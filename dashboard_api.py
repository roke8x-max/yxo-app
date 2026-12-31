# -*- coding: utf-8 -*-
"""任务 48 · 个人驾驶舱（前端 dashboard.html / dashboard.css / dashboard.js）后端接口。

严格白名单增量模块：由 admin_api.py 在末尾调用 register_routes(admin_bp) 挂到既有 admin 蓝图，
不新增蓝图、不改 app.py；全部路由登记 auth/rbac.py，权限沿用 record:read（写操作走既有 CSRF）。

接口清单（02_TASK.md §6 / 03_data_sources.md N1–N6 / N11）：
  GET  /api/dashboard/snapshot           N11 单一聚合快照（指标 / badge / 分组计数 / 三队列 / 通知 / 日历 / 转发 / 待办 / 批次 / 运踪）
  GET  /api/dashboard/mail_detail        N1  邮件详情（只读 BODY.PEEK[]，永不置 Seen）
  POST /api/dashboard/mail_forward       N2  编辑后转发（幂等键由后端生成；成功后再标已读）
  POST /api/dashboard/attachment_upload  N3  附件上传 / 元数据校验
  POST /api/dashboard/attachment_delete  N3  附件删除
  POST /api/dashboard/mail_action        N4  处置台动作（立即重判 / 重试转发 / 标记已处理 / 转人工 / 确认放行 / 退回重判）
  POST /api/dashboard/todos              手写待办持久化（add / toggle / delete）

任务 50 增量（R6 / R8 / R9；R7 移出待主表改造）：
  GET  /api/dashboard/snapshot           tracking 每条补 time/loc/days/level/delivered；manual 行补公司/负责人真值
  POST /api/dashboard/tracking_delivered R6「已送达」（op=deliver；op=undo 预留给后续 R7）
  GET  /api/dashboard/attachment_stream  R8 附件只读文件流（HMAC token + record:read + 白名单 + 10MB + Range，不置 Seen）
  GET  /api/dashboard/attachment_preview R8 Excel 后端转 HTML 分页预览（PDF 走浏览器内置/attachment_stream）
  GET  /api/dashboard/station_dict       中俄英站名别名字典（Issue #89）
  GET  /api/dashboard/tracking_debug     按箱号返回运踪状态（验收反证用）
  GET  /api/dashboard/mail_detail        N1 att[] 增量返回 HMAC 签名 token（R8）

数据源：
  - 通知 / 三队列：8765 内部接口（X-Forward-Secret），主站不 import mailbots_next 的业务写路径；
    读 bot_config.db（只读）取公司收件人与负责人；读 yxo.db（只读）取主库记录 / 舱单批次 / 待办。
  - 转发流水：旧 mailbots/data/forward_log.db + 新 bot_config.db:forward_log（sent_local 分天，零去重）。
"""
import base64
import email
import email.policy
import hashlib
import hmac
import html as _html
import imaplib
import io
import json
import os
import re
import smtplib
import sqlite3
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import config
import dashboard_tracking as dtrack

# 负责人邮箱 → 中文姓名（全仓唯一映射表 WeComNotifier._WECOM_NAME_BY_EMAIL 的同值镜像；
# 仅用于把 bot_config owner 行的 email 显示成姓名，公司 → 负责人关系永远从 bot_config 读）。
EMAIL_NAME = {
    "maoxiaoyang@cqtransit.com": "毛骁洋",
    "yangyawen@cqtransit.com": "杨雅雯",
    "fengqian@cqtransit.com": "冯茜",
    "hanwenhao@cqtransit.com": "韩文豪",
}
ATT_WHITELIST = (".pdf", ".xls", ".xlsx")
ATT_MAX_BYTES = 10 * 1024 * 1024


# ---------------------------------------------------------------- 路径与连接
def _bot_config_db():
    return os.environ.get("BOT_CONFIG_DB_PATH") or os.path.join(
        config.BASE, "mailbots_next", "data", "bot_config.db")


def _dedup_db():
    return os.environ.get("DEDUP_DB_PATH") or os.path.join(
        config.BASE, "mailbots_next", "data", "dedup.db")


def _legacy_fwd_db():
    return os.environ.get("LEGACY_FORWARD_LOG_PATH") or os.path.join(
        config.BASE, "mailbots", "data", "forward_log.db")


def _secrets_path():
    return os.environ.get("MAILBOT_SECRETS_PATH") or os.path.join(
        config.BASE, "mailbots_next", "secrets.json")


def _secrets():
    try:
        with open(_secrets_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _accounts():
    acc = dict(_secrets().get("ACCOUNTS") or {})
    for mail in EMAIL_NAME:
        key = "MAIL_PWD_" + mail.replace("@", "_").replace(".", "_")
        if mail not in acc and os.environ.get(key):
            acc[mail] = os.environ[key]
    return acc


def _ro_conn(path):
    """只读打开 sqlite；文件缺失/损坏返回 None（不抛）。"""
    try:
        if not path or not os.path.isfile(path):
            return None
        conn = sqlite3.connect("file:" + str(path).replace("\\", "/") + "?mode=ro", uri=True,
                               timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def _yxo_path():
    return getattr(config, "DB_PATH", "") or os.path.join(config.BASE, "data", "yxo.db")


def _now_local():
    return datetime.now().astimezone()


def _today():
    return _now_local().strftime("%Y-%m-%d")


def _parse_dt(s):
    """尽量把字符串时间解析成带时区的 datetime；解析失败返回 None。"""
    s = str(s or "").strip()
    if not s:
        return None
    try:
        if "T" in s or "+" in s[10:] or s.endswith("Z"):
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d
        d = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        return d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _hhmm(s):
    d = _parse_dt(s)
    if d is None:
        return ""
    return d.astimezone().strftime("%H:%M")


def _date_of(s):
    d = _parse_dt(s)
    if d is None:
        return str(s or "")[:10]
    return d.astimezone().strftime("%Y-%m-%d")


def _sender_email(raw):
    s = str(raw or "")
    m = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", s)
    return m.group(0) if m else s.strip()


def _ref_encode(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _ref_decode(ref):
    try:
        pad = "=" * (-len(str(ref)) % 4)
        raw = base64.urlsafe_b64decode(str(ref) + pad)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _ref_canon(ref_raw):
    """把客户端传回的 ref 字符串规范化成后端可重算的同一串（R8 token 绑定用）。"""
    ref = _ref_decode(ref_raw)
    return _ref_encode(ref) if ref else ""


def _mail_post(path, payload):
    from admin_api import _mailbot_post
    return _mailbot_post(path, payload)


# ---------------------------------------------------------------- 组织配置（bot_config.db，只读）
def load_org():
    """公司收件人 / 负责人（唯一来源 bot_config.db，不手写映射）。"""
    org = {"companies": {}, "company_owner": {}, "owner_mail": {}, "owners_email": {}}
    conn = _ro_conn(_bot_config_db())
    if conn is None:
        return org
    try:
        for r in conn.execute(
                "SELECT bot, scope, key, to_addrs, cc_addrs, extra FROM bot_config "
                "WHERE bot IN ('all', '') AND scope IN ('company', 'owner') ORDER BY id"):
            key = str(r["key"] or "").strip()
            if not key:
                continue
            if r["scope"] == "company":
                try:
                    to = json.loads(r["to_addrs"] or "[]")
                except Exception:
                    to = []
                try:
                    cc = json.loads(r["cc_addrs"] or "[]")
                except Exception:
                    cc = []
                org["companies"][key] = {"to": [str(x) for x in (to or [])],
                                         "cc": [str(x) for x in (cc or [])]}
            else:
                try:
                    extra = json.loads(r["extra"] or "{}")
                except Exception:
                    extra = {}
                email_addr = str((extra or {}).get("email") or "").strip()
                if not email_addr:
                    continue
                name = EMAIL_NAME.get(email_addr, email_addr)
                org["owners_email"][key] = email_addr
                org["company_owner"][key] = name
                org["owner_mail"][name] = email_addr
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return org


# ---------------------------------------------------------------- 通知 / 队列（46 号契约）
def _owner_for_item(it, org, fallback_user):
    owner_raw = str(it.get("owner") or "")
    if owner_raw in EMAIL_NAME:
        return EMAIL_NAME[owner_raw]
    if "@" in owner_raw:
        return EMAIL_NAME.get(owner_raw, owner_raw)
    company = str(it.get("company") or "")
    if company and company in org["company_owner"]:
        return org["company_owner"][company]
    return owner_raw or fallback_user


# ---------------------------------------------------------------- R9：manual 队列公司 / 负责人 enrichment
# 唯一来源：dedup.db:error_queue（按 message_id 取 raw_hex / extra）；口径复用 46 号 _enrich/_mail_summary：
#   - extra 里有 company / 负责公司 直接用（46 号 _mail_summary 同口径）；
#   - 否则从 raw_hex 原始邮件正文/附件名匹配已知公司名，或用箱号/客编回查主库 records.开票子公司名称；
#   - 负责人映射复用 48 号 load_org()（bot_config company/owner 行），无法判定时返回空串，不再按当前用户兜底。
_BOX_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{4}\d{7}(?![A-Za-z0-9])")
_CODE_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]{3,}")
_REC_COMPANY_CACHE = {"path": None, "mtime": None, "box": {}, "code": {}, "names": set()}


def _records_company_index():
    """主库 records → {箱号: 公司} / {客户编码: 公司} / 公司名集合（带 mtime 缓存，只读）。"""
    path = _yxo_path()
    try:
        mt = os.path.getmtime(path) if path else None
    except Exception:
        mt = None
    if _REC_COMPANY_CACHE["path"] == path and _REC_COMPANY_CACHE["mtime"] == mt \
            and (_REC_COMPANY_CACHE["box"] or _REC_COMPANY_CACHE["code"]):
        return _REC_COMPANY_CACHE
    box_map, code_map, names = {}, {}, set()
    for r in _record_rows():
        comp = str(r.get("开票子公司名称") or "").strip()
        if not comp:
            continue
        names.add(comp)
        box = str(r.get("箱号") or "").strip().upper()
        code = str(r.get("客户编码") or "").strip()
        if box:
            box_map.setdefault(box, comp)
        if code:
            code_map.setdefault(code, comp)
    _REC_COMPANY_CACHE.update({"path": path, "mtime": mt, "box": box_map,
                               "code": code_map, "names": names})
    return _REC_COMPANY_CACHE


def _error_queue_raw(message_id):
    """R9：按 message_id 从 dedup.db error_queue 取 (extra, raw_bytes)。读不到返回 ('', b'')。"""
    mid = str(message_id or "").strip()
    if not mid:
        return "", b""
    conn = _ro_conn(_dedup_db())
    if conn is None:
        return "", b""
    try:
        extra = ""
        raw = b""
        try:
            r = conn.execute(
                "SELECT extra FROM error_queue WHERE message_id=? AND COALESCE(extra,'')<>'' "
                "AND extra<>'{}' ORDER BY id DESC LIMIT 1", (mid,)).fetchone()
            if r and r["extra"]:
                extra = str(r["extra"])
        except Exception:
            extra = ""
        try:
            r2 = conn.execute(
                "SELECT raw_hex FROM error_queue WHERE message_id=? AND COALESCE(raw_hex,'')<>'' "
                "ORDER BY id DESC LIMIT 1", (mid,)).fetchone()
            if r2 and r2["raw_hex"]:
                raw = bytes.fromhex(str(r2["raw_hex"]))
        except Exception:
            raw = b""
        return extra, raw
    except Exception:
        return "", b""
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _company_from_mail_text(subject, body, att_names, org):
    """从邮件文本（主题 / 正文 / 附件名）判定负责公司：先公司名直配，再箱号 / 客编回查主库。"""
    text = "\n".join(str(x or "") for x in [subject, body, " ".join(att_names or [])])
    if not text.strip():
        return ""
    known = [c for c in (org.get("companies") or {}).keys() if c]
    try:
        known += [c for c in _records_company_index()["names"] if c and c not in known]
    except Exception:
        pass
    for comp in sorted(set(known), key=len, reverse=True):
        if comp and comp in text:
            return comp
    try:
        idx = _records_company_index()
    except Exception:
        idx = None
    if idx:
        for box in _BOX_TOKEN_RE.findall(text):
            comp = idx["box"].get(box.upper())
            if comp:
                return comp
        for tok in _CODE_TOKEN_RE.findall(text):
            comp = idx["code"].get(tok)
            if comp:
                return comp
    return ""


def _manual_company_owner(it, org):
    """R9：manual 队列项 → {"company": 公司, "owner": 负责人真值}（无法判定均为空串）。"""
    company = str(it.get("company") or "").strip()
    extra_sp, raw = _error_queue_raw(it.get("message_id") or "")
    if not company and extra_sp:
        try:
            obj = json.loads(extra_sp)
            if isinstance(obj, dict):
                company = str(obj.get("company") or obj.get("负责公司") or "").strip()
        except Exception:
            pass
    if not company and raw:
        try:
            mail = _parse_mail(raw)
            company = _company_from_mail_text(mail.get("subject") or "", mail.get("body") or "",
                                              [a.get("name") for a in (mail.get("att") or [])], org)
        except Exception:
            company = ""
    owner = str(org.get("company_owner", {}).get(company) or "") if company else ""
    if not owner and str(it.get("owner") or ""):
        owner = _owner_for_item(it, org, "")
    return {"company": company, "owner": owner}


def _build_notices(raw_items, org, now, current_user):
    out = []
    for it in raw_items or []:
        kind = str(it.get("kind") or "")
        subject = str(it.get("subject") or "")
        arrived = str(it.get("arrived_at") or "")
        owner_name = _owner_for_item(it, org, current_user)
        if kind == "manual":
            # R9：manual 通知项也补真实负责人；无真值留空，不再按当前用户兜底
            try:
                owner_name = _manual_company_owner(it, org).get("owner") or ""
            except Exception:
                owner_name = ""
        sender_mail = _sender_email(it.get("sender") or "")
        if kind == "inbox_overdue":
            gs = int(it.get("group_size") or 1)
            dt = _parse_dt(arrived)
            mins = int((now - dt.astimezone()).total_seconds() // 60) if dt else 0
            folder = str(it.get("folder") or "")
            m = f"{folder} · {sender_mail} · 超期 {max(0, mins)} 分钟"
            if gs > 1:
                m += f" · 共 {gs} 封"
            out.append({
                "id": str(it.get("id") or ""), "kind": "inbox_overdue", "group": "not_entered",
                "owner": owner_name, "subject": subject, "groupSize": gs, "m": m,
                "detail": str(it.get("detail") or ""), "arrived_at": arrived, "sender": sender_mail,
            })
        elif kind in ("pool", "error", "manual"):
            if kind == "pool":
                m = "未发出 · 每 5 分钟重判"
            elif kind == "error":
                m = "待处理 · 未转走 · 待重试"
            else:
                m = "人工待确认 · 禁止自动放行"
            out.append({
                "id": str(it.get("id") or ""), "kind": kind, "group": "in_pipeline",
                "owner": owner_name, "subject": subject, "groupSize": int(it.get("group_size") or 1),
                "m": m, "detail": str(it.get("detail") or ""), "arrived_at": arrived,
                "sender": sender_mail,
            })
    out.sort(key=lambda x: str(x.get("arrived_at") or ""), reverse=True)
    return out


def _build_pool_rows(pool_items, org, current_user, now):
    rows = []
    for it in pool_items or []:
        mid = str(it.get("message_id") or "")
        rk = str(it.get("row_key") or "")
        retry = int(it.get("retry_count") or 0)
        max_r = 5
        stopped = retry >= max_r
        last = it.get("last_try_at") or it.get("claimed_at") or ""
        nxt = ""
        dt = _parse_dt(last)
        if dt is not None:
            nxt = (dt.astimezone() + timedelta(minutes=5)).strftime("%H:%M")
        sender_raw = it.get("sender") or ""
        rows.append({
            "q": "未发出", "k": "pool", "s": str(it.get("subject") or ""),
            "f": _sender_email(sender_raw), "o": _owner_for_item(it, org, current_user),
            "t": _hhmm(last), "st": "未转走 · 已达重试上限" if stopped else "未转走 · 待重判",
            "tag": "warn", "retries": retry, "maxRetries": max_r, "nextRetry": nxt,
            "stopped": stopped, "ref": _ref_encode({"k": "pool", "mid": mid, "rk": rk}),
            "id": mid, "row_key": rk, "account": str(it.get("account") or ""),
            "folder": str(it.get("folder") or ""), "uid": int(it.get("uid") or 0),
            "message_id": mid, "company": str(it.get("company") or ""),
            "sender_full": sender_raw,
        })
    return rows


def _build_error_rows(error_items, org, current_user):
    rows = []
    for it in error_items or []:
        eid = it.get("id")
        st = str(it.get("status") or "pending")
        sender_raw = it.get("sender") or ""
        rows.append({
            "q": "待处理", "k": "error", "s": str(it.get("subject") or ""),
            "f": _sender_email(sender_raw), "o": _owner_for_item(it, org, current_user),
            "t": _hhmm(it.get("created_at") or it.get("arrived_at") or ""),
            "st": "未转走 · 需人工处理" if st == "manual" else "未转走 · 待重试",
            "tag": "danger", "ref": _ref_encode({"k": "error", "id": eid}),
            "id": eid, "status": st, "account": str(it.get("account") or ""),
            "folder": str(it.get("folder") or ""), "uid": int(it.get("uid") or 0),
            "message_id": str(it.get("message_id") or ""),
            "company": str(it.get("company") or ""), "sender_full": sender_raw,
        })
    return rows


def _build_manual_rows(manual_items, org, current_user):
    """R9：manual 行补齐真实公司 / 负责人（无真值时留空，不再按当前用户兜底）。"""
    rows = []
    for it in manual_items or []:
        mid = it.get("id")
        sender_raw = it.get("sender") or ""
        try:
            enr = _manual_company_owner(it, org)
        except Exception:
            enr = {"company": str(it.get("company") or ""), "owner": ""}
        company = enr.get("company") or str(it.get("company") or "")
        owner = enr.get("owner") or ""
        rows.append({
            "q": "人工待确认", "k": "manual", "s": str(it.get("subject") or ""),
            "f": _sender_email(sender_raw), "o": owner,
            "t": _hhmm(it.get("arrived_at") or ""), "st": "待人工确认", "tag": "",
            "ref": _ref_encode({"k": "manual", "id": mid}),
            "id": mid, "account": str(it.get("account") or ""),
            "folder": str(it.get("folder") or ""), "uid": int(it.get("uid") or 0),
            "message_id": str(it.get("message_id") or ""),
            "company": company, "owner": owner, "sender_full": sender_raw,
        })
    return rows


def _build_inbox_rows(raw_items, org, now, current_user):
    rows = []
    for it in raw_items or []:
        if str(it.get("kind") or "") != "inbox_overdue":
            continue
        gs = int(it.get("group_size") or 1)
        arrived = str(it.get("arrived_at") or "")
        dt = _parse_dt(arrived)
        mins = int((now - dt.astimezone()).total_seconds() // 60) if dt else 0
        sender_raw = it.get("sender") or ""
        st = f"未进入自动转发流程 · 超期 {max(0, mins)} 分钟"
        if gs > 1:
            st += f" · 共 {gs} 封"
        rows.append({
            "q": "未进入流程", "k": "inbox", "s": str(it.get("subject") or ""),
            "f": _sender_email(sender_raw), "o": _owner_for_item(it, org, current_user),
            "t": _hhmm(arrived), "st": st, "tag": "",
            "ref": _ref_encode({"k": "inbox", "nid": str(it.get("id") or ""),
                                "uid": int(it.get("uid") or 0),
                                "folder": str(it.get("folder") or ""),
                                "account": str(it.get("account") or ""),
                                "mid": str(it.get("message_id") or "")}),
            "id": str(it.get("id") or ""), "uid": int(it.get("uid") or 0),
            "folder": str(it.get("folder") or ""), "account": str(it.get("account") or ""),
            "message_id": str(it.get("message_id") or ""), "groupSize": gs,
            "company": "", "sender_full": sender_raw,
        })
    return rows


# ---------------------------------------------------------------- 主库记录 / 舱单批次 / 转发流水
def _record_rows():
    conn = _ro_conn(_yxo_path())
    if conn is None:
        return []
    try:
        rows = conn.execute(
            'SELECT "客户编码","箱号","班列号","发班时间","口岸","目的站","开票子公司名称",'
            '"箱属","状态","班列类型" FROM records '
            "WHERE COALESCE(is_deleted,0)=0 AND COALESCE(\"状态\",'')<>'退舱'").fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _rec_to_ui(r):
    return {
        "code": str(r.get("客户编码") or ""),
        "box": str(r.get("箱号") or ""),
        "company": str(r.get("开票子公司名称") or ""),
        "boxType": str(r.get("箱属") or ""),
        "port": str(r.get("口岸") or ""),
        "dest": str(r.get("目的站") or ""),
        "waybill": "",
        "rawDate": str(r.get("发班时间") or ""),
        "train": str(r.get("班列号") or ""),
    }


def _build_calendar(records):
    cal = {}
    for r in records:
        date = str(r.get("发班时间") or "")[:10]
        train = str(r.get("班列号") or "").strip()
        if not train or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            continue
        day = cal.setdefault(date, {})
        tr = day.get(train)
        if tr is None:
            tr = {"train": train, "dest": str(r.get("目的站") or ""), "rows": [], "kind": ""}
            day[train] = tr
        # 任务51 P10：班列带班列类型（专列/散舱），前端日历按类型配色；同班列多类型时归并标注
        kind = str(r.get("班列类型") or "").strip()
        if kind and kind not in (tr.get("kind") or ""):
            tr["kind"] = (tr["kind"] + "/" + kind) if tr["kind"] else kind
        tr["rows"].append(_rec_to_ui(r))
    out = {}
    for date, trains in cal.items():
        out[date] = list(trains.values())
    return out


def _train_summary():
    try:
        from app import api_train_summary as _train_summary_view
        resp = _train_summary_view()
        data = json.loads(resp.get_data(as_text=True))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _build_unshipped(records, today=None):
    """任务51 P3：未发运班列改主库口径——按主库 发班时间[:10] > 今天 聚合班列，
    不筛班列类型（专列/散舱都算），_record_rows 已排除退舱/软删；口径与发班日历
    （_build_calendar 按发班时间聚合）对齐，每行明细带客编/箱号，点开可查。"""
    if today is None:
        today = _today()
    groups = {}
    for r in records:
        date = str(r.get("发班时间") or "")[:10]
        train = str(r.get("班列号") or "").strip()
        # 与 _build_calendar 同口径：无班列号的记录不构成「班列」，日历也不会展示
        if not train or not re.match(r"^\d{4}-\d{2}-\d{2}$", date) or date <= today:
            continue
        key = (train, date)
        g = groups.setdefault(key, {"train": train, "dest": "",
                                    "port": "", "date": date, "rows": []})
        if not g["dest"]:
            g["dest"] = str(r.get("目的站") or "")
        if not g["port"]:
            g["port"] = str(r.get("口岸") or "")
        g["rows"].append(_rec_to_ui(r))
    return [groups[k] for k in sorted(groups, key=lambda k: (k[1], k[0]))]


def _tracking_candidates(records, today):
    """R6：主库候选（48 号原口径，不改判定）：已发运专列在运箱（排除退舱/软删/散舱/未发运/未到发班日）。"""
    unshipped_trains = {str(t.get("train") or "") for t in _train_summary()
                        if str(t.get("status") or "") == "未发运"}
    out = []
    for r in records:
        box = str(r.get("箱号") or "").strip()
        depart = str(r.get("发班时间") or "")[:10]
        if not box or not re.match(r"^\d{4}-\d{2}-\d{2}$", depart) or depart > today:
            continue
        if str(r.get("班列类型") or "") != "专列":
            continue
        if str(r.get("班列号") or "").strip() in unshipped_trains:
            continue
        out.append({
            "box": box, "code": str(r.get("客户编码") or ""),
            "company": str(r.get("开票子公司名称") or ""),
            "train": str(r.get("班列号") or ""), "depart": depart,
            "dest": str(r.get("目的站") or ""),
        })
    return out


def _build_tracking(records, today, sync=True):
    """R6 运踪信息：主库候选（48 号筛选） + 邮件运踪最新位置/时间（dashboard_tracking）。
    days = max(0, 今天 − max(发班日, 最新运踪日))；>5 notice / >10 alarm；按 days 倒序；
    delivered=1（终点命中自动 / 人工点已送达）关闭该箱展示。"""
    cands = _tracking_candidates(records, today)
    if sync and cands:
        try:
            dtrack.sync_tracking(cands, accounts=_accounts())
        except Exception:
            pass  # 同步失败不影响快照返回已持久化状态
    state = {}
    try:
        state = dtrack.load_state() or {}
    except Exception:
        state = {}
    by_box = {}
    for (code, box), row in state.items():
        by_box.setdefault(box, row)
    out = []
    for c in cands:
        box = c["box"]
        st = state.get((c["code"], box)) or by_box.get(box)
        if st and int(st.get("delivered") or 0):
            continue
        tracking_at = str((st or {}).get("tracking_at") or "")
        loc_raw = str((st or {}).get("loc") or "")
        loc = dtrack.norm_station(loc_raw) if loc_raw else ""
        days = dtrack.tracking_days(c["depart"], tracking_at, today)
        out.append({
            "box": box, "code": c["code"], "company": c["company"],
            "train": c["train"], "depart": c["depart"],
            "time": tracking_at, "loc": loc,
            "days": int(days), "level": dtrack.tracking_level(days),
            "delivered": False,
        })
    out.sort(key=lambda x: x["box"])
    out.sort(key=lambda x: (x["days"], x["depart"]), reverse=True)
    return out[:80]


def _build_batches():
    conn = _ro_conn(_yxo_path())
    if conn is None:
        return []
    out = []
    try:
        batches = conn.execute(
            "SELECT batch_id, batch_type, source_files, operator, created_at FROM import_batch "
            "WHERE COALESCE(reverted,0)=0 ORDER BY created_at DESC LIMIT 5").fetchall()
        for b in batches:
            bid = b["batch_id"]
            cols = ['"客户编码"', "箱号", "field", "old_value", "new_value", "action"]
            try:
                cols.append('"负责公司"')
                sel = ",".join(cols)
                logs = conn.execute(
                    f"SELECT {sel} FROM update_log WHERE batch_id=? "
                    "AND COALESCE(reverted,0)=0 ORDER BY id", (bid,)).fetchall()
                has_co = True
            except Exception:
                sel = ",".join(cols[:-1])
                logs = conn.execute(
                    f"SELECT {sel} FROM update_log WHERE batch_id=? "
                    "AND COALESCE(reverted,0)=0 ORDER BY id", (bid,)).fetchall()
                has_co = False
            updated, added = [], []
            for lg in logs:
                action = str(lg["action"] or "")
                field = str(lg["field"] or "")
                code = str(lg["客户编码"] or "")
                co = str(lg["负责公司"] or "") if has_co else ""
                if field in ("(新增专列箱)", "(新增)") or action == "增":
                    added.append({"code": code, "co": co})
                else:
                    fld = "客户编码（后缀变更）" if field == "客户编码" else field
                    updated.append({"code": code, "co": co, "field": fld,
                                    "old": str(lg["old_value"] or ""),
                                    "now": str(lg["new_value"] or "")})
            if not updated and not added:
                continue
            out.append({
                "id": str(bid), "time": str(b["created_at"] or "")[:16],
                "operator": str(b["operator"] or ""), "source": str(b["source_files"] or ""),
                "updated": updated, "added": added,
            })
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def _build_manifest_notice(batches, current_user):
    if not batches:
        return None
    n = len(batches)
    upd = sum(len(b.get("updated") or []) for b in batches)
    add = sum(len(b.get("added") or []) for b in batches)
    latest = batches[0]
    t = str(latest.get("time") or "")
    m = f"舱单导入 · {t[5:10] if len(t) >= 10 else t} {t[11:16]} · 点击查看批次明细"
    return {
        "id": "manifest:" + str(latest.get("id") or ""), "kind": "manifest", "group": "manifest",
        "owner": current_user, "subject": f"最新舱单导入变动：{n} 个批次 · 更新 {upd} 项 / 新增客编 {add} 个",
        "groupSize": 1, "m": m,
        "detail": "按批次展示更新的结果与导入的新记录客编",
        "arrived_at": t, "sender": "",
    }


def _legacy_rows(day_start=None, day_only=None):
    conn = _ro_conn(_legacy_fwd_db())
    if conn is None:
        return []
    out = []
    try:
        if day_only:
            cur = conn.execute(
                "SELECT robot, ts, owner, company, code, box, subject FROM forward_log "
                "WHERE day=? AND test=0 ORDER BY ts", (day_only,))
        else:
            cur = conn.execute(
                "SELECT robot, ts, owner, company, code, box, subject, day FROM forward_log "
                "WHERE day>=? AND test=0 ORDER BY ts", (day_start,))
        for r in cur:
            ts = str(r["ts"] or "")
            d = {
                "robot": str(r["robot"] or "?").strip(), "time": ts[11:16], "t": ts[11:16],
                "company": str(r["company"] or ""), "code": str(r["code"] or ""),
                "box": str(r["box"] or ""), "subject": str(r["subject"] or ""),
                "date": ts[:10], "src": "旧库", "train": "",
            }
            out.append(d)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def _new_fwd_rows(day=None, day_start=None):
    conn = _ro_conn(_bot_config_db())
    if conn is None:
        return []
    out = []
    try:
        if day:
            cur = conn.execute(
                "SELECT robot, sent_local, company, code, box, train_no, subject FROM forward_log "
                "WHERE sent_local LIKE ? ORDER BY sent_local", (day + "%",))
        else:
            cur = conn.execute(
                "SELECT robot, sent_local, company, code, box, train_no, subject FROM forward_log "
                "WHERE sent_local >= ? ORDER BY sent_local", (day_start + " 00:00:00",))
        for r in cur:
            st = str(r["sent_local"] or "")
            d = {
                "robot": str(r["robot"] or "").strip() or "手动", "time": st[11:16], "t": st[11:16],
                "company": str(r["company"] or ""), "code": str(r["code"] or ""),
                "box": str(r["box"] or ""), "subject": str(r["subject"] or ""),
                "date": st[:10], "src": "新系统", "train": str(r["train_no"] or ""),
            }
            out.append(d)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def _today_forward_rows(day):
    rows = _legacy_rows(day_only=day) + _new_fwd_rows(day=day)
    rows.sort(key=lambda r: r.get("time") or "")
    return rows


def _fwd_history(day_start):
    rows = _legacy_rows(day_start=day_start) + _new_fwd_rows(day_start=day_start)
    rows.sort(key=lambda r: (r.get("date") or "", r.get("time") or ""), reverse=True)
    return rows[:500]


def _train_digits(s):
    """取班列号中的数字段（如 1127-1 → 1127），用于与 tracking_state 的 train 对齐。"""
    m = re.search(r"(\d{3,6})", str(s or ""))
    return m.group(1) if m else ""


def _enrich_fwd_rows(rows):
    """任务51 P6：运踪类转发记录补 train/箱摘要。映射唯一来源 dashboard_tracking_state
    （与运踪信息卡片 R6 判定同一套数据），按（负责公司, 班列数字）聚合为
    「train N · M 箱」摘要 + box_list（客编/箱号明细）；无映射留空、不回猜主库。
    只读映射，不改转发记录本身口径与 R6 判定。"""
    try:
        fmap = dtrack.boxes_by_train() or {}
    except Exception:
        fmap = {}
    out = []
    idx = {}
    for r in rows:
        robot = str(r.get("robot") or "").strip()
        code = str(r.get("code") or "").strip()
        box = str(r.get("box") or "").strip()
        tno = str(r.get("train") or "").strip()  # 新库 train_no；旧库恒空
        digits = _train_digits(tno)
        is_tracking = ("trac" in robot.lower()) or (not code and not box and digits)
        if not is_tracking or not digits:
            out.append(r)
            continue
        key = (str(r.get("company") or ""), digits)
        boxes = []
        for src in (fmap.get(tno) or fmap.get(digits) or []):
            item = {"code": str(src.get("code") or ""), "box": str(src.get("box") or "")}
            if item not in boxes:
                boxes.append(item)
        hit = idx.get(key)
        if boxes and hit is not None:
            # 同（公司, 班列）多封邮件：并入既有聚合行，时间取最早一封
            hit["t"] = min(str(hit.get("t") or "99:99"), str(r.get("t") or "99:99"))
            hit["time"] = hit["t"]
            hit["date"] = min(str(hit.get("date") or ""), str(r.get("date") or ""))
            continue
        if boxes:
            agg = dict(r)
            agg["train_no"] = digits
            agg["box_list"] = boxes
            agg["box_count"] = len(boxes)
            idx[key] = agg
            out.append(agg)
        else:
            # 无映射：逐封保留原样（客编/箱号留空），不猜主库
            out.append(r)
    return out


# ---------------------------------------------------------------- 待办持久化（yxo.db user_state）
def _state_conn():
    conn = sqlite3.connect(_yxo_path(), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS user_state (user TEXT, key TEXT, value TEXT, "
                 "PRIMARY KEY (user, key))")
    return conn


def _todos_load(user, today):
    items = []
    conn = _ro_conn(_yxo_path())
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT value FROM user_state WHERE user=? AND key='dashboard_todos'",
                (user,)).fetchone()
            if row and row["value"]:
                data = json.loads(row["value"])
                if isinstance(data, list):
                    items = [x for x in data if isinstance(x, dict)]
        except Exception:
            items = []
        finally:
            try:
                conn.close()
            except Exception:
                pass
    # 每日 24:00 归档：已完成且日期早于今天的 → archived
    changed = False
    for it in items:
        if it.get("done") and not it.get("archived") and str(it.get("date") or "") < today:
            it["archived"] = True
            changed = True
    if changed:
        try:
            _todos_save(user, items)
        except Exception:
            pass
    return items


def _todos_save(user, items):
    conn = _state_conn()
    try:
        conn.execute(
            "INSERT INTO user_state(user, key, value) VALUES (?, 'dashboard_todos', ?) "
            "ON CONFLICT(user, key) DO UPDATE SET value=excluded.value",
            (user, json.dumps(items, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 邮件详情（N1，只读 BODY.PEEK[]）
def _imap_open(account):
    pwd = _accounts().get(account)
    if not pwd:
        raise RuntimeError(f"缺少邮箱授权码：{account}")
    import mailbots_next.config.settings as st
    conn = imaplib.IMAP4_SSL(st.IMAP_SERVER, int(st.IMAP_PORT))
    try:
        conn.login(account, pwd)
    except Exception:
        try:
            conn.logout()
        except Exception:
            pass
        raise
    return conn


def _folder_utf7(folder):
    name = str(folder or "")
    if not name:
        return ""
    try:
        from mailbots_next.config import settings as st
        for fn, fu in st.WATCH_FOLDERS:
            if fn == name or fu == name:
                return fu
    except Exception:
        pass
    # 兜底：若已是 ASCII 可见字符直接原样；中文名按修改版 UTF-7 编码
    try:
        name.encode("ascii")
        return name
    except UnicodeEncodeError:
        out = []
        buf = []

        def flush():
            if buf:
                b = base64.b64encode("".join(buf).encode("utf-16-be")).decode("ascii").rstrip("=")
                out.append("&" + b.replace("/", ",") + "-")
                buf.clear()
        for ch in name:
            if 0x20 <= ord(ch) <= 0x7E:
                flush()
                out.append("-" if ch == "&" else ch)
            else:
                buf.append(ch)
        flush()
        return "".join(out)


def _imap_fetch_raw(account, folder, uid):
    conn = _imap_open(account)
    try:
        typ, _ = conn.select('"%s"' % _folder_utf7(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"无法打开文件夹 {folder}")
        typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK" or not data:
            raise RuntimeError("未取到邮件内容")
        for part in data:
            if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], (bytes, bytearray)):
                return bytes(part[1])
        raise RuntimeError("邮件内容为空")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _imap_mark_seen(account, folder, uid):
    conn = _imap_open(account)
    try:
        typ, _ = conn.select('"%s"' % _folder_utf7(folder), readonly=False)
        if typ != "OK":
            return False
        typ, _ = conn.uid("STORE", str(uid), "+FLAGS", "(\\Seen)")
        return typ == "OK"
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _att_type(name):
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext == ".pdf":
        return "PDF"
    if ext in (".xls", ".xlsx"):
        return "Excel"
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
        return "图片"
    if ext in (".doc", ".docx"):
        return "Word"
    return "附件"


def _parse_mail(raw_bytes, uid_label=""):
    msg = email.message_from_bytes(raw_bytes or b"", policy=email.policy.default)
    body_text = ""
    html_text = ""
    atts = []
    idx = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = str(part.get_content_disposition() or "")
        fname = str(part.get_filename() or "")
        ctype = str(part.get_content_type() or "")
        if disp == "attachment" or fname or not ctype.startswith("text/"):
            try:
                payload = part.get_payload(decode=True) or b""
            except Exception:
                payload = b""
            if fname or disp == "attachment":
                atts.append({"name": fname or f"附件{idx + 1}", "type": _att_type(fname),
                             "size": len(payload), "index": idx})
                idx += 1
                continue
        if ctype == "text/plain" and not body_text:
            try:
                body_text = part.get_content()
            except Exception:
                try:
                    body_text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
                except Exception:
                    body_text = ""
        elif ctype == "text/html" and not html_text:
            try:
                html_text = part.get_content()
            except Exception:
                html_text = ""
    if not body_text and html_text:
        body_text = re.sub(r"<[^>]+>", "", re.sub(r"(?is)<(script|style).*?</\1>", "", html_text))
        body_text = (body_text.replace("&nbsp;", " ").replace("&amp;", "&")
                     .replace("&lt;", "<").replace("&gt;", ">"))
    return {
        "uid": str(uid_label or ""),
        "subject": str(msg.get("Subject") or ""),
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "cc": str(msg.get("Cc") or ""),
        "date": str(msg.get("Date") or ""),
        "body": (body_text or "").strip(),
        "att": atts,
    }


def _mail_att_bytes(raw_bytes):
    """解析原始邮件里的附件二进制：[(name, ctype, bytes)]。"""
    out = []
    if not raw_bytes:
        return out
    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = str(part.get_content_disposition() or "")
            fname = str(part.get_filename() or "")
            if disp == "attachment" or fname:
                try:
                    payload = part.get_payload(decode=True) or b""
                except Exception:
                    payload = b""
                ctype = str(part.get_content_type() or "application/octet-stream")
                out.append((fname or "attachment.bin", ctype, payload))
    except Exception:
        pass
    return out


def _raw_from_queue(ref):
    """从 dedup error_queue 里找原始邮件（pool / error / manual 都可能有）。"""
    conn = _ro_conn(_dedup_db())
    if conn is None:
        return ""
    try:
        q = None
        if ref.get("k") == "error" and ref.get("id") is not None:
            q = conn.execute("SELECT raw_hex, message_id, account, folder, uid, subject, sender, "
                             "date FROM error_queue WHERE id=?", (int(ref["id"]),)).fetchone()
        elif ref.get("mid"):
            q = conn.execute("SELECT raw_hex, message_id, account, folder, uid, subject, sender, "
                             "date FROM error_queue WHERE message_id=? ORDER BY id DESC LIMIT 1",
                             (str(ref["mid"]),)).fetchone()
        if q and q["raw_hex"]:
            try:
                return bytes.fromhex(str(q["raw_hex"]))
            except Exception:
                return ""
        return ""
    except Exception:
        return ""
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _queue_meta(ref):
    """取队列记录的 account / folder / uid / message_id / subject / sender。"""
    meta = {"account": str(ref.get("account") or ""), "folder": str(ref.get("folder") or ""),
            "uid": int(ref.get("uid") or 0), "message_id": str(ref.get("mid") or ""),
            "subject": "", "sender": ""}
    if ref.get("k") == "inbox" and ref.get("nid"):
        nid = str(ref["nid"])
        try:
            table_id = int(nid.split(":", 1)[1]) if ":" in nid else int(nid)
        except Exception:
            table_id = None
        if table_id is not None:
            conn = _ro_conn(_bot_config_db())
            if conn is not None:
                try:
                    r = conn.execute("SELECT account, folder, uid, message_id, subject, sender, arrived_at "
                                     "FROM watch_notice WHERE id=?", (table_id,)).fetchone()
                    if r:
                        meta.update({"account": str(r["account"] or meta["account"]),
                                     "folder": str(r["folder"] or meta["folder"]),
                                     "uid": int(r["uid"] or meta["uid"]),
                                     "message_id": str(r["message_id"] or ""),
                                     "subject": str(r["subject"] or ""),
                                     "sender": str(r["sender"] or "")})
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
    conn = _ro_conn(_dedup_db())
    if conn is not None:
        try:
            if ref.get("k") == "error" and ref.get("id") is not None:
                r = conn.execute("SELECT account, folder, uid, message_id, subject, sender, date "
                                 "FROM error_queue WHERE id=?", (int(ref["id"]),)).fetchone()
            elif ref.get("k") == "manual" and ref.get("id") is not None:
                r = conn.execute("SELECT account, folder, uid, message_id, subject, sender, date_hdr "
                                 "FROM manual_queue WHERE id=?", (int(ref["id"]),)).fetchone()
            elif ref.get("k") == "pool" and ref.get("mid"):
                r = conn.execute("SELECT account, folder, uid, message_id, subject, sender, date "
                                 "FROM error_queue WHERE message_id=? ORDER BY id DESC LIMIT 1",
                                 (str(ref["mid"]),)).fetchone()
            else:
                r = None
            if r is not None:
                keys = r.keys()
                meta["account"] = str(r["account"] or meta["account"]) if "account" in keys else meta["account"]
                meta["folder"] = str(r["folder"] or meta["folder"]) if "folder" in keys else meta["folder"]
                meta["uid"] = int(r["uid"] or meta["uid"]) if "uid" in keys else meta["uid"]
                meta["message_id"] = str(r["message_id"] or meta["message_id"]) if "message_id" in keys else meta["message_id"]
                if "subject" in keys and r["subject"]:
                    meta["subject"] = str(r["subject"])
                if "sender" in keys and r["sender"]:
                    meta["sender"] = str(r["sender"])
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return meta


def mail_detail(ref, ref_raw=""):
    """N1：返回真实邮件详情（只读，不置 Seen）。R8 增量：att[] 每项带 HMAC 签名 token / preview 类型。"""
    ref = ref or {}
    meta = _queue_meta(ref)
    raw = _raw_from_queue(ref)
    source = "dedup"
    if not raw and meta.get("account") and meta.get("folder") and meta.get("uid"):
        try:
            raw = _imap_fetch_raw(meta["account"], meta["folder"], meta["uid"])
            source = "imap"
        except Exception as e:
            return {"ok": False, "reason": f"读取邮件失败：{e}"}
    if not raw:
        return {"ok": False, "reason": "未找到对应邮件原文（缺少 account/folder/uid）"}
    info = _parse_mail(raw, uid_label=str(meta.get("uid") or ""))
    if not info.get("subject") and meta.get("subject"):
        info["subject"] = meta["subject"]
    if not info.get("from") and meta.get("sender"):
        info["from"] = meta["sender"]
    info["source"] = source
    info["meta"] = meta
    canon = _ref_canon(ref_raw) or _ref_encode(ref)
    for at in info.get("att") or []:
        idx = int(at.get("index") or 0)
        at["token"] = _att_token_make(canon, idx)
        at["preview"] = _att_preview_kind(at.get("name") or "")
    return {"ok": True, "mail": info}


# ---------------------------------------------------------------- 附件（N3）
def _att_dir():
    d = os.path.join(config.DATA_DIR, "dashboard_att")
    os.makedirs(d, exist_ok=True)
    return d


def _att_safe_name(name):
    base = os.path.basename(str(name or "")).replace("\\", "_").replace("/", "_")
    base = re.sub(r'[\x00-\x1f<>:"|?*]', "_", base).strip()
    return base[:120] or "attachment"


def _att_validate(name, size):
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext not in ATT_WHITELIST:
        return f"不支持的文件类型：仅允许 {' / '.join(ATT_WHITELIST)}"
    if size <= 0:
        return "文件内容为空"
    if size > ATT_MAX_BYTES:
        return f"文件超过大小上限（{ATT_MAX_BYTES // (1024 * 1024)} MB）"
    return ""


def save_upload(file_storage):
    name = _att_safe_name(getattr(file_storage, "filename", "") or "")
    data = file_storage.read() or b""
    err = _att_validate(name, len(data))
    if err:
        return {"ok": False, "reason": err}
    token = uuid.uuid4().hex[:16]
    path = os.path.join(_att_dir(), token + "__" + name)
    with open(path, "wb") as f:
        f.write(data)
    return {"ok": True, "meta": {"token": token, "name": name,
                                 "type": "PDF" if name.lower().endswith(".pdf") else "Excel",
                                 "size": len(data)}}


def load_upload(token):
    if not re.match(r"^[0-9a-f]{16}$", str(token or "")):
        return None
    try:
        for fn in os.listdir(_att_dir()):
            if fn.startswith(token + "__"):
                path = os.path.join(_att_dir(), fn)
                with open(path, "rb") as f:
                    return fn.split("__", 1)[1], f.read()
    except Exception:
        return None
    return None


def delete_upload(token):
    if not re.match(r"^[0-9a-f]{16}$", str(token or "")):
        return False
    try:
        for fn in os.listdir(_att_dir()):
            if fn.startswith(token + "__"):
                os.remove(os.path.join(_att_dir(), fn))
                return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------- R8：附件只读文件流 / 在线预览（N5/N6）
_ATT_TOKEN_TTL = 1800  # 附件访问 token 有效期（秒）


def _att_preview_kind(name):
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".xls", ".xlsx"):
        return "excel"
    return ""


def _att_secret():
    """R8 token 签名密钥：独立派生自 auth.service._secret()（不新增加密配置项）。"""
    try:
        from auth.service import _secret as _auth_secret
        base = str(_auth_secret())
    except Exception:
        base = "dashboard-att-fallback"
    return "dashboard-att|" + base


def _att_token_make(ref_canon, index, ttl=_ATT_TOKEN_TTL):
    exp = int(time.time()) + int(ttl)
    payload = {"r": str(ref_canon), "i": int(index), "e": exp}
    raw = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii").rstrip("=")
    sig = hmac.new(_att_secret().encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return raw + "." + sig


def _att_token_verify(token, ref_raw):
    """校验 token：签名（含 ref + index + 过期时间）防篡改 / 防换 ref 越权。返回 {ref, index, ref_canon} 或 None。"""
    tok = str(token or "").strip()
    if "." not in tok:
        return None
    raw, _, sig = tok.rpartition(".")
    if not raw or not sig:
        return None
    expect = hmac.new(_att_secret().encode("utf-8"), raw.encode("ascii", "ignore"),
                      hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        pad = "=" * (-len(raw) % 4)
        obj = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    try:
        if int(obj.get("e") or 0) < int(time.time()):
            return None
    except Exception:
        return None
    canon = _ref_canon(ref_raw)
    if not canon or str(obj.get("r") or "") != canon:
        return None
    idx = obj.get("i")
    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
        return None
    ref = _ref_decode(ref_raw)
    if not ref:
        return None
    return {"ref": ref, "index": idx, "ref_canon": canon}


def _att_stream_dir():
    d = os.path.join(_att_dir(), "stream")
    os.makedirs(d, exist_ok=True)
    return d


def _att_stream_key(ref, meta, index):
    parts = [str(meta.get("account") or ""), str(meta.get("folder") or ""),
             str(meta.get("uid") or 0), str(meta.get("message_id") or ""),
             json.dumps(ref or {}, sort_keys=True, ensure_ascii=False), str(int(index))]
    return hashlib.sha256(("|".join(parts)).encode("utf-8")).hexdigest()[:32]


def _att_mime_for(name):
    ext = os.path.splitext(str(name or ""))[1].lower()
    return {
        ".pdf": "application/pdf",
        ".xls": "application/vnd.ms-excel",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }.get(ext, "application/octet-stream")


def _att_stream_load(ref, meta, index, max_bytes=None):
    """取邮件附件原始字节（缓存层 data/dashboard_att/stream/）。
    命中缓存直接返回；未命中优先 error_queue 原文，其次 IMAP BODY.PEEK[]（只读，不置 Seen），成功后写缓存。
    返回 {ok:True,name,ctype,data,cached} 或 {ok:False,code,reason}。"""
    if max_bytes is None:
        max_bytes = ATT_MAX_BYTES
    idx = int(index)
    key = _att_stream_key(ref, meta, idx)
    d = _att_stream_dir()
    mp, bp = os.path.join(d, key + ".json"), os.path.join(d, key + ".bin")
    try:
        if os.path.isfile(mp) and os.path.isfile(bp):
            with open(mp, "r", encoding="utf-8") as f:
                m = json.load(f)
            with open(bp, "rb") as f:
                data = f.read()
            name = str(m.get("name") or "")
            err = _att_validate(name, len(data))
            if not err and data:
                return {"ok": True, "name": name, "ctype": _att_mime_for(name),
                        "data": data, "cached": True}
    except Exception:
        pass
    raw = b""
    try:
        raw = _raw_from_queue(ref) or b""
    except Exception:
        raw = b""
    if not raw and meta.get("account") and meta.get("folder") and meta.get("uid"):
        try:
            raw = _imap_fetch_raw(meta["account"], meta["folder"], int(meta["uid"]))
        except Exception:
            raw = b""
    if not raw:
        return {"ok": False, "code": 404, "reason": "未找到对应邮件原文"}
    atts = _mail_att_bytes(raw)
    if idx < 0 or idx >= len(atts):
        return {"ok": False, "code": 404, "reason": "附件不存在"}
    name, _ctype, data = atts[idx]
    name = str(name or f"附件{idx + 1}")
    ext = os.path.splitext(name)[1].lower()
    if ext not in ATT_WHITELIST:
        return {"ok": False, "code": 415, "reason": f"不支持的文件类型：仅允许 {' / '.join(ATT_WHITELIST)}"}
    if not data:
        return {"ok": False, "code": 400, "reason": "文件内容为空"}
    if len(data) > max_bytes:
        return {"ok": False, "code": 413,
                "reason": f"文件超过大小上限（{max_bytes // (1024 * 1024)} MB）"}
    try:
        with open(bp, "wb") as f:
            f.write(data)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump({"name": name, "ctype": _att_mime_for(name), "size": len(data),
                       "index": idx, "cached_at": int(time.time())}, f, ensure_ascii=False)
    except Exception:
        pass
    return {"ok": True, "name": name, "ctype": _att_mime_for(name), "data": data, "cached": False}


def _parse_range(hdr, total):
    """解析单段 Range；返回 (start, end) / None（无或忽略）/ 'bad'（416）。"""
    s = str(hdr or "").strip()
    if not s or total <= 0:
        return None
    m = re.match(r"^bytes=(\d*)-(\d*)$", s)
    if not m:
        return None
    a, b = m.group(1), m.group(2)
    if a == "" and b == "":
        return "bad"
    if a == "":
        try:
            n = int(b)
        except Exception:
            return "bad"
        if n <= 0:
            return "bad"
        start, end = max(0, total - n), total - 1
    else:
        try:
            start = int(a)
            end = int(b) if b != "" else total - 1
        except Exception:
            return "bad"
    if start >= total or start > end:
        return "bad"
    return start, min(end, total - 1)


def _att_content_disposition(name):
    base = _att_safe_name(name)
    ascii_name = re.sub(r'[^\x20-\x7e]', "_", base).replace('"', "_")
    return "inline; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, urllib.parse.quote(base))


def _preview_html(title, body, status=200):
    from flask import Response
    page = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>" + _html.escape(title) + "</title><style>"
        "body{margin:0;font:13px/1.5 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
        "color:#1f2329;background:#fff}"
        ".bar{position:sticky;top:0;background:#f7f8fa;border-bottom:1px solid #e5e6eb;"
        "padding:8px 12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}"
        ".bar .nm{font-weight:600;margin-right:8px}.bar .meta{color:#86909c;font-size:12px}"
        ".bar a.tab{padding:2px 8px;border:1px solid #d0d5dd;border-radius:4px;background:#fff;"
        "color:#1f2329;text-decoration:none}.bar a.tab.on{background:#e8f3ff;border-color:#165dff;color:#165dff}"
        ".bar a.pg{padding:2px 8px;border:1px solid #d0d5dd;border-radius:4px;background:#fff;"
        "color:#1f2329;text-decoration:none}.bar a.pg.off{opacity:.4;pointer-events:none}"
        ".wrap{overflow:auto;padding:8px 12px}"
        "table{border-collapse:collapse;font-size:12px}"
        "th,td{border:1px solid #e5e6eb;padding:3px 6px;vertical-align:top;white-space:pre-wrap;"
        "max-width:420px;word-break:break-all}"
        "th{background:#f2f3f5;position:sticky;top:0}"
        "td.rn{background:#f7f8fa;color:#86909c;text-align:right;position:sticky;left:0}"
        ".msg{padding:24px;color:#86909c;font-size:14px}"
        "</style></head><body>" + body + "</body></html>"
    )
    return Response(page, status=status, mimetype="text/html")


def _excel_preview_html(name, data, sheet_arg="", page_arg="", size_arg="", base_qs=""):
    """R8：Excel（.xls/.xlsx）后端转 HTML 分页（Sheet 标签 + 行分页；不引第三方前端库）。"""
    try:
        sheets = dtrack._read_sheets(data, name)
    except Exception as e:
        if "xlrd" in str(e).lower() or isinstance(e, ImportError):
            return _preview_html("Excel 预览", "<div class=\"msg\">缺少 .xls 解析依赖（xlrd），"
                                 "请下载后查看。</div>", 200)
        return _preview_html("Excel 预览", "<div class=\"msg\">解析失败：" + _html.escape(str(e)) + "</div>", 200)
    sheets = [(str(sn), rows) for sn, rows in (sheets or []) if rows is not None]
    if not sheets:
        return _preview_html("Excel 预览", "<div class=\"msg\">该工作簿没有可显示的工作表</div>", 200)
    try:
        s_idx = int(sheet_arg) if str(sheet_arg).strip() != "" else 0
    except Exception:
        s_idx = 0
    s_idx = max(0, min(len(sheets) - 1, s_idx))
    sname, rows = sheets[s_idx]
    try:
        page = max(1, int(page_arg)) if str(page_arg).strip() != "" else 1
    except Exception:
        page = 1
    try:
        page_size = int(size_arg) if str(size_arg).strip() != "" else 100
    except Exception:
        page_size = 100
    page_size = max(10, min(200, page_size))
    total_rows = len(rows)
    pages = max(1, (total_rows + page_size - 1) // page_size)
    page = min(page, pages)
    start = (page - 1) * page_size
    chunk = rows[start:start + page_size]
    max_cols = 40
    ncols = 0
    for r in chunk:
        ncols = max(ncols, len(r or []))
    ncols = min(ncols, max_cols)
    bar = ["<div class=\"bar\"><span class=\"nm\">" + _html.escape(name) + "</span>"
           "<span class=\"meta\">" + _html.escape(sname) + " · " + f"{total_rows} 行 · 第 {page}/{pages} 页</span>"]
    for i, (sn, _rows) in enumerate(sheets):
        cls = "tab on" if i == s_idx else "tab"
        href = "?" + base_qs + "&sheet=" + str(i) + "&page=1&size=" + str(page_size)
        bar.append("<a class=\"" + cls + "\" href=\"" + _html.escape(href, quote=True) + "\">"
                   + _html.escape(sn or ("Sheet%d" % (i + 1))) + "</a>")
    if page > 1:
        bar.append("<a class=\"pg\" href=\"?" + base_qs + "&sheet=" + str(s_idx) + "&page="
                   + str(page - 1) + "&size=" + str(page_size) + "\">上一页</a>")
    else:
        bar.append("<a class=\"pg off\" href=\"#\">上一页</a>")
    if page < pages:
        bar.append("<a class=\"pg\" href=\"?" + base_qs + "&sheet=" + str(s_idx) + "&page="
                   + str(page + 1) + "&size=" + str(page_size) + "\">下一页</a>")
    else:
        bar.append("<a class=\"pg off\" href=\"#\">下一页</a>")
    bar.append("</div>")
    table = ["<div class=\"wrap\"><table>"]
    for ri, r in enumerate(chunk):
        table.append("<tr><td class=\"rn\">" + str(start + ri + 1) + "</td>")
        for ci in range(ncols):
            val = str(r[ci]) if ci < len(r) and r[ci] is not None else ""
            if len(val) > 500:
                val = val[:500] + "…"
            table.append("<td>" + _html.escape(val) + "</td>")
        table.append("</tr>")
    table.append("</table>")
    if ncols >= max_cols:
        table.append("<div class=\"msg\">仅显示前 " + str(max_cols) + " 列</div>")
    table.append("</div>")
    return _preview_html("Excel 预览 · " + name, "".join(bar) + "".join(table))


# ---------------------------------------------------------------- 编辑后转发（N2）
def _split_addrs(s):
    parts = re.split(r"[,;，；\s]+", str(s or ""))
    return [p.strip() for p in parts if p.strip() and "@" in p]


def _forward_log_idem_exists(fid):
    conn = _ro_conn(_bot_config_db())
    if conn is None:
        return False
    try:
        row = conn.execute("SELECT 1 FROM forward_log WHERE forward_id=?", (fid,)).fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _forward_log_write(fid, meta, to_list, cc_list, sent_by, company, subject, sender,
                       raw_bytes):
    try:
        db = sqlite3.connect(_bot_config_db(), timeout=10)
    except Exception:
        return False
    try:
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        raw_hex = (raw_bytes or b"").hex() if raw_bytes else ""
        db.execute(
            "INSERT OR REPLACE INTO forward_log "
            "(forward_id, message_id, row_key, account, folder, uid, subject, sender, date_hdr, "
            " raw_hex, to_list, cc_list, sent_by, company, checked_at, check_result, sent_at, "
            " bounced, robot, sent_local, code, box, train_no) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),'dashboard',datetime('now'),0,"
            "        '手动',?,'','','')",
            (fid, meta.get("message_id") or "", meta.get("row_key") or "",
             meta.get("account") or "", meta.get("folder") or "", int(meta.get("uid") or 0),
             subject, sender, "", raw_hex, ",".join(to_list), ",".join(cc_list),
             sent_by, company, now_local))
        db.commit()
        return True
    except Exception:
        return False
    finally:
        try:
            db.close()
        except Exception:
            pass


def mail_forward(payload, who):
    """N2：编辑后转发。幂等键 = sha256(记录键 | 收件人 | 主题 | 正文哈希) 由后端生成。"""
    ref = _ref_decode(payload.get("ref"))
    if not ref:
        return {"ok": False, "reason": "缺少有效的邮件记录标识"}
    subject = str(payload.get("subject") or "").strip()
    body = str(payload.get("body") or "")
    to_list = _split_addrs(payload.get("to"))
    cc_list = _split_addrs(payload.get("cc"))
    companies = [str(c) for c in (payload.get("companies") or []) if str(c)]
    if not subject:
        return {"ok": False, "reason": "主题不能为空"}
    if not to_list and not cc_list:
        return {"ok": False, "reason": "请先选择负责公司或填写收件人"}
    org = load_org()
    from_mail = ""
    for c in companies:
        if org["owners_email"].get(c):
            from_mail = org["owners_email"][c]
            break
    if not from_mail:
        who_mail = org["owner_mail"].get(who)
        from_mail = who_mail or next(iter(org["owners_email"].values()), "")
    if not from_mail:
        return {"ok": False, "reason": "未配置发件邮箱（负责人邮箱缺失）"}
    pwd = _accounts().get(from_mail)
    if not pwd:
        return {"ok": False, "reason": f"发件邮箱未配置授权码：{from_mail}"}
    company = companies[0] if companies else ""

    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    idem_src = "|".join([str(payload.get("ref") or ""), ",".join(to_list),
                         subject, body_hash])
    fid = "dash-" + hashlib.sha256(idem_src.encode("utf-8")).hexdigest()[:32]
    if _forward_log_idem_exists(fid):
        return {"ok": True, "dedup": True, "from": from_mail, "to": ", ".join(to_list),
                "cc": ", ".join(cc_list), "company": company,
                "msg": "该请求已发送（幂等命中，未重复发送）"}

    meta = _queue_meta(ref)
    raw = _raw_from_queue(ref)
    if not raw and meta.get("account") and meta.get("folder") and meta.get("uid"):
        try:
            raw = _imap_fetch_raw(meta["account"], meta["folder"], meta["uid"])
        except Exception:
            raw = b""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_mail
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg.set_content(body or "")
    # 原附件（keep_attachments 指定索引） + 新上传附件（tokens）
    keep = payload.get("keep_attachments")
    orig_atts = _mail_att_bytes(raw)
    if keep:
        for i in keep:
            try:
                name, ctype, data = orig_atts[int(i)]
            except Exception:
                continue
            maintype, _, subtype = ctype.partition("/")
            try:
                msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                                   filename=name)
            except Exception:
                pass
    for tok in (payload.get("attachments") or []):
        got = load_upload(tok)
        if not got:
            continue
        name, data = got
        ext = os.path.splitext(name)[1].lower()
        maintype, subtype = ("application", "pdf") if ext == ".pdf" else (
            "application", "vnd.ms-excel" if ext == ".xls" else
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)

    try:
        import mailbots_next.config.settings as st
        smtp = smtplib.SMTP_SSL(st.SMTP_SERVER, int(st.SMTP_PORT), timeout=25)
    except Exception as e:
        return {"ok": False, "reason": f"无法连接发件服务器：{e}"}
    try:
        try:
            smtp.login(from_mail, pwd)
        except smtplib.SMTPAuthenticationError:
            return {"ok": False, "reason": f"发件邮箱认证失败（授权码无效）：{from_mail}"}
        try:
            smtp.send_message(msg, from_addr=from_mail, to_addrs=to_list + cc_list)
        except smtplib.SMTPRecipientsRefused as e:
            refused = ", ".join(str(k) for k in (e.recipients or {}).keys()) or "收件人"
            return {"ok": False, "reason": f"收件人被拒：{refused}"}
        except smtplib.SMTPException as e:
            return {"ok": False, "reason": f"发送失败：{e}"}
    finally:
        try:
            smtp.quit()
        except Exception:
            pass

    # 发送成功：写 forward_log（失败不影响已发送结果）
    try:
        _forward_log_write(fid, {"message_id": meta.get("message_id"),
                                 "row_key": "", "account": meta.get("account"),
                                 "folder": meta.get("folder"), "uid": meta.get("uid")},
                           to_list, cc_list, from_mail, company, subject, meta.get("sender") or "",
                           raw)
    except Exception:
        pass
    # 先发送后标已读；标失败不影响转发（不进 error_queue）
    if meta.get("account") and meta.get("folder") and meta.get("uid"):
        try:
            _imap_mark_seen(meta["account"], meta["folder"], meta["uid"])
        except Exception:
            pass
    # 同步移出原队列 / 撤通知（失败忽略）
    try:
        _consume_after_forward(ref, who)
    except Exception:
        pass
    _audit_log_event("驾驶舱:改后转发", who,
                     target=str(meta.get("message_id") or payload.get("ref"))[:80],
                     detail=f"to={len(to_list)} cc={len(cc_list)}")
    return {"ok": True, "dedup": False, "from": from_mail, "to": ", ".join(to_list),
            "cc": ", ".join(cc_list), "company": company, "msg": "已发送"}


def _audit_log_event(action, who, target="", detail=""):
    try:
        from auth import audit as _audit
        _audit.log_event(action, who, target=str(target or ""), detail=str(detail or "")[:160])
    except Exception:
        pass


def _consume_after_forward(ref, who):
    k = ref.get("k")
    if k == "inbox":
        _mail_post("/internal/notice/ack", {"id": str(ref.get("nid") or ""), "who": who})
    elif k == "pool":
        from mailbots_next.core import dedup
        try:
            dedup.set_status(str(ref.get("mid") or ""), str(ref.get("rk") or ""),
                             dedup.STATUS_SENT, source="manual", close_reason="改后转发")
        except Exception:
            pass
    elif k == "error":
        try:
            from mailbots_next.core import dedup
            dedup.mark_error_resolved(int(ref.get("id")))
        except Exception:
            pass
    elif k == "manual":
        try:
            from mailbots_next.core import dedup
            dedup.resolve_manual(int(ref.get("id")))
        except Exception:
            pass


# ---------------------------------------------------------------- 处置台动作（N4）
def _friendly_fail(resp, default):
    msg = str((resp or {}).get("msg") or "").strip()
    if not msg:
        return default
    low = msg.lower()
    if "机器人服务未运行" in msg:
        return "邮件机器人服务未运行，请稍后重试"
    if "已发出" in msg:
        return "该邮件已发出，不能重复处置"
    if "not found" in low:
        return "重判失败：未发出池中未找到该记录（可能已被其他会话处理）"
    return msg


def _pool_to_manual(ref, who):
    from mailbots_next.core import dedup
    mid, rk = str(ref.get("mid") or ""), str(ref.get("rk") or "")
    if not mid:
        return {"ok": False, "reason": "缺少邮件记录标识，无法转人工"}
    meta = _queue_meta(ref)
    new_id = dedup.add_manual(mid, account=meta.get("account") or "", folder=meta.get("folder") or "",
                              uid=int(meta.get("uid") or 0), subject=meta.get("subject") or "",
                              sender=meta.get("sender") or "")
    if new_id is None or int(new_id) < 0:
        return {"ok": False, "reason": "转人工失败：人工待确认队列写入失败"}
    try:
        dedup.set_status(mid, rk, dedup.STATUS_SENT, source="manual", close_reason="转人工待确认")
    except Exception:
        pass
    return {"ok": True, "msg": "已转人工"}


def _error_to_manual(ref, who):
    from mailbots_next.core import dedup
    if ref.get("id") is None:
        return {"ok": False, "reason": "缺少记录 id，无法转人工"}
    try:
        conn = dedup.get_connection()
        row = None
        try:
            row = conn.execute("SELECT * FROM error_queue WHERE id=?", (int(ref["id"]),)).fetchone()
        finally:
            conn.close()
    except Exception:
        row = None
    if row is None:
        return {"ok": False, "reason": "记录不存在或已被处理"}
    new_id = dedup.add_manual(str(row["message_id"] or ""), account=str(row["account"] or ""),
                              folder=str(row["folder"] or ""), uid=int(row["uid"] or 0),
                              subject=str(row["subject"] or ""), sender=str(row["sender"] or ""))
    if new_id is None or int(new_id) < 0:
        return {"ok": False, "reason": "转人工失败：人工待确认队列写入失败"}
    dedup.mark_error_manual(int(ref["id"]))
    return {"ok": True, "msg": "已转人工"}


def _inbox_to_manual(ref, who):
    from mailbots_next.core import dedup
    meta = _queue_meta(ref)
    if not meta.get("message_id"):
        return {"ok": False, "reason": "缺少邮件 Message-ID，无法转人工"}
    new_id = dedup.add_manual(meta["message_id"], account=meta.get("account") or "",
                              folder=meta.get("folder") or "", uid=int(meta.get("uid") or 0),
                              subject=meta.get("subject") or "", sender=meta.get("sender") or "")
    if new_id is None or int(new_id) < 0:
        return {"ok": False, "reason": "转人工失败：人工待确认队列写入失败"}
    resp, _st = _mail_post("/internal/notice/ack", {"id": str(ref.get("nid") or ""), "who": who})
    return {"ok": True, "msg": "已转人工", "ack": bool((resp or {}).get("ok"))}


def _manual_release(ref, who):
    """确认放行：按既定规则转发（复用 /internal/forward 的唯一重发流程）。"""
    from mailbots_next.core import dedup
    if ref.get("id") is None:
        return {"ok": False, "reason": "缺少记录 id，无法放行"}
    mid = ""
    try:
        conn = dedup.get_connection()
        try:
            row = conn.execute("SELECT message_id FROM manual_queue WHERE id=?",
                               (int(ref["id"]),)).fetchone()
            mid = str(row["message_id"] or "") if row else ""
        finally:
            conn.close()
    except Exception:
        mid = ""
    err_id = None
    if mid:
        try:
            conn = dedup.get_connection()
            try:
                r = conn.execute(
                    "SELECT id, status FROM error_queue WHERE message_id=? "
                    "ORDER BY CASE WHEN status IN ('pending','manual') THEN 0 ELSE 1 END, id DESC LIMIT 1",
                    (mid,)).fetchone()
                err_id = int(r["id"]) if r else None
            finally:
                conn.close()
        except Exception:
            err_id = None
    if err_id is not None:
        resp, st = _mail_post("/internal/forward", {"error_id": err_id, "who": who})
        ok = (st == 200) and (not isinstance(resp, dict) or bool(resp.get("ok", True)))
        if ok:
            dedup.resolve_manual(int(ref["id"]))
            return {"ok": True, "msg": "已放行"}
        reason = str((resp or {}).get("msg") or "") if isinstance(resp, dict) else ""
        return {"ok": False, "reason": f"放行失败：{reason or '转发服务返回失败'}"}
    # 无 error_queue 记录时，尝试在未发出池重判
    if mid:
        rc_ok = _pool_retry(mid, "", who)
        if rc_ok.get("ok"):
            dedup.resolve_manual(int(ref["id"]))
            return {"ok": True, "msg": "已放行"}
        return {"ok": False, "reason": rc_ok.get("reason") or "放行失败：缺少可转发的原始邮件"}
    return {"ok": False, "reason": "放行失败：未找到对应转发记录（缺少原始邮件）"}


def _pool_retry(mid, rk, who):
    if not mid:
        return {"ok": False, "reason": "缺少邮件记录标识"}
    resp, st = _mail_post("/internal/pool/retry", {"message_id": mid, "row_key": rk, "who": who})
    if st == 200 and isinstance(resp, dict) and resp.get("ok"):
        return {"ok": True, "msg": "已重判"}
    return {"ok": False, "reason": _friendly_fail(resp if isinstance(resp, dict) else {},
                                                 "重判失败：未发出池暂时不可用")}


def _manual_return_pool(ref, who):
    """退回重判：退回未发出池（重置 0/5 次、5 分钟后重判）。"""
    from mailbots_next.core import dedup
    if ref.get("id") is None:
        return {"ok": False, "reason": "缺少记录 id，无法退回"}
    mid = ""
    try:
        conn = dedup.get_connection()
        try:
            row = conn.execute("SELECT message_id FROM manual_queue WHERE id=?",
                               (int(ref["id"]),)).fetchone()
            mid = str(row["message_id"] or "") if row else ""
        finally:
            conn.close()
    except Exception:
        return {"ok": False, "reason": "未发出池暂时不可写（队列繁忙），无法退回，请稍后重试"}
    if not mid:
        return {"ok": False, "reason": "缺少邮件 Message-ID，无法退回未发出池"}
    try:
        conn = dedup.get_connection()
        try:
            cur = conn.execute("SELECT status FROM dedup WHERE message_id=?", (mid,)).fetchone()
            if cur is not None and cur["status"] == dedup.STATUS_SENT:
                return {"ok": False, "reason": "该邮件已发出，不能退回重判"}
            if cur is None:
                conn.execute(
                    "INSERT OR IGNORE INTO dedup (message_id, claimed_at, claimed_by, status, "
                    "last_try_at, source, close_reason, retry_count) "
                    "VALUES (?, datetime('now'), ?, ?, datetime('now'), 'manual', '', 0)",
                    (mid, who or "manual", dedup.STATUS_UNRESOLVED))
            else:
                conn.execute(
                    "UPDATE dedup SET status=?, source='manual', close_reason='', retry_count=0, "
                    "last_try_at=datetime('now'), claimed_by=?, lease_until='' "
                    "WHERE message_id=?", (dedup.STATUS_UNRESOLVED, who or "manual", mid))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return {"ok": False, "reason": "未发出池暂时不可写（队列繁忙），无法退回，请稍后重试"}
    try:
        dedup.resolve_manual(int(ref["id"]))
    except Exception:
        pass
    return {"ok": True, "msg": "已退回未发出池"}


def mail_action(ref, action, who):
    """N4：处置台统一动作入口。返回 {ok, reason?}。"""
    ref = ref or {}
    if not ref:
        return {"ok": False, "reason": "缺少有效的邮件记录标识"}
    k = str(ref.get("k") or "")
    act = str(action or "")
    if k == "pool":
        if act == "requeue":
            return _pool_retry(str(ref.get("mid") or ""), str(ref.get("rk") or ""), who)
        if act == "to_manual":
            return _pool_to_manual(ref, who)
    elif k == "error":
        eid = ref.get("id")
        if eid is None:
            return {"ok": False, "reason": "缺少记录 id"}
        if act == "retry":
            resp, st = _mail_post("/internal/errors/retry", {"id": int(eid), "who": who})
            if st == 200 and isinstance(resp, dict) and resp.get("ok"):
                return {"ok": True, "msg": "已重试转发"}
            return {"ok": False, "reason": _friendly_fail(resp if isinstance(resp, dict) else {},
                                                         "重试转发失败：邮件服务返回失败")}
        if act == "resolve":
            resp, st = _mail_post("/internal/errors/resolve", {"id": int(eid), "who": who})
            if st == 200 and isinstance(resp, dict) and resp.get("ok"):
                return {"ok": True, "msg": "已标记已处理"}
            return {"ok": False, "reason": _friendly_fail(resp if isinstance(resp, dict) else {},
                                                         "标记失败：记录不存在或已处理")}
        if act == "to_manual":
            return _error_to_manual(ref, who)
    elif k == "manual":
        if act == "release":
            return _manual_release(ref, who)
        if act == "return_pool":
            return _manual_return_pool(ref, who)
    elif k == "inbox":
        if act == "ack_inbox":
            resp, st = _mail_post("/internal/notice/ack", {"id": str(ref.get("nid") or ""), "who": who})
            if st == 200 and isinstance(resp, dict) and resp.get("ok"):
                return {"ok": True, "msg": "已标记已处理"}
            return {"ok": False, "reason": _friendly_fail(resp if isinstance(resp, dict) else {},
                                                         "标记失败：通知不存在或已处理")}
        if act == "to_manual":
            return _inbox_to_manual(ref, who)
    return {"ok": False, "reason": "不支持的动作"}


# ---------------------------------------------------------------- 聚合快照（N11）
def build_snapshot(user="", light=False):
    now = _now_local()
    current_user = user or EMAIL_NAME.get("maoxiaoyang@cqtransit.com", "毛骁洋")
    org = load_org()
    today = now.strftime("%Y-%m-%d")

    notice_resp, nst = _mail_post("/internal/notice/list", {})
    pool_resp, pst = _mail_post("/internal/pool/list", {})
    err_resp, est = _mail_post("/internal/errors/list", {})
    man_resp, mst = _mail_post("/internal/manual/list", {"status": "pending"})
    mail_ok = 502 not in (nst, pst, est, mst)
    raw_items = (notice_resp or {}).get("items") or [] if mail_ok else []

    notices = _build_notices(raw_items, org, now, current_user)
    batches = _build_batches()
    mf_notice = _build_manifest_notice(batches, current_user)
    if mf_notice:
        notices = notices + [mf_notice]

    q_pool = _build_pool_rows((pool_resp or {}).get("items") or [], org, current_user, now) if mail_ok else []
    q_error = _build_error_rows((err_resp or {}).get("items") or [], org, current_user) if mail_ok else []
    q_manual = _build_manual_rows((man_resp or {}).get("items") or [], org, current_user) if mail_ok else []
    inbox_rows = _build_inbox_rows(raw_items, org, now, current_user) if mail_ok else []

    # 超期未读口径：优先用 46 号契约的全局 counts.overdue_unread（按 group_size 求和），
    # 缺失时才按 not_entered 组 groupSize 回退求和（两项数 ≠ 封数，不得混淆）。
    resp_counts = (notice_resp or {}).get("counts") or {} if mail_ok else {}
    overdue_unread = resp_counts.get("overdue_unread")
    if overdue_unread is None:
        overdue_unread = sum(int(n.get("groupSize") or 1) for n in notices
                             if n["group"] == "not_entered")
    counts = {
        "total": len(notices),
        "not_entered": sum(1 for n in notices if n["group"] == "not_entered"),
        "in_pipeline": sum(1 for n in notices if n["group"] == "in_pipeline"),
        "manifest": sum(1 for n in notices if n["group"] == "manifest"),
        "overdue_unread": int(overdue_unread or 0),
        "error": len(q_error), "pool": len(q_pool), "manual": len(q_manual),
    }
    snap = {
        "ok": True, "mail_ok": mail_ok, "today": today,
        "server_now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "user": current_user,
        "meta": {"companies": org["companies"], "company_owner": org["company_owner"],
                 "owners_email": org["owners_email"], "owner_mail": org["owner_mail"]},
        "counts": counts, "notices": notices,
        "notice_counts": {"total": counts["total"], "not_entered": counts["not_entered"],
                          "in_pipeline": counts["in_pipeline"], "overdue_unread": counts["overdue_unread"]},
        "queue_rows": q_pool + q_error + q_manual,
        "inbox_rows": inbox_rows,
    }
    if not mail_ok:
        snap["reason"] = "邮件机器人服务未运行（127.0.0.1:8765）"
    if light:
        snap["counts"]["unshipped_trains"] = None
        snap["counts"]["today_forwarded"] = None
        return snap

    records = _record_rows()
    calendar = _build_calendar(records)
    unshipped = _build_unshipped(records)
    tracking = _build_tracking(records, today)
    fwd_rows = _today_forward_rows(today)
    day_start = (now - timedelta(days=60)).strftime("%Y-%m-%d")
    fwd_history = _fwd_history(day_start)
    # 任务51 P6：运踪类转发行补映射摘要；「今日已转发 N 封」按原始邮件数计，不受聚合影响
    snap["counts"]["today_forwarded"] = len(fwd_rows)
    fwd_rows = _enrich_fwd_rows(fwd_rows)
    fwd_history = _enrich_fwd_rows(fwd_history)
    todos = _todos_load(current_user, today)
    snap["counts"]["unshipped_trains"] = len(unshipped)
    snap.update({
        "fwd_rows": fwd_rows, "fwd_history": fwd_history, "calendar": calendar,
        "unshipped": unshipped, "tracking": tracking, "batches": batches,
        "todos": todos,
        "handled_todos": [t for t in todos if t.get("handled")],
    })
    return snap


# ---------------------------------------------------------------- 路由注册（由 admin_api 调用）
def register_routes(bp):
    from flask import g, jsonify, request

    def _who():
        ident = getattr(g, "identity", None)
        name = getattr(ident, "username", "") if ident is not None else ""
        if not name:
            name = request.args.get("user") or ""
        if not name:
            from flask import request as _rq
            try:
                body = _rq.get_json(silent=True) or {}
                name = str(body.get("user") or "")
            except Exception:
                name = ""
        return name or EMAIL_NAME.get("maoxiaoyang@cqtransit.com", "毛骁洋")

    @bp.route("/api/dashboard/snapshot", methods=["GET"])
    def api_dashboard_snapshot():
        light = str(request.args.get("light") or "") in ("1", "true", "yes")
        try:
            snap = build_snapshot(user=_who(), light=light)
            return jsonify(snap), (200 if snap.get("ok") else 200)
        except Exception as e:
            return jsonify({"ok": False, "reason": f"快照生成失败：{type(e).__name__}: {e}"}), 500

    @bp.route("/api/dashboard/mail_detail", methods=["GET"])
    def api_dashboard_mail_detail():
        ref_raw = request.args.get("ref") or ""
        ref = _ref_decode(ref_raw)
        if not ref:
            return jsonify({"ok": False, "reason": "缺少有效的邮件记录标识"}), 400
        resp = mail_detail(ref, ref_raw=ref_raw)
        return jsonify(resp), (200 if resp.get("ok") else 404)

    # ---------------- 任务50 R8：附件只读文件流 + Excel 后端 HTML 预览 + 站名字典 + R6 已送达/调试
    @bp.route("/api/dashboard/attachment_stream", methods=["GET"])
    def api_dashboard_attachment_stream():
        from flask import Response
        token = request.args.get("token") or ""
        ref_raw = request.args.get("ref") or ""
        info = _att_token_verify(token, ref_raw)
        if not info:
            return jsonify({"ok": False, "reason": "附件访问令牌无效或已过期"}), 403
        ref = info["ref"]
        meta = _queue_meta(ref)
        res = _att_stream_load(ref, meta, info["index"])
        if not res.get("ok"):
            return jsonify({"ok": False, "reason": res.get("reason") or "附件读取失败"}), int(res.get("code") or 400)
        name, ctype, data = res["name"], res["ctype"], res["data"]
        total = len(data)
        rng = _parse_range(request.headers.get("Range"), total)
        if rng == "bad":
            resp = Response(status=416)
            resp.headers["Content-Range"] = f"bytes */{total}"
            return resp
        if rng:
            start, end = rng
            body = data[start:end + 1]
            resp = Response(body, status=206, mimetype=ctype or "application/octet-stream")
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        else:
            resp = Response(data, status=200, mimetype=ctype or "application/octet-stream")
        resp.headers["Content-Length"] = str(len(resp.get_data()))
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Disposition"] = _att_content_disposition(name)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @bp.route("/api/dashboard/attachment_preview", methods=["GET"])
    def api_dashboard_attachment_preview():
        token = request.args.get("token") or ""
        ref_raw = request.args.get("ref") or ""
        info = _att_token_verify(token, ref_raw)
        if not info:
            return _preview_html("附件预览", "<div class=\"msg\">附件访问令牌无效或已过期</div>", 403)
        ref = info["ref"]
        meta = _queue_meta(ref)
        res = _att_stream_load(ref, meta, info["index"])
        if not res.get("ok"):
            return _preview_html("附件预览", "<div class=\"msg\">"
                                 + _html.escape(str(res.get("reason") or "附件读取失败")) + "</div>",
                                 int(res.get("code") or 400))
        name, data = res["name"], res["data"]
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".xls", ".xlsx"):
            return _preview_html("附件预览", "<div class=\"msg\">该类型请使用文件流直接打开："
                                 + _html.escape(name) + "</div>", 400)
        qs = urllib.parse.urlencode({"token": token, "ref": ref_raw})
        return _excel_preview_html(name, data, request.args.get("sheet") or "",
                                   request.args.get("page") or "", request.args.get("size") or "",
                                   base_qs=qs)

    @bp.route("/api/dashboard/station_dict", methods=["GET"])
    def api_dashboard_station_dict():
        try:
            payload = dtrack.station_dict_payload()
        except Exception as e:
            return jsonify({"ok": False, "reason": f"站名字典读取失败：{type(e).__name__}: {e}"}), 500
        return jsonify(payload), 200

    @bp.route("/api/dashboard/tracking_delivered", methods=["POST"])
    def api_dashboard_tracking_delivered():
        body = request.get_json(silent=True) or {}
        op = str(body.get("op") or "deliver").strip().lower()
        code = str(body.get("code") or "").strip()
        box = str(body.get("box") or "").strip().upper()
        who = _who()
        try:
            resp = dtrack.mark_delivered(op, code, box, who)
        except Exception as e:
            resp = {"ok": False, "reason": f"写入失败：{type(e).__name__}: {e}"}
        if resp.get("ok"):
            _audit_log_event("驾驶舱:运踪已送达" if op == "deliver" else "驾驶舱:运踪撤销送达",
                             who, target=f"{code}/{box}", detail=op)
        return jsonify(resp), (200 if resp.get("ok") else 400)

    @bp.route("/api/dashboard/tracking_debug", methods=["GET"])
    def api_dashboard_tracking_debug():
        box = str(request.args.get("box") or "").strip().upper()
        if not box:
            return jsonify({"ok": False, "reason": "缺少箱号"}), 400
        try:
            resp = dtrack.debug_box(box)
        except Exception as e:
            return jsonify({"ok": False, "reason": f"查询失败：{type(e).__name__}: {e}"}), 500
        return jsonify(resp), 200

    @bp.route("/api/dashboard/mail_forward", methods=["POST"])
    def api_dashboard_mail_forward():
        payload = request.get_json(silent=True) or {}
        who = _who()
        try:
            resp = mail_forward(payload, who)
        except Exception as e:
            resp = {"ok": False, "reason": f"发送失败：{type(e).__name__}: {e}"}
        if resp.get("ok"):
            _audit_log_event("驾驶舱:编辑后转发", who, target=payload.get("ref"), detail=resp.get("msg", ""))
        return jsonify(resp), (200 if resp.get("ok") else 200)

    @bp.route("/api/dashboard/attachment_upload", methods=["POST"])
    def api_dashboard_attachment_upload():
        f = request.files.get("file")
        if f is None:
            return jsonify({"ok": False, "reason": "未收到文件"}), 400
        resp = save_upload(f)
        return jsonify(resp), (200 if resp.get("ok") else 400)

    @bp.route("/api/dashboard/attachment_delete", methods=["POST"])
    def api_dashboard_attachment_delete():
        body = request.get_json(silent=True) or {}
        ok = delete_upload(str(body.get("token") or ""))
        return jsonify({"ok": ok, "reason": "" if ok else "附件不存在或已删除"}), 200

    @bp.route("/api/dashboard/mail_action", methods=["POST"])
    def api_dashboard_mail_action():
        body = request.get_json(silent=True) or {}
        ref = _ref_decode(body.get("ref") or "")
        if not ref:
            return jsonify({"ok": False, "reason": "缺少有效的邮件记录标识"}), 400
        who = _who()
        try:
            resp = mail_action(ref, body.get("action"), who)
        except Exception as e:
            resp = {"ok": False, "reason": f"处置失败：{type(e).__name__}: {e}"}
        if resp.get("ok"):
            _audit_log_event("驾驶舱:" + str(body.get("action") or ""), who,
                             target=str(ref.get("mid") or ref.get("id") or ref.get("nid") or ""),
                             detail=str(resp.get("msg") or "")[:120])
        return jsonify(resp), 200

    @bp.route("/api/dashboard/todos", methods=["POST"])
    def api_dashboard_todos():
        body = request.get_json(silent=True) or {}
        op = str(body.get("op") or "")
        who = _who()
        today = _today()
        items = _todos_load(who, today)
        if op == "add":
            text = str(body.get("text") or "").strip()
            if not text:
                return jsonify({"ok": False, "reason": "待办内容不能为空"}), 400
            items.insert(0, {"id": int(datetime.now().timestamp() * 1000), "text": text[:500],
                             "done": False, "date": today, "archived": False})
        elif op == "toggle":
            tid = body.get("id")
            hit = False
            for it in items:
                if str(it.get("id")) == str(tid):
                    it["done"] = not bool(it.get("done"))
                    if it["done"]:
                        it["date"] = it.get("date") or today
                    else:
                        it["archived"] = False
                    hit = True
                    break
            if not hit:
                return jsonify({"ok": False, "reason": "待办不存在"}), 404
        elif op == "delete":
            tid = body.get("id")
            items = [it for it in items if str(it.get("id")) != str(tid)]
        else:
            return jsonify({"ok": False, "reason": "不支持的操作"}), 400
        try:
            _todos_save(who, items)
        except Exception:
            return jsonify({"ok": False, "reason": "待办写入失败：主库暂不可写，请稍后重试"}), 500
        return jsonify({"ok": True, "todos": items,
                        "handled_todos": [t for t in items if t.get("handled")]}), 200
