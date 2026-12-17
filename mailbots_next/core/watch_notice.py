# -*- coding: utf-8 -*-
"""任务46（v2）：站内通知项 —— 唯一一套真实路径。

唯一写入 = bot_config.db 的新表 watch_notice（可从邮箱只读重算，无业务真值）。
不碰业务库 / 转发日志 / 收信水位文件 / 已读标志；三队列项只读映射现有函数结果。
"""
import sqlite3
from datetime import datetime

from ..config import settings
from .log import get_logger
from .store import get_bot_config_connection

_log = get_logger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS watch_notice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    uid INTEGER NOT NULL DEFAULT 0,
    message_id TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    subject_norm TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    arrived_at TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'watch'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_notice_key
    ON watch_notice(owner, account, folder, uid, kind);
"""

_INSERT_SQL = (
    "INSERT INTO watch_notice "
    "(owner,account,folder,uid,message_id,subject,subject_norm,sender,arrived_at,kind,"
    "detail,created_at,updated_at,source) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(owner,account,folder,uid,kind) DO UPDATE SET updated_at=excluded.updated_at"
)

# 统一分组键 = subject_norm + folder（折叠与 ack 两处共用；单人版 owner/account 恒同，不作分组键）
# item 可能是 dict（list_items 折叠）或 sqlite3.Row（ack 查表），两者都支持下标取值。
def _group_key(item) -> tuple:
    try:
        norm, folder = item["subject_norm"], item["folder"]
    except (TypeError, KeyError, IndexError):
        norm, folder = "", ""
    return (str(norm or ""), str(folder or ""))


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def init_db() -> None:
    """建表；由 run_watch_loop 循环外调一次。"""
    conn = get_bot_config_connection()
    try:
        conn.executescript(_DDL)
        conn.commit()
    finally:
        conn.close()


def record_events(events: list) -> int:
    """唯一写入口：写 watch_notice 表，返回实际写入/更新条数。"""
    if not events:
        return 0
    try:
        conn = get_bot_config_connection()
    except Exception as e:
        _log.error(f"watch notice db connect failed | {e}")
        return 0
    try:
        try:
            conn.execute("SELECT 1 FROM watch_notice LIMIT 1")
        except sqlite3.Error as e:
            _log.error(f"watch notice table unavailable | {e}")
            return 0
        written = 0
        now = _now_iso()
        for ev in events:
            try:
                conn.execute(_INSERT_SQL, (
                    str(ev.get("owner") or ""),
                    str(ev.get("account") or ""),
                    str(ev.get("folder") or ""),
                    int(ev.get("uid") or 0),
                    str(ev.get("message_id") or ""),
                    str(ev.get("subject") or ""),
                    str(ev.get("subject_norm") or ""),
                    str(ev.get("sender") or ""),
                    str(ev.get("arrived_at") or ""),
                    str(ev.get("kind") or ""),
                    str(ev.get("detail") or ""),
                    now,
                    now,
                    "watch",
                ))
                written += 1
                # 六字段齐全；不打印正文/凭证；sender 原样保留，收件人/抄送人不入日志。
                _log.info(
                    f"watch notice | kind={ev.get('kind')} | folder={ev.get('folder')} | "
                    f"sender={ev.get('sender')} | subject={ev.get('subject')} | "
                    f"arrived_at={ev.get('arrived_at')} | age_sec={ev.get('age_sec')}"
                )
            except sqlite3.Error as e:
                _log.error(f"watch notice insert failed | folder={ev.get('folder')} | "
                           f"uid={ev.get('uid')} | {e}")
        conn.commit()
        return written
    except sqlite3.Error as e:
        _log.error(f"watch notice write failed | {e}")
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _fold(items: list) -> list:
    """同 subject_norm+folder 的 inbox_overdue 折叠一条；三队列项原样保留。"""
    folded = []
    groups = {}
    for it in items:
        if it.get("kind") != "inbox_overdue":
            folded.append(it)
            continue
        key = _group_key(it)
        if key in groups:
            g = groups[key]
            g["group_size"] = int(g.get("group_size", 1)) + 1
            arrived = str(it.get("arrived_at") or "")
            if arrived and (not g.get("arrived_at") or arrived < g["arrived_at"]):
                g["arrived_at"] = arrived
        else:
            g = dict(it)
            g["group_size"] = 1
            groups[key] = g
            folded.append(g)
    for g in folded:
        if g.get("kind") == "inbox_overdue" and int(g.get("group_size", 1)) > 1:
            g["detail"] = f"{g.get('detail') or ''} 共 {int(g['group_size'])} 封"
    folded.sort(key=lambda x: str(x.get("arrived_at") or ""), reverse=True)
    return folded


def list_items(owner: str = "", limit: int = 200) -> list:
    """统一通知项列表：watch_notice 表 pending 行 + 三队列映射，按 arrived_at 倒序。"""
    from mailbots_next.serve import _pool_items, _error_items, _manual_items
    from . import inbox_watch

    items = []
    try:
        conn = get_bot_config_connection()
        try:
            rows = conn.execute(
                "SELECT * FROM watch_notice WHERE status='pending' "
                "ORDER BY arrived_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        finally:
            conn.close()
        for r in rows:
            items.append({
                "id": "inbox:%s" % r["id"],
                "owner": r["owner"],
                "account": r["account"],
                "folder": r["folder"],
                "uid": int(r["uid"] or 0),
                "message_id": r["message_id"],
                "subject": r["subject"],
                "subject_norm": r["subject_norm"],
                "sender": r["sender"],
                "arrived_at": r["arrived_at"],
                "kind": r["kind"],
                "status": r["status"],
                "detail": r["detail"],
                "group_size": 1,
            })
    except sqlite3.Error as e:
        _log.error(f"watch notice list failed | {e}")

    try:
        for it in _pool_items():
            subject = str(it.get("subject") or "")
            items.append({
                "id": "pool:%s" % (it.get("id") or 0),
                "owner": settings.WATCH_ACCOUNT,
                "account": str(it.get("account") or ""),
                "folder": str(it.get("folder") or ""),
                "uid": int(it.get("uid") or 0),
                "message_id": str(it.get("message_id") or ""),
                "subject": subject,
                "subject_norm": inbox_watch.strip_reply_prefixes(subject),
                "sender": str(it.get("sender") or ""),
                "arrived_at": str(it.get("last_try_at") or it.get("claimed_at") or ""),
                "kind": "pool",
                "status": str(it.get("status") or ""),
                "detail": "已进入自动转发流程（待重判池），需处置",
                "group_size": 1,
            })
    except Exception as e:
        _log.error(f"watch notice pool map failed | {e}")

    try:
        # _error_items() 返回二元组 (pending, manual)，与 /internal/errors/list 同口径
        pending, manual_kind = _error_items()
        error_items = pending + manual_kind
        for it in error_items:
            subject = str(it.get("subject") or "")
            items.append({
                "id": "error:%s" % (it.get("id") or 0),
                "owner": settings.WATCH_ACCOUNT,
                "account": str(it.get("account") or ""),
                "folder": str(it.get("folder") or ""),
                "uid": int(it.get("uid") or 0),
                "message_id": str(it.get("message_id") or ""),
                "subject": subject,
                "subject_norm": inbox_watch.strip_reply_prefixes(subject),
                "sender": str(it.get("sender") or ""),
                "arrived_at": str(it.get("created_at") or ""),
                "kind": "error",
                "status": str(it.get("status") or ""),
                "detail": "已进入自动转发流程（失败队列），需处置",
                "group_size": 1,
            })
    except Exception as e:
        _log.error(f"watch notice error map failed | {e}")

    try:
        for it in _manual_items(status="pending"):
            subject = str(it.get("subject") or "")
            items.append({
                "id": "manual:%s" % (it.get("id") or 0),
                "owner": settings.WATCH_ACCOUNT,
                "account": str(it.get("account") or ""),
                "folder": str(it.get("folder") or ""),
                "uid": int(it.get("uid") or 0),
                "message_id": str(it.get("message_id") or ""),
                "subject": subject,
                "subject_norm": inbox_watch.strip_reply_prefixes(subject),
                "sender": str(it.get("sender") or ""),
                "arrived_at": str(it.get("arrived_at") or ""),
                "kind": "manual",
                "status": str(it.get("status") or ""),
                "detail": "已进入自动转发流程（人工待处理），需处置",
                "group_size": 1,
            })
    except Exception as e:
        _log.error(f"watch notice manual map failed | {e}")

    folded = _fold(items)
    return folded[:int(limit)]


def ack(notice_key: str, owner: str = "") -> bool:
    """只接受 'inbox:' 前缀；把该行所在回复链整组置 done，返回是否命中。

    🔴 owner 参数只用于按人过滤（本包单人版忽略），不参与分组键。
    分组键恒为 subject_norm + folder，与 list_items 折叠处共用同一定义。
    三队列项（pool:/error:/manual:）不走这里，继续走既有处置动作。
    """
    key = str(notice_key or "")
    if not key.startswith("inbox:"):
        return False
    try:
        table_id = int(key.split(":", 1)[1])
    except (TypeError, ValueError):
        return False
    try:
        conn = get_bot_config_connection()
    except Exception as e:
        _log.error(f"watch notice ack connect failed | {e}")
        return False
    try:
        row = conn.execute(
            "SELECT folder, subject_norm FROM watch_notice "
            "WHERE id=? AND kind='inbox_overdue'", (table_id,)
        ).fetchone()
        if not row:
            return False
        subject_norm, folder = _group_key(row)  # _group_key 顺序 = (subject_norm, folder)
        cur = conn.execute(
            "UPDATE watch_notice SET status='done', updated_at=? "
            "WHERE status='pending' AND kind='inbox_overdue' "
            "AND folder=? AND subject_norm=?",
            (_now_iso(), folder, subject_norm),
        )
        conn.commit()
        return cur.rowcount > 0
    except sqlite3.Error as e:
        _log.error(f"watch notice ack failed | key={key} | {e}")
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def notice_counts(items: list) -> dict:
    """{'total':N, 'not_entered':N, 'in_pipeline':N, 'overdue_unread':N}"""
    return {
        "total": len(items),
        "not_entered": sum(1 for x in items if x.get("kind") == "inbox_overdue"),
        "in_pipeline": sum(1 for x in items if x.get("kind") in ("pool", "error", "manual")),
        "overdue_unread": sum(int(x.get("group_size", 1)) for x in items
                              if x.get("kind") == "inbox_overdue"),
    }
