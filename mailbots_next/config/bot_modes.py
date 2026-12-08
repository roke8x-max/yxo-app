# -*- coding: utf-8 -*-
"""任务 40：六机器人三态配置（run / stop / test）。

叠加在任务 39 的 ``MBN_TYPE_*_ENABLED``（"类型是否启用"）之上，只管"这一类现在
是运行、停用还是测试"。优先级：``stop`` 最高（即使 env=1 也不识别），``test`` /
``run`` 在 env 启用前提下生效。

🔴 **只读一次**：模块加载时把 ``bot_modes.json`` 读进 ``_MODES``，之后不再重读。
变更必须重启进程才生效 —— 严禁加"5 秒 TTL 自动重读"：那会让旧进程在重启前读到
新写入的 ``run``，把冻结水位破坏掉，catch_up 询问随即失去意义。
"""

import json
import os
import shutil
import tempfile
from pathlib import Path

# 🔴 冻结信号唯一常量。serve.py 与 ingest.py 都从这里导入，
#    字符串字面量在全仓只此一处（AC5 断言 LITERAL_HITS == 1）。
WATERMARK_FROZEN = "STOPPED_BY_OPERATOR"

# 6 个键：报放三类（release / release_cancel / retbox）合并成一个 release_group。
MODE_KEYS = ("atb", "draft", "dsk", "waybill", "tracing", "release_group")
VALID_MODES = ("run", "stop", "test")

# EmailType.value → 配置键。未映射的类型一律按 run 处理（不崩、不猜）。
_TYPE_TO_KEY = {
    "atb": "atb",
    "draft": "draft",
    "dsk": "dsk",
    "waybill": "waybill",
    "tracing": "tracing",
    "release": "release_group",
    "release_cancel": "release_group",
    "retbox": "release_group",
}


def bot_modes_path() -> Path:
    """配置文件路径。每次调用都重取，便于测试 monkeypatch settings。"""
    from . import settings as _s
    p = getattr(_s, "BOT_MODES_PATH", None)
    if p is None:
        p = _s.DATA_DIR / "bot_modes.json"
    return Path(p)


def _normalize(raw) -> dict:
    """6 键归一化为 run/stop/test；缺键或非法值一律回落 run。"""
    out = {k: "run" for k in MODE_KEYS}
    if not isinstance(raw, dict):
        return out
    for k in MODE_KEYS:
        v = str(raw.get(k) or "").strip().lower()
        if v in VALID_MODES:
            out[k] = v
    return out


def load_bot_modes() -> dict:
    """读 bot_modes.json，6 键归一化为 run/stop/test；文件缺失/损坏全回 run。"""
    try:
        raw = json.loads(bot_modes_path().read_text(encoding="utf-8"))
    except Exception:
        return {k: "run" for k in MODE_KEYS}
    return _normalize(raw)


def read_raw() -> dict:
    """读整份原始 JSON（含 _updated_at / _skip_once 等非 6 键字段）。

    写入口（admin_api 的 restart）用它做"读-改-写"，避免把 _skip_once 洗掉。
    文件缺失/损坏返回 {}。
    """
    try:
        raw = json.loads(bot_modes_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def atomic_write(data: dict, backup: bool = True) -> Path:
    """整份备份 + 临时文件 + os.replace 原子替换。返回备份路径（无备份时 None）。"""
    path = bot_modes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    bak = None
    if backup:
        bak = Path(str(path) + ".bak")
        if path.exists():
            shutil.copy2(path, bak)
        else:
            bak.write_text("{}", encoding="utf-8")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".bot_modes.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return bak


# 🔴 模块加载时只读一次。之后不再重读 —— 改配置必须重启进程。
_MODES = load_bot_modes()


def type_mode(email_type) -> str:
    """EmailType.value → 'run'|'stop'|'test'；release/release_cancel/retbox 都查 release_group。

    email_type 可能是 EmailType 枚举或裸字符串 'dsk'；None / 未映射一律按 run。
    """
    et = getattr(email_type, "value", email_type) or ""
    key = _TYPE_TO_KEY.get(str(et).strip().lower())
    if key is None:
        return "run"
    return _MODES.get(key, "run")


def _global_is_live() -> bool:
    """读全局 MAILBOT_MODE。每次调用都从 config 包取属性，便于测试 monkeypatch。"""
    from .. import config as _cfg
    return _cfg.is_live()


def is_effective_live(email_type=None) -> bool:
    """type_mode=='test' → False；其余 → 全局 MAILBOT_MODE is_live()。

    email_type=None 时按 run 处理（尊重全局 MODE），供拿不到类型的老调用点兜底。
    """
    if type_mode(email_type) == "test":
        return False
    return _global_is_live()


def is_mark_seen_enabled(email_type=None) -> bool:
    """标已读专用：per-type test 也标已读；全局 MODE=test 且非 per-type test 时不标。

    stop 永不进到这里（serve.py 的三态 gate 已提前 return）。
    """
    return type_mode(email_type) == "test" or _global_is_live()
