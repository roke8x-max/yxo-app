# -*- coding: utf-8 -*-
"""任务 50 · 驾驶舱运踪后端（R6）+ 中俄英站名别名字典（Issue #89）。

职责：
  1. 站名别名字典（dashboard_station_dict.json）：norm_station() / station_key() /
     覆盖度自检 check_station_dict_coverage()；用于终点命中判 delivered 与位置展示。
  2. 运踪邮件解析：只读 `Tracing` 文件夹（select(readonly=True) + BODY.PEEK[]，永不置 Seen），
     识别 `tracing-system@yxologistics.com` / `Tracing info of YXO 2026 train <N> - <日期> ...`，
     解析 HTML 正文 current station/tracing time 与 .xls 三 sheet（格式 A 班列级 / 格式 B 逐箱备注表）。
  3. 按箱号聚合：同班列多封多附件时对每箱取所有命中附件的最大 tracking_at（绝不是邮件接收时间）；
     格式 B 无逐箱时间的重复行不得重置 tracking_at（仅位置变化才更新）。
  4. 状态持久化：独立 SQLite 表 dashboard_tracking_state（不改 yxo.db 结构；预留 ext_json）。
  5. 统一口径：days = max(0, 今天 − max(发班日, 最新运踪日))；发班前邮件不参与；>5 提示、>10 告警。

红线：本模块所有 IMAP 访问只读 + BODY.PEEK[]，绝不调用 STORE/Seen/EXPUNGE；
     不改 yxo.db；不 import mailbots（旧系统）。
"""
import base64
import email
import email.policy
import hashlib
import html as _html
import imaplib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path

import config

TRACING_SENDER = "tracing-system@yxologistics.com"
TRACING_FOLDER = "Tracing"
TRACING_ACCOUNT_DEFAULT = "maoxiaoyang@cqtransit.com"
NOTICE_DAYS = 5      # 超 5 天「提示」
ALARM_DAYS = 10      # 超 10 天「告警」
BOX_RE = re.compile(r"[A-Za-z]{4}\d{7}")
CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{7}$")
SUBJECT_TRAIN_RE = re.compile(r"train\s+(\d+)", re.IGNORECASE)
BODY_RE = re.compile(
    r"current\s*station\s*[:：]\s*(.+?)\s*tracing\s*time\s*[:：]\s*"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", re.IGNORECASE | re.DOTALL)

SYNC_INTERVAL_SEC = int(os.environ.get("DASHBOARD_TRACKING_SYNC_SEC", "300"))
SYNC_MAX_FETCH = int(os.environ.get("DASHBOARD_TRACKING_MAX_FETCH", "80"))
SYNC_MAX_TRAINS = int(os.environ.get("DASHBOARD_TRACKING_MAX_TRAINS", "60"))
IMAP_TIMEOUT = int(os.environ.get("DASHBOARD_TRACKING_IMAP_TIMEOUT", "10"))
SYNC_ENABLED = os.environ.get("DASHBOARD_TRACKING_SYNC", "1") not in ("0", "false", "False", "off")

_SYNC_LOCK = threading.Lock()
_STATION_LOCK = threading.Lock()
_STATION_CACHE = {"mtime": None, "entries": [], "alias": {}, "path": None}


# ================================================================ 路径
def _data_dir():
    d = getattr(config, "DATA_DIR", None) or os.path.join(getattr(config, "BASE", "."), "data")
    return d


def station_dict_path():
    return os.environ.get("DASHBOARD_STATION_DICT") or os.path.join(
        getattr(config, "BASE", "."), "dashboard_station_dict.json")


def state_db_path():
    return os.environ.get("DASHBOARD_TRACKING_DB") or os.path.join(
        _data_dir(), "dashboard_tracking.db")


def cache_path():
    return os.environ.get("DASHBOARD_TRACKING_CACHE") or os.path.join(
        _data_dir(), "dashboard_tracking_cache.json")


# ================================================================ 站名字典（Issue #89）
def _norm_token(s):
    """归一化匹配键：NFKC / 小写 / ё→е / 合并空白 / 去首尾标点。"""
    s = unicodedata.normalize("NFKC", str(s or ""))
    s = s.replace("Ё", "Е").replace("ё", "е")
    s = s.replace("\u00a0", " ").lower()
    s = re.sub(r"\s+", " ", s).strip(" \t\r\n\"'“”‘’")
    return s


def _strip_decoration(tok):
    """反复去掉 (arrival)/(departure) 与国家/地区后缀（,CN / , KZH / (rzd) 保留为名称部分时不动）。"""
    out = tok
    prev = None
    while out != prev:
        prev = out
        out = re.sub(r"\s*\((?:arrival|departure)\)\s*$", "", out)
        out = re.sub(r",\s*(?:cn|kz|ru|prv|msk|kbsh|kzh|pl|de)\s*$", "", out)
        out = re.sub(r"\s*\((?:arrival|departure)\)\s*$", "", out)
        out = out.strip(" ,;")
    return out


def _variants(name):
    """一个站名可能被索引出的全部归一化键（含去备注、去国家后缀、| 分段、拉丁/中文混合拆分）。"""
    base = _norm_token(name)
    if not base:
        return []
    out = []

    def add(x):
        x = (x or "").strip(" ,;")
        if x and x not in out:
            out.append(x)

    add(base)
    s1 = _strip_decoration(base)
    add(s1)
    # | 分隔（含 || 空段）
    for piece in re.split(r"\s*\|\s*", base):
        piece = piece.strip()
        if piece:
            add(piece)
            add(_strip_decoration(piece))
    for piece in re.split(r"\s*\|\s*", s1):
        piece = piece.strip()
        if piece:
            add(piece)
    # 中英混合：拆出连续拉丁段与连续中文段
    for tok in list(out):
        for m in re.findall(r"[a-z0-9][a-z0-9 .\-]*|[一-鿿]+", tok):
            piece = m.strip()
            if len(piece) >= 2:
                add(piece)
    return out


def _load_station_index():
    path = station_dict_path()
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = None
    with _STATION_LOCK:
        if _STATION_CACHE["path"] == path and _STATION_CACHE["mtime"] == mt and _STATION_CACHE["entries"]:
            return _STATION_CACHE
        entries, alias = [], {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            entries = data.get("stations") or []
        except Exception:
            entries = []
        for ent in entries:
            names = [ent.get("zh"), ent.get("en"), ent.get("ru")] + list(ent.get("aliases") or [])
            for nm in names:
                for key in _variants(nm):
                    # 先到先得：字典中 major 条目在前，优先命中
                    alias.setdefault(key, ent)
        _STATION_CACHE.update({"path": path, "mtime": mt, "entries": entries, "alias": alias})
        return _STATION_CACHE


def _station_entry(name):
    alias = _load_station_index()["alias"]
    for key in _variants(name):
        ent = alias.get(key)
        if ent is not None:
            return ent
    # 兜底：去掉 (arrival)/(departure) 后原样再试一次
    tok = _strip_decoration(_norm_token(name))
    return alias.get(tok)


def station_display(ent):
    if not ent:
        return ""
    return ent.get("zh") or ent.get("ru") or ent.get("en") or ent.get("key") or ""


def norm_station(name):
    """站名归一化 → 标准展示名（有确切中文名用中文；否则俄文标准名；否则英文）。
    未知站名原样返回（去首尾空白），不抛异常。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    ent = _station_entry(raw)
    if ent:
        return station_display(ent)
    return raw


def station_key(name):
    """站名归一化 → 稳定比较键（用于终点命中判断）。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    ent = _station_entry(raw)
    if ent and ent.get("key"):
        return str(ent["key"])
    return "raw:" + _strip_decoration(_norm_token(raw))


def same_station(a, b):
    ka, kb = station_key(a), station_key(b)
    return bool(ka) and ka == kb


def station_dict_payload():
    idx = _load_station_index()
    rows = []
    for ent in idx["entries"]:
        rows.append({
            "key": ent.get("key") or "",
            "zh": ent.get("zh") or "",
            "en": ent.get("en") or "",
            "ru": ent.get("ru") or "",
            "name": station_display(ent),
            "aliases": list(ent.get("aliases") or []),
        })
    return {"ok": True, "count": len(rows), "stations": rows}


def check_station_dict_coverage(extra_destinations=None):
    """覆盖度自检：Issue #89 三处全量站名 + 主表 records.目的站 distinct，缺一即报错（ok=False）。"""
    idx = _load_station_index()
    alias = idx["alias"]
    try:
        with open(station_dict_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {"ok": False, "error": f"字典读取失败：{e}", "missing": []}
    src = data.get("source_lists") or {}
    lists = {
        "remarks": list(src.get("remarks") or []),
        "current_location": list(src.get("current_location") or []),
        "destination": list(src.get("destination") or []),
    }
    extra = [str(x).strip() for x in (extra_destinations or []) if str(x).strip()]
    missing = []
    counts = {}
    for name, items in lists.items():
        miss = [x for x in items if not any(k in alias for k in _variants(x))]
        counts[name] = {"total": len(items), "missing": len(miss)}
        missing.extend({"list": name, "name": x} for x in miss)
    miss_dest = [x for x in extra if not any(k in alias for k in _variants(x))]
    counts["records_dest"] = {"total": len(extra), "missing": len(miss_dest)}
    missing.extend({"list": "records_dest", "name": x} for x in miss_dest)
    # 每个条目是否有可展示名与比较键
    bad_entries = [e.get("key") for e in idx["entries"]
                   if not (e.get("key") and (e.get("zh") or e.get("en") or e.get("ru")))]
    distinct = set()
    for items in lists.values():
        distinct.update(items)
    distinct.update(extra)
    return {
        "ok": not missing and not bad_entries,
        "stations_in_dict": len(idx["entries"]),
        "distinct_checked": len(distinct),
        "missing": missing,
        "bad_entries": bad_entries,
        "counts": counts,
    }


def _records_destinations_from_db(db_path, read_only=True):
    out = []
    try:
        if not db_path or not os.path.isfile(db_path):
            return out
        conn = sqlite3.connect("file:" + str(db_path).replace("\\", "/") + "?mode=ro", uri=True, timeout=5)
        try:
            for r in conn.execute('SELECT DISTINCT "目的站" FROM records '
                                  "WHERE COALESCE(is_deleted,0)=0 AND COALESCE(\"目的站\",'')<>''"):
                v = str(r[0] or "").strip()
                if v:
                    out.append(v)
        finally:
            conn.close()
    except Exception:
        return out
    return out


# ================================================================ 时间工具
def _norm_dt(v):
    """把各种时间串/Excel 序列号统一成 'YYYY-MM-DD HH:MM:SS'；失败返回 ''。"""
    if v is None:
        return ""
    s = str(v).strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        return "%04d-%02d-%02d %02d:%02d:%02d" % (int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m:
        d, mo, y, hh, mm, ss = m.groups()
        y = int(y)
        if y < 100:
            y += 2000
        return "%04d-%02d-%02d %02d:%02d:%02d" % (y, int(mo), int(d), int(hh), int(mm), int(ss or 0))
    return ""


def _date10(s):
    d = _norm_dt(s)
    return d[:10] if d else ""


def tracking_days(depart, tracking_at, today):
    """统一口径（R2/R6 共用）：days = max(0, 今天 − max(发班日, 最新运踪日))。"""
    d0 = _date10(depart)
    t0 = _date10(tracking_at)
    td = _date10(today)
    if not d0 or not td:
        return 0
    base = d0
    if t0 and t0 >= d0:
        base = t0
    try:
        return max(0, (date.fromisoformat(td) - date.fromisoformat(base)).days)
    except Exception:
        return 0


def tracking_level(days):
    try:
        d = int(days)
    except Exception:
        d = 0
    if d > ALARM_DAYS:
        return "alarm"
    if d > NOTICE_DAYS:
        return "notice"
    return ""


def train_number(train):
    """records.班列号（如 2026-WB802 / WB802 / YXO-2026-802）→ 邮件主题里的班列数字（802）。"""
    m = re.search(r"(\d+)\s*$", str(train or "").strip())
    return int(m.group(1)) if m else 0


# ================================================================ 邮件与 .xls 解析
def _html_to_text(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = _html.unescape(s).replace("\u00a0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def _cell_str(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _sheet_to_rows(rows_iter, is_xlrd=False, datemode=0):
    """统一读取 sheet 为 list[list[str]]。rows_iter: xlrd sheet 或 openpyxl worksheet。"""
    out = []
    if is_xlrd:
        import xlrd
        sh = rows_iter
        for r in range(sh.nrows):
            row = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        row.append(xlrd.xldate_as_datetime(cell.value, datemode).strftime("%Y-%m-%d %H:%M:%S"))
                        continue
                    except Exception:
                        pass
                row.append(_cell_str(cell.value))
            out.append(row)
    else:
        for row in rows_iter.iter_rows(values_only=True):
            out.append([_cell_str(v) for v in row])
    return out


def _read_sheets(data, filename=""):
    """返回 [(sheet_name, rows)]；.xls 用 xlrd，.xlsx 用 openpyxl。"""
    name = str(filename or "").lower()
    if name.endswith(".xlsx") or data[:2] == b"PK":
        import io
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            return [(ws.title, _sheet_to_rows(ws)) for ws in wb.worksheets]
        finally:
            try:
                wb.close()
            except Exception:
                pass
    import xlrd
    wb = xlrd.open_workbook(file_contents=data)
    return [(sh.name, _sheet_to_rows(sh, is_xlrd=True, datemode=wb.datemode)) for sh in wb.sheets()]


def _parse_container_sheet(rows):
    """Daily container list → {BOX: destination}。箱号在第 4 列（index 3，表头「箱号」），dest 同表。"""
    boxes = {}
    header_idx = -1
    box_col, dest_col = 3, 4
    for i, row in enumerate(rows[:12]):
        joined = " ".join(str(x) for x in row)
        if ("箱号" in joined and "destination" in joined.lower()) or "no.of ct" in joined.lower():
            header_idx = i
            for j, c in enumerate(row):
                low = str(c).lower()
                if "箱号" in str(c) or "container" in low or "№ контейнера" in low:
                    box_col = j
                if "destination" in low:
                    dest_col = j
            break
    start = header_idx + 1 if header_idx >= 0 else 0
    for row in rows[start:]:
        if not row or len(row) <= box_col:
            continue
        m = BOX_RE.search(str(row[box_col] or ""))
        if not m:
            continue
        box = m.group(0).upper()
        dest = str(row[dest_col]).strip() if dest_col < len(row) else ""
        if box not in boxes or (dest and not boxes[box]):
            boxes[box] = dest
    return boxes


def _parse_remarks_cell(text):
    """格式 B Remarks 多行文本 → [(box, loc, time_str)]。"""
    out = []
    for line in re.split(r"[\r\n]+", str(text or "")):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 2:
            parts = [p.strip() for p in re.split(r"\s{2,}", line)]
        if not parts:
            continue
        m = BOX_RE.search(parts[0])
        if not m:
            continue
        box = m.group(0).upper()
        loc = parts[1].strip() if len(parts) > 1 else ""
        tstr = parts[2].strip() if len(parts) > 2 else ""
        t = _norm_dt(tstr) if tstr else ""
        out.append((box, loc, t))
    return out


def parse_attachment_xls(data, filename=""):
    """解析一份运踪 .xls：返回 {boxes, format, box_track, train_nodes}。
    boxes: {BOX: dest}
    box_track: {BOX: {"time","loc"}}（格式 A=班列级最新节点；格式 B=逐箱备注最新状态）
    """
    sheets = _read_sheets(data, filename)
    containers, containers_rows = {}, None
    tracing_rows = None
    for name, rows in sheets:
        low = name.lower()
        if "container" in low:
            containers = _parse_container_sheet(rows)
            containers_rows = rows
        elif "tracing" in low:
            tracing_rows = rows
    if containers_rows is None and tracing_rows is None:
        return {"boxes": {}, "format": "A", "box_track": {}, "train_nodes": []}

    nodes = []          # [(dt, loc)] 班列级节点（非 UPDATE）
    remarks = []        # [(row_dt, box, loc, explicit_dt)]
    is_update = False
    if tracing_rows:
        header_idx = -1
        date_col, loc_col, rem_col = 2, 4, 12
        for i, row in enumerate(tracing_rows[:12]):
            joined = " ".join(str(x) for x in row).lower()
            if "current location" in joined or "date日期" in joined or "现在位置" in joined:
                header_idx = i
                for j, c in enumerate(row):
                    low = str(c).lower()
                    if "date" in low and "日期" in str(c) and "time" not in low and "时间" not in str(c):
                        date_col = j
                    elif "current location" in low or "现在位置" in str(c):
                        loc_col = j
                    elif "remarks" in low or "备注" in str(c):
                        rem_col = j
                break
        start = header_idx + 1 if header_idx >= 0 else 0
        for row in tracing_rows[start:]:
            if not row:
                continue
            cell = lambda j: str(row[j]).strip() if j < len(row) and row[j] is not None else ""
            dt = _norm_dt(cell(date_col))
            loc = cell(loc_col)
            rem = cell(rem_col)
            if loc and loc.strip().upper() == "UPDATE":
                is_update = True
            elif dt and loc:
                nodes.append((dt, loc))
            if rem and len(rem.split()) >= 2 and BOX_RE.search(rem):
                for box, bl, bt in _parse_remarks_cell(rem):
                    remarks.append((dt, box, bl, bt))
    # 按时间稳定排序班列级节点（同时间保持原顺序）
    nodes_sorted = sorted(nodes, key=lambda x: x[0])
    format_b = is_update or bool(remarks)
    box_track = {}
    if format_b:
        base_t, base_l = (nodes_sorted[-1] if nodes_sorted else ("", ""))
        per_box = {}
        for row_dt, box, loc, bt in remarks:
            if not loc or loc.strip().upper() == "UPDATE":
                continue
            cur = per_box.get(box) or [base_t, base_l]
            cur_t, cur_l = cur[0], cur[1]
            if bt:
                if (not cur_t) or bt >= cur_t:
                    cur_t, cur_l = bt, loc
            else:
                # 无逐箱时间：只有位置变化才更新 tracking_at（用该行 date日期），重复行不重置
                if _norm_token(loc) != _norm_token(cur_l):
                    rt = row_dt or cur_t
                    if (not cur_t) or rt >= cur_t:
                        cur_t, cur_l = rt, loc
            per_box[box] = [cur_t, cur_l]
        for box in containers:
            cur = per_box.get(box) or [base_t, base_l]
            if cur[1]:
                box_track[box] = {"time": cur[0], "loc": cur[1]}
        # 附件 remarks 中出现但 container list 没有的箱号也保留
        for box, cur in per_box.items():
            if box not in box_track and cur[1]:
                box_track[box] = {"time": cur[0], "loc": cur[1]}
    else:
        latest = nodes_sorted[-1] if nodes_sorted else ("", "")
        for box in containers:
            box_track[box] = {"time": latest[0], "loc": latest[1]}
    return {"boxes": containers, "format": "B" if format_b else "A",
            "box_track": box_track, "train_nodes": nodes_sorted}


def parse_tracing_email(raw_bytes, uid=""):
    """解析一封运踪邮件；非运踪邮件返回 None。
    返回 {uid, train, subject, date, from, body_station, body_time, format, boxes:{BOX:{dest,time,loc}}}。
    """
    if not raw_bytes:
        return None
    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    except Exception:
        return None
    sender = str(msg.get("From") or "")
    if TRACING_SENDER not in sender.lower():
        return None
    subject = str(msg.get("Subject") or "")
    mt = SUBJECT_TRAIN_RE.search(subject)
    if not mt:
        return None
    train = int(mt.group(1))
    plain, html_text = "", ""
    atts = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = str(part.get_content_type() or "")
        disp = str(part.get_content_disposition() or "")
        fname = str(part.get_filename() or "")
        if disp == "attachment" or fname or not ctype.startswith("text/"):
            if fname or disp == "attachment":
                try:
                    payload = part.get_payload(decode=True) or b""
                except Exception:
                    payload = b""
                atts.append((fname, ctype, payload))
            continue
        try:
            text = part.get_payload(decode=True) or b""
            cs = part.get_content_charset() or "utf-8"
            decoded = text.decode(cs, "replace")
        except Exception:
            decoded = ""
        if ctype == "text/html" and not html_text:
            html_text = decoded
        elif ctype == "text/plain" and not plain:
            plain = decoded
    body_text = plain or _html_to_text(html_text)
    body_station, body_time = "", ""
    bm = BODY_RE.search(body_text or "") or BODY_RE.search(_html_to_text(html_text) or "")
    if bm:
        body_station = re.sub(r"\s+", " ", bm.group(1)).strip()
        body_time = _norm_dt(bm.group(2))

    merged = {}      # box -> {"dest","time","loc"}
    train_nodes = []
    formats = set()
    for fname, ctype, payload in atts:
        if not payload or not str(fname or "").lower().endswith((".xls", ".xlsx")):
            continue
        try:
            res = parse_attachment_xls(payload, fname)
        except Exception:
            continue
        formats.add(res.get("format") or "A")
        if res.get("train_nodes"):
            train_nodes = res["train_nodes"]
        for box, tr in (res.get("box_track") or {}).items():
            dest = (res.get("boxes") or {}).get(box, "")
            cur = merged.get(box)
            t, loc = tr.get("time") or "", tr.get("loc") or ""
            if not loc:
                continue
            if cur is None or (t and t > (cur.get("time") or "")):
                merged[box] = {"dest": dest or (cur or {}).get("dest", ""), "time": t, "loc": loc}
            elif dest and not cur.get("dest"):
                cur["dest"] = dest
    # 正文兜底：附件缺位置/时间时用正文（仅格式 A 且正文非 UPDATE）
    if body_station and body_station.strip().upper() != "UPDATE":
        if not merged and not train_nodes:
            pass  # 没有箱号清单，无法归属，不硬套
        elif merged:
            for box, cur in merged.items():
                if not cur.get("time") and body_time:
                    cur["time"], cur["loc"] = body_time, body_station
        elif train_nodes and body_time and body_time >= train_nodes[-1][0]:
            train_nodes = train_nodes + [(body_time, body_station)]
    fmt = "B" if "B" in formats else "A"
    return {
        "uid": str(uid or ""), "train": train, "subject": subject,
        "from": sender, "date": str(msg.get("Date") or ""),
        "body_station": body_station, "body_time": body_time,
        "format": fmt, "boxes": merged,
    }


def _extract_raw_message(fetch_data):
    for part in fetch_data or []:
        if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return b""


# ================================================================ 缓存
def _load_cache():
    p = cache_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("emails"), dict):
            return data
    except Exception:
        pass
    return {"uidvalidity": "", "emails": {}, "last_sync": 0, "failed_at": 0}


def _save_cache(cache):
    p = cache_path()
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        pass


# ================================================================ 状态表（独立 SQLite）
def _state_conn():
    p = state_db_path()
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_tracking_state ("
        " code TEXT NOT NULL DEFAULT '',"
        " box TEXT NOT NULL DEFAULT '',"
        " train TEXT NOT NULL DEFAULT '',"
        " depart TEXT NOT NULL DEFAULT '',"
        " tracking_uid TEXT NOT NULL DEFAULT '',"
        " tracking_at TEXT NOT NULL DEFAULT '',"
        " loc TEXT NOT NULL DEFAULT '',"
        " delivered INTEGER NOT NULL DEFAULT 0,"
        " delivered_at TEXT NOT NULL DEFAULT '',"
        " ext_json TEXT NOT NULL DEFAULT '{}',"
        " updated_at TEXT NOT NULL DEFAULT '',"
        " PRIMARY KEY (code, box))")
    conn.commit()
    return conn


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_state():
    """返回 {(code, box): row_dict}；DB 不可用时返回 {}（不抛）。"""
    try:
        conn = _state_conn()
    except Exception:
        return {}
    out = {}
    try:
        for r in conn.execute("SELECT * FROM dashboard_tracking_state"):
            d = dict(r)
            out[(str(d.get("code") or ""), str(d.get("box") or ""))] = d
    except Exception:
        out = {}
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def boxes_by_train(state=None):
    """任务51 P6：只读映射——班列号（含数字索引）→ [{"code","box"}]。
    来源为 dashboard_tracking_state（与运踪信息卡片 R6 判定同一套数据），只读、不写库、不改任何判定；
    无映射的班列返回 {}（调用方留空展示，不回猜主库）。DB 不可用时返回 {}（不抛）。"""
    try:
        state = load_state() if state is None else (state or {})
    except Exception:
        return {}
    out = {}
    for (code, box), row in state.items():
        train = str(row.get("train") or "").strip()
        if not train:
            continue
        item = {"code": str(code or ""), "box": str(box or "")}
        out.setdefault(train, []).append(item)
        m = re.search(r"(\d{3,6})", train)
        if m and m.group(1) != train:
            out.setdefault(m.group(1), []).append(item)
    return out


def _state_by_box(state_map):
    out = {}
    for (code, box), row in (state_map or {}).items():
        out.setdefault(box, []).append(row)
    return out


def upsert_state(row):
    conn = _state_conn()
    try:
        conn.execute(
            "INSERT INTO dashboard_tracking_state "
            "(code, box, train, depart, tracking_uid, tracking_at, loc, delivered, delivered_at, ext_json, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(code, box) DO UPDATE SET "
            " train=excluded.train, depart=excluded.depart, tracking_uid=excluded.tracking_uid,"
            " tracking_at=excluded.tracking_at, loc=excluded.loc, delivered=excluded.delivered,"
            " delivered_at=excluded.delivered_at, ext_json=excluded.ext_json, updated_at=excluded.updated_at",
            (str(row.get("code") or ""), str(row.get("box") or ""), str(row.get("train") or ""),
             str(row.get("depart") or ""), str(row.get("tracking_uid") or ""),
             str(row.get("tracking_at") or ""), str(row.get("loc") or ""),
             int(row.get("delivered") or 0), str(row.get("delivered_at") or ""),
             row.get("ext_json") if isinstance(row.get("ext_json"), str) else
             json.dumps(row.get("ext_json") or {}, ensure_ascii=False),
             str(row.get("updated_at") or _now_str())))
        conn.commit()
    finally:
        conn.close()


def mark_delivered(op, code, box, who=""):
    """R6「已送达」/ 预留 R7「撤销」：写独立状态表。op ∈ deliver|undo。"""
    op = str(op or "").strip().lower()
    if op not in ("deliver", "undo"):
        return {"ok": False, "reason": "不支持的操作"}
    code = str(code or "").strip()
    box = str(box or "").strip().upper()
    if not box or not CONTAINER_RE.match(box):
        return {"ok": False, "reason": "箱号格式不正确"}
    if not code:
        return {"ok": False, "reason": "缺少客编"}
    state = load_state()
    row = state.get((code, box)) or next((r for r in state.values() if r.get("box") == box), None)
    now = _now_str()
    if op == "deliver":
        if row is None:
            row = {"code": code, "box": box, "train": "", "depart": "", "tracking_uid": "",
                   "tracking_at": "", "loc": "", "delivered": 1, "delivered_at": now,
                   "ext_json": "{}", "updated_at": now}
        try:
            ext = json.loads(row.get("ext_json") or "{}")
        except Exception:
            ext = {}
        ext["manual_delivered"] = True
        ext["delivered_by"] = who or ""
        row.update({"code": code, "box": box, "delivered": 1, "delivered_at": now,
                    "ext_json": ext, "updated_at": now})
        upsert_state(row)
        return {"ok": True, "delivered": True, "box": box, "code": code, "msg": "已标记送达"}
    # undo
    if row is None:
        return {"ok": False, "reason": "未找到该箱的已送达记录"}
    try:
        ext = json.loads(row.get("ext_json") or "{}")
    except Exception:
        ext = {}
    ext["manual_delivered"] = False
    ext["undone_by"] = who or ""
    row.update({"delivered": 0, "delivered_at": "", "ext_json": ext, "updated_at": now})
    upsert_state(row)
    return {"ok": True, "delivered": False, "box": box, "code": code, "msg": "已撤销送达"}


def debug_box(box):
    box = str(box or "").strip().upper()
    rows = []
    for (code, b), r in load_state().items():
        if b != box and code != box:
            continue
        try:
            ext = json.loads(r.get("ext_json") or "{}")
        except Exception:
            ext = {}
        rows.append({
            "code": code, "box": b, "train": r.get("train") or "",
            "depart": r.get("depart") or "", "tracking_uid": r.get("tracking_uid") or "",
            "tracking_at": r.get("tracking_at") or "", "loc": r.get("loc") or "",
            "loc_key": station_key(r.get("loc") or ""),
            "delivered": bool(int(r.get("delivered") or 0)),
            "delivered_at": r.get("delivered_at") or "",
            "updated_at": r.get("updated_at") or "", "ext": ext,
        })
    return {"ok": True, "box": box, "states": rows}


# ================================================================ 汇总与同步
def aggregate_track(emails, train_int):
    """把缓存中同班列所有邮件的逐箱状态聚合：每箱取最大 tracking_at（多附件按箱号聚合）。"""
    agg = {}
    for uid, em in (emails or {}).items():
        if not em or int(em.get("train") or 0) != int(train_int):
            continue
        # 邮箱数据里保存在 em["boxes"] 的最终逐箱状态（解析时已对单封内多附件聚合）
        for box, d in (em.get("boxes") or {}).items():
            loc = d.get("loc") or ""
            if not loc:
                continue
            t = d.get("time") or ""
            cur = agg.get(box)
            if cur is None or (t and t > (cur.get("time") or "")):
                agg[box] = {"time": t, "loc": loc,
                            "dest": d.get("dest") or (cur or {}).get("dest", ""),
                            "uid": str(uid), "format": em.get("format") or ""}
            elif d.get("dest") and not cur.get("dest"):
                cur["dest"] = d["dest"]
    return agg


def _imap_connect(accounts):
    account = os.environ.get("DASHBOARD_TRACING_ACCOUNT") or TRACING_ACCOUNT_DEFAULT
    pwd = (accounts or {}).get(account) or ""
    if not pwd:
        raise RuntimeError(f"缺少邮箱授权码：{account}")
    import mailbots_next.config.settings as st
    conn = imaplib.IMAP4_SSL(st.IMAP_SERVER, int(st.IMAP_PORT), timeout=IMAP_TIMEOUT)
    try:
        conn.login(account, pwd)
    except Exception:
        try:
            conn.logout()
        except Exception:
            pass
        raise
    return conn, account


def _search_train_uids(conn, train_int):
    """UID SEARCH SUBJECT "train N"（只读）。返回 uid 字符串列表；失败返回 None 表示需回退。"""
    try:
        typ, data = conn.uid("SEARCH", None, "SUBJECT", '"train %d"' % int(train_int))
        if typ != "OK":
            return None
        raw = b" ".join(x for x in (data or []) if isinstance(x, (bytes, bytearray)))
        return [u.decode("ascii", "ignore") for u in raw.split() if u.strip()]
    except Exception:
        return None


def _bulk_subject_index(conn):
    """回退：一次拉全部邮件头（BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)]），绝不置 Seen。"""
    out = {}
    try:
        typ, data = conn.uid("FETCH", "1:*", "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
        if typ != "OK":
            return out
        for part in data or []:
            if not isinstance(part, tuple) or len(part) < 2:
                continue
            meta = part[0].decode("ascii", "replace") if isinstance(part[0], (bytes, bytearray)) else str(part[0])
            m = re.search(r"UID\s+(\d+)", meta, re.I)
            if not m:
                continue
            uid = m.group(1)
            try:
                hdr = email.message_from_bytes(part[1], policy=email.policy.default)
                subj = str(hdr.get("Subject") or "")
                frm = str(hdr.get("From") or "")
            except Exception:
                subj, frm = "", ""
            tm = SUBJECT_TRAIN_RE.search(subj)
            if tm and TRACING_SENDER in frm.lower():
                out[uid] = int(tm.group(1))
    except Exception:
        return out
    return out


def _fetch_header_subjects(conn, uid_spec):
    """批量/单个拉邮件头（UID FETCH ... BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)]，绝不置 Seen）。
    返回 {uid: train}；协议/连接异常返回 None。"""
    try:
        typ, data = conn.uid("FETCH", str(uid_spec), "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
    except Exception:
        return None
    if typ != "OK":
        return None
    out = {}
    for part in data or []:
        if not isinstance(part, tuple) or len(part) < 2:
            continue
        meta = part[0].decode("ascii", "replace") if isinstance(part[0], (bytes, bytearray)) else str(part[0])
        m = re.search(r"UID\s+(\d+)", meta, re.I)
        if not m:
            continue
        try:
            hdr = email.message_from_bytes(part[1], policy=email.policy.default)
            subj = str(hdr.get("Subject") or "")
            frm = str(hdr.get("From") or "")
        except Exception:
            continue
        tm = SUBJECT_TRAIN_RE.search(subj)
        if tm and TRACING_SENDER in frm.lower():
            out[m.group(1)] = int(tm.group(1))
    return out


def _index_scan(conn, cache, reconnect=None, batch=100, max_batches=200, delay=0.3):
    """维护 uid→train 索引：阿里云 IMAP 的 SEARCH SUBJECT/HEADER 会 BAD，改用
    UID SEARCH ALL + 分批 BODY.PEEK[HEADER.FIELDS] 抓头（只读、不置 Seen）；
    服务器对连续 FETCH 会偶发断连（ConnectionResetError）→ 节流 + 断线重连重试。
    索引值 0 = 该 UID 非运踪邮件；已入索引的 UID 不再重复抓。
    返回 (已入索引数, 是否还有剩余, 当前连接)。"""
    idx = cache.setdefault("index", {})
    try:
        typ, data = conn.uid("SEARCH", None, "ALL")
    except Exception:
        return 0, False, conn
    if typ != "OK":
        return 0, False, conn
    all_uids = []
    for part in data or []:
        if isinstance(part, (bytes, bytearray)):
            for tok in bytes(part).split():
                try:
                    all_uids.append(int(tok))
                except Exception:
                    pass
    if not all_uids:
        return 0, False, conn
    todo = [str(u) for u in all_uids if str(u) not in idx]
    if not todo:
        return 0, False, conn
    added = 0
    i = 0
    done = 0
    while i < len(todo) and done < max_batches:
        chunk = todo[i:i + batch]
        got = _fetch_header_subjects(conn, ",".join(chunk))
        tries = 0
        while got is None and reconnect is not None and tries < 2:
            tries += 1
            try:
                conn.logout()
            except Exception:
                pass
            time.sleep(0.8)
            try:
                conn = reconnect()
            except Exception:
                conn = None
                break
            got = _fetch_header_subjects(conn, ",".join(chunk))
        if got is None:
            break  # 连接/协议异常：保留已完成进度，下轮继续
        for u in chunk:
            idx[u] = int(got.get(u) or 0)
        added += len(chunk)
        i += batch
        done += 1
        if done % 10 == 0:
            cache["index_scanned_at"] = time.time()
            cache["index_size"] = len(idx)
            _save_cache(cache)
        if delay:
            time.sleep(delay)
    cache["index_scanned_at"] = time.time()
    cache["index_size"] = len(idx)
    return added, i < len(todo), conn


def _sync_run(candidate_rows, accounts=None, max_fetch=None, max_batches=200, force=False):
    """真实同步一轮（供后台线程/离线验证调用，可抛异常由调用方兜住）。"""
    cache = _load_cache()
    by_train = {}
    for row in candidate_rows or []:
        n = train_number(row.get("train"))
        if n:
            by_train.setdefault(n, []).append(row)
    stats = {"ok": True, "fetched": 0, "new_emails": 0, "trains": len(by_train), "indexed": 0}
    if not by_train:
        return stats
    train_ints = sorted(by_train.keys())[:SYNC_MAX_TRAINS]
    target = set(train_ints)
    limit = SYNC_MAX_FETCH if max_fetch is None else int(max_fetch)
    new_count = 0
    conn, account = _imap_connect(accounts)
    try:
        typ, _ = conn.select('"%s"' % TRACING_FOLDER, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"无法打开文件夹 {TRACING_FOLDER}")
        uv = ""
        try:
            for resp in conn.response("UIDVALIDITY") or []:
                if resp and resp[1]:
                    uv = resp[1][0].decode() if isinstance(resp[1][0], (bytes, bytearray)) else str(resp[1][0])
                    break
        except Exception:
            uv = ""
        if uv and cache.get("uidvalidity") and cache.get("uidvalidity") != uv:
            cache["emails"] = {}
            cache["index"] = {}
        if uv:
            cache["uidvalidity"] = uv
        def _reconnect():
            c2, _acc2 = _imap_connect(accounts)
            t2, _ = c2.select('"%s"' % TRACING_FOLDER, readonly=True)
            if t2 != "OK":
                try:
                    c2.logout()
                except Exception:
                    pass
                raise RuntimeError(f"无法打开文件夹 {TRACING_FOLDER}")
            return c2

        # 1) 先尝试 SEARCH SUBJECT（支持的服务器直连，快）；BAD/异常则回退 uid 索引
        server_search_ok = True
        uid_by_train = {}
        for n in train_ints:
            uids = _search_train_uids(conn, n)
            if uids is None:
                server_search_ok = False
                break
            uid_by_train[n] = uids
        if server_search_ok:
            target_uids = []
            for n in train_ints:
                for u in uid_by_train.get(n) or []:
                    target_uids.append((str(u), n))
        else:
            idx = cache.setdefault("index", {})
            added, more, conn = _index_scan(conn, cache, reconnect=_reconnect, max_batches=max_batches)
            stats["indexed"] = added
            stats["index_remaining"] = bool(more)
            stats["index_size"] = len(idx)
            target_uids = [(str(u), n) for u, n in idx.items() if n in target]
        cache["last_sync"] = time.time()
        _save_cache(cache)
        known = cache.setdefault("emails", {})
        todo = []
        seen_u = set()
        for u, _n in sorted(target_uids, key=lambda x: int(x[0]) if str(x[0]).isdigit() else 0, reverse=True):
            su = str(u)
            if su in known or su in seen_u:
                continue
            seen_u.add(su)
            todo.append(su)
        lim = len(todo) if force else limit
        for u in todo[:lim]:
            ok_fetch = False
            for attempt in range(2):
                try:
                    if conn is None:
                        conn = _reconnect()
                    typ, data = conn.uid("FETCH", str(u), "(BODY.PEEK[])")
                    if typ != "OK":
                        break
                    raw = _extract_raw_message(data)
                    parsed = parse_tracing_email(raw, uid=str(u))
                    known[u] = parsed if parsed is not None else {"skip": True}
                    if parsed is not None:
                        new_count += 1
                    ok_fetch = True
                    break
                except Exception:
                    try:
                        if conn is not None:
                            conn.logout()
                    except Exception:
                        pass
                    conn = None
                    time.sleep(0.5)
                    try:
                        conn = _reconnect()
                    except Exception:
                        conn = None
                        break
            if conn is None:
                break
            _ = ok_fetch
        stats["new_emails"] = new_count
        stats["fetched"] = new_count
        stats["remaining"] = max(0, len(todo) - lim)
        cache["last_sync"] = time.time()
        _save_cache(cache)
    finally:
        try:
            if conn is not None:
                conn.logout()
        except Exception:
            pass
    _apply_cache_to_state(cache.get("emails") or {}, by_train, stats)
    return stats


def _sync_worker(candidate_rows, accounts, max_fetch=None, force=False):
    try:
        _sync_run(candidate_rows, accounts, max_fetch=max_fetch, force=force)
    except Exception as e:
        try:
            c = _load_cache()
            c["last_sync"] = time.time()
            c["last_error"] = f"{type(e).__name__}: {e}"
            _save_cache(c)
        except Exception:
            pass
    finally:
        try:
            _SYNC_LOCK.release()
        except Exception:
            pass


def sync_tracking(candidate_rows, accounts=None, force=False):
    """增量同步运踪邮件 → 更新 dashboard_tracking_state（非阻塞）。
    candidate_rows: [{code, box, train, depart, dest}]（48 号 _build_tracking 主库筛选后的在运候选）。
    真实 IMAP 访问放后台线程（全量 uid 索引首轮较慢，且阿里云 SEARCH 受限），
    快照读取已持久化状态立即返回；失败不影响快照，下一轮按间隔重试。"""
    if not SYNC_ENABLED and not force:
        return {"ok": True, "skipped": "disabled"}
    cache = _load_cache()
    now_ts = time.time()
    if not force and (now_ts - float(cache.get("last_sync") or 0)) < SYNC_INTERVAL_SEC:
        return {"ok": True, "skipped": "interval"}
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "busy"}
    try:
        cache["last_sync"] = now_ts
        _save_cache(cache)
        th = threading.Thread(target=_sync_worker,
                              args=(list(candidate_rows or []), accounts, None, force),
                              name="dashboard-tracking-sync", daemon=True)
        th.start()
    except Exception as e:
        try:
            _SYNC_LOCK.release()
        except Exception:
            pass
        return {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    return {"ok": True, "scheduled": True}


def _apply_cache_to_state(emails, by_train, stats=None):
    """把缓存中每个候选箱的最新运踪写入 dashboard_tracking_state（保留人工已送达）。"""
    state = load_state()
    now = _now_str()
    for train_int, rows in (by_train or {}).items():
        agg = aggregate_track(emails, train_int)
        for row in rows:
            box = str(row.get("box") or "").upper()
            code = str(row.get("code") or "")
            depart = str(row.get("depart") or "")[:10]
            tr = agg.get(box)
            if not tr:
                continue
            t = tr.get("time") or ""
            loc_raw = tr.get("loc") or ""
            # 发班前邮件不参与：最新运踪日必须 >= 发班日（否则忽略该箱运踪）
            if depart and _date10(t) and _date10(t) < depart:
                continue
            dest = (tr.get("dest") or row.get("dest") or "").strip()
            loc_disp = norm_station(loc_raw)
            dest_key = station_key(dest) if dest else ""
            loc_key = station_key(loc_raw)
            auto_delivered = bool(dest_key and loc_key and dest_key == loc_key)
            old = state.get((code, box)) or next(
                (r for r in state.values() if r.get("box") == box and str(r.get("code") or "") == code), None)
            try:
                ext = json.loads((old or {}).get("ext_json") or "{}")
            except Exception:
                ext = {}
            ext.update({
                "dest": dest, "dest_key": dest_key, "loc_raw": loc_raw,
                "loc_key": loc_key, "auto_delivered": auto_delivered,
                "source": "tracing-mail", "format": tr.get("format") or "",
            })
            delivered = int((old or {}).get("delivered") or 0)
            delivered_at = str((old or {}).get("delivered_at") or "")
            if auto_delivered and not delivered:
                delivered = 1
                delivered_at = t or now
            row_out = {
                "code": code, "box": box, "train": str(row.get("train") or ""),
                "depart": depart, "tracking_uid": str(tr.get("uid") or ""),
                "tracking_at": t, "loc": loc_disp,
                "delivered": delivered, "delivered_at": delivered_at,
                "ext_json": ext, "updated_at": now,
            }
            # 相同才跳过写
            try:
                old_ext = json.loads((old or {}).get("ext_json") or "{}")
            except Exception:
                old_ext = {}
            if (old and all(str(old.get(k) or "") == str(row_out.get(k) or "")
                            for k in ("train", "depart", "tracking_uid", "tracking_at", "loc",
                                      "delivered", "delivered_at"))
                    and bool(old_ext.get("auto_delivered")) == bool(auto_delivered)
                    and old_ext.get("loc_raw") == loc_raw
                    and old_ext.get("dest") == dest):
                continue
            try:
                upsert_state(row_out)
            except Exception:
                continue
            state[(code, box)] = row_out


def sync_from_email_blocks(candidate_rows, parsed_emails):
    """离线/单测入口：直接用已解析的邮件列表（不连 IMAP）更新状态与缓存。"""
    cache = _load_cache()
    for em in parsed_emails or []:
        uid = str(em.get("uid") or "")
        if uid:
            cache.setdefault("emails", {})[uid] = em
    cache["last_sync"] = time.time()
    _save_cache(cache)
    by_train = {}
    for row in candidate_rows or []:
        n = train_number(row.get("train"))
        if n:
            by_train.setdefault(n, []).append(row)
    _apply_cache_to_state(cache["emails"], by_train, None)


# ================================================================ CLI（覆盖度自检）
def _main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--check-stations" in argv:
        extra = []
        if "--yxo-db" in argv:
            try:
                extra = _records_destinations_from_db(argv[argv.index("--yxo-db") + 1])
            except Exception:
                extra = []
        else:
            try:
                extra = _records_destinations_from_db(getattr(config, "DB_PATH", ""))
            except Exception:
                extra = []
        # 主表 records.目的站 下拉选项（config.FIELD_DEFS，离线也能全量内检）
        try:
            for fd in getattr(config, "FIELD_DEFS", []):
                if fd.get("name") == "目的站":
                    extra = list(extra) + list(fd.get("options") or [])
        except Exception:
            pass
        res = check_station_dict_coverage(extra)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    print("usage: python dashboard_tracking.py --check-stations [--yxo-db PATH]")
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(_main())
