#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
管理页 API（毛骁洋 全权；杨雅雯/冯茜/韩文豪 受限：仅价格维护）
---------------------------------------------------
功能：
1. 服务状态：本机各服务端口探活 + 邮件机器人最近运行情况 + 最近错误日志
2. 转发日志：ATB / DSK 本地日志、运踪飞书日志表、error_logs 错误日志
3. 配置管理：运踪配置表 / DSK配置表（ATB共用）在线增删改（直连飞书 HTTP API）

说明：
- 飞书凭据从 D:/YXO_DATA/WeComBot/config.py 动态加载（避免与本项目 config.py 重名冲突）
- 配置写入后自动清掉 ATB/DSK 的本地缓存文件，机器人下次运行立即用新配置
- 权限：毛骁洋 全权；杨雅雯/冯茜/韩文豪 为受限管理员，仅价格维护类接口放行（allow_limited=True），服务状态/转发日志/配置管理仍仅毛骁洋。
"""
import os
import json
import glob
import socket
import shutil
import importlib.util
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timedelta
import sqlite3
import re
import config  # 同目录 yxo_app 配置，提供本地库路径 DB_PATH

from flask import Blueprint, g, request, jsonify, render_template

admin_bp = Blueprint("admin", __name__)

# G8：旧硬编码 ADMIN_USER/LIMITED_ADMINS 已删（权限唯一来源 = auth/rbac.py 中央门禁）。

# ---------- 加载外部模块（可配置路径 + 优雅降级，2026-08-04 dev 改造） ----------
# 原实现硬编码 D:\YXO_DATA\{WeComBot,MailBots}\*.py，本机 dev 环境无法 import。
# 新实现：路径可经环境变量 / config_local.py 配置；文件缺失时加载"虚拟模块"降级，
#         函数内所有 wb.XXX / atomic_write_json(...) 调用保持原样即可工作，
#         飞书类接口因凭据为空在本机失败（dev 不调用），生产环境有真文件则完全不变。
try:
    import config_local  # 仅本地存在（.gitignore 屏蔽），生产/CI 无此文件
except ImportError:
    config_local = None


def _resolve_path(env_name, local_attr, default):
    """路径解析优先级：环境变量 > config_local.<attr> > 默认 D 盘路径"""
    if os.environ.get(env_name):
        return os.environ[env_name]
    if config_local is not None and hasattr(config_local, local_attr):
        return getattr(config_local, local_attr)
    return default


def _load_optional_module(name, path):
    """延迟加载外部模块：文件不存在或导入失败时返回 None（由调用方降级处理）。"""
    if not os.path.exists(path):
        print(f"[admin_api] WARNING: 外部模块 {path} 不存在，使用虚拟模块降级（dev 环境预期）")
        return None
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        print(f"[admin_api] WARNING: 外部模块 {path} 加载失败: {e}，使用虚拟模块降级")
        return None


def _make_dummy_wb():
    """虚拟飞书配置模块：所有属性返回空串，避免 wb.XXX 在 dev 环境 AttributeError。"""
    import types
    m = types.SimpleNamespace()
    for _a in ("TABLE_CONFIG", "TABLE_DSK_CONFIG", "TABLE_LOG",
               "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_APP_TOKEN"):
        setattr(m, _a, "")
    return m


def _fallback_atomic_write_json(path, data):
    """无 common_io 时的简单实现（dev 环境用，无 Windows 文件占用回退）。"""
    import tempfile, os
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


WECOMBOT_CONFIG_PATH = _resolve_path(
    "WECOMBOT_CONFIG_PATH", "WECOMBOT_CONFIG_PATH", r"D:\YXO_DATA\WeComBot\config.py")
COMMON_IO_PATH = _resolve_path(
    "MAILBOTS_COMMON_IO_PATH", "MAILBOTS_COMMON_IO_PATH", r"D:\YXO_DATA\MailBots\common_io.py")

wb = _load_optional_module("wb_config", WECOMBOT_CONFIG_PATH) or _make_dummy_wb()
_common_io_mod = _load_optional_module("common_io", COMMON_IO_PATH)
atomic_write_json = getattr(_common_io_mod, "atomic_write_json", None) or _fallback_atomic_write_json

FEISHU_BASE = "https://open.feishu.cn/open-apis"

# 可管理的飞书表：key -> (table_id, 可编辑字段列表, 关键字段名)
TABLES = {
    "tracing_config": {
        "table_id": wb.TABLE_CONFIG,
        "fields": ["班列号", "公司名称", "收件人 (To)", "抄送人 (CC)"],
        "label": "运踪配置表",
    },
    "dsk_config": {
        "table_id": wb.TABLE_DSK_CONFIG,
        "fields": ["箱号", "公司名称", "收件人 (To)", "抄送人 (CC)"],
        "label": "DSK/ATB 配置表",
    },
    "tracing_log": {
        "table_id": wb.TABLE_LOG,
        "fields": [],  # 只读
        "label": "运踪日志表",
    },
}

# ATB/DSK 机器人的本地配置缓存（写配置后删除，让机器人立刻拿到新配置）
DSK_CACHE_FILE = r"D:\YXO_DATA\WeComBot\cache\dsk_config_cache.json"

BOT_LOG_DIR = r"D:\YXO_DATA\WeComBot\logs"
ERROR_LOG_DIR = r"D:\YXO_DATA\MailBots\error_logs"
TRACING_REPORT_DIR = r"D:\YXO_DATA\MailBots\TracingLog"

# 机器人统一配置（2026-08-03 姐姐规格书）：config 文件路径映射
BOT_CONFIG_MAP = {
    "draft_forward": r"D:\YXO_DATA\MailBots\draft_robot_config.json",
    "waybill":       r"D:\YXO_DATA\MailBots\waybill_robot_config.json",
    "atb":           r"D:\YXO_DATA\MailBots\atb_robot_config.json",
    "dsk":           r"D:\YXO_DATA\MailBots\dsk_robot_config.json",
    "tracing":       r"D:\YXO_DATA\MailBots\tracing_robot_config.json",
}
# live 缺省值：draft/waybill 默认关闭（保持原语义）；atb/dsk/tracing 默认开启
# （姐姐规格书第四节：这 3 个 config 若文件缺失或 live 缺省 → 视为 true，不误停现有运行）
# 注：数据库同步机器人(syncer)已于 2026-08-03 经毛骁洋确认提前退休（飞书数据已不如本地库权威），不再纳入统一开关。
BOT_LIVE_DEFAULT = {
    "draft_forward": False,
    "waybill": False,
    "atb": True,
    "dsk": True,
    "tracing": True,
}

# 本机常驻服务端口表
SERVICES = [
    ("nginx 反向代理", 5000),
    ("订舱数据管理 (YXO)", 5011),
    ("订舱助手 (企微机器人)", 5001),
    ("FileBrowser 文件", 8080),
    ("Netdata 监控", 19999),
]
# 注：AList/Navidrome/Jellyfin 为个人媒体服务，已从管理页监控移除（数科部要求公网不暴露）。
# 其存活状态改由导航页 /index 以"状态卡片"展示（轮询 /api/service_status），链接不对外。


# ====================== 权限（2026-09-28 RBAC：服务端基于角色，不再信任客户端 user） ======================
def _check_user(allow_limited=False):
    from flask import g
    ident = getattr(g, "identity", None)
    if ident is None:
        return False
    perms = ident.permissions or []
    if allow_limited:
        # 价格维护：price:manage（admin/manager 持有）
        return "price:manage" in perms or "config:manage" in perms
    # 配置管理 / 服务状态 / 日志：config:manage（admin/manager 持有，visitor 无）
    return "config:manage" in perms


def _forbid():
    return jsonify({"ok": False, "msg": "无权限：该功能仅限管理员使用"}), 403


# ====================== 飞书 HTTP 封装 ======================
_token_cache = {"token": "", "expire_at": 0}


def _feishu_token():
    now = datetime.now().timestamp()
    if _token_cache["token"] and now < _token_cache["expire_at"] - 60:
        return _token_cache["token"]
    body = json.dumps({"app_id": wb.FEISHU_APP_ID, "app_secret": wb.FEISHU_APP_SECRET}).encode("utf-8")
    req = urllib.request.Request(
        FEISHU_BASE + "/auth/v3/tenant_access_token/internal",
        data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
    if data.get("code") != 0:
        raise RuntimeError("获取飞书凭证失败: " + str(data))
    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expire_at"] = now + int(data.get("expire", 3600))
    return _token_cache["token"]


def _feishu_req(method, path, payload=None, params=None):
    url = FEISHU_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + _feishu_token(),
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _feishu_list_records(table_id):
    """拉取全表记录（带创建时间）"""
    items, page_token = [], ""
    while True:
        params = {"page_size": 500, "automatic_fields": "true"}
        if page_token:
            params["page_token"] = page_token
        data = _feishu_req("GET", f"/bitable/v1/apps/{wb.FEISHU_APP_TOKEN}/tables/{table_id}/records", params=params)
        if data.get("code") != 0:
            raise RuntimeError("读取飞书表失败: " + str(data.get("msg")))
        d = data.get("data") or {}
        items.extend(d.get("items") or [])
        if not d.get("has_more"):
            break
        page_token = d.get("page_token", "")
    return items


def _clear_dsk_cache():
    try:
        if os.path.exists(DSK_CACHE_FILE):
            os.remove(DSK_CACHE_FILE)
    except Exception:
        pass


# ====================== 页面 ======================
@admin_bp.route("/admin")
def admin_page():
    # 禁止浏览器缓存：避免受限管理员改版后一直看到旧的 admin.html
    from flask import make_response
    resp = make_response(render_template("admin.html"))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ====================== 服务状态 ======================
def _port_alive(port, timeout=1.5):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except Exception:
        return False


def _latest_file_info(pattern):
    """返回匹配文件中最新一个的 (文件名, 修改时间str)；没有则 (None, None)"""
    files = glob.glob(pattern)
    if not files:
        return None, None
    f = max(files, key=os.path.getmtime)
    ts = datetime.fromtimestamp(os.path.getmtime(f)).strftime("%Y-%m-%d %H:%M:%S")
    return os.path.basename(f), ts


@admin_bp.route("/api/admin/status")
def api_status():
    if not _check_user():
        return _forbid()
    services = [{"name": n, "port": p, "alive": _port_alive(p)} for n, p in SERVICES]

    # 邮件机器人（非常驻，按最近日志时间判断活跃度）
    bots = []
    for key, label, pattern in [
        ("draft_forward", "草单转发机器人", os.path.join(BOT_LOG_DIR, "draft_forward_*.log")),
        ("waybill",       "运单号机器人",   os.path.join(r"D:\YXO_DATA\MailBots\logs", "waybill_*.log")),
        ("atb",           "ATB 转发机器人",  os.path.join(BOT_LOG_DIR, "atb_*.log")),
        ("dsk",           "DSK 转发机器人",  os.path.join(BOT_LOG_DIR, "dsk_*.log")),
        ("tracing",       "运踪转发机器人",  os.path.join(TRACING_REPORT_DIR, "*.txt")),
    ]:
        fname, ts = _latest_file_info(pattern)
        # 可选增强：读 config 的 live 显示「运行中 / 已停用」
        live = None
        cfg_path = BOT_CONFIG_MAP.get(key)
        if cfg_path:
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    c = json.load(f)
                live = bool(c.get("live", BOT_LIVE_DEFAULT.get(key, False)))
            except Exception:
                live = BOT_LIVE_DEFAULT.get(key, False)
        bots.append({"key": key, "name": label, "last_file": fname,
                     "last_time": ts, "live": live})

    # 最近 48 小时错误日志
    errors = []
    cutoff = datetime.now() - timedelta(hours=48)
    for f in sorted(glob.glob(os.path.join(ERROR_LOG_DIR, "*.log")), key=os.path.getmtime, reverse=True):
        mt = datetime.fromtimestamp(os.path.getmtime(f))
        if mt < cutoff:
            break
        errors.append({"file": os.path.basename(f), "time": mt.strftime("%Y-%m-%d %H:%M:%S")})

    return jsonify({"ok": True, "services": services, "bots": bots,
                    "recent_errors": errors,
                    "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})


# ====================== 日志查看 ======================
def _tail_file(path, lines=300):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
        return "".join(all_lines[-lines:])
    except FileNotFoundError:
        return ""


@admin_bp.route("/api/admin/logs")
def api_logs():
    if not _check_user():
        return _forbid()
    bot = request.args.get("bot", "atb")
    date = request.args.get("date") or datetime.now().strftime("%Y-%m-%d")
    lines = min(int(request.args.get("lines", 300)), 2000)

    if bot in ("atb", "dsk"):
        path = os.path.join(BOT_LOG_DIR, f"{bot}_{date}.log")
        content = _tail_file(path, lines)
        # 列出可选日期
        dates = sorted({os.path.basename(f)[len(bot) + 1:-4]
                        for f in glob.glob(os.path.join(BOT_LOG_DIR, f"{bot}_*.log"))}, reverse=True)
        return jsonify({"ok": True, "type": "text", "content": content or "（该日期暂无日志）", "dates": dates})

    if bot == "tracing":
        # 运踪转发日志：本地 yxo.db tracing_log 表（P3 起为唯一数据源，替代飞书 TABLE_LOG）
        # Task#174：分页 + 公司/班列 搜索，避免一次性渲染全部行卡顿
        try:
            company = (request.args.get("company") or "").strip()
            train = (request.args.get("train") or "").strip()
            page = max(int(request.args.get("page", 1)), 1)
            page_size = min(max(int(request.args.get("page_size", 50)), 1), 200)

            where, params = [], []
            if company:
                where.append("company LIKE ?")
                params.append(f"%{company}%")
            if train:
                where.append("train_no LIKE ?")
                params.append(f"%{train}%")
            wh = (" WHERE " + " AND ".join(where)) if where else ""

            conn = sqlite3.connect(config.DB_PATH)
            conn.row_factory = sqlite3.Row
            total = conn.execute(f"SELECT COUNT(*) FROM tracing_log{wh}", params).fetchone()[0]
            offset = (page - 1) * page_size
            cur = conn.execute(
                'SELECT log_date AS "日期", train_no AS "班列号", company AS "接收公司", forward_detail AS "转发详情" '
                f'FROM tracing_log{wh} ORDER BY log_date DESC LIMIT ? OFFSET ?',
                params + [page_size, offset]
            )
            rows = [dict(r) for r in cur.fetchall()]
            # 下拉候选：去重公司 / 班列
            comps = [r[0] for r in conn.execute(
                "SELECT DISTINCT company FROM tracing_log WHERE company<>'' ORDER BY company").fetchall()]
            trains = [r[0] for r in conn.execute(
                "SELECT DISTINCT train_no FROM tracing_log WHERE train_no<>'' ORDER BY train_no DESC").fetchall()]
            conn.close()
            pages = (total + page_size - 1) // page_size if total else 1
            return jsonify({"ok": True, "type": "table",
                            "columns": ["日期", "班列号", "接收公司", "转发详情"],
                            "rows": rows, "total": total, "page": page,
                            "page_size": page_size, "pages": pages,
                            "companies": comps, "trains": trains})
        except Exception as e:
            return jsonify({"ok": False, "msg": "读取本地运踪日志失败：" + str(e)})

    if bot == "errors":
        file = request.args.get("file", "")
        if file:
            # 防目录穿越：只允许纯文件名
            if os.path.basename(file) != file:
                return jsonify({"ok": False, "msg": "非法文件名"})
            content = _tail_file(os.path.join(ERROR_LOG_DIR, file), lines)
            return jsonify({"ok": True, "type": "text", "content": content or "（文件为空）"})
        files = sorted(glob.glob(os.path.join(ERROR_LOG_DIR, "*.log")), key=os.path.getmtime, reverse=True)
        return jsonify({"ok": True, "type": "list",
                        "files": [{"file": os.path.basename(f),
                                   "time": datetime.fromtimestamp(os.path.getmtime(f)).strftime("%Y-%m-%d %H:%M")}
                                  for f in files[:100]]})

    return jsonify({"ok": False, "msg": "未知日志类型"})


# ====================== 配置管理（飞书表增删改查） ======================
def _get_table_or_none(key, need_editable=False):
    t = TABLES.get(key)
    if not t:
        return None
    if need_editable and not t["fields"]:
        return None
    return t


# ====================== 本地配置表闭环（yxo.db bot_config，替代飞书） ======================
# 背景：P4 已把路由数据从飞书迁到 yxo.db，机器人改读 yxo.db；但配置管理页仍写飞书导致闭环断裂。
# 这里把 tracing_config / dsk_config 的增删改查改走 yxo.db，UI 加的路由机器人下次运行即生效。
# 模型：tracing -> bot='tracking'（scope='train' 存 班列号->[公司]，scope='company' 存 公司->收件人）；
#       dsk    -> bot in ('dsk','atb') scope='company'（DSK/ATB 共用历史表，写两边）。
DB_TABLES = {
    "tracing_config": {"label": "运踪配置表（按班列号）", "kind": "tracing",
                       "fields": ["班列号", "公司名称", "收件人 (To)", "抄送人 (CC)"]},
    "dsk_config":     {"label": "DSK/ATB 配置表（按公司）", "kind": "dsk",
                       "fields": ["公司名称", "收件人 (To)", "抄送人 (CC)"]},
}


def _db_join_addrs(s):
    try:
        return ";".join(json.loads(s or "[]"))
    except Exception:
        return (s or "")


def _db_parse_addrs(s):
    if s is None:
        return []
    s = str(s).strip()
    if not s:
        return []
    return [p.strip() for p in re.split(r"[;,]", s) if p.strip()]


def _db_upsert_company(cur, bot, company, to_list, cc_list):
    cur.execute(
        """INSERT INTO bot_config(bot,scope,key,to_addrs,cc_addrs,source,updated_at)
           VALUES(?,?,?,?,?,'manual',datetime('now','localtime'))
           ON CONFLICT(bot,scope,key) DO UPDATE SET
             to_addrs=excluded.to_addrs, cc_addrs=excluded.cc_addrs,
             source='manual', updated_at=excluded.updated_at""",
        (bot, "company", company,
         json.dumps(to_list, ensure_ascii=False), json.dumps(cc_list, ensure_ascii=False)))


def _db_cfg_list(kind):
    conn = sqlite3.connect(config.DB_PATH); cur = conn.cursor()
    rows = []
    if kind == "tracing":
        comp = {k: (to, cc) for k, to, cc in cur.execute(
            "SELECT key,to_addrs,cc_addrs FROM bot_config WHERE bot='tracking' AND scope='company'")}
        for tid, ex in cur.execute(
                "SELECT key,extra FROM bot_config WHERE bot='tracking' AND scope='train' ORDER BY CAST(key AS INT)"):
            try:
                companies = json.loads(ex or "{}").get("companies", [])
            except Exception:
                companies = []
            for c in companies:
                to, cc = comp.get(c, ("[]", "[]"))
                rows.append({"record_id": "TR|%s|%s" % (tid, c), "班列号": tid, "公司名称": c,
                             "收件人 (To)": _db_join_addrs(to), "抄送人 (CC)": _db_join_addrs(cc)})
    else:
        for k, to, cc in cur.execute(
                "SELECT key,to_addrs,cc_addrs FROM bot_config WHERE bot='dsk' AND scope='company' ORDER BY key"):
            rows.append({"record_id": "DSK|%s" % k, "公司名称": k,
                         "收件人 (To)": _db_join_addrs(to), "抄送人 (CC)": _db_join_addrs(cc)})
    conn.close()
    return rows


def _db_cfg_upsert_tracing(train, company, to_list, cc_list):
    conn = sqlite3.connect(config.DB_PATH); cur = conn.cursor()
    _db_upsert_company(cur, "tracking", company, to_list, cc_list)
    row = cur.execute("SELECT extra FROM bot_config WHERE bot='tracking' AND scope='train' AND key=?",
                      (train,)).fetchone()
    if row:
        try:
            comps = json.loads(row[0] or "{}").get("companies", [])
        except Exception:
            comps = []
        if company not in comps:
            comps.append(company)
        cur.execute("UPDATE bot_config SET extra=?, updated_at=datetime('now','localtime') "
                    "WHERE bot='tracking' AND scope='train' AND key=?",
                    (json.dumps({"companies": comps}, ensure_ascii=False), train))
    else:
        cur.execute("INSERT INTO bot_config(bot,scope,key,to_addrs,cc_addrs,extra,source,updated_at) "
                    "VALUES('tracking','train',?,'[]','[]',?,'manual',datetime('now','localtime'))",
                    (train, json.dumps({"companies": [company]}, ensure_ascii=False)))
    conn.commit(); conn.close()


def _db_cfg_upsert_dsk(company, to_list, cc_list):
    conn = sqlite3.connect(config.DB_PATH); cur = conn.cursor()
    _db_upsert_company(cur, "dsk", company, to_list, cc_list)
    _db_upsert_company(cur, "atb", company, to_list, cc_list)   # DSK/ATB 共用，写两边
    conn.commit(); conn.close()
    _clear_dsk_cache()


def _db_cfg_delete(kind, record_id):
    conn = sqlite3.connect(config.DB_PATH); cur = conn.cursor()
    if kind == "tracing":
        parts = record_id.split("|")
        if len(parts) == 3:
            _, train, company = parts
            row = cur.execute("SELECT extra FROM bot_config WHERE bot='tracking' AND scope='train' AND key=?",
                              (train,)).fetchone()
            if row:
                try:
                    comps = json.loads(row[0] or "{}").get("companies", [])
                except Exception:
                    comps = []
                comps = [c for c in comps if c != company]
                if comps:
                    cur.execute("UPDATE bot_config SET extra=?, updated_at=datetime('now','localtime') "
                                "WHERE bot='tracking' AND scope='train' AND key=?",
                                (json.dumps({"companies": comps}, ensure_ascii=False), train))
                else:
                    cur.execute("DELETE FROM bot_config WHERE bot='tracking' AND scope='train' AND key=?",
                                (train,))
    else:
        parts = record_id.split("|")
        if len(parts) == 2:
            _, company = parts
            cur.execute("DELETE FROM bot_config WHERE bot IN ('dsk','atb') AND scope='company' AND key=?",
                        (company,))
            _clear_dsk_cache()
    conn.commit(); conn.close()


@admin_bp.route("/api/admin/table/<key>", methods=["GET"])
def api_table_list(key):
    if not _check_user():
        return _forbid()
    t = _get_table_or_none(key)
    if not t:
        return jsonify({"ok": False, "msg": "未知配置表"}), 404
    if key in DB_TABLES:                      # 本地 yxo.db 闭环（替代飞书）
        try:
            rows = _db_cfg_list(DB_TABLES[key]["kind"])
        except Exception as e:
            return jsonify({"ok": False, "msg": "读取失败：" + str(e)})
        return jsonify({"ok": True, "label": DB_TABLES[key]["label"],
                        "fields": DB_TABLES[key]["fields"], "rows": rows})
    try:
        items = _feishu_list_records(t["table_id"])
    except Exception as e:
        return jsonify({"ok": False, "msg": "读取失败：" + str(e)})
    rows = []
    for it in items:
        f = it.get("fields") or {}
        row = {"record_id": it.get("record_id")}
        for name in (t["fields"] or list(f.keys())):
            v = f.get(name)
            # 飞书文本字段可能是富文本数组，统一转成字符串
            if isinstance(v, list):
                v = "".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in v)
            row[name] = "" if v is None else str(v)
        ct = it.get("created_time")
        if ct:
            try:
                row["_created"] = datetime.fromtimestamp(float(ct) / 1000).strftime("%Y-%m-%d")
            except Exception:
                row["_created"] = ""
        rows.append(row)
    return jsonify({"ok": True, "label": t["label"], "fields": t["fields"], "rows": rows})


@admin_bp.route("/api/admin/table/<key>", methods=["POST"])
def api_table_create(key):
    if not _check_user():
        return _forbid()
    t = _get_table_or_none(key, need_editable=True)
    if not t:
        return jsonify({"ok": False, "msg": "该表不可编辑"}), 400
    data = request.get_json(force=True, silent=True) or {}
    if key in DB_TABLES:                      # 本地 yxo.db 闭环（替代飞书）
        try:
            f = {k: str(v).strip() for k, v in (data.get("fields") or {}).items()}
            kind = DB_TABLES[key]["kind"]
            if kind == "tracing":
                train = f.get("班列号", ""); company = f.get("公司名称", "")
                if not train or not company:
                    return jsonify({"ok": False, "msg": "班列号与公司名称必填"}), 400
                _db_cfg_upsert_tracing(train, company,
                                      _db_parse_addrs(f.get("收件人 (To)", "")),
                                      _db_parse_addrs(f.get("抄送人 (CC)", "")))
            else:
                company = f.get("公司名称", "")
                if not company:
                    return jsonify({"ok": False, "msg": "公司名称必填"}), 400
                _db_cfg_upsert_dsk(company,
                                   _db_parse_addrs(f.get("收件人 (To)", "")),
                                   _db_parse_addrs(f.get("抄送人 (CC)", "")))
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"ok": False, "msg": "写入异常：" + str(e)})
    fields = {k: str(v) for k, v in (data.get("fields") or {}).items() if k in t["fields"]}
    if not fields:
        return jsonify({"ok": False, "msg": "没有可写入的字段"}), 400
    try:
        r = _feishu_req("POST", f"/bitable/v1/apps/{wb.FEISHU_APP_TOKEN}/tables/{t['table_id']}/records",
                        payload={"fields": fields})
        if r.get("code") != 0:
            return jsonify({"ok": False, "msg": "飞书写入失败：" + str(r.get("msg"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": "写入异常：" + str(e)})
    if key == "dsk_config":
        _clear_dsk_cache()
    return jsonify({"ok": True})


@admin_bp.route("/api/admin/table/<key>/<record_id>", methods=["PATCH"])
def api_table_update(key, record_id):
    if not _check_user():
        return _forbid()
    t = _get_table_or_none(key, need_editable=True)
    if not t:
        return jsonify({"ok": False, "msg": "该表不可编辑"}), 400
    data = request.get_json(force=True, silent=True) or {}
    if key in DB_TABLES:                      # 本地 yxo.db 闭环（替代飞书）
        try:
            f = {k: str(v).strip() for k, v in (data.get("fields") or {}).items()}
            kind = DB_TABLES[key]["kind"]
            to = _db_parse_addrs(f.get("收件人 (To)", ""))
            cc = _db_parse_addrs(f.get("抄送人 (CC)", ""))
            if kind == "tracing":
                parts = record_id.split("|")
                if len(parts) != 3:
                    return jsonify({"ok": False, "msg": "非法记录标识"}), 400
                _, train, old_company = parts
                new_company = (f.get("公司名称", "") or old_company).strip()
                conn = sqlite3.connect(config.DB_PATH); cur = conn.cursor()
                _db_upsert_company(cur, "tracking", new_company, to, cc)
                if new_company != old_company:
                    row = cur.execute("SELECT extra FROM bot_config WHERE bot='tracking' AND scope='train' AND key=?", (train,)).fetchone()
                    comps = json.loads(row[0] or "{}").get("companies", []) if row else []
                    comps = [c for c in comps if c != old_company]
                    if new_company not in comps:
                        comps.append(new_company)
                    if comps:
                        cur.execute("UPDATE bot_config SET extra=?, updated_at=datetime('now','localtime') WHERE bot='tracking' AND scope='train' AND key=?",
                                    (json.dumps({"companies": comps}, ensure_ascii=False), train))
                    else:
                        cur.execute("DELETE FROM bot_config WHERE bot='tracking' AND scope='train' AND key=?", (train,))
                conn.commit(); conn.close()
            else:
                company = (f.get("公司名称", "") or record_id.split("|")[-1]).strip()
                _db_cfg_upsert_dsk(company, to, cc)
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"ok": False, "msg": "更新异常：" + str(e)})
    fields = {k: str(v) for k, v in (data.get("fields") or {}).items() if k in t["fields"]}
    if not fields:
        return jsonify({"ok": False, "msg": "没有可写入的字段"}), 400
    try:
        r = _feishu_req("PUT", f"/bitable/v1/apps/{wb.FEISHU_APP_TOKEN}/tables/{t['table_id']}/records/{record_id}",
                        payload={"fields": fields})
        if r.get("code") != 0:
            return jsonify({"ok": False, "msg": "飞书更新失败：" + str(r.get("msg"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": "更新异常：" + str(e)})
    if key == "dsk_config":
        _clear_dsk_cache()
    return jsonify({"ok": True})


@admin_bp.route("/api/admin/table/<key>/<record_id>", methods=["DELETE"])
def api_table_delete(key, record_id):
    if not _check_user():
        return _forbid()
    t = _get_table_or_none(key, need_editable=True)
    if not t:
        return jsonify({"ok": False, "msg": "该表不可编辑"}), 400
    if key in DB_TABLES:                      # 本地 yxo.db 闭环（替代飞书）
        try:
            _db_cfg_delete(DB_TABLES[key]["kind"], record_id)
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"ok": False, "msg": "删除异常：" + str(e)})
    try:
        r = _feishu_req("DELETE", f"/bitable/v1/apps/{wb.FEISHU_APP_TOKEN}/tables/{t['table_id']}/records/{record_id}")
        if r.get("code") != 0:
            return jsonify({"ok": False, "msg": "飞书删除失败：" + str(r.get("msg"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": "删除异常：" + str(e)})
    if key == "dsk_config":
        _clear_dsk_cache()
    return jsonify({"ok": True})


# ====================== 草单转发机器人配置（draft_robot_config.json） ======================
DRAFT_ROBOT_CFG = r"D:\YXO_DATA\MailBots\draft_robot_config.json"


def _draft_robot_last_run():
    try:
        fs = sorted(glob.glob(os.path.join(BOT_LOG_DIR, "draft_forward_*.log")),
                    key=os.path.getmtime, reverse=True)
        if fs:
            return datetime.fromtimestamp(os.path.getmtime(fs[0])).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return None


@admin_bp.route("/api/admin/draft_robot_config", methods=["GET"])
def api_draft_robot_config():
    if not _check_user():  # 配置管理仅毛骁洋
        return _forbid()
    default_accounts = [
        "maoxiaoyang@cqtransit.com", "yangyawen@cqtransit.com",
        "fengqian@cqtransit.com", "hanwenhao@cqtransit.com",
    ]
    try:
        with open(DRAFT_ROBOT_CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    return jsonify({"ok": True,
                    "live": bool(cfg.get("live", False)),
                    "forward_since": cfg.get("forward_since"),
                    "accounts": cfg.get("accounts", default_accounts),
                    "last_run": _draft_robot_last_run()})


@admin_bp.route("/api/admin/draft_robot_config", methods=["POST"])
def api_draft_robot_config_save():
    if not _check_user():
        return _forbid()
    data = request.get_json(silent=True) or {}
    # 注：身份由门禁层 session 判定（config:manage），不再信任 body 里的 user 字段
    try:
        live = bool(data.get("live", False))
        fs = data.get("forward_since")  # "YYYY-MM-DDTHH:MM:SS" 或 None
        if fs:
            datetime.strptime(fs, "%Y-%m-%dT%H:%M:%S")  # 校验
        accounts = [a.strip().lower() for a in (data.get("accounts") or []) if a.strip()]
        cfg = {"live": live, "forward_since": fs, "accounts": accounts}
        os.makedirs(os.path.dirname(DRAFT_ROBOT_CFG), exist_ok=True)
        atomic_write_json(DRAFT_ROBOT_CFG, cfg)
    except ValueError:
        return jsonify({"ok": False, "msg": "转发起始时间格式不正确（应为 YYYY-MM-DDTHH:MM:SS）"}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": "保存失败：" + str(e)}), 500
    return jsonify({"ok": True})


# ====================== 统一机器人配置（所有机器人共用 schema） ======================
# schema：{"live": bool, "forward_since": str|null, "accounts": []}
# 草单转发旧接口 /api/admin/draft_robot_config 保留兼容，新 UI 统一走这里。
@admin_bp.route("/api/admin/bot_config/<name>", methods=["GET"])
def api_bot_config(name):
    if not _check_user():                       # 配置管理仅毛骁洋
        return _forbid()
    path = BOT_CONFIG_MAP.get(name)
    if not path:
        return jsonify(ok=False, msg="未知机器人"), 404
    cfg = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    live_default = BOT_LIVE_DEFAULT.get(name, False)
    return jsonify(ok=True, name=name,
                   live=bool(cfg.get("live", live_default)),
                   forward_since=cfg.get("forward_since"),
                   accounts=cfg.get("accounts", []))


@admin_bp.route("/api/admin/bot_config/<name>", methods=["POST"])
def api_bot_config_save(name):
    if not _check_user():
        return _forbid()
    data = request.get_json(silent=True) or {}
    # 注：身份由门禁层 session 判定（config:manage），不再信任 body 里的 user 字段
    path = BOT_CONFIG_MAP.get(name)
    if not path:
        return jsonify(ok=False, msg="未知机器人"), 404
    try:
        live = bool(data.get("live", False))
        fs = data.get("forward_since")
        if fs:
            datetime.strptime(fs, "%Y-%m-%dT%H:%M:%S")   # 校验
        accounts = [a.strip().lower() for a in (data.get("accounts") or []) if a.strip()]
        cfg = {"live": live, "forward_since": fs, "accounts": accounts}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 原子写（atomic_write_json 内置 Windows 文件占用回退，等价于原 open(path,'w')+回退方案）
        atomic_write_json(path, cfg)
    except ValueError:
        return jsonify(ok=False, msg="转发起始时间格式不正确（应为 YYYY-MM-DDTHH:MM:SS）"), 400
    except Exception as e:
        return jsonify(ok=False, msg="保存失败：" + str(e)), 500
    return jsonify(ok=True)


# ====================== 价格维护（price_config.json） ======================
PRICE_CONFIG = r"D:\YXO_DATA\MailBots\price_config.json"
PRICE_BACKUP_DIR = r"D:\YXO_DATA\MailBots\price_backups"
PRICE_PENDING = r"D:\YXO_DATA\MailBots\price_import_pending.json"
YXO_DB = r"D:\YXO_DATA\yxo_app\data\yxo.db"

# 与 app.py compute_price 一致的回退站（此处独立实现，避免循环导入）
_MOSCOW_FB = {"别雷拉斯特", "沃尔西诺", "电煤", "谢利亚季诺"}
_MINSK_FB = {"科里亚季奇"}

_MONTH_RE_STR = r"^\d{4}-\d{2}$"


class PriceConfigError(RuntimeError):
    """价格配置读取失败（B①）：绝不能再渲染成"空价格表"，否则用户一保存就覆盖整份配置。"""


def _load_price_cfg():
    try:
        # utf-8-sig：兼容记事本另存为带来的 BOM（体检报告 3.6）
        with open(PRICE_CONFIG, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as e:
        raise PriceConfigError(f"价格配置读取失败: {e}")


@admin_bp.errorhandler(PriceConfigError)
def _price_config_error(e):
    # B① 统一出口：读失败 → 5xx 明确报错，本次未改动任何数据（各端点无需逐个 try）。
    # 只捕获 PriceConfigError，不碰其他 RuntimeError（如飞书凭证类）。
    return jsonify({"ok": False, "msg": f"{e}（本次未改动任何数据）"}), 500


def _save_price_cfg(cfg):
    """写前自动备份到 price_backups/，再原子替换；随后按保留上限清理旧备份。"""
    os.makedirs(PRICE_BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if os.path.exists(PRICE_CONFIG):
        shutil.copy2(PRICE_CONFIG, os.path.join(PRICE_BACKUP_DIR, f"price_config_{ts}.json"))
    atomic_write_json(PRICE_CONFIG, cfg)
    _prune_price_backups(keep=30)


def _prune_price_backups(keep=30, backup_dir=None):
    """备份保留上限（B④，N=30）：按文件名时间戳倒序保留最新 keep 份，多余删除。
    纯函数（便于单测）；只认 price_config_YYYYMMDD_HHMMSS.json，其余文件不动。"""
    d = backup_dir or PRICE_BACKUP_DIR
    if not os.path.isdir(d):
        return 0
    names = sorted((n for n in os.listdir(d)
                    if re.match(r"^price_config_\d{8}_\d{6}\.json$", n)), reverse=True)
    removed = 0
    for n in names[keep:]:
        try:
            os.remove(os.path.join(d, n))
            removed += 1
        except Exception:
            pass
    return removed


def _num_or_none(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(str(v).replace(",", "").replace("$", "").replace("￥", "").strip())
    except Exception:
        return None


def _compute_price_local(port, dest, cntr_type, mk, cfg):
    """按月 key 直接算价（与 app.py compute_price 同逻辑，mk 已解析好）。"""
    if not (port and dest and mk):
        return None
    ct = "COC" if cntr_type and "COC" in str(cntr_type).upper() else "SOC"
    prices = cfg.get("prices", {}).get(mk, {})
    if not prices:
        return None
    pi = prices.get(f"{port}|{dest}")
    if pi is None and dest in _MOSCOW_FB:
        pi = prices.get(f"{port}|莫斯科")
    if pi is None and dest in _MINSK_FB:
        pi = prices.get(f"{port}|明斯克")
    if pi is None:
        return None
    rp = pi.get(ct)
    # B②：COC 无价时不再回落 SOC（留空），与 app.py compute_price 保持一致
    if rp is None:
        return None
    cur = pi.get("currency", "USD")
    if cur == "RMB":
        return round(rp, 2)
    rate = cfg.get("exrates", {}).get(mk, {}).get("USD")
    if rate is None:
        return None
    return round(rp * rate, 2)


def _mk_of_depart(depart_str):
    if not depart_str:
        return None
    head = str(depart_str).strip().split(" ")[0].split("T")[0]
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(head, fmt).strftime("%Y-%m")
        except Exception:
            continue
    return None


@admin_bp.route("/api/admin/price")
def api_price_get():
    if not _check_user(allow_limited=True):
        return _forbid()
    import re as _re
    cfg = _load_price_cfg()
    months = sorted(set(list(cfg.get("prices", {}).keys()) + list(cfg.get("exrates", {}).keys())), reverse=True)
    month = request.args.get("month") or (months[0] if months else datetime.now().strftime("%Y-%m"))
    if not _re.match(_MONTH_RE_STR, month):
        return jsonify({"ok": False, "msg": "月份格式应为 YYYY-MM"})
    entries = []
    for key, pi in sorted((cfg.get("prices", {}).get(month) or {}).items()):
        port, _, dest = key.partition("|")
        entries.append({"port": port, "dest": dest, "SOC": pi.get("SOC"),
                        "COC": pi.get("COC"), "currency": pi.get("currency", "USD")})
    return jsonify({"ok": True, "months": months, "month": month,
                    "exrates": cfg.get("exrates", {}).get(month, {}),
                    "entries": entries,
                    "unmatched": cfg.get("unmatched", [])})


@admin_bp.route("/api/admin/price/exrate", methods=["POST"])
def api_price_exrate():
    if not _check_user(allow_limited=True):
        return _forbid()
    import re as _re
    d = request.get_json(force=True, silent=True) or {}
    month, cur = str(d.get("month", "")).strip(), str(d.get("currency", "USD")).strip().upper() or "USD"
    rate = _num_or_none(d.get("rate"))
    if not _re.match(_MONTH_RE_STR, month):
        return jsonify({"ok": False, "msg": "月份格式应为 YYYY-MM"})
    if rate is None or rate <= 0:
        return jsonify({"ok": False, "msg": "汇率必须是正数"})
    cfg = _load_price_cfg()
    old_rate = cfg.get("exrates", {}).get(month, {}).get(cur)
    cfg.setdefault("exrates", {}).setdefault(month, {})[cur] = rate
    _save_price_cfg(cfg)
    from auth import audit as _audit
    _audit.log_event("改价·汇率", g.identity.username, detail=f"{month} {cur} {old_rate}→{rate}")
    return jsonify({"ok": True})


@admin_bp.route("/api/admin/price/entry", methods=["POST"])
def api_price_entry_save():
    """新增或修改一条价格（month+port+dest 定位）。"""
    if not _check_user(allow_limited=True):
        return _forbid()
    import re as _re
    d = request.get_json(force=True, silent=True) or {}
    month = str(d.get("month", "")).strip()
    port = str(d.get("port", "")).strip()
    dest = str(d.get("dest", "")).strip()
    if not _re.match(_MONTH_RE_STR, month) or not port or not dest:
        return jsonify({"ok": False, "msg": "月份/口岸/目的站必填，月份格式 YYYY-MM"})
    soc, coc = _num_or_none(d.get("SOC")), _num_or_none(d.get("COC"))
    if soc is None and coc is None:
        return jsonify({"ok": False, "msg": "SOC/COC 至少填一个价"})
    cur = str(d.get("currency", "USD")).strip().upper() or "USD"
    if cur not in ("USD", "RMB"):
        return jsonify({"ok": False, "msg": "币种只能是 USD 或 RMB"})
    cfg = _load_price_cfg()
    key = f"{port}|{dest}"
    old_pi = (cfg.get("prices", {}).get(month) or {}).get(key)
    pi = {}
    if soc is not None:
        pi["SOC"] = soc
    if coc is not None:
        pi["COC"] = coc
    pi["currency"] = cur
    cfg.setdefault("prices", {}).setdefault(month, {})[key] = pi
    _save_price_cfg(cfg)
    from auth import audit as _audit
    _audit.log_event("改价·条目", g.identity.username,
                     detail=f"{month} {key} {old_pi}→{pi}")
    return jsonify({"ok": True})


@admin_bp.route("/api/admin/price/entry/delete", methods=["POST"])
def api_price_entry_delete():
    if not _check_user(allow_limited=True):
        return _forbid()
    d = request.get_json(force=True, silent=True) or {}
    month = str(d.get("month", "")).strip()
    key = f"{str(d.get('port','')).strip()}|{str(d.get('dest','')).strip()}"
    cfg = _load_price_cfg()
    if key in (cfg.get("prices", {}).get(month) or {}):
        old_pi = cfg["prices"][month][key]
        del cfg["prices"][month][key]
        if not cfg["prices"][month]:
            del cfg["prices"][month]
        _save_price_cfg(cfg)
        from auth import audit as _audit
        _audit.log_event("删价·条目", g.identity.username, detail=f"{month} {key} {old_pi}")
        return jsonify({"ok": True})
    return jsonify({"ok": False, "msg": "未找到该条价格"})


@admin_bp.route("/api/admin/price/backups")
def api_price_backups():
    """备份列表（B④）：倒序返回 items[{file,mtime,size}]，供恢复下拉用。"""
    if not _check_user(allow_limited=True):
        return _forbid()
    items = []
    if os.path.isdir(PRICE_BACKUP_DIR):
        for n in sorted((x for x in os.listdir(PRICE_BACKUP_DIR)
                         if re.match(r"^price_config_\d{8}_\d{6}\.json$", x)),
                        reverse=True):
            p = os.path.join(PRICE_BACKUP_DIR, n)
            try:
                st = os.stat(p)
            except Exception:
                continue
            items.append({"file": n,
                          "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                          "size": st.st_size})
    return jsonify({"ok": True, "items": items})


@admin_bp.route("/api/admin/price/restore", methods=["POST"])
def api_price_restore():
    """从备份恢复（B④）：权限 price:manage；二次确认由前端 confirm；恢复前先备份当前；写审计。"""
    if not _check_user(allow_limited=True):
        return _forbid()
    d = request.get_json(force=True, silent=True) or {}
    name = str(d.get("file", "")).strip()
    # 文件名白名单：只允许本目录下 price_config_*.json，禁止路径穿越
    if not re.match(r"^price_config_\d{8}_\d{6}\.json$", name) or os.path.basename(name) != name:
        return jsonify({"ok": False, "msg": "备份文件名非法"}), 400
    src = os.path.join(PRICE_BACKUP_DIR, name)
    if not os.path.isfile(src):
        return jsonify({"ok": False, "msg": "备份文件不存在"}), 404
    try:
        with open(src, "r", encoding="utf-8-sig") as f:
            restored = json.load(f)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"备份文件损坏，未恢复：{e}"}), 500
    # 恢复前先备份当前（留一份）：用原始拷贝、不经解析 ——
    # 当前配置读不出来时（正是要恢复的场景）也必须能备份。
    if os.path.exists(PRICE_CONFIG):
        os.makedirs(PRICE_BACKUP_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(PRICE_CONFIG, os.path.join(PRICE_BACKUP_DIR, f"price_config_{ts}.json"))
    _prune_price_backups(keep=30)
    atomic_write_json(PRICE_CONFIG, restored)
    from auth import audit as _audit
    _audit.log_event("恢复价格", g.identity.username, detail=f"file={name}")
    return jsonify({"ok": True})


def _parse_price_workbook(stream):
    """解析上传的《价格表导入模板》。返回 (prices, exrates, pending, errors)
    prices: {month: {"口岸|目的站": {SOC, COC, currency}}}
    pending: 备注含「待确认」的行（不入正式价格）
    errors: 格式非法的行说明"""
    import io
    import re as _re
    import openpyxl
    wbk = openpyxl.load_workbook(io.BytesIO(stream), read_only=True, data_only=True)
    prices, exrates, pending, errors = {}, {}, [], []

    if "价格" in wbk.sheetnames:
        ws = wbk["价格"]
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if row is None or not any(v not in (None, "") for v in row):
                continue
            vals = list(row) + [None] * 7
            mk = str(vals[0] or "").strip()
            port = str(vals[1] or "").strip()
            dest = str(vals[2] or "").strip()
            soc, coc = _num_or_none(vals[3]), _num_or_none(vals[4])
            cur = (str(vals[5] or "").strip().upper() or "USD")
            note = str(vals[6] or "").strip()
            if not (mk or port or dest):
                continue
            if "待确认" in note:
                pending.append({"row": i, "month": mk, "port": port, "dest": dest,
                                "SOC": soc, "COC": coc, "currency": cur, "note": note})
                continue
            if not _re.match(_MONTH_RE_STR, mk):
                errors.append(f"价格 第{i}行：月份「{mk}」格式应为 YYYY-MM")
                continue
            if not port or not dest:
                errors.append(f"价格 第{i}行：口岸/目的站不能为空")
                continue
            if soc is None and coc is None:
                errors.append(f"价格 第{i}行：SOC/COC 至少要有一个价")
                continue
            if cur not in ("USD", "RMB"):
                errors.append(f"价格 第{i}行：币种「{cur}」只能是 USD 或 RMB")
                continue
            pi = {}
            if soc is not None:
                pi["SOC"] = soc
            if coc is not None:
                pi["COC"] = coc
            pi["currency"] = cur
            prices.setdefault(mk, {})[f"{port}|{dest}"] = pi

    if "汇率" in wbk.sheetnames:
        ws = wbk["汇率"]
        for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if row is None or not any(v not in (None, "") for v in row):
                continue
            vals = list(row) + [None] * 3
            mk = str(vals[0] or "").strip()
            cur = (str(vals[1] or "").strip().upper() or "USD")
            rate = _num_or_none(vals[2])
            if not _re.match(_MONTH_RE_STR, mk):
                errors.append(f"汇率 第{i}行：月份「{mk}」格式应为 YYYY-MM")
                continue
            if rate is None or rate <= 0:
                errors.append(f"汇率 第{i}行：汇率必须是正数")
                continue
            exrates.setdefault(mk, {})[cur] = rate

    wbk.close()
    return prices, exrates, pending, errors


@admin_bp.route("/api/admin/price/import", methods=["POST"])
def api_price_import_preview():
    """上传模板 → 只做解析和差异预览，不落盘正式配置。"""
    if not _check_user(allow_limited=True):
        return _forbid()
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "msg": "没有收到文件"})
    try:
        prices, exrates, pending, errors = _parse_price_workbook(f.read())
    except Exception as e:
        return jsonify({"ok": False, "msg": "解析 Excel 失败：" + str(e)})
    cfg = _load_price_cfg()
    diff = []
    for mk in sorted(prices.keys()):
        old = cfg.get("prices", {}).get(mk, {}) or {}
        new = prices[mk]
        added = sorted(set(new) - set(old))
        removed = sorted(set(old) - set(new))
        changed = sorted(k for k in set(new) & set(old) if new[k] != old[k])
        diff.append({"month": mk, "total": len(new),
                     "added": len(added), "changed": len(changed), "removed": len(removed),
                     "added_keys": added[:20], "changed_keys": changed[:20], "removed_keys": removed[:20]})
    ex_diff = []
    for mk in sorted(exrates.keys()):
        for cur, rate in exrates[mk].items():
            old_rate = cfg.get("exrates", {}).get(mk, {}).get(cur)
            if old_rate != rate:
                ex_diff.append({"month": mk, "currency": cur, "old": old_rate, "new": rate})
    # 暂存待确认导入的数据
    atomic_write_json(PRICE_PENDING, {"prices": prices, "exrates": exrates,
                                       "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    return jsonify({"ok": True, "diff": diff, "ex_diff": ex_diff,
                    "pending": pending, "errors": errors,
                    "note": "导入按月整体覆盖：文件里出现的月份会替换该月全部价格；未出现的月份不受影响。"})


@admin_bp.route("/api/admin/price/import/confirm", methods=["POST"])
def api_price_import_confirm():
    if not _check_user(allow_limited=True):
        return _forbid()
    if not os.path.exists(PRICE_PENDING):
        return jsonify({"ok": False, "msg": "没有待确认的导入，请先上传预览"})
    with open(PRICE_PENDING, "r", encoding="utf-8") as fp:
        pend = json.load(fp)
    cfg = _load_price_cfg()
    months = []
    for mk, entries in (pend.get("prices") or {}).items():
        cfg.setdefault("prices", {})[mk] = entries   # 按月整体覆盖
        months.append(mk)
    for mk, rates in (pend.get("exrates") or {}).items():
        cfg.setdefault("exrates", {}).setdefault(mk, {}).update(rates)
    _save_price_cfg(cfg)
    try:
        os.remove(PRICE_PENDING)
    except Exception:
        pass
    from auth import audit as _audit
    _audit.log_event("导入价格", g.identity.username, detail=f"months={','.join(sorted(months))}")
    return jsonify({"ok": True, "months": sorted(months)})


@admin_bp.route("/api/admin/price/recalc", methods=["POST"])
def api_price_recalc():
    """重算某月：只覆盖「算价/批量算价/重算」写入的行；单价为空的行顺带补算；手填价格一律不动。"""
    if not _check_user(allow_limited=True):
        return _forbid()
    import sqlite3
    import re as _re
    d = request.get_json(force=True, silent=True) or {}
    month = str(d.get("month", "")).strip()
    if not _re.match(_MONTH_RE_STR, month):
        return jsonify({"ok": False, "msg": "月份格式应为 YYYY-MM"})
    cfg = _load_price_cfg()
    conn = sqlite3.connect(YXO_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        'SELECT id, "口岸", "目的站", "箱属", "发班时间", "单箱价格", "状态", updated_by '
        'FROM records WHERE COALESCE(is_deleted,0)=0').fetchall()
    MACHINE = ("算价", "批量算价", "重算")
    scanned = updated = filled = failed = 0
    # deleted_skipped 恒为 0：WHERE 已过滤软删行，取不回是正常值（不是 bug）
    cancelled_skipped = 0
    deleted_skipped = 0
    total = len(rows)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    for r in rows:
        mk = _mk_of_depart(r["发班时间"])
        if mk != month:
            continue
        scanned += 1
        # PR-E 退舱守卫：放在 scanned 之后（scanned 语义不变），MACHINE 判定之前
        if str(r["状态"] or "").strip() == "退舱":
            cancelled_skipped += 1
            continue
        old_raw = r["单箱价格"]
        is_empty = old_raw is None or str(old_raw).strip() == ""
        is_machine = (r["updated_by"] or "") in MACHINE
        if not (is_empty or is_machine):
            continue   # 手填价格不动
        p = _compute_price_local(r["口岸"], r["目的站"], r["箱属"], mk, cfg)
        if p is None:
            failed += 1
            continue
        old_num = _num_or_none(old_raw)
        if old_num is not None and abs(old_num - p) < 0.005:
            continue   # 没变化
        conn.execute('UPDATE records SET "单箱价格"=?, updated_at=?, updated_by=? WHERE id=?',
                     (p, now, "重算", r["id"]))
        if is_empty:
            filled += 1
        else:
            updated += 1
    if updated or filled:
        conn.execute(
            "INSERT INTO meta_kv (key, value) VALUES ('data_version', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")
    conn.commit()
    conn.close()
    from auth import audit as _audit
    _audit.log_event("重算价格", g.identity.username, detail=f"{month} priced={updated + filled}")
    return jsonify({"ok": True, "scanned": scanned, "updated": updated,
                    "filled": filled, "failed": failed, "total": total,
                    "priced": updated + filled, "cancelled_skipped": cancelled_skipped,
                    "deleted_skipped": deleted_skipped})

# ====================== 任务31 / §6：邮件待处理代理 + 工作台汇总 ======================
# 技术路线 B：主站不 import mailbots_next，只用 urllib POST 到本机 8765 内部接口。
MAILBOT_INTERNAL_BASE = "http://127.0.0.1:%s" % os.environ.get("INBOUND_PORT", "8765")
MAILBOT_FORWARD_SECRET = os.environ.get("INBOUND_SHARED_SECRET", "")


def _mailbot_post(internal_path, payload):
    """POST → (dict, http_status)。后端不可达时明确 502，绝不静默成功。"""
    req = urllib.request.Request(
        MAILBOT_INTERNAL_BASE + internal_path,
        data=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "X-Forward-Secret": MAILBOT_FORWARD_SECRET},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            raw = r.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw), r.status
            except Exception:
                return {"ok": True, "msg": raw}, r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"ok": False, "msg": raw or str(e)}
        body.setdefault("ok", False)
        return body, e.code
    except Exception:
        return {"ok": False, "msg": "机器人服务未运行"}, 502


def _forward_log_today():
    """今日已转发：只读 forward_log.db，不 import mailbots/ 旧系统。"""
    path = os.path.join(config.BASE, "mailbots", "data", "forward_log.db")
    if not os.path.isfile(path):
        return 0
    try:
        conn = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)
        try:
            day = datetime.now().strftime("%Y-%m-%d")
            row = conn.execute("SELECT COUNT(*) FROM forward_log WHERE day=?", (day,)).fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()
    except Exception:
        return 0


def _mail_overview():
    pool, pcode = _mailbot_post("/internal/pool/list", {})
    errors, ecode = _mailbot_post("/internal/errors/list", {})
    manual, mcode = _mailbot_post("/internal/manual/list", {"status": "pending"})
    if 502 in (pcode, ecode, mcode):
        return {"ok": False, "msg": "机器人服务未运行"}
    today = datetime.now().strftime("%Y-%m-%d")
    unclassified = sum(1 for it in manual.get("items", [])
                       if str(it.get("arrived_at") or "").startswith(today))
    return {"ok": True,
            "pool": pool, "errors": errors, "manual": manual,
            "today_forwarded": _forward_log_today(),
            "today_unclassified": unclassified,
            "notices": _mailbot_post("/internal/notice/list", {})[0]}


@admin_bp.route("/api/mailbot/pool")
def api_mailbot_pool():
    body, status = _mailbot_post("/internal/pool/list", {})
    body["today_forwarded"] = _forward_log_today() if status == 200 else 0
    return jsonify(body), status


@admin_bp.route("/api/mailbot/errors")
def api_mailbot_errors():
    body, status = _mailbot_post("/internal/errors/list", {})
    return jsonify(body), status


@admin_bp.route("/api/mailbot/manual")
def api_mailbot_manual():
    status_req = request.args.get("status", "pending")
    body, status = _mailbot_post("/internal/manual/list", {"status": status_req})
    return jsonify(body), status


@admin_bp.route("/api/mailbot/action", methods=["POST"])
def api_mailbot_action():
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "")
    who = getattr(g.identity, "username", "") or "unknown"
    item = {"who": who}
    if action == "retry_pool":
        internal = "/internal/pool/retry"
        item.update(message_id=str(body.get("message_id") or ""),
                    row_key=str(body.get("row_key") or ""))
    elif action == "close_pool":
        internal = "/internal/pool/close"
        item.update(message_id=str(body.get("message_id") or ""),
                    row_key=str(body.get("row_key") or ""),
                    reason=str(body.get("reason") or ""))
    elif action == "delete_pool":
        internal = "/internal/pool/close"
        item.update(message_id=str(body.get("message_id") or ""),
                    row_key=str(body.get("row_key") or ""),
                    mode="delete", confirm_prefix=str(body.get("confirm_prefix") or ""))
    elif action in ("retry_error", "resolve_error"):
        internal = "/internal/errors/retry" if action == "retry_error" else "/internal/errors/resolve"
        try:
            item["id"] = int(body.get("id"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "msg": "缺少有效 id"}), 400
    elif action == "resolve_manual":
        internal = "/internal/manual/resolve"
        try:
            item["id"] = int(body.get("id"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "msg": "缺少有效 id"}), 400
    elif action == "ack_notice":
        internal = "/internal/notice/ack"
        key = str(body.get("id") or "")
        if not key.startswith("inbox:"):
            return jsonify({"ok": False, "msg": "该通知项请在邮件待处理页处置"}), 400
        item["id"] = key
    else:
        return jsonify({"ok": False, "msg": "未知操作"}), 400
    resp, status = _mailbot_post(internal, item)
    from auth import audit as _audit
    _audit.log_event("邮件待处理:" + action, who,
                     target=str(item.get("message_id") or item.get("id") or ""),
                     detail=str(resp.get("msg") or "")[:120])
    return jsonify(resp), status


@admin_bp.route("/api/dashboard/summary")
def api_dashboard_summary():
    overview = _mail_overview()
    if not overview.get("ok"):
        return jsonify(overview), 502
    # 未发运班列：复用主站既有 train_summary（含 scope 过滤与人工状态优先级），不另写口径。
    from app import api_train_summary as _train_summary
    trains = json.loads(_train_summary().get_data(as_text=True))
    unshipped = sum(1 for t in trains if t.get("status") == "未发运")
    return jsonify({"ok": True,
                    "pending": overview["errors"].get("total", 0),
                    "pool": overview["pool"].get("total", 0),
                    "manual": overview["manual"].get("total", 0),
                    "unshipped_trains": unshipped,
                    "today_forwarded": overview["today_forwarded"],
                    "today_unclassified": overview["today_unclassified"],
                    "pool_items": overview["pool"].get("items", []),
                    "error_items": overview["errors"].get("items", []),
                    "manual_items": overview["manual"].get("items", []),
                    "notices": overview["notices"].get("items", []),
                    "notice_counts": overview["notices"].get("counts", {}),
                    "overdue_unread": overview["notices"].get("counts", {}).get("overdue_unread", 0)})



# =============================================================================
# 任务 40：六机器人三态（run / stop / test）+ 真停用 + 重启询问
# =============================================================================
# 🔴 唯一三态写入口 = POST /api/admin/bot/restart。前端不得单独写 modes。
#    bot_modes.py 模块加载时只读一次 ⇒ 写完必须重启进程才生效。

MBN_BOT_KEYS = ("atb", "draft", "dsk", "waybill", "tracing", "release_group")

# 按钮键 → 该键控制的 EmailType 列表（6 按钮 / 8 类型）。
MBN_BOT_TYPES = {
    "atb": ["atb"],
    "draft": ["draft"],
    "dsk": ["dsk"],
    "waybill": ["waybill"],
    "tracing": ["tracing"],
    "release_group": ["release", "release_cancel", "retbox"],
}

MBN_BOT_LABELS = {
    "atb": "Atb", "draft": "Draft", "dsk": "Dsk",
    "waybill": "Waybill", "tracing": "运踪", "release_group": "报放",
}

MBN_PORT = 8765


def _mbn_import():
    """延迟导入 mailbots_next（admin 进程与机器人进程分离，导入失败要能明确报错）。"""
    from mailbots_next.config import bot_modes
    return bot_modes


def _mbn_bot_folders(bot_key: str):
    """该按钮涉及的 (folder, folder_utf7) 列表 —— 从 IDLE_GROUPS 按 types 反查。"""
    from mailbots_next.config import IDLE_GROUPS
    types = set(MBN_BOT_TYPES.get(bot_key) or [])
    out = []
    for grp in (IDLE_GROUPS or {}).values():
        if not (types & set(grp.get("types") or [])):
            continue
        for name, u7 in zip(grp.get("folders") or [], grp.get("folder_utf7") or []):
            out.append((name, u7))
    return out


def _mbn_accounts():
    from mailbots_next.config import DEFAULT_ACCOUNTS, get_accounts
    creds = get_accounts() or {}
    return [(a, creds.get(a) or "") for a in (DEFAULT_ACCOUNTS or [])]


def _mbn_process_status():
    """机器人进程真运行状态。

    🔴 判据：psutil 命令行匹配 `mailbots_next/serve.py`（正/反斜杠都认）取 PID +
    create_time()；另用 net_connections() 查 8765 监听 PID；**两者必须同一 PID**
    才判运行中 —— 只查端口会把占用 8765 的无关进程误判为机器人（AC8 反证）。
    无权限时返回固定结构，不返回空体或 500。
    """
    try:
        import psutil
    except Exception:
        return {"ok": False, "reason": "psutil_missing", "pid": None, "port_alive": None}
    try:
        bot_pids = []
        for p in psutil.process_iter(["pid", "cmdline", "create_time"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
            except Exception:
                continue
            norm = cmd.replace("\\", "/").lower()
            # 特征串：脚本路径（正/反斜杠都认）+ `-m mailbots_next.serve` 启动形式
            if "mailbots_next/serve.py" in norm or "mailbots_next.serve" in norm:
                bot_pids.append((p.info.get("pid"), p.info.get("create_time") or 0.0))
        port_pids = set()
        for c in psutil.net_connections(kind="inet"):
            try:
                if c.laddr and c.laddr.port == MBN_PORT and c.pid:
                    port_pids.add(c.pid)
            except Exception:
                continue
    except Exception as e:
        if type(e).__name__ in ("AccessDenied", "PermissionError") or "denied" in str(e).lower():
            return {"ok": False, "reason": "permission_denied", "pid": None, "port_alive": None}
        return {"ok": False, "reason": f"probe_failed: {type(e).__name__}", "pid": None, "port_alive": None}

    same = [t for t in bot_pids if t[0] in port_pids]
    if not same:
        return {"ok": True, "running": False, "pid": None, "port_alive": bool(port_pids),
                "port": MBN_PORT, "bot_candidates": [t[0] for t in bot_pids],
                "port_pids": sorted(port_pids)}
    pid, ct = same[0]
    started = datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if ct else ""
    return {"ok": True, "running": True, "pid": pid, "create_time": ct,
            "started_at": started, "port_alive": True, "port": MBN_PORT}


@admin_bp.route("/api/admin/mbn/process", methods=["GET"])
def api_mbn_process():
    if not _check_user():
        return _forbid()
    return jsonify(_mbn_process_status())


@admin_bp.route("/api/admin/bot/modes", methods=["GET"])
def api_bot_modes_get():
    """只读当前三态（前端展示用）。写入只发生在 restart 接口内。"""
    if not _check_user():
        return _forbid()
    try:
        bm = _mbn_import()
        modes = bm.load_bot_modes()          # 每次重读文件，展示磁盘真值
        raw = bm.read_raw()
    except Exception as e:
        return jsonify(ok=False, msg=f"读取三态配置失败：{e}"), 500
    env = {}
    for k in MBN_BOT_KEYS:
        for t in MBN_BOT_TYPES[k]:
            env[t] = os.environ.get(f"MBN_TYPE_{t.upper()}_ENABLED", "")
    return jsonify(ok=True, modes=modes, labels=MBN_BOT_LABELS,
                   types=MBN_BOT_TYPES, env_enabled=env,
                   updated_at=raw.get("_updated_at", ""),
                   skip_once=raw.get("_skip_once", {}) or {})


# ---------------------------------------------------------------- restart 原子流程

def _mbn_backup_file(path, suffix):
    """整份备份；源不存在则写一份空 JSON 占位，保证回滚目标一定存在。"""
    import pathlib
    p = pathlib.Path(path)
    bak = pathlib.Path(str(p) + suffix)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        shutil.copy2(p, bak)
    else:
        bak.write_text("{}", encoding="utf-8")
    return bak


def _mbn_restore_file(bak, path):
    import pathlib
    shutil.copy2(bak, pathlib.Path(path))


def _mbn_kill_bot():
    """杀旧机器人进程（= 停轮询线程 + 冻结并发）。返回被杀掉的 PID 列表。"""
    import psutil
    killed = []
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmd = " ".join(p.info.get("cmdline") or [])
        except Exception:
            continue
        norm = cmd.replace("\\", "/").lower()
        if "mailbots_next/serve.py" in norm or "mailbots_next.serve" in norm:
            try:
                p.terminate()
                killed.append(p.info.get("pid"))
            except Exception:
                pass
    for pid in killed:
        try:
            psutil.Process(pid).wait(timeout=10)
        except Exception:
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass
    return killed


def _mbn_max_uid_snapshot(bot_key):
    """对每个 (account, folder) 做 SELECT/SEARCH 取 max UID 快照。

    🔴 必须在轮询停止后调用；边跑边取会因新邮件到达导致推进过头。
    返回 {(account, folder): (uidvalidity, max_uid)}；连不上的跳过并记日志。
    """
    import imaplib
    from mailbots_next.config import IMAP_SERVER, IMAP_PORT
    snap = {}
    for account, password in _mbn_accounts():
        if not password:
            continue
        try:
            conn = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT, timeout=30)
        except Exception as e:
            print(f"[restart] IMAP 连接失败 account={account}: {type(e).__name__}: {e}")
            continue
        try:
            conn.login(account, password)
            for folder, _u7 in _mbn_bot_folders(bot_key):
                try:
                    typ, _ = conn.select(folder, readonly=True)
                    if typ != "OK":
                        continue
                    validity = None
                    try:
                        raw = conn.untagged_responses.get("UIDVALIDITY")
                        if raw:
                            v = raw[0]
                            validity = int(v.decode() if isinstance(v, bytes) else v)
                    except Exception:
                        validity = None
                    typ, data = conn.search(None, "ALL")
                    if typ != "OK" or not data or not data[0]:
                        continue
                    uids = [int(x) for x in data[0].split() if x.isdigit()]
                    if not uids:
                        continue
                    snap[(account, folder)] = (validity, max(uids))
                except Exception as e:
                    print(f"[restart] 取 max UID 失败 {account}/{folder}: {type(e).__name__}: {e}")
        except Exception as e:
            print(f"[restart] IMAP 登录失败 account={account}: {type(e).__name__}: {e}")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    return snap


def _mbn_advance_state(snapshot):
    """整份读-改-写 + os.replace，把快照里的 last_uid 推进到位。"""
    import pathlib
    from mailbots_next.config import IMAP_STATE_PATH
    p = pathlib.Path(IMAP_STATE_PATH)
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    for (account, folder), (validity, max_uid) in snapshot.items():
        key = f"{account}|{folder}"
        old = data.get(key) or {}
        v = validity if validity is not None else old.get("uidvalidity")
        data[key] = {"uidvalidity": v, "last_uid": int(max_uid)}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _mbn_launch_bot():
    """拉起机器人进程。命令可用 MBN_BOT_LAUNCH_CMD 覆盖（运维/验收用）。

    默认 = 与 AGENTS.md 一致的启动方式：`<python> -m mailbots_next.serve --live`。
    返回 (ok, detail)。
    """
    import subprocess
    import sys
    cmd = os.environ.get("MBN_BOT_LAUNCH_CMD", "").strip()
    if not cmd:
        cmd = f'"{sys.executable}" -m mailbots_next.serve --live'
    try:
        subprocess.Popen(cmd, shell=True, cwd=os.path.dirname(os.path.abspath(__file__)),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return False, f"launch_failed: {type(e).__name__}: {e}"
    # 等新进程把 8765 拉起来（同 PID 判据）
    import time
    for _ in range(30):
        time.sleep(1)
        st = _mbn_process_status()
        if st.get("running"):
            return True, f"pid={st.get('pid')}"
    return False, "launched_but_not_listening"


@admin_bp.route("/api/admin/bot/restart", methods=["POST"])
def api_bot_restart():
    """🔴 唯一三态写入口。原子流程 ⓪→①→②→③→④→⑤（§7.3）。

    body: {"bot": "dsk", "mode": "run"|"stop"|"test", "catch_up": true|false}
    · mode 省略 = "run"（兼容任务书示例 body {"bot":"dsk","catch_up":true}）
    · catch_up 只在 旧态=stop → 新态=run 时有意义，且必须显式给
    """
    if not _check_user():
        return _forbid()
    data = request.get_json(silent=True) or {}
    bot = str(data.get("bot") or "").strip().lower()
    target = str(data.get("mode") or "run").strip().lower()
    if bot not in MBN_BOT_KEYS:
        return jsonify(ok=False, msg=f"未知机器人：{bot}"), 400
    if target not in ("run", "stop", "test"):
        return jsonify(ok=False, msg=f"非法三态：{target}"), 400
    has_catch_up = "catch_up" in data
    catch_up = bool(data.get("catch_up"))

    try:
        bm = _mbn_import()
    except Exception as e:
        return jsonify(ok=False, msg=f"三态模块不可用：{e}"), 500

    from mailbots_next.config import IMAP_STATE_PATH
    steps = []

    # ⓪ 整份备份两份文件
    try:
        bak_state = _mbn_backup_file(IMAP_STATE_PATH, ".bak.restart")
        bak_modes = _mbn_backup_file(bm.bot_modes_path(), ".bak")
        steps.append("0-backup")
    except Exception as e:
        return jsonify(ok=False, msg=f"⓪ 备份失败：{type(e).__name__}: {e}",
                       steps=steps), 500

    def _rollback_before_3(reason):
        """③ 之前任一步失败 ⇒ 恢复 ⓪ 两份备份。"""
        try:
            _mbn_restore_file(bak_state, IMAP_STATE_PATH)
            _mbn_restore_file(bak_modes, bm.bot_modes_path())
        except Exception as e:
            return jsonify(ok=False, msg=f"{reason}；且回滚失败：{type(e).__name__}: {e}",
                           steps=steps, rolled_back=False), 500
        return jsonify(ok=False, msg=reason, steps=steps, rolled_back=True), 500

    # ① 读 modes + 断言
    raw = bm.read_raw()
    old_mode = str(raw.get(bot) or "run").strip().lower()
    if old_mode not in ("run", "stop", "test"):
        old_mode = "run"
    is_stop_to_run = (old_mode == "stop" and target == "run")
    if has_catch_up and not is_stop_to_run:
        return jsonify(ok=False, msg="catch_up 只在「停用 → 运行」时有效；本次未改动任何配置",
                       steps=steps), 400
    if is_stop_to_run and not has_catch_up:
        return jsonify(ok=False, msg="从停用恢复运行必须选择是否转发停用期间收到的邮件",
                       steps=steps), 400
    steps.append(f"1-assert old={old_mode} target={target}")

    # ② catch_up=false ⇒ 一次性推进水位（2a 停轮询 → 2b 快照 → 2c 写 _skip_once → 2d 推进）
    if is_stop_to_run and catch_up is False:
        try:
            killed = _mbn_kill_bot()          # 2a 停轮询线程 / 冻结并发
            steps.append(f"2a-stop-pollers killed={killed}")
        except Exception as e:
            return _rollback_before_3(f"2a 停轮询失败：{type(e).__name__}: {e}")
        try:
            snapshot = _mbn_max_uid_snapshot(bot)   # 2b 轮询停止后取快照
            steps.append(f"2b-snapshot pairs={len(snapshot)}")
        except Exception as e:
            return _rollback_before_3(f"2b 取 max UID 快照失败：{type(e).__name__}: {e}")
        # 🔴 顺序写死：2c 先写 _skip_once，2d 后才推进水位
        try:
            raw = bm.read_raw()
            skip = raw.get("_skip_once")
            if not isinstance(skip, dict):
                skip = {}
            skip[bot] = True
            raw["_skip_once"] = skip
            bm.atomic_write(raw, backup=True)
            steps.append("2c-skip_once-written")
        except Exception as e:
            return _rollback_before_3(f"2c 写 _skip_once 失败：{type(e).__name__}: {e}")
        try:
            _mbn_advance_state(snapshot)      # 2d 原子推进 last_uid
            steps.append("2d-watermark-advanced")
        except Exception as e:
            return _rollback_before_3(f"2d 推进水位失败：{type(e).__name__}: {e}")

    # ③ 写 modes（原子写 + 备份）
    try:
        raw = bm.read_raw()
        raw[bot] = target
        raw["_updated_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        bm.atomic_write(raw, backup=True)
        steps.append(f"3-modes-written {bot}={target}")
    except Exception as e:
        return _rollback_before_3(f"③ 写 modes 失败：{type(e).__name__}: {e}")

    # ④ 重启机器人工序（杀旧 PID → 重新拉起）
    try:
        _mbn_kill_bot()
        ok, detail = _mbn_launch_bot()
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    if not ok:
        # ④/⑤ 失败：modes 回滚 stop，_skip_once 保留，水位保持已推进
        try:
            raw = bm.read_raw()
            raw[bot] = old_mode
            bm.atomic_write(raw, backup=True)
        except Exception:
            pass
        steps.append(f"4-restart-failed {detail}")
        return jsonify(ok=False, msg=f"④ 重启失败：{detail}（modes 已回滚为 {old_mode}）",
                       steps=steps, modes_rolled_back=True, skip_once_kept=True), 500
    steps.append(f"4-restarted {detail}")

    # ⑤ 重启成功后清除 _skip_once
    try:
        raw = bm.read_raw()
        skip = raw.get("_skip_once")
        if isinstance(skip, dict) and bot in skip:
            skip.pop(bot, None)
            if skip:
                raw["_skip_once"] = skip
            else:
                raw.pop("_skip_once", None)
            bm.atomic_write(raw, backup=True)
        steps.append("5-skip_once-cleared")
    except Exception as e:
        steps.append(f"5-skip_once-clear-failed {type(e).__name__}: {e}")

    return jsonify(ok=True, bot=bot, old_mode=old_mode, mode=target,
                   catch_up=(catch_up if is_stop_to_run else None),
                   steps=steps, process=_mbn_process_status())


# ---------------------------------------------------------------- 公司收件人统一维护

MBN_COMPANIES = ["太平洋", "港九港铁", "同程配", "东盟", "保时达", "联运", "沙坪坝", "中欧木业"]


def _mbn_company_rows():
    """读全部 scope='company' 行（真源 bot='all' + 各 bot 副本）。"""
    from mailbots_next.core.store import get_bot_config_connection
    conn = get_bot_config_connection()
    try:
        rows = conn.execute(
            "SELECT bot, scope, key, to_addrs, cc_addrs, extra FROM bot_config "
            "WHERE scope='company' ORDER BY bot, key"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@admin_bp.route("/api/admin/company_recipients", methods=["GET"])
def api_company_recipients_get():
    if not _check_user():
        return _forbid()
    try:
        rows = _mbn_company_rows()
    except Exception as e:
        return jsonify(ok=False, msg=f"读取公司收件人失败：{e}"), 500
    out = {}
    for r in rows:
        try:
            to = json.loads(r.get("to_addrs") or "[]")
        except Exception:
            to = []
        try:
            cc = json.loads(r.get("cc_addrs") or "[]")
        except Exception:
            cc = []
        out.setdefault(r["key"], {"to": [], "cc": [], "copies": []})
        if r["bot"] == "all":
            out[r["key"]]["to"] = to
            out[r["key"]]["cc"] = cc
        else:
            out[r["key"]]["copies"].append({"bot": r["bot"], "to": to, "cc": cc})
    return jsonify(ok=True, companies=MBN_COMPANIES, rows=out)


@admin_bp.route("/api/admin/company_recipients", methods=["POST"])
def api_company_recipients_save():
    """8 家全量提交（不许只提交差异行）。

    写顺序：整份备份相关行 → 单事务写真源 + 全部副本 → 提交。
    真源与副本同库同表（mailbots_next/data/bot_config.db 的 bot_config）⇒ 单事务成立。
    任一步失败整体回滚，接口报错、页面不刷新。
    """
    if not _check_user():
        return _forbid()
    data = request.get_json(silent=True) or {}
    rows_in = data.get("companies")
    if not isinstance(rows_in, dict):
        return jsonify(ok=False, msg="提交格式错误：需要 companies 字典"), 400
    missing = [c for c in MBN_COMPANIES if c not in rows_in]
    if missing:
        return jsonify(ok=False, msg=f"必须提交全量 8 家，缺：{missing}"), 400

    from mailbots_next.core.store import get_bot_config_connection
    import pathlib
    backup_path = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / "data" / \
        f"bot_config_company_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    try:
        before = _mbn_company_rows()
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps(before, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    except Exception as e:
        return jsonify(ok=False, msg=f"备份失败，未改动任何数据：{type(e).__name__}: {e}"), 500

    conn = None
    try:
        conn = get_bot_config_connection()
        conn.execute("BEGIN IMMEDIATE")
        for company in MBN_COMPANIES:
            item = rows_in.get(company) or {}
            to = [str(a).strip().lower() for a in (item.get("to") or []) if str(a).strip()]
            cc = [str(a).strip().lower() for a in (item.get("cc") or []) if str(a).strip()]
            to_txt = json.dumps(to, ensure_ascii=False)
            cc_txt = json.dumps(cc, ensure_ascii=False)
            # 真源
            conn.execute(
                """INSERT INTO bot_config (bot, scope, key, to_addrs, cc_addrs, extra, updated_at)
                   VALUES ('all','company',?,?,?,'{}',datetime('now'))
                   ON CONFLICT(bot, scope, key) DO UPDATE SET
                     to_addrs=excluded.to_addrs, cc_addrs=excluded.cc_addrs,
                     updated_at=datetime('now')""",
                (company, to_txt, cc_txt))
            # 各 bot 副本（同一张表内 bot<>'all' 且 scope='company' 的同 key 行）
            conn.execute(
                """UPDATE bot_config SET to_addrs=?, cc_addrs=?, updated_at=datetime('now')
                   WHERE scope='company' AND key=? AND bot<>'all'""",
                (to_txt, cc_txt, company))
        conn.commit()
    except Exception as e:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        # 事务已回滚；再从备份逐行补偿一次，保证"整体可恢复到请求前状态"
        try:
            conn2 = get_bot_config_connection()
            try:
                conn2.execute("BEGIN IMMEDIATE")
                conn2.execute("DELETE FROM bot_config WHERE scope='company'")
                for r in before:
                    conn2.execute(
                        """INSERT INTO bot_config (bot, scope, key, to_addrs, cc_addrs, extra)
                           VALUES (?,?,?,?,?,?)""",
                        (r["bot"], r["scope"], r["key"], r.get("to_addrs") or "[]",
                         r.get("cc_addrs") or "[]", r.get("extra") or "{}"))
                conn2.commit()
            finally:
                conn2.close()
        except Exception:
            pass
        return jsonify(ok=False, msg=f"写入失败，已整体回滚：{type(e).__name__}: {e}",
                       backup=str(backup_path)), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # 下游取数验证：走真实取数路径 get_recipients()，不是只查库
    verified = {}
    try:
        from mailbots_next.core.store import get_recipients
        for company in MBN_COMPANIES:
            to, cc = get_recipients(company, scope="company")
            verified[company] = {"to": to, "cc": cc}
    except Exception as e:
        return jsonify(ok=False, msg=f"写入后下游取数失败：{type(e).__name__}: {e}",
                       backup=str(backup_path)), 500
    return jsonify(ok=True, backup=str(backup_path), verified=verified)


# =============================================================================
# 任务 48：个人驾驶舱后端接口（dashboard_api.py，路由挂在 admin_bp，权限沿用 record:read）
# =============================================================================
from dashboard_api import register_routes as _register_dashboard_routes
_register_dashboard_routes(admin_bp)
