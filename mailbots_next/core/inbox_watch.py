# -*- coding: utf-8 -*-
"""任务46（v2）：洋本人 3 个收信夹的超期未读只读扫描器。

只读三件事：select(readonly=True) + conn.uid("SEARCH", ...) + conn.uid("FETCH", ... BODY.PEEK[HEADER])。
绝不取全文、绝不写邮件状态、绝不拿序号当 UID；不复用现有收信轮询器
（其 on_raw 会进 process_email 入队/推进水位/标已读，会污染现有流水线）。
"""
import imaplib
import re
import email
import email.policy
import threading
import time
from datetime import datetime, timedelta, timezone

from ..config import settings
from ..config.secrets import get_accounts
from .log import get_logger

_log = get_logger(__name__)

MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}
_REPLY_RE = re.compile(r"^\s*(?:Re|RE|Fw|FW|Fwd|回复|答复|转发)\s*[:：]\s*")
_DATE_RE = re.compile(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})\s+(\d{2}:\d{2}:\d{2})\s+([+-]\d{4})")
_INTERNALDATE_FMT = "%d-%m-%Y %H:%M:%S %z"  # 含 %m 不含 %b：月份已手工映射，避免 locale 影响
_MAX_PER_FOLDER = 200


def parse_internaldate(raw: str):
    """'16-Dec-2026 10:32:00 +0800' -> aware datetime；解析不了返回 None。

    不用 email.utils.parsedate_to_datetime：Python 3.13 对 IMAP 两位日期串会抛 ValueError。
    非法/空值/非英文月份一律返回 None，不抛异常。
    """
    if not raw:
        return None
    m = _DATE_RE.search(str(raw))
    if not m or m.group(2) not in MONTHS:
        return None
    day, mon, year, hms, tz = m.groups()
    try:
        return datetime.strptime(
            f"{int(day):02d}-{MONTHS[mon]:02d}-{year} {hms} {tz}", _INTERNALDATE_FMT)
    except ValueError:
        return None


def strip_reply_prefixes(subject: str) -> str:
    """剥掉连续 Re:/回复:/转发:/Fw: 前缀，返回规范主题（折叠同主题回复链用）。"""
    s = subject or ""
    while True:
        new = _REPLY_RE.sub("", s)
        if new == s:
            return s
        s = new


def _head(msg, name: str) -> str:
    try:
        return str(msg.get(name) or "")
    except Exception:
        return ""


def scan_once(conn) -> list:
    """一条只读连接遍历 WATCH_FOLDERS，返回超期未读事件 dict 列表；绝不写任何邮件状态。"""
    events = []
    now = datetime.now(timezone.utc)
    overdue = settings.WATCH_OVERDUE_SEC
    account = settings.WATCH_ACCOUNT

    for folder_name, folder_utf7 in settings.WATCH_FOLDERS:
        try:
            typ, _ = conn.select('"%s"' % folder_utf7, readonly=True)
            if typ != "OK":
                _log.warning(f"watch select failed | folder={folder_name} | typ={typ}")
                continue

            # 🔴 真实 UID：绝不拿 sequence number 当 uid（bounce.py:172-179「绝不回退序号」）
            typ, data = conn.uid("SEARCH", None, "UNSEEN")
            if typ != "OK":
                _log.warning(f"watch uid search failed | folder={folder_name} | typ={typ}")
                continue
            uids = [int(x) for x in (data[0] or b"").split() if x.isdigit()]
            if len(uids) > _MAX_PER_FOLDER:
                _log.warning(f"watch uid candidates over cap | folder={folder_name} | "
                             f"total={len(uids)} | cap={_MAX_PER_FOLDER}")
                uids = uids[:_MAX_PER_FOLDER]

            for uid in uids:
                try:
                    ftyp, fdata = conn.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[HEADER])")
                    if ftyp != "OK" or not fdata or not isinstance(fdata[0], tuple):
                        _log.warning(f"watch uid fetch empty | folder={folder_name} | uid={uid} | typ={ftyp}")
                        continue

                    # data[0] 是 tuple：item[0] 为 bytes 头（含 INTERNALDATE），item[1] 为头正文
                    header_meta = fdata[0][0] if fdata[0] else b""
                    head_bytes = fdata[0][1] if len(fdata[0]) > 1 else b""
                    m = re.search(rb'INTERNALDATE "([^"]+)"', header_meta or b"")
                    internaldate = parse_internaldate(
                        m.group(1).decode("ascii", "replace") if m else "")
                    if internaldate is None:
                        continue

                    age = (now - internaldate).total_seconds()
                    if age < overdue:
                        continue

                    msg = email.message_from_bytes(head_bytes or b"", policy=email.policy.default)
                    subject = _head(msg, "Subject")
                    sender = _head(msg, "From")
                    events.append({
                        "owner": account,
                        "account": account,
                        "folder": folder_name,
                        "uid": int(uid),
                        "message_id": _head(msg, "Message-ID"),
                        "subject": subject,
                        "subject_norm": strip_reply_prefixes(subject),
                        "sender": sender,
                        "arrived_at": internaldate.isoformat(),
                        "age_sec": int(age),
                        "kind": "inbox_overdue",
                        "detail": f"{folder_name} 未读超 {int(age)} 秒，需人工处理",
                    })
                except Exception as e:
                    _log.warning(f"watch uid fetch failed | folder={folder_name} | uid={uid} | {e}")
                    continue
        except Exception as e:
            _log.error(f"watch folder failed | folder={folder_name} | {e}")
            continue
    return events


def run_watch_loop(stop_event) -> None:
    """daemon 线程入口：每 WATCH_POLL_SEC 跑一次 scan_once，异常只记日志不中断。"""
    from . import watch_notice  # 函数内延迟 import，避免模块级循环依赖

    try:
        watch_notice.init_db()
    except Exception as e:
        _log.error(f"watch notice init_db failed | {e}")

    while not stop_event.wait(settings.WATCH_POLL_SEC):
        conn = None
        try:
            conn = imaplib.IMAP4_SSL(settings.IMAP_SERVER, settings.IMAP_PORT)
            conn.login(settings.WATCH_ACCOUNT, get_accounts().get(settings.WATCH_ACCOUNT, ""))
            events = scan_once(conn)
            watch_notice.record_events(events)
        except Exception as e:
            _log.error(f"watch loop round failed | {e}")
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
