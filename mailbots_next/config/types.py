import re
import os
from enum import Enum, StrEnum
from dataclasses import dataclass
from typing import List, Dict, Any


class EmailType(str, Enum):
    DRAFT = "draft"
    WAYBILL = "waybill"
    TRACING = "tracing"
    DSK = "dsk"
    ATB = "atb"
    RELEASE = "release"
    RELEASE_CANCEL = "release_cancel"
    RETBOX = "retbox"


# ---------------------------------------------------------------------------
# 任务 18：机器人类型 → 中文名（全仓唯一一处定义，别在别处再写一张表）。
# 取值必须逐字保持：旧表 `forward_log.robot` 的实际取值就是 草单/运单号/ATB/DSK，
# 日报第二节 ROBOT_ORDER 也认这几个词 —— 改字 = 整列归零。
# ---------------------------------------------------------------------------
ROBOT_LABELS = {
    EmailType.DRAFT: "草单",
    EmailType.WAYBILL: "运单号",
    EmailType.TRACING: "运踪",
    EmailType.DSK: "DSK",
    EmailType.ATB: "ATB",
    EmailType.RELEASE: "放箱令",
    EmailType.RELEASE_CANCEL: "还箱令",
    EmailType.RETBOX: "还箱",
}


def robot_label(email_type) -> str:
    """email_type 可能是 EmailType 枚举、也可能是裸字符串 'dsk'；统一取中文名。未映射的原样返回。

    ⚠️ 实测 `str(EmailType.DSK)` == 'EmailType.DSK'（不是 'dsk'）⇒ 先用 `str()` 再查表
    必然查不到。EmailType 是 (str, Enum)，只有 `.value` 才拿到 'dsk'。
    """
    et = getattr(email_type, "value", email_type) or ""
    return ROBOT_LABELS.get(et, et)


class DraftCategory(StrEnum):
    """草单分类。⚠️ 值一律保持历史字符串（A/B/C1/C2/OTHER），不要改值 ——
    老系统台账 (draft_forward_ledger.processed_mails.category 271 行) 与
    pending_queue.category (11 行) 里存的就是这些字符串，改值会造成跨系统对照困难。"""
    NEW = "A"                     # 新草单（原 A）
    UPDATE = "B"                  # ⚠️ 历史值：新系统不再产生（恒判 A），保留仅为识别老库历史数据
    UPSTREAM_FEEDBACK = "C1"      # 上游问题反馈（原 C1）
    EXTERNAL_REPLY = "C2"         # 外部回复/确认（原 C2）
    OTHER = "OTHER"               # ⚠️ 历史值：新系统不再产生


EXTRACTION_KEYS: Dict[EmailType, List[str]] = {
    EmailType.DRAFT: ["customer_code", "container_no"],
    EmailType.WAYBILL: ["customer_code", "container_no"],
    EmailType.TRACING: ["train_no", "container_no"],
    EmailType.DSK: ["container_no"],
    EmailType.ATB: ["container_no"],
    EmailType.RELEASE: ["customer_code", "release_no", "code_no"],
    EmailType.RELEASE_CANCEL: ["customer_code", "release_no", "code_no"],
    EmailType.RETBOX: ["customer_code", "container_no", "train_no"],
}

TYPE_ROUTES = [
    {
        "type": EmailType.WAYBILL,
        "enabled": True,
        "priority": 10,
        "match": {
            "sender_whitelist": ["docwbfb@yxologistics.com"],
        },
    },
    {
        "type": EmailType.ATB,
        "enabled": True,
        "priority": 20,
        "match": {
            "sender_whitelist": ["atb@yxologistics.com"],
        },
    },
    {
        "type": EmailType.DSK,
        "enabled": True,
        "priority": 30,
        "match": {
            "sender_whitelist": ["kasa@rtsb.de", "reex.mala@deutschebahn.com"],
        },
    },
    {
        "type": EmailType.TRACING,
        "enabled": True,
        "priority": 40,
        "match": {
            "sender_whitelist": ["tracing-system@yxologistics.com"],
        },
    },
    {
        "type": EmailType.DRAFT,
        "enabled": True,
        "priority": 50,
        "match": {
            "attachment_pattern": r"已加密|箱号",
            "sender_exclude": [
                "docwbfb@yxologistics.com",
                "atb@yxologistics.com",
                "kasa@rtsb.de",
                "reex.mala@deutschebahn.com",
                "tracing-system@yxologistics.com",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# 放箱令 / 取消放箱令 / 还箱令 —— 第一阶段只做识别与提取，规则**停用**合入。
# `enabled: False` 时 _identify_type() 直接跳过，现有 5 类行为完全不变。
# 必须插到列表最前面：_identify_type() 是按列表顺序遍历、命中即停，
# 而「取消放箱令」的主题同样含「放箱」，排在 release 之后会被它先吃掉。
# priority 运行时无人读取，但 tests/test_core.py 会断言整体升序，故必须带 5/6/7。
# ---------------------------------------------------------------------------
_TYPE_ROUTES_NEW = [
    {
        "type": EmailType.RELEASE_CANCEL,
        "enabled": False,
        "priority": 5,
        "match": {
            "sender_whitelist": ["shidong@yxologistics.com"],
            "subject_pattern": r"取消放箱令",
        },
    },
    {
        "type": EmailType.RELEASE,
        "enabled": False,
        "priority": 6,
        "match": {
            "sender_whitelist": ["shidong@yxologistics.com"],
            "subject_pattern": r"放箱",
            "subject_exclude": r"取消",
        },
    },
    {
        "type": EmailType.RETBOX,
        "enabled": False,
        "priority": 7,
        "match": {
            "sender_whitelist": ["luohua@yxologistics.com", "735274962@qq.com"],
            "subject_pattern": r"还箱令",
        },
    },
]

# ---------------------------------------------------------------------------
# 任务 13：回复类邮件识别入口（切换前必修）。
# 回复邮件通常没有草单 PDF 附件 ⇒ 上面 priority 50 的 DRAFT 规则命中不了
# （它只认 attachment_pattern），整封邮件在 _identify_type 里返回 None。
# 这里补一条「完整客编 + yxo 域」入口：命中后进 DraftExtractor，由域判 C1/C2。
#
# 🔴 必须追加在**整个列表最后**：_identify_type 按列表顺序遍历、命中即停，
#    插到前面会抢走 docwbfb / atb / tracing-system 这些白名单类型。
# 🔴 不设 subject_exclude：全量核实「渝新欧放箱 / 取消放箱令 / 机器人日报 /
#    系统通知」共 300 条对「完整客编」0 命中（见 02_TASK.md §4.2）。
# 🔴 客编用 CQWLJT[0-9A-Za-z\-]+，不能是裸 CQWLJT（会吸进「CQWLJT 6柜」）。
# priority 60：现最大 50，tests/test_core.py 断言整体升序。
# ---------------------------------------------------------------------------
TYPE_ROUTES = _TYPE_ROUTES_NEW + [
    r for r in TYPE_ROUTES
    if r["type"] not in (EmailType.RELEASE, EmailType.RELEASE_CANCEL, EmailType.RETBOX)
] + [
    {
        "type": EmailType.DRAFT,
        "enabled": True,
        "priority": 60,
        "match": {
            "subject_pattern": r"CQWLJT[0-9A-Za-z\-]+",
            "sender_domain_whitelist": ["yxologistics.com"],
        },
    },
]

# ---------------------------------------------------------------------------
# 任务 39：运维开关 MBN_TYPE_<TYPE>_ENABLED。
# 只覆盖 enabled 默认值，不改源码里的 9 条默认字面量：不设 env 时行为 100% 不变。
# 模块加载时读一次；变更须重启进程（改 bat → 重启 8765）。
# ---------------------------------------------------------------------------
_ENV_TRUE = ("1", "true", "yes", "on")
_ENV_FALSE = ("0", "false", "no", "off")


def _apply_type_enabled_env(routes):
    """env 覆盖 TYPE_ROUTES 的 enabled 默认值。

    · 未设置 / 空串 / 非法值 ⇒ 保留源码默认值，不崩、不猜。
    · 返回值就是传入的同一个 routes 对象（原地改 dict），
      这样 config/__init__.py:68、provider.py:15、serve.py:639 导入的引用自动同步。
    """
    for r in routes:
        key = f"MBN_TYPE_{r['type'].value.upper()}_ENABLED"
        raw = os.environ.get(key)
        if raw is None:
            continue
        val = str(raw).strip().lower()
        if not val:
            continue
        if val in _ENV_TRUE:
            r["enabled"] = True
        elif val in _ENV_FALSE:
            r["enabled"] = False
        # 其它取值一律保留源码默认 —— 非法值不许被当成 False。
    return routes


TYPE_ROUTES = _apply_type_enabled_env(TYPE_ROUTES)

# 需要"留人工"的草单分类：不自动转发、不进错误队列、不标已读。
# 2026-09-23 收敛：原全量分类表（五个历史字符串，注意 W 从来不在其中）已删
# （删掉死值后零消费者，且原名会让人误以为它是"所有分类"）；
# 原三处各写一遍的留人工元组（draft.py／decide.py／serve.py）收敛到这里。
NON_AUTO_DRAFT_CATEGORIES = ("C2",)

ENC_PDF_RE = re.compile(r'^[A-Z]{4}\d{7}-\d{6}-\d{6}已加密\.pdf$', re.I)
BOX_PDF_RE = re.compile(r'^[A-Z]{4}\d{7}\.pdf$', re.I)
UPDATE_KEYWORDS = ("更新草单", "草单更新", "更新的草单", "请查收更新")
WAYBILL_REJECT_KEYWORD = "单证审核驳回"
YXO_DOMAIN = "yxologistics.com"