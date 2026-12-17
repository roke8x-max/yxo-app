#!/usr/bin/env python3
import argparse
import email
import email.policy
import logging
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from typing import List, Dict, Any, Optional
import json
from email.utils import parsedate_to_datetime

from mailbots_next import config
from mailbots_next.config import (
    DEFAULT_ACCOUNTS,
    IDLE_GROUPS,
    INGEST_POLL_SEC,
    NON_AUTO_DRAFT_CATEGORIES,
    INBOUND_PORT,
    INBOUND_SHARED_SECRET,
    OPS_OWNER_EMAIL,
    FORWARD_SINCE,
    BOUNCE_MONITOR_ENABLED,
    BOUNCE_POLL_SEC,
    DAILY_REPORT_HOUR,
    DAILY_REPORT_MINUTE,
    EmailType,
    get_accounts,
    is_type_enabled,
    get_folder_groups,
    snapshot,
    ConfigSnapshot,
)
from mailbots_next.core import (
    Poller,
    extract_email,
    route_row,
    decide,
    execute_action,
    get_notifier,
    try_claim,
    add_error,
    has_pending_error,
    get_responsible_person,
    get_recipients,
    get_sender_by_email,
    increment_counter,
    flush_counters,
    has_pending_error,
    has_pending_message,
    mark_seen,
    enqueue_mark_seen,
    EmailLogger,
    get_connection,
    poll_bounces,
    record_issue,
    write_digest_snapshot,
)
# 任务 12：复制归档 / 每日核对删除（独立模块，不参与 core 的 __init__ 汇总导出）
from mailbots_next.core import archive
# 任务 44：告警负责人按班列年份消歧——年份口径与 DSK 同源（YXO token），不从
# core/__init__ 汇总导出里取（该处未导出 extract_train_number_with_year）。
from mailbots_next.core import boxmatch
# 任务 13：发件人域规范化 —— 与 core/extractors/draft.py 共用同一份实现，
# 不许在本文件里再写一遍（两份实现早晚漂移，只改一处 = 白改）。
from mailbots_next.core.sender_addr import normalize_sender_domain
# 任务 33 / 需求3：唯一一份 records 快照（默认 60 秒刷新，硬上限 300 秒）。
from mailbots_next.core.snapshot_provider import RecordsSnapshotProvider

# 任务 20：三态状态机（sent / closed / unresolved）+ 未发出池 + 告警折叠状态。
# 直接从 core.dedup 取，**不走 core/__init__ 的汇总导出**（那个文件不在本任务的改动集内）。
from mailbots_next.core.dedup import (
    STATUS_SENT,
    STATUS_CLOSED,
    STATUS_UNRESOLVED,
    set_status,
    get_status,
    is_inflight,
    reopen as dedup_reopen,
    bump_retry,
    reset_retry,
    list_unresolved,
    count_unresolved,
    get_status,
    join_key,
    delete_pool_item,
    write_admin_audit,
    get_pending_errors,
    get_manual_errors,
    mark_error_resolved,
    list_manual,
    resolve_manual,
    item_age_days,
    bump_alarm,
    list_expired_alarms,
    delete_alarm_state,
    # 任务 24：人工待处理队列。has_manual **必须改名导入** —— process_email 里已有
    # 同名局部变量（C2 留人工标志，见下面的 `has_manual = False`），裸名调用会在
    # 那一行之前的 if 分支里 UnboundLocalError（Python 按「函数内有赋值」判局部）。
    add_manual,
    has_manual as dedup_has_manual,
    # 任务 33：失败告警宽限期状态（dedup.db，重启不丢）
    upsert_pending_alarm,
    get_alarm,
    cancel_alarm,
    mark_due_alarms,
    claim_alarm_for_send,
    finish_alarm,
    is_error_unresolved,
    is_error_resolved,
)

# 任务 24：下游回复草单的判定（唯一定义处在 core/draft_reply.py，别在本文件再写一份）。
# 只依赖 config 与 core/sender_addr（后者仅 import parseaddr）⇒ 无循环导入风险。
from mailbots_next.core.draft_reply import is_downstream_draft_reply, parse_draft_reply_ids

# 任务 20 的新常量统一从 settings 取（config/__init__ 不在改动集内，不改导出面）。
from mailbots_next.config.settings import (
    ALARM_FOLD_SEC,
    ALARM_GRACE_SEC,
    SNAPSHOT_REFRESH_SEC,
    FAILURE_OWNER_HISTORY_N,
    POOL_EMPTY_RETRY_MAX,
    POOL_STALE_DAYS,
    REPOOL_BATCH_MAX,
    REPOOL_REQUEST_PATH,
    REPOOL_STATE_PATH,
)

_log = EmailLogger("mailbots_next.serve")

# ---------------------------------------------------------------- 任务38 / commit C：非阻塞刷新
def _safe_force_refresh(timeout: float = 3.0) -> bool:
    """在 daemon 线程里 force_refresh，超时即放弃，绝不阻塞调用方。

    sqlite3.connect(timeout=) 与 ThreadPoolExecutor 都管不到网络盘 conn.close() 挂起，
    必须用 daemon 线程 + Event.wait 外层超时。后台线程若最终挂住，持锁时间受 commit D
    的 _yxo_lock.acquire(timeout=3) 约束 → 其他请求最多降级 3 秒，不会全站卡死。
    """
    done = threading.Event()
    result = {"ok": False}

    def _work():
        try:
            get_records_provider().force_refresh()
            result["ok"] = True
        except Exception as e:
            _log.warning(f"force_refresh thread failed: {type(e).__name__}: {e}")
        finally:
            done.set()

    threading.Thread(target=_work, daemon=True, name="force-refresh-guard").start()
    if not done.wait(timeout=timeout):
        _log.warning(f"force_refresh timed out after {timeout:.1f}s -> using stale snapshot; stale=true")
        return False
    return result["ok"]

# ---------------------------------------------------------------- 任务38 / commit D：启动路径校验
def _check_yxo_db_path():
    """启动必经点留痕：本地 info，UNC error；不强行改显式配置，只告警。"""
    p = str(config.YXO_DB_PATH)
    if p.startswith("\\\\") or p.startswith("//"):
        _log.error(f"YXO_DB_PATH is UNC network path: {p} — this can hang SQLite close and stall the whole site")
    else:
        _log.info(f"YXO_DB_PATH = {p} (local)")


_check_yxo_db_path()

_shutdown_event = threading.Event()
_pollers: List[Poller] = []
_inbound_server: Optional[HTTPServer] = None
_last_bounce_poll_ts: float = float("-inf")  # G3: guarantee first tick polls

# ---------------------------------------------------------------- 任务 33 / 需求3：共享快照
_records_provider: Optional[RecordsSnapshotProvider] = None
_records_provider_lock = threading.Lock()


def get_records_provider() -> RecordsSnapshotProvider:
    """进程级唯一 provider。所有判定入口（轮询 / sweeper / repool / 手动转发）共用。"""
    global _records_provider
    if _records_provider is None:
        with _records_provider_lock:
            if _records_provider is None:
                _records_provider = RecordsSnapshotProvider(SNAPSHOT_REFRESH_SEC)
                _log.info(
                    f"RecordsSnapshotProvider ready | version={_records_provider.version} "
                    f"| refresh_sec={_records_provider.refresh_sec}"
                )
    return _records_provider


def set_records_provider(provider: Optional[RecordsSnapshotProvider]) -> None:
    """测试/集成替换 provider 的唯一入口（不增加运行时 reload 点）。"""
    global _records_provider
    with _records_provider_lock:
        _records_provider = provider


def new_processor(config: ConfigSnapshot) -> "MailProcessor":
    """sweeper / repool / 手动转发等旁路入口统一走这里：共享 provider，不自己读库。"""
    return MailProcessor(config, provider=get_records_provider())


# 到期告警扫描周期：min(60, ALARM_GRACE_SEC/3)，默认 60 秒。
ALARM_FLUSH_SEC = min(60, max(1, int(ALARM_GRACE_SEC / 3)))


class MailProcessor:
    def __init__(self, config: ConfigSnapshot, provider: Optional[RecordsSnapshotProvider] = None):
        self.config = config
        # 需求3：唯一数据源。poller 线程只 current() 取 (version, records)，不 reload。
        self._provider = provider if provider is not None else get_records_provider()
        self.records = self._provider.records()
        self._provider_records_at_init = self.records
        self.accounts = get_accounts()
        self.notifier = get_notifier()
        # 行级明细的线程本地槽（T5-5）：12 条轮询线程共享同一 processor 实例，
        # 实例属性会被并发覆盖；sweeper 在自己线程内 set 后 get，行为不变。
        self._outcome_local = threading.local()
        # 任务 20：本行「逐发送单元结果」的线程本地槽 —— dedup 状态只能按它聚合，
        # **不许用 _process_row 的返回值定状态**（那是 queued > forwarded > alarm …
        # 的优先级，[forwarded, alarm] 会被判成 forwarded）。
        self._units_local = threading.local()
        # 池子重判轮次标志（线程本地）：重判期间压掉逐行即时告警，改为每件一条折叠告警。
        self._pool_round_local = threading.local()
        # 任务 33 / 需求3：每条判定链开始处取 (version, records) 局部快照；
        # 12 条轮询线程共享实例，实例属性会被并发覆盖，故必须线程本地。
        self._snap_local = threading.local()

    # ------------------------------------------------------------ 需求3：判定链快照
    def _begin_snapshot(self):
        """判定链入口：取一次 (version, records) 并锁定到本线程局部。"""
        # 既有测试会用 __new__/Mock 造 processor 再直接调 _process_row；
        # 这些对象没有 __init__ 的槽位，惰性补齐，不能把既有调用方打掉。
        loc = getattr(self, "_snap_local", None)
        if loc is None:
            loc = threading.local()
            self._snap_local = loc
        provider = getattr(self, "_provider", None)
        version = 0
        records = getattr(self, "records", None)
        if provider is not None:
            version, provider_records = provider.current()
            # 既有测试/集成会显式注入 proc.records；尊重它（版本仍取共享 provider）。
            if records is getattr(self, "_provider_records_at_init", None):
                records = provider_records
        loc.version = version
        loc.records = records
        return version, records

    def _chain_version(self) -> int:
        return int(getattr(getattr(self, "_snap_local", None), "version", 0) or 0)

    def _chain_records(self):
        records = getattr(getattr(self, "_snap_local", None), "records", None)
        return getattr(self, "records", None) if records is None else records

    def _set_last_outcome(self, outcome: dict) -> None:
        self._outcome_local.value = outcome

    def _get_last_outcome(self):
        return getattr(self._outcome_local, "value", None)

    @staticmethod
    def _rows_to_send(email_type, rows):
        """本封邮件真正进入「claim → 路由 → 发送」的行。

        运踪口径（任务 19 / 旧系统 Tracing_Robot_IMAP.py）：一封运踪邮件 =
        **命中公司数封整封副本**，箱号完全不参与拆分。但提取层带 XLS 附件时按
        箱号一行一箱（TracingExtractor），行循环又是每行独立 claim、独立发送
        ⇒ 20 个箱号会变成 20 封、20 行 forward_log、日报 20 票。
        所以对运踪只放**一个固定的代表行**进去，其余行不 claim、不发信；
        多公司仍由 route_tracing 返回 list 扇出（N 家公司 = N 封，不受影响）。

        为什么代表行取 rows[0]（而不是「随便挑一行」）：rows 由同一份 raw_bytes
        经确定性解析得到，重扫时 rows[0] 恒是同一行 ⇒ 去重键
        `message_id|row_key` 不漂移。代表行一旦漂移，重扫就会被当成新票再发一封。

        其余类型原样返回：按行处理是它们本来的口径（waybill/draft/dsk/atb 走
        _forward_split 分组、release 走聚合池），不许在这里顺手改。
        """
        if email_type == EmailType.TRACING and len(rows) > 1:
            return rows[:1]
        return rows

    def process_email(self, account: str, folder: str, message_id: str, uid: int, subject: str, sender: str, date_hdr: str, raw_bytes: bytes) -> bool:
        """统一契约：返回布尔，True = 该封已纳入持久化流程（全成功 或 至少已入 error_queue）。

        - 任何单封级失败（含 _identify_type / extract_email 前置阶段）内部负责入队（带 raw_bytes）并正常返回 True。
        - 只有致命错误（DB 不可达等、连入队本身都无法完成）才向上抛异常。
        - 返回 False = 未纳入（理论上不应出现），外层不得推进水位。
        - 外层（Poller）判断只依赖这一个值。
        """
        _log.log_email_received(message_id, folder, sender, subject)

        if not message_id:
            import hashlib
            message_id = f"SYN::{hashlib.sha256(f'{account}|{folder}|{uid}'.encode()).hexdigest()[:32]}"

        try:
            email_type = self._identify_type(sender, subject, raw_bytes)
        except Exception as e:
            error_id = _log.error(f"Identify failed: {type(e).__name__}: {e}", error_id=None)
            if not has_pending_message(message_id):
                add_error(message_id, "", "identify", "IDENTIFY_EXCEPTION",
                          f"{type(e).__name__}: {e}", error_id,
                          account=account, folder=folder, uid=uid,
                          subject=subject, sender=sender, date_hdr=date_hdr,
                          raw_bytes=raw_bytes)
            increment_counter("identify_failed")
            self._set_last_outcome({"queued": 1})
            return True
        if not email_type:
            # 任务 24：下游回复的草单 → 人工待处理，不进 error_queue / 不告警 / 不标已读。
            # 本分支提前 return True（纳入持久化流程），页尾 mark_seen 不会执行。
            if is_downstream_draft_reply(sender, subject):
                _code, _box = parse_draft_reply_ids(subject)
                if not dedup_has_manual(message_id):
                    add_manual(message_id, account=account, folder=folder, uid=uid,
                               subject=subject, sender=sender, date_hdr=date_hdr,
                               code=_code, box=_box)
                    increment_counter("draft_reply_manual")  # 每封只计一次
                self._set_last_outcome({"manual": 1})
                return True
            # ↓ 原有 UNCLASSIFIED 逻辑从这里原样继续，一字不改
            _log.log_unclassified_email(message_id, folder, sender, subject)
            error_id = _log.error(f"Unclassified email: folder={folder}, from={sender}, subject={subject[:100]}")
            if not has_pending_message(message_id):
                add_error(message_id, "", "identify", "UNCLASSIFIED",
                          f"Unclassified email: {subject[:100]}", error_id,
                          account=account, folder=folder, uid=uid,
                          subject=subject, sender=sender, date_hdr=date_hdr,
                          raw_bytes=raw_bytes)
            # 任务 16：未分类不再逐封弹企微，改为记进当日汇总项（每日邮件第三节）；
            # 逐条 add_error / 日志保持不变。
            record_issue(
                "unclassified",
                f"来自 {sender}「{subject[:60]}」",
            )
            self._set_last_outcome({"queued": 1})
            return True

        if not is_type_enabled(email_type):
            _log.log_type_skipped(message_id, email_type, "Type disabled via config")
            self._set_last_outcome({"skipped": 1})
            return True

        # 任务40：三态 gate。stop 返回专门的冻结信号，
        # 既不能是 True（ingest.py:523 会推进水位 → 停用期邮件永久丢失），
        # 也不能是 False（ingest.py:527 会记 poll_not_persisted ERROR + 告警刷屏）。
        from mailbots_next.config.bot_modes import WATERMARK_FROZEN, type_mode
        _mode = type_mode(email_type)
        if _mode == "stop":
            _log.log_type_skipped(message_id, email_type, "Stopped by operator (watermark frozen)")
            self._set_last_outcome({"stopped": 1})
            return WATERMARK_FROZEN            # 冻结信号，ingest 专属识别

        _log.log_type_identified(message_id, email_type, f"sender={sender}, subject={subject[:50]}")

        try:
            rows = extract_email(email_type, raw_bytes)
        except Exception as e:
            error_id = _log.error(f"Extract failed: {type(e).__name__}: {e}", error_id=None)
            if not has_pending_message(message_id):
                add_error(message_id, "", "extract", "EXTRACT_EXCEPTION",
                          f"{type(e).__name__}: {e}", error_id,
                          account=account, folder=folder, uid=uid,
                          subject=subject, sender=sender, date_hdr=date_hdr,
                          raw_bytes=raw_bytes)
            increment_counter("extract_failed")
            self._set_last_outcome({"queued": 1})
            return True
        if not rows:
            _log.warning(f"No rows extracted for {message_id} type={email_type}")
            error_id = _log.error(f"Empty extract: type={email_type} subject={subject[:100]}", error_id=None)
            if not has_pending_message(message_id):
                add_error(message_id, "", "extract", "EMPTY_ROWS",
                          f"No rows extracted type={email_type}", error_id,
                          account=account, folder=folder, uid=uid,
                          subject=subject, sender=sender, date_hdr=date_hdr,
                          raw_bytes=raw_bytes)
            self._set_last_outcome({"queued": 1})
            return True

        send_ctx = self._build_send_ctx(email_type, rows, raw_bytes)

        # NDR 增强：把邮件级元数据带入 send_ctx，供 _record_forward 写 forward_log
        # （单目标邮件 send_ctx 为 None，起空 dict 承载 _meta；空 dict 仍为
        # falsy，不影响 execute_action 的 multi 分支判断）
        if send_ctx is None:
            send_ctx = {}
        send_ctx["_meta"] = {
            "account": account, "folder": folder, "uid": uid,
            "sender": sender, "subject": subject, "date_hdr": date_hdr,
        }

        has_manual = False
        # 入池的票还没发出去 ⇒ 本封不能标已读（发送成功后由 flush_batch 补标）
        has_pooled = False
        outcome = {"forwarded": 0, "alarm": 0, "pending": 0, "queued": 0,
                   "manual": 0, "duplicate": 0, "skipped": 0,
                   "pooled": 0}
        for row in self._rows_to_send(email_type, rows):
            from mailbots_next.core.rowkey import serve_row_key
            row_key = serve_row_key(row)
            if send_ctx is not None:
                # 单一来源：_record_forward 优先取此键，缺失才自行推导
                send_ctx["_row_key"] = row_key
            try:
                row_outcome = self._process_row(row, row_key, email_type, message_id, raw_bytes,
                                                account, folder, uid, sender, subject, date_hdr,
                                                send_ctx)
                if row_outcome == "manual":
                    has_manual = True
                elif row_outcome == "pooled":
                    # 重复票（is_dup）走的也是 "pooled"（见 _process_routing_result），
                    # 所以这里天然覆盖 —— 它同样还没进任何合并邮件，标已读等于漏处理。
                    has_pooled = True
                outcome[row_outcome] = outcome.get(row_outcome, 0) + 1
            except Exception as e:
                # Pure last-resort guard: one row's unexpected failure must
                # never abort the remaining rows of the same email.
                error_id = _log.error(
                    f"Row failed unexpectedly: row={row.row_idx} "
                    f"error={type(e).__name__}: {e}",
                    error_id=None,
                )
                if not has_pending_error(message_id, row_key):
                    add_error(message_id, row_key, "row", "ROW_EXCEPTION",
                              f"{type(e).__name__}: {e}", error_id,
                              account=account, folder=folder, uid=uid,
                              subject=subject, sender=sender, date_hdr=date_hdr,
                              raw_bytes=raw_bytes)
                increment_counter("row_exception")
                outcome["queued"] += 1
                continue

        # End-of-mail mark-seen: only when live, with a real uid, no manual
        # rows, and no unsettled error-queue entries for this message.
        # Mark-seen is a UX aid only — forward-first ordering is guaranteed
        # because this runs after the whole row loop above.
        # 任务40 #1：标已读专用 helper —— per-type test 也必须标已读，
        # 故不能用让 test 返回 False 的 is_effective_live。
        from mailbots_next.config.bot_modes import is_mark_seen_enabled, type_mode
        if is_mark_seen_enabled(email_type) and uid and not has_manual and not has_pooled \
                and not has_pending_message(message_id):
            # 🔴 只有三态非 run 时才把 email_type 传给 mark_seen：
            #    run 态下 is_mark_seen_enabled(类型) 与全局 is_live() 完全等价，
            #    传类型是纯 no-op；不传可保持基线的三参调用形状，
            #    不破坏既有单测对 mark_seen(account, folder, uid) 的断言。
            #    test/stop 态必须传，否则 #8 拿不到类型（per-type test 会不标已读）。
            if type_mode(email_type) == "run":
                mark_seen(account, folder, uid)
            else:
                mark_seen(account, folder, uid, email_type=email_type)
        # sweep_once 需要行级明细（queued  vs forwarded）来决定 resolve/attempt，
        # 但 Poller 水位线只依赖布尔返回值。两全：返回 True，同时把明细挂在实例上。
        self._set_last_outcome(outcome)
        return True

    def _build_send_ctx(self, email_type, rows, raw_bytes):
        """Pre-resolve per-row companies for multi-target split sending.

        Returns None for single-target mails (legacy whole-mail path, zero
        behavior change) and for tracing (per-company full copies are already
        correct). Otherwise a dict with group keys (company, or
        (company, box) for dsk/atb), the designated sending row per key, the
        row dicts, per-company recipients, and the parsed mail parts.
        """
        from mailbots_next.core.extract import parse_email
        from mailbots_next.core.extractors.dsk import DSKExtractor
        import email as email_mod

        if email_type == EmailType.TRACING or len(rows) <= 1:
            return None
        per_box = (email_type == EmailType.DSK or email_type == EmailType.ATB)
        keys, companies_seen = {}, []
        for row in rows:
            routing = route_row(email_type, row, self._chain_records())
            company = routing.company if getattr(routing, "success", False) else None
            if not company:
                continue
            box = (row.container_no or "") if per_box else ""
            key = (company, box) if per_box else company
            keys[row.row_idx] = key
            if company not in companies_seen:
                companies_seen.append(company)
        uniq_keys = []
        for idx in sorted(keys):
            if keys[idx] not in uniq_keys:
                uniq_keys.append(keys[idx])
        if len(uniq_keys) <= 1:
            return None
        designated = {}
        for idx in sorted(keys):
            designated.setdefault(keys[idx], idx)
        group_rows = {k: [] for k in uniq_keys}
        for row in rows:
            key = keys.get(row.row_idx)
            if key is None:
                continue
            wb_row = (row.raw_data.get("waybill_row") or {}) if isinstance(row.raw_data, dict) else {}
            group_rows[key].append({
                "客户编码": row.customer_code or "",
                "箱号": row.container_no or "",
                "运单号": wb_row.get("运单号", ""),
                "company": key[0] if per_box else key,
            })
        company_routes = {c: get_recipients(c) for c in companies_seen}
        ctx = {
            "email_type": str(email_type),
            "multi": True,
            "keys": keys,
            "designated": designated,
            "group_rows": group_rows,
            "company_routes": company_routes,
            "records": self._chain_records(),
            "all_boxes": set(),
            "html_body": None,
            "attachments": [],
            "container_rows": [],
        }
        if per_box:
            msg = email_mod.message_from_bytes(raw_bytes, policy=email_mod.policy.default)
            parsed = parse_email(msg)
            ctx["html_body"] = parsed.get("html_body")
            ctx["attachments"] = parsed.get("attachments", [])
            ctx["container_rows"] = DSKExtractor()._extract_container_table(ctx["html_body"])
            ctx["all_boxes"] = {r.container_no for r in rows if r.container_no}
        return ctx

    def _process_row(self, row, row_key, email_type, message_id, raw_bytes,
                     account, folder, uid, sender, subject, date_hdr, send_ctx=None):
        """Process one extracted row: claim, manual-skip, route, act.

        Returns the row outcome: "duplicate" | "manual" | "forwarded" |
        "alarm" | "pending" | "queued" | "skipped". "queued" means this row
        produced (or kept) an error-queue entry and still needs attention.

        🔴 任务 20：返回值**只用于旧调用方的统计**（process_email 的 outcome 计数、
        sweep 的 resolve 判据）。dedup 三态**只按逐发送单元结果聚合**（见
        _settle_row），两者刻意解耦：本函数返回值的优先级会把 [forwarded, alarm]
        判成 forwarded，用它定状态会让失败的那一家永不重判。
        """
        full_msg_id = f"{message_id}|{row_key}"
        # 判定链开始处锁定本线程的 (version, records)：claim → route → decide →
        # settle / 告警日志全部用同一个版本，杜绝「判定用旧、告警用新」混搭。
        version, records = self._begin_snapshot()
        _log.info(
            f"Snapshot | msg_id={message_id[:50]} | row_key={row_key} | "
            f"snapshot_version={version} | records_n={len(records or [])}"
        )

        # 认领必须带定位字段：pending / alarm 分支不写 error_queue，dedup 的
        # account/folder/uid 是它们进池后取原文的唯一来源（02_TASK 2.2a）。
        if not try_claim(message_id, row_key, account=account, folder=folder, uid=uid):
            _log.log_dedup_claim(full_msg_id, False, row_key)
            return "duplicate"

        _log.log_dedup_claim(full_msg_id, True, row_key)

        units = []
        self._set_row_units(units)

        # Manual categories leave it to humans: skip before routing so
        # they never enter the error queue (留人工，不标已读).
        if getattr(row, "draft_category", None) in NON_AUTO_DRAFT_CATEGORIES:
            _log.info(
                f"Manual skip | msg_id={message_id[:50]} | row={row.row_idx} | "
                f"category={row.draft_category} | left unread for humans"
            )
            self._settle_row(message_id, row_key, "manual", units)
            return "manual"

        # waybill_rejected 单证审核驳回：业务上不需要通知（渝新欧会直接与同事沟通），
        # 故静默跳过 —— 不通知、不转发、不进错误队列、不记 ERROR。
        # 🔴 仍必须在路由【之前】：路由失败会走错误队列分支，又变回噪音。
        if getattr(row, "waybill_rejected", False):
            _log.info(
                f"waybill_rejected skipped by design (no notify) | msg_id={message_id[:50]} | "
                f"row={row.row_idx} | code={row.customer_code or '-'} | subject={subject[:100]}"
            )
            increment_counter("action_wayb_rejected_skipped")
            self._settle_row(message_id, row_key, "rejected", units)
            return "rejected"

        routing = route_row(email_type, row, records)
        outcomes = []
        if isinstance(routing, list):
            for r in routing:
                outcomes.append(self._process_routing_result(r, row, email_type, message_id, row_key, raw_bytes, account, folder, uid, sender, subject, date_hdr, send_ctx))
        else:
            outcomes.append(self._process_routing_result(routing, row, email_type, message_id, row_key, raw_bytes, account, folder, uid, sender, subject, date_hdr, send_ctx))
        # A multi-company fan-out row is only as good as its worst outcome.
        terminal = "queued"
        for candidate in ("queued", "forwarded", "alarm", "pending", "skipped"):
            if candidate in outcomes:
                terminal = candidate
                break
        self._settle_row(message_id, row_key, terminal, units)
        return terminal

    # ------------------------------------------------------------ 任务 20：状态聚合
    def _set_row_units(self, units) -> None:
        loc = getattr(self, "_units_local", None)
        if loc is None:
            loc = threading.local()
            self._units_local = loc
        loc.value = units

    def _get_row_units(self):
        return getattr(getattr(self, "_units_local", None), "value", None)

    def _push_unit(self, record) -> None:
        units = self._get_row_units()
        if units is not None:
            units.append(record)

    def _settle_row(self, message_id, row_key, row_outcome, units) -> None:
        """把「逐发送单元结果」聚合成 dedup 三态（02_TASK 2.1.3，写死）。

        · 全部单元 forwarded（含「forward_log 命中 ⇒ 跳过发送」）→ sent，source='auto'
        · 任一单元 alarm / pending / queued                      → unresolved（进池）
        · 全部单元 manual / rejected / skipped（判定不发）        → closed，close_reason=分支名
        · 全部单元 pooled（已交给专列聚合池，由聚合批次负责发）  → closed，reason=release_pooled
        · duplicate 根本不进这里（认领就没过）
        其余混合情形一律留 unresolved（宁可重判一次，也不许把没发出去的判成已发）。
        """
        acts = [u.get("outcome") for u in (units or []) if u.get("outcome")]
        if not acts:
            acts = [row_outcome] if row_outcome else []
        try:
            if any(a in ("queued", "alarm", "pending") for a in acts):
                set_status(message_id, row_key, STATUS_UNRESOLVED)
            elif acts and all(a == "forwarded" for a in acts):
                set_status(message_id, row_key, STATUS_SENT, source="auto")
            elif "pooled" in acts:
                # 专列聚合池：这批邮件的发送由 aggregate.flush_batch 负责（它有自己的
                # 状态机与重试），本封不再单独重判 —— 否则每轮 repool 都会重复入池。
                set_status(message_id, row_key, STATUS_CLOSED, source="auto",
                           close_reason="release_pooled")
            elif acts and all(a in ("manual", "rejected", "skipped") for a in acts):
                set_status(message_id, row_key, STATUS_CLOSED, source="auto",
                           close_reason=",".join(sorted(set(acts))))
            else:
                set_status(message_id, row_key, STATUS_UNRESOLVED)
        except Exception as e:
            # 状态写失败不许打掉主链路（邮件已经发了/没发都在 forward_log 里），
            # 但必须留痕：这是「账本不准」的唯一信号。
            _log.error(
                f"settle status failed | msg={message_id[:50]} | row_key={row_key} | "
                f"acts={acts} | {type(e).__name__}: {e}"
            )

    def _identify_type(self, sender: str, subject: str, raw_bytes: bytes) -> Optional[str]:
        from mailbots_next.config import TYPE_ROUTES, ENC_PDF_RE, BOX_PDF_RE, UPDATE_KEYWORDS
        import re

        sender_lower = sender.lower() if sender else ""
        subject = subject or ""
        # 规范化后的发件人域：只有配置了 sender_domain_whitelist 的规则才用到，
        # 惰性算一次（其它规则不受影响，现有 5 条行为 100% 不变）。
        sender_domain = None

        for route in TYPE_ROUTES:
            # 停用的规则整条跳过（现有 5 条均为 enabled: True，行为不变）
            if not route.get("enabled", True):
                continue

            match = route["match"]

            # 主题必须包含 / 必须不含（仅新规则配置了这两个键，
            # 现有 5 条没有 ⇒ match.get() 恒为 None ⇒ 行为 100% 不变）
            subject_pattern = match.get("subject_pattern")
            if subject_pattern and not re.search(subject_pattern, subject):
                continue

            subject_exclude = match.get("subject_exclude")
            if subject_exclude and re.search(subject_exclude, subject):
                continue

            if "sender_whitelist" in match:
                for wl in match["sender_whitelist"]:
                    if wl.lower() in sender_lower:
                        return route["type"].value
            if "sender_domain_whitelist" in match:
                # 与上面的子串匹配不同：域必须**精确相等**，
                # 否则 notyxologistics.com 之类会误命中。
                if sender_domain is None:
                    sender_domain = normalize_sender_domain(sender)
                whitelist = {
                    (d or "").strip().strip("<>").strip().lower()
                    for d in match["sender_domain_whitelist"]
                }
                if sender_domain and sender_domain in whitelist:
                    return route["type"].value
            if "attachment_pattern" in match:
                msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                att_names = []
                for part in msg.walk():
                    if part.is_multipart():
                        continue
                    fn = part.get_filename()
                    if fn:
                        att_names.append(fn)
                pattern = match["attachment_pattern"]
                for fn in att_names:
                    if re.search(pattern, fn, re.I):
                        excluded = False
                        for ex in match.get("sender_exclude", []):
                            if ex.lower() in sender_lower:
                                excluded = True
                                break
                        if not excluded:
                            return route["type"].value
        return None

    def _process_routing_result(self, routing, row, email_type, message_id, row_key, raw_bytes, account, folder, uid, sender, subject, date_hdr, send_ctx=None):
        """一个「发送单元」= 一条 routing 结果。返回值原样透传；额外把结果记进本行
        units，供 _settle_row 逐单元聚合（任务 20）。"""
        outcome = self._process_routing_result_impl(
            routing, row, email_type, message_id, row_key, raw_bytes,
            account, folder, uid, sender, subject, date_hdr, send_ctx,
        )
        self._push_unit({
            "outcome": outcome,
            "company": (getattr(routing, "company", "") or ""),
        })
        return outcome

    def _process_routing_result_impl(self, routing, row, email_type, message_id, row_key, raw_bytes, account, folder, uid, sender, subject, date_hdr, send_ctx=None):
        from mailbots_next.core import Decision

        if not routing.success:
            # Tracing zero-hit is a normal business branch (type recognized,
            # just no company owns these boxes): INFO only, no forward, no
            # alarm, no error-queue entry.
            if email_type == EmailType.TRACING and routing.route_source == "no_company_match":
                _log.info(
                    f"Tracing zero hit | msg_id={message_id[:50]} | row={row.row_idx} | "
                    f"train={getattr(row, 'train_no', '')} box={getattr(row, 'container_no', '')} | "
                    "no responsible company, skipped without alert"
                )
                increment_counter("tracing_zero_hit")
                return "skipped"
            # 需求2：同一条诊断日志行，空值打印 None；版本取本判定链锁定的快照版本。
            self._log_routing_failed_diag(message_id, row, routing, account)
            error_id = _log.error(
                f"Routing failure recorded | route_source={routing.route_source}", error_id=None)
            add_error(message_id, row_key, "routing", "NO_ROUTE", routing.route_source, error_id,
                      account=account, folder=folder, uid=uid,
                      subject=subject, sender=sender, date_hdr=date_hdr,
                      raw_bytes=raw_bytes)
            increment_counter("routing_failed")
            # E2 config-missing: company resolved but no recipients configured —
            # log + queue，并记进当日汇总项（任务 16：不再逐封弹企微）。
            if routing.company:
                record_issue(
                    "config_missing",
                    f"无收件人：公司 {routing.company} 未配置收件人"
                    f"（type={email_type} source={routing.route_source} subject={subject[:60]}）",
                    code="no_recipients",
                )
            # 任务 33 / 需求1：首次失败**照常**留痕（日志 / error_queue / 计数 /
            # unresolved 池），但**不在这里发企微**。等 180 秒宽限期到期、
            # flush_due_alarms 复查确认没有成功转发且 error_queue 未 resolved 才发。
            # 🔴 SWEEP_MAX_RETRY 达上限也不得绕过宽限期提前发（验收4）。
            # 只对走组合键路由的花名册挂起；TRACING 零命中已在上方 return "skipped"。
            if email_type in (EmailType.DSK, EmailType.ATB, EmailType.DRAFT,
                              EmailType.WAYBILL, EmailType.RELEASE,
                              EmailType.RELEASE_CANCEL, EmailType.RETBOX):
                # 任务 20 / 3.4.1：success=False 时 responsible_person 恒为空，
                # 反查（班列号前缀 → 发件人历史归属 → 落洋）在挂起时算好并落库，
                # 到期发送直接用同一份，不需要 row 对象（重启也能发）。
                recipients = self._failure_recipients(row, sender)
                detail = (
                    f"路由失败（{routing.route_source}），未转发，需人工处理 | "
                    f"type={email_type} | 客编{row.customer_code or '-'} "
                    f"箱{row.container_no or '-'} 班列{getattr(row, 'train_no', '') or '-'} | "
                    f"发件人{sender or '-'} | {subject[:100]}"
                )
                cycle = upsert_pending_alarm(
                    message_id, row_key, error_id=error_id or "", detail=detail,
                    recipients=recipients, snapshot_version=self._chain_version(),
                )
                if cycle == "repeat_same_cycle":
                    # 验收11：同一折叠周期的重复失败必须继续累加 alarm_state 计数，
                    # 但**不发通知**（bump_alarm 只改计数、返回 send=False，
                    # 不走 _alarm_keyed，所以不会在宽限期内提前弹企微）。
                    # 🔴 必须在 upsert 返回、_db_lock 释放之后再调：dedup 用的是
                    # 普通 Lock，bump_alarm 自己也要拿锁，锁内调会自锁。
                    try:
                        bump_alarm(f"alarm|{message_id}|{row_key}", int(ALARM_FOLD_SEC))
                    except Exception as e:
                        _log.error(
                            f"alarm fold count failed | msg_id={message_id[:50]} | "
                            f"row_key={row_key} | {type(e).__name__}: {e}"
                        )
                _log.info(
                    f"alarm_deferred | msg_id={message_id[:50]} | row_key={row_key} | "
                    f"error_id={error_id} | grace_sec={ALARM_GRACE_SEC} | "
                    f"cycle={cycle} | snapshot_version={self._chain_version()}"
                )
            return "queued"

        _log.log_routing(message_id, row.row_idx, routing.company, routing.responsible_person or "", routing.to_list, routing.cc_list)

        decision = decide(email_type, row, routing, self._chain_records())
        _log.log_decide(message_id, row.row_idx, decision.tier, decision.action, decision.reason)

        # 阶段三：专列聚合池（任务 11 / spec 03）。入池既不发送、也不标已读 ——
        # 邮件的"已读"改由 aggregate.flush_batch 发送成功后补标，
        # 这样「未读 = 还没发出去」，人工待处理视图才准。
        if decision.action == "pool":
            from mailbots_next.core import aggregate
            added, is_dup = aggregate.pool_add(
                company=routing.company,
                train_no=getattr(row, "train_no", "") or "",
                email_type=email_type,
                message_id=message_id,
                account=account, folder=folder, uid=uid,
                customer_code=row.customer_code or "",
                release_no=row.raw_data.get("release_no") or "",
                code_no=row.raw_data.get("code_no") or "",
                box_no=row.container_no or "",
                note=row.raw_data.get("tail_note") or "",
                validity=row.raw_data.get("validity") or "",
                link=row.raw_data.get("link") or "",
                retbox_doc=row.raw_data.get("retbox_doc") or "",
            )
            if is_dup:
                increment_counter("release_pool_duplicate")
            # 🔴 两种（新增 / 已在池里）都返回 "pooled"，绝不返回 "duplicate"：
            # 后者在 _process_row 里是 dedup claim 命中的意思，混用会污染 outcome
            # 统计；而且重复票同样还没发出去 ⇒ 同样不能标已读（见 process_email）。
            _log.info(
                f"Release pooled | msg={message_id[:50]} | company={routing.company} | "
                f"train={getattr(row, 'train_no', '')} | type={email_type} | "
                f"added={added} dup={is_dup}"
            )
            return "pooled"

        # 任务 20 / D1：forward_log 是**硬终态**。该发送单元
        # (message_id, row_key, company) 已有「未退信」的发送记录 ⇒ 不发送，
        # 但按「已转发」计入本行聚合（这样重放收尾时 dedup 能落到 sent、
        # error 条目能 resolved，而不是永远卡在池子里）。
        # 🔴 只认 bounced = 0 的行：bounced=1 表示那封信被退回过、从未送达，属于
        #    「没发出去」，重发由退信重排队（bounce.py）负责，不算重复发送。
        if decision.action == "forward" and self._forward_log_hit(
                message_id, row_key, routing.company):
            _log.info(
                f"Skip resend, forward_log hit | msg_id={message_id[:50]} | "
                f"row={row.row_idx} | row_key={row_key} | "
                f"company={routing.company or '-'}"
            )
            increment_counter("resend_blocked_forward_log")
            # 重判发现早已成功落账 ⇒ 立即撤销挂起的失败告警（需求1）。
            self._cancel_alarm_on_forward(message_id, row_key, "forwarded", routing.company)
            return "forwarded"

        sender_info = None
        if routing.responsible_person:
            sender_info = get_sender_by_email(routing.responsible_person)
        if not sender_info:
            sender_info = (account, self.accounts.get(account, ""))

        sender_email, sender_password = sender_info

        # E2 missing-credentials: no SMTP password for the sender account —
        # never attempt the login, alert the ops owner instead.
        if not sender_password:
            eid = _log.error(
                f"Missing SMTP credentials for sender {sender_email or account}",
                error_id=None,
            )
            add_error(message_id, row_key, "act", "MISSING_CREDENTIALS",
                      f"No SMTP password for {sender_email or account}", eid,
                      account=account, folder=folder, uid=uid,
                      subject=subject, sender=sender, date_hdr=date_hdr,
                      raw_bytes=raw_bytes)
            increment_counter("missing_credentials")
            # 任务 16：不再逐封弹企微，改记进当日汇总项（每日邮件第三节）
            record_issue(
                "config_missing",
                f"无 SMTP 密码：发信账号 {sender_email or account} 缺密码"
                f"（type={email_type} subject={subject[:60]}）",
                code="no_smtp_credentials",
            )
            return "queued"

        success, detail = execute_action(decision, row, routing, raw_bytes, sender_email, sender_password, message_id, send_ctx, email_type=email_type)

        if success:
            _log.log_action(message_id, row.row_idx, decision.action, detail,
                            snapshot_version=self._chain_version())
            increment_counter(f"action_{decision.action}")

            # 归档（任务 12）：邮件**已经发出去了**才复制到「放箱令 / 还箱令」夹。
            # 🔴 detail 有两个值表示"已发出"：forwarded（本行单独发了一封）和
            # group-covered（本行被公司组邮件覆盖，组邮件已发出）。只判 forwarded
            # 会让被组合邮件覆盖的票永远不归档、也就永远不删，在收信夹越积越多。
            # 失败只记 ERROR + 计数，**绝不影响主流程**（邮件已经发出去了）。
            target_folder = archive.TARGET_BY_TYPE.get(str(email_type or ""))
            if detail in ("forwarded", "group-covered") and target_folder:
                try:
                    archive.copy_after_forward(
                        account, folder, uid, message_id, target_folder,
                        email_type=email_type,
                    )
                except Exception as e:
                    _log.error(
                        f"Archive copy failed (mail already sent) | "
                        f"msg={message_id} detail={detail}: {type(e).__name__}: {e}"
                    )
                    increment_counter("archive_copy_failed")

            # Group-covered rows ride on their company's group mail: no
            # extra notify, no extra send.
            if detail == "forwarded" and decision.action == "forward":
                # 任务 22-C（洋 2026-11-18）：运踪**成功**不再推企微。
                # 11-18 上午半小时涌了 40 条「✅ 已转发」（运踪 20 + ATB 20，后者由
                # A1 修掉）。运踪量大、扇出多，日报第一节已有完整统计 ⇒ 成功静默；
                # 失败 / 告警 / 待办仍走下面三个分支，一个字都不许静默。
                if email_type == EmailType.TRACING:
                    increment_counter("notify_skip_tracing_forwarded")
                else:
                    # 非运踪：负责人 + 抄送运维，行为与任务 16 一致。
                    # cc_admin 显式传 True：既有 test_non_tracing_forwarded_still_cc_admin
                    # 断言 kwargs.get("cc_admin") is True（该测试不许改）；省略靠默认值
                    # 会让 kwargs 里没有这个键 ⇒ 断言失败。
                    self.notifier.send_forwarded(
                        routing.responsible_person or "",
                        OPS_OWNER_EMAIL,
                        f"Email forwarded: {subject[:100]}",
                        cc_admin=True,
                    )
            elif decision.action == "alarm":
                self.notifier.send_alarm(
                    routing.responsible_person or "",
                    OPS_OWNER_EMAIL,
                    f"Alarm: {decision.reason} | {subject[:100]}"
                )
            elif decision.action == "pending":
                # 待办仍实时发企微给洋（判据 8），同时记进当日汇总项（邮件第三节）
                detail_text = f"Pending: {decision.reason} | {subject[:100]}"
                self.notifier.send_pending(
                    routing.responsible_person or "",
                    OPS_OWNER_EMAIL,
                    detail_text
                )
                record_issue(
                    "pending",
                    f"{decision.reason} | {email_type} "
                    f"客编{row.customer_code or '-'} 箱{row.container_no or '-'}"
                    f" | {subject[:60]}",
                )
            # 任务 33 / 需求1：本单元真正发出去了（forward_log 已落账）⇒ 撤销
            # 首次失败挂起的告警；只判 routing.success=True 不足以撤销（验收10）。
            if decision.action == "forward" and detail in ("forwarded", "group-covered"):
                self._cancel_alarm_on_forward(message_id, row_key, detail, routing.company)

            # NB: outcome vocabulary uses "forwarded" (past) while
            # Decision.action uses "forward" — map explicitly.
            if detail == "group-covered":
                return "forwarded"
            return {"forward": "forwarded", "alarm": "alarm",
                    "pending": "pending"}.get(decision.action, "skipped")
        else:
            error_id = _log.error(f"Action failed: {detail}", error_id=None)
            _log.log_action_failed(message_id, row.row_idx, decision.action, detail, error_id)
            add_error(message_id, row_key, "act", "ACTION_FAILED", detail, error_id,
                      account=account, folder=folder, uid=uid,
                      subject=subject, sender=sender, date_hdr=date_hdr,
                      raw_bytes=raw_bytes)
            increment_counter("action_failed")
            return "queued"


    # ------------------------------------------------------------ 任务 20：D1 / D3 支撑

    @staticmethod
    def _forward_log_hit(message_id: str, row_key: str, company: str) -> bool:
        """(message_id, row_key, company) 是否已有「未退信」的 forward_log 行。

        company 的来源写死 = 该发送单元的 `routing.company`（也就是
        act._record_forward(..., company=...) 写进 forward_log 的那个值），
        **不是**从 records 反查、也不是从邮件正文取；多公司扇出时每个单元各一个。
        查询任何异常一律按「没发过」处理（宁可多查一次，也不能因读不到库就不发）。
        """
        try:
            from mailbots_next.core.store import get_bot_config_connection

            conn = get_bot_config_connection()
            try:
                sql = (
                    "SELECT 1 FROM forward_log WHERE message_id = ? AND row_key = ? "
                    "AND COALESCE(bounced, 0) = 0"
                )
                params = [message_id, row_key or ""]
                if company:
                    sql += " AND company = ?"
                    params.append(company)
                return conn.execute(sql + " LIMIT 1", tuple(params)).fetchone() is not None
            finally:
                conn.close()
        except Exception as e:
            _log.warning(
                f"forward_log lookup failed, treated as not-sent | msg={message_id[:50]} | "
                f"{type(e).__name__}: {e}"
            )
            return False

    def _failure_recipients(self, row, sender: str):
        """路由失败时的告警收件人：①班列号前缀→承运公司→负责人 ②发件人历史归属 ③落洋。

        🔴 禁止用「箱号所属记录的公司」反查（箱号查不到时本来就没有记录可查）。
        """
        # 任务 44：年份优先取主题 YXO token（与 Bug1 同口径：Date 头年份 ≠ 班列年份），
        # 取不到才退回邮件日期，且 RFC822 Date 头必须归一化成 YYYY-MM-DD。
        _raw = getattr(row, "raw_data", None)
        _raw = _raw if isinstance(_raw, dict) else {}
        _subject = (_raw.get("subject") or "") if isinstance(_raw, dict) else ""
        try:
            _y, _ = boxmatch.extract_train_number_with_year(_subject)
        except Exception:
            _y = None
        if _y:
            _md = str(_y)                      # '2026'；_owner_by_train 只取 md[:4]，天然是年份
        else:
            _md = getattr(row, "email_date", "") or _raw.get("date", "") or ""
            _md = str(_md) if _md else ""
            if _md and not (_md[:4].isdigit() and len(_md[:4]) == 4):
                try:
                    _md = str(parsedate_to_datetime(_md).date())   # RFC822 → YYYY-MM-DD
                except Exception:
                    _md = ""
        mail_date = _md
        person = self._owner_by_train(getattr(row, "train_no", "") or "", mail_date)
        if not person:
            person = self._owner_by_sender(sender)
        # 去重保序：反查结果可能就等于 OPS_OWNER_EMAIL（同一个人），
        # 不去重会让企微对同一人发两条、也让「只发给洋」的判据出现两个同值元素。
        return list(dict.fromkeys([x for x in (person, OPS_OWNER_EMAIL) if x]))

    def _owner_by_train(self, train_no: str, mail_date: str = ""):
        """班列号（可带年份）→ 承运公司 → 负责人；跨年同号按班列号年份消歧。

        两侧都取末段连续数字比对（库内 `2026-WB943`、邮件侧 `943` 或 `WB943` 都能命中）。
        多候选时按「班列号前 4 位与邮件日期年份的差」升序取最近的一条；年份无效
        （库内旧格式或无 mail_date）的候选按任务书口径排最后 / 取年份最新。
        """
        text = (train_no or "").strip().upper()
        dm = re.search(r"(\d+)\s*$", text)
        if not dm:
            return None
        digits = dm.group(1)
        md = (mail_date or "").strip()

        cands = []   # [(absdiff, year_int, rec), ...]
        for rec in (self._chain_records() or []):
            lib = (rec.get("班列号") or "").strip().upper()
            if not lib:
                continue
            lm = re.search(r"(\d+)\s*$", lib)
            if not lm:
                continue
            lib_digits = lm.group(1)
            if lib_digits != digits and not lib_digits.endswith(digits):
                continue
            if not (rec.get("company") or ""):
                continue
            # 🔴 年份只能取「班列号前 4 位」——_chain_records 的 dict 里没有「发班时间」
            # （store.py:137-142 的 SELECT 不含该列）。迁移前库内 WB943 → 无年份，
            # 走「无年份排最后」，行为与基线等价。
            ym = re.match(r"^(\d{4})-WB", lib)
            y_int = int(ym.group(1)) if ym else None
            if y_int is None:
                cands.append((10**9, 0, rec))
            elif md[:4].isdigit() and len(md[:4]) == 4:
                cands.append((abs(y_int - int(md[:4])), y_int, rec))
            else:
                cands.append((0, y_int, rec))   # mail_date 无效 → 按年份最新取

        cands.sort(key=lambda t: (t[0], -t[1]))   # 差最小优先；同差取年份大
        for _diff, _year, rec in cands:
            person = get_responsible_person(rec.get("company") or "")
            if person:
                return person
        return None

    def _owner_by_sender(self, sender: str):
        """发件人历史归属：该 sender 在 forward_log 中最近 N=20 条（company 或 sent_by
        非空的才算）的 company/owner 众数；并列取最近一条。查不到返回 None。"""
        import re as _re

        from mailbots_next.core.store import get_bot_config_connection

        text = (sender or "").strip()
        if not text:
            return None
        m = _re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+", text)
        addr = m.group(0) if m else text
        try:
            conn = get_bot_config_connection()
            try:
                rows = conn.execute(
                    "SELECT company, sent_by FROM forward_log "
                    "WHERE sender LIKE ? AND (COALESCE(company, '') <> '' "
                    "      OR COALESCE(sent_by, '') <> '') "
                    "ORDER BY sent_at DESC, rowid DESC LIMIT ?",
                    (f"%{addr}%", int(FAILURE_OWNER_HISTORY_N)),
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            _log.warning(f"sender history lookup failed | {type(e).__name__}: {e}")
            return None
        counts = {}
        order = []
        for r in rows:
            company = r["company"] or ""
            if not company:
                continue
            if company not in counts:
                counts[company] = 0
                order.append(company)
            counts[company] += 1
        if not counts:
            return None
        best = sorted(order, key=lambda c: (-counts[c], order.index(c)))[0]
        return get_responsible_person(best)

    # ------------------------------------------------------------ 任务 20：D3 告警折叠

    def _pool_round_active(self) -> bool:
        return bool(getattr(getattr(self, "_pool_round_local", None), "value", False))

    def _alarm_suppressed(self) -> bool:
        """池子重判期间为 True：压掉逐行即时告警，改由每件一条折叠告警承担。"""
        return self._pool_round_active()

    def _begin_pool_round(self) -> None:
        loc = getattr(self, "_pool_round_local", None)
        if loc is None:
            loc = threading.local()
            self._pool_round_local = loc
        loc.value = True

    def _end_pool_round(self) -> None:
        loc = getattr(self, "_pool_round_local", None)
        if loc is not None:
            loc.value = False

    def _alarm_keyed(self, key: str, recipients, content: str, kind: str = "alarm",
                     detail: str = "", code: str = "") -> bool:
        """同一 key 24h 只发 1 条，重复的只累加计数（D3）。

        🔴 这是**频率策略，不是规则排除**：真实歧义必须实时到人（首条照发），
        折叠只解决刷屏；也**不许**改成「只进日报不报警」。
        🔴 计数与窗口落 dedup.db 的 alarm_state（重启不丢，否则重启就重复告警）。
        返回 True = 本次真的发出去了。
        """
        window = int(ALARM_FOLD_SEC)
        try:
            res = bump_alarm(key, window)
        except Exception as e:
            _log.error(f"alarm fold state failed | key={key}: {type(e).__name__}: {e}")
            res = {"send": True, "count": 1, "previous": 0}
        if not res.get("send"):
            _log.info(f"Alarm folded | key={key} | count={res.get('count')}")
            return False
        targets = list(dict.fromkeys([r for r in (recipients or []) if r])) \
            or [OPS_OWNER_EMAIL]
        try:
            self.notifier.notify(kind, targets, content)
        except Exception as e:
            _log.error(f"Alarm notify failed | key={key}: {type(e).__name__}: {e}")
        # 同时记进当日汇总项（kind=pool_alarm 独立成类，不动原有四类的计数口径）
        try:
            record_issue("pool_alarm", detail or content, code=code or "")
        except Exception as e:
            _log.error(f"Alarm record_issue failed | key={key}: {type(e).__name__}: {e}")
        return True

    # ------------------------------------------------------------ 任务 33：诊断 / 撤销
    def _log_routing_failed_diag(self, message_id, row, routing, account: str) -> None:
        """需求2：唯一一条 no_route 诊断日志行（字段固定，空值 None）。"""
        _log.log_routing_failed(
            message_id, row.row_idx, routing.route_source,
            customer_code=getattr(row, "customer_code", None),
            container_no=getattr(row, "container_no", None),
            train_no=getattr(row, "train_no", None),
            records_n=len(self._chain_records() or []),
            processor_id=id(self),
            snapshot_version=self._chain_version(),
            thread=threading.current_thread().name,
            account=account or None,
        )

    def _cancel_alarm_on_forward(self, message_id: str, row_key: str,
                                 detail: str = "", company: str = "") -> bool:
        """只有 forward_log 真正落账才撤销 pending/due 告警（验收10）。

        🔴 `routing.success=True` 但发信失败不得撤销：这里先查 forward_log。
        撤销对 pending 和 due 两态都生效（验收9 情形②）；状态已是 sent/suppressed
        时登记 `alarm_late_success`（到期后仍成功，残余风险留痕）。
        """
        try:
            authentic = self._forward_log_hit(message_id, row_key, company)
            if not authentic and detail == "group-covered":
                # 组合邮件覆盖的行：forward_log 落在代表行上，按 msg_id 认账。
                authentic = has_successful_forward(message_id)
            if not authentic:
                return False
            state = get_alarm(message_id, row_key)
            if state and state.get("status") in ("pending", "due", "sending"):
                if cancel_alarm(message_id, row_key, "forward_log_committed"):
                    _log.info(
                        f"alarm_cancelled_on_recheck | msg_id={message_id[:50]} | "
                        f"row_key={row_key} | snapshot_version={self._chain_version()}"
                    )
            elif state and state.get("status") in ("sent", "suppressed"):
                _log.warning(
                    f"alarm_late_success | msg_id={message_id[:50]} | row_key={row_key} | "
                    f"alarm_status={state.get('status')} | snapshot_version={self._chain_version()}"
                )
            return True
        except Exception as e:
            _log.error(
                f"alarm cancel recheck failed | msg={message_id[:50]} | row_key={row_key}: "
                f"{type(e).__name__}: {e}"
            )
            return False


def signal_handler(signum, frame):
    _log.info(f"Received signal {signum}, shutting down...")
    _shutdown_event.set()


# 轮询周期上限：25 分钟，相对常见的 30 分钟服务端空闲超时留 5 分钟余量（洋 2026-09-20 拍板）。
# 必须在两条入口（INGEST_POLL_SEC / --poll-secs）合流之后夹取 —— 放在 settings.py 会被 --poll-secs 绕过。
POLL_SECS_MAX = 1500


def _clamp_poll_secs(secs, source: str) -> int:
    """轮询周期上限夹取：超限 ⇒ WARN + 夹到 POLL_SECS_MAX。

    周期越大，连接空闲越久，越可能被服务端空闲超时断开；而断开只能由"下一条命令失败"
    发现 ⇒ 告警延迟最长一个周期。夹取让这个延迟有上界。
    （不会漏信：重连后会重跑本轮，且水位不推进，邮件仍在。）
    """
    secs = int(secs)
    if secs > POLL_SECS_MAX:
        _log.warning(
            f"poll_secs={secs} exceeds POLL_SECS_MAX={POLL_SECS_MAX} ({source}),"
            f" clamped to {POLL_SECS_MAX}"
        )
        return POLL_SECS_MAX
    return secs


def _build_pollers(processor: MailProcessor, poll_secs: int = 0):
    """组装 12 条 Poller（3 组 × 4 账号），不起线程。start_pollers / poll_once 共用。"""
    from mailbots_next.config import FORWARD_SINCE as _FS, INGEST_POLL_SEC as _DEF
    if not poll_secs or poll_secs <= 0:
        poll_secs = _DEF
    poll_secs = max(1, int(poll_secs))
    pollers = []
    for group_config in IDLE_GROUPS.values():
        folders = list(zip(group_config["folders"], group_config["folder_utf7"]))
        for account in DEFAULT_ACCOUNTS:
            password = processor.accounts.get(account)
            if not password:
                _log.warning(f"No password for account {account}, skipping")
                continue

            def callback(acct, folder, folder_utf7, message_id, uid, subject, sender, date_hdr, raw_bytes):
                return processor.process_email(acct, folder, message_id, uid, subject, sender, date_hdr, raw_bytes)

            pollers.append(Poller(
                account=account,
                password=password,
                folders=folders,
                on_raw=callback,
                state_path="",
                poll_secs=poll_secs,
                forward_since=_FS,
            ))
    return pollers, poll_secs


def start_pollers(processor: MailProcessor, poll_secs: int = 0):
    """Start poll listeners. Topology is fixed: one Poller per group x account
    (3 groups x 4 accounts = 12 connections). Each Poller traverses all folders
    in its group every round (UID watermark discovery)."""
    global _pollers
    built, poll_secs = _build_pollers(processor, poll_secs)
    for poller in built:
        _pollers.append(poller)
        poller.start()

    n_folders = sum(len(g.get("folders", [])) for g in IDLE_GROUPS.values())
    _log.info(f"Started {len(_pollers)} ingest pollers (poll {poll_secs}s)")
    _log.info(f"Ingest mode: poll {poll_secs}s | connections={len(_pollers)} | folders={n_folders} | discovery=uid-watermark")


def poll_once(processor: MailProcessor, poll_secs: int = 0) -> dict:
    """顺序单轮（--once / 部署自检）：12 条 Poller 逐个 run_once，不起线程即退出。"""
    built, poll_secs = _build_pollers(processor, poll_secs)
    for poller in built:
        poller.run_once()
    _log.info(f"Once scan complete | pollers={len(built)}")
    return {"pollers": len(built)}


def stop_pollers():
    global _pollers
    for poller in _pollers:
        poller.stop()
    _pollers.clear()
    _log.info("All ingest pollers stopped")


# ===== 任务31 / §6：内部管理接口（技术路线 B，唯一处置逻辑） =====
# 所有路径均 POST、共用 X-Forward-Secret；状态机仍只有 dedup 三态，禁止第四种。
_INTERNAL_ADMIN_PATHS = {
    "/internal/forward",
    "/internal/notice/list", "/internal/notice/ack",
    "/internal/pool/list", "/internal/pool/retry", "/internal/pool/close",
    "/internal/errors/list", "/internal/errors/resolve", "/internal/errors/retry",
    "/internal/manual/list", "/internal/manual/resolve",
}


def _audit_admin(data, action, target, result, detail=""):
    """写留痕；审计失败不能影响主流程（机器人生产在跑）。"""
    try:
        write_admin_audit(str(data.get("who") or "internal"), action,
                          str(target or ""), result, str(detail or ""))
    except Exception as e:
        _log.warning(f"admin audit write failed: action={action} target={target} err={e}")


def _mail_summary(raw_hex="", subject="", sender="", extra=""):
    """正文摘要（只用于抽屉展示，不参与任何判定）。"""
    out = {"subject": subject or "", "sender": sender or "",
           "body_excerpt": "", "attachments": [], "company": ""}
    if extra:
        try:
            obj = json.loads(extra) if isinstance(extra, str) else extra
            if isinstance(obj, dict):
                out["company"] = str(obj.get("company") or obj.get("负责公司") or "")
        except Exception:
            pass
    if not raw_hex:
        return out
    try:
        msg = email.message_from_bytes(bytes.fromhex(str(raw_hex)), policy=email.policy.default)
        out["subject"] = out["subject"] or str(msg.get("Subject") or "")
        out["sender"] = out["sender"] or str(msg.get("From") or "")
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = str(part.get_content_disposition() or "")
            name = str(part.get_filename() or "")
            if disp == "attachment" or name:
                if name:
                    out["attachments"].append(name)
                continue
            if out["body_excerpt"]:
                continue
            text = part.get_content()
            if not isinstance(text, str):
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            out["body_excerpt"] = "\n".join(lines[:12])
    except Exception:
        pass
    return out


def _owner_of(company):
    """公司 → 负责人中文姓名；唯一映射在 mailbots_next（bot_config + notify 表）。"""
    company = (company or "").strip()
    if not company:
        return ""
    try:
        from mailbots_next.core.daily_report import _owner_display
        owner = _owner_display(company)
        return owner if owner and owner != company else ""
    except Exception:
        return ""


def _enrich(item, raw_hex="", subject="", sender="", extra=""):
    row = dict(item)
    summary = _mail_summary(raw_hex, subject or row.get("subject") or "",
                            sender or row.get("sender") or "", extra)
    row.update(summary)
    row["owner"] = _owner_of(row["company"])
    row["is_sent"] = (str(row.get("status") or "") == STATUS_SENT)
    return row


def _pool_items():
    items = list_unresolved(limit=int(REPOOL_BATCH_MAX))
    conn = get_connection()
    try:
        enriched = []
        for it in items:
            row = conn.execute(
                "SELECT subject,sender,raw_hex,extra FROM error_queue "
                "WHERE message_id=? ORDER BY id DESC LIMIT 1", (it["message_id"],)
            ).fetchone()
            enriched.append(_enrich(it, row["raw_hex"] if row else "",
                                    row["subject"] if row else "",
                                    row["sender"] if row else "",
                                    row["extra"] if row else ""))
        return enriched
    finally:
        conn.close()


def _error_items():
    pending = get_pending_errors(100)
    manual = get_manual_errors(100)
    return ([_enrich(e, e.get("raw_hex") or "", e.get("subject") or "",
                     e.get("sender") or "", e.get("extra") or "") for e in pending],
            [_enrich(e, e.get("raw_hex") or "", e.get("subject") or "",
                     e.get("sender") or "", e.get("extra") or "") for e in manual])


def _manual_items(status="pending"):
    return [_enrich(m) for m in list_manual(100, status)]


def _forward_error(data):
    """`--internal/forward` 与 `/internal/errors/retry` 共用的唯一重发流程。"""
    error_id = data.get("error_id", data.get("id"))
    if not error_id or not isinstance(error_id, int):
        return 400, "Missing or invalid error_id"
    from mailbots_next.core import claim_manual_forward, reopen_error
    conn = get_connection()
    row = conn.execute("SELECT * FROM error_queue WHERE id = ?", (error_id,)).fetchone()
    conn.close()
    if not row:
        return 404, "Error record not found or already processed"
    target = dict(row)
    if not claim_manual_forward(error_id):
        return 404, "Already being processed"
    try:
        # 任务38：手动转发前不再同步 force_refresh（网络盘 close 可无限挂起并占住全局锁）。
        # 用现有快照即可；需要新鲜数据时由 repool 脏标记让机器人线程自行刷新。
        processor = new_processor(snapshot())
        raw_bytes = bytes.fromhex(target["raw_hex"]) if target["raw_hex"] else b""
        if not raw_bytes:
            raise ValueError("No raw email data stored")
        processor.process_email(
            target["account"] or "", target["folder"] or "",
            target["message_id"], target["uid"] or 0,
            target["subject"] or "", target["sender"] or "",
            target["date"] or "", raw_bytes)
        return 200, "Forwarded successfully"
    except Exception as e:
        _log.error(f"Inbound forward failed for error_id={error_id}: {e}")
        reopen_error(error_id)
        return 500, f"Forward failed: {e}"


def _admin_json(status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, body, "application/json; charset=utf-8"


def _dispatch_admin(path, data):
    """返回 (status, body_bytes, content_type)。"""
    who = str(data.get("who") or "internal")

    if path == "/internal/forward":
        code, msg = _forward_error(data)
        return code, str(msg).encode("utf-8"), "text/plain; charset=utf-8"

    if path == "/internal/pool/list":
        items = _pool_items()
        return _admin_json(200, {"ok": True, "items": items, "total": count_unresolved()})

    if path == "/internal/pool/retry":
        mid = str(data.get("message_id") or "").strip()
        rk = str(data.get("row_key") or "")
        if not mid:
            return _admin_json(400, {"ok": False, "msg": "缺少 message_id"})
        status = get_status(mid, rk)
        if status == STATUS_SENT:
            _audit_admin(data, "pool.retry", mid, "refused", "已发出，永不重发")
            return _admin_json(403, {"ok": False, "msg": "已发出，永不重发"})
        rc = pool_cli(["retry", mid], row_key=rk, operator=who)
        if rc != 0:
            _audit_admin(data, "pool.retry", mid, "failed", f"rc={rc}")
            return _admin_json(409, {"ok": False, "msg": "重判失败（键不存在或未发出池状态异常）"})
        _audit_admin(data, "pool.retry", mid, "ok", f"row_key={rk}")
        return _admin_json(200, {"ok": True, "msg": "已重判"})

    if path == "/internal/pool/close":
        mid = str(data.get("message_id") or "").strip()
        rk = str(data.get("row_key") or "")
        if not mid:
            return _admin_json(400, {"ok": False, "msg": "缺少 message_id"})
        key = join_key(mid, rk)
        status = get_status(mid, rk)
        if status == STATUS_SENT:
            _audit_admin(data, "pool.close", key, "refused", "已发出，永不重发")
            return _admin_json(403, {"ok": False, "msg": "已发出，永不重发"})
        if str(data.get("mode") or "") == "delete":
            prefix = str(data.get("confirm_prefix") or "")
            if len(prefix) < 8 or not key.startswith(prefix[:8]):
                _audit_admin(data, "pool.delete", key, "refused", "确认前缀不匹配")
                return _admin_json(400, {"ok": False, "msg": "请输入 message_id 前 8 位"})
            if status is None:
                return _admin_json(404, {"ok": False, "msg": "记录不存在"})
            if not delete_pool_item(mid, rk, prefix[:8], who):
                _audit_admin(data, "pool.delete", key, "refused", "状态不允许删除")
                return _admin_json(403, {"ok": False, "msg": "该状态不允许删除"})
            _audit_admin(data, "pool.delete", key, "ok", "二级确认通过")
            return _admin_json(200, {"ok": True, "msg": "已删除"})
        reason = str(data.get("reason") or "").strip()
        if not reason:
            return _admin_json(400, {"ok": False, "msg": "请填写认定不必发的原因"})
        if status is None:
            return _admin_json(404, {"ok": False, "msg": "记录不存在"})
        set_status(mid, rk, STATUS_SENT, source="manual", close_reason=reason)
        _audit_admin(data, "pool.close", key, "ok", reason)
        return _admin_json(200, {"ok": True, "msg": "已认定不必发"})

    if path == "/internal/errors/list":
        pending, manual = _error_items()
        return _admin_json(200, {"ok": True, "items": pending + manual,
                                 "pending": len(pending), "manual": len(manual),
                                 "total": len(pending) + len(manual)})

    if path == "/internal/errors/resolve":
        eid = data.get("id")
        if not isinstance(eid, int):
            return _admin_json(400, {"ok": False, "msg": "缺少 id"})
        conn = get_connection()
        row = conn.execute("SELECT status FROM error_queue WHERE id=?", (eid,)).fetchone()
        conn.close()
        if not row:
            return _admin_json(404, {"ok": False, "msg": "记录不存在"})
        if row["status"] == "resolved":
            return _admin_json(200, {"ok": True, "skipped": True, "msg": "已处理（幂等）"})
        mark_error_resolved(eid)
        _audit_admin(data, "errors.resolve", f"error_queue:{eid}", "ok", "标记已处理")
        return _admin_json(200, {"ok": True, "msg": "已标记已处理"})

    if path == "/internal/errors/retry":
        eid = data.get("id")
        if not isinstance(eid, int):
            return _admin_json(400, {"ok": False, "msg": "缺少 id"})
        code, msg = _forward_error({"error_id": eid})
        _audit_admin(data, "errors.retry", f"error_queue:{eid}",
                     "ok" if code == 200 else "failed", str(msg)[:120])
        return _admin_json(code, {"ok": code == 200, "msg": str(msg)})

    if path == "/internal/manual/list":
        status = str(data.get("status") if data.get("status") is not None else "pending")
        items = _manual_items(status)
        return _admin_json(200, {"ok": True, "items": items, "total": len(items)})

    if path == "/internal/manual/resolve":
        mid = data.get("id")
        if not isinstance(mid, int):
            return _admin_json(400, {"ok": False, "msg": "缺少 id"})
        conn = get_connection()
        row = conn.execute("SELECT status FROM manual_queue WHERE id=?", (mid,)).fetchone()
        conn.close()
        if not row:
            return _admin_json(404, {"ok": False, "msg": "记录不存在"})
        if row["status"] == "resolved":
            return _admin_json(200, {"ok": True, "skipped": True, "msg": "已处理（幂等）"})
        resolve_manual(mid)
        _audit_admin(data, "manual.resolve", f"manual_queue:{mid}", "ok", "标记已处理")
        return _admin_json(200, {"ok": True, "msg": "已标记已处理"})

    if path == "/internal/notice/list":
        from mailbots_next.core import watch_notice
        items = watch_notice.list_items(limit=int(data.get("limit") or 200))
        _audit_admin(data, "notice.list", "watch_notice", "ok")
        return _admin_json(200, {"ok": True, "items": items,
                                "counts": watch_notice.notice_counts(items)})
    if path == "/internal/notice/ack":
        from mailbots_next.core import watch_notice
        key = str(data.get("id") or "")
        if not key.startswith("inbox:"):
            return _admin_json(400, {"ok": False, "msg": "该通知项请在邮件待处理页处置"})
        ok = watch_notice.ack(key, str(data.get("who") or ""))
        _audit_admin(data, "notice.ack", f"watch_notice:{key}", "ok" if ok else "skip")
        return _admin_json(200, {"ok": ok, "msg": "已标记已处理" if ok else "未找到该 id"})

    return _admin_json(404, {"ok": False, "msg": "Not Found"})

class InboundHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in _INTERNAL_ADMIN_PATHS:
            self._respond(404, b"Not Found")
            return

        if INBOUND_SHARED_SECRET:
            auth = self.headers.get("X-Forward-Secret", "")
            if auth != INBOUND_SHARED_SECRET:
                self._respond(401, b"Unauthorized")
                return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8")
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            self._respond(400, b"Invalid JSON")
            return
        if not isinstance(data, dict):
            self._respond(400, b"Invalid JSON")
            return
        status, payload, ctype = _dispatch_admin(path, data)
        self._respond(status, payload, ctype)

def start_inbound_server():
    global _inbound_server
    _inbound_server = HTTPServer(("127.0.0.1", INBOUND_PORT), InboundHandler)
    thread = threading.Thread(target=_inbound_server.serve_forever, daemon=True)
    thread.start()
    _log.info(f"Inbound HTTP server started on 127.0.0.1:{INBOUND_PORT}")


def stop_inbound_server():
    global _inbound_server
    if _inbound_server:
        _inbound_server.shutdown()
        _inbound_server = None
        _log.info("Inbound HTTP server stopped")


def sweep_once(processor=None) -> dict:
    """Single sweeper pass over the error queue.

    任务 20 / D1 改造（三条，写死）：
    · **不再释放认领**：认领只有三种状态，重放只改 status。释放会把「已发出的件」
      重新变回可处理，正是 2026-11-16 09:52 重复转发的成因。
    · 重放前逐发送单元查 forward_log：命中（未退信）的单元不发送（挡在
      _process_routing_result 里，日志出现 `forward_log hit`）⇒ 一次重放中
      已发出的单元发送次数必须为 0。
    · 退信（BOUNCE）条目对应的发送单元**没有送达** ⇒ 先把 dedup 从 sent 退回
      unresolved，否则 D1 的 claim 会把它挡成 duplicate，退信重发永远不会发生。

    Success closes the entry (+mark-seen enqueue when no sibling rows are
    still pending); failure increments attempts and, at the cap, moves the
    error-queue entry to manual + one E1 — 但**邮件本身不锁死**：它仍在未发出池
    （dedup.status='unresolved'）里，由 repool_once 继续重判。
    Entries without payload can't replay: WARN + counter.
    Returns {"retried": n, "escalated": n}; retried counts real replays.
    """
    from mailbots_next.core.dedup import (
        get_pending_errors, get_manual_errors, increment_attempt,
        mark_error_manual, mark_error_resolved, is_error_notified,
        set_error_notified,
    )
    from mailbots_next.config import SWEEP_MAX_RETRY

    if processor is None:
        # 需求3：共享 provider，不再各自 load_records()。
        processor = new_processor(snapshot())

    from mailbots_next.core.ingest import fetch_raw_by_uid

    stats = {"retried": 0, "escalated": 0}
    for e in get_pending_errors(100):
        raw_hex = e.get("raw_hex") or ""
        account = e.get("account") or ""
        raw_bytes = bytes.fromhex(raw_hex) if raw_hex else b""
        if not raw_bytes and account and (e.get("uid") or 0):
            # 大邮件重放：无 payload 但 account/uid 俱全 → 从 IMAP 按 UID 重取原文
            raw_bytes = fetch_raw_by_uid(account, e.get("folder") or "", e.get("uid")) or b""
            if not raw_bytes:
                increment_counter("retry_refetch_failed")
        if not raw_bytes or not account:
            _log.warning(
                f"Sweep retry skipped, no replay payload | id={e['id']} "
                f"msg_id={e['message_id'][:50]}"
            )
            increment_counter("retry_no_payload")
            increment_attempt(e["id"])
            if e["attempt_count"] >= SWEEP_MAX_RETRY:
                mark_error_manual(e["id"])
                if not is_error_notified(e["id"]):
                    get_notifier().send_program_error(OPS_OWNER_EMAIL, e["error_id"], f"Max retries reached for {e['message_id']}")
                    set_error_notified(e["id"])
                stats["escalated"] += 1
            else:
                stats["retried"] += 1
            continue

        row_key = e.get("row_key") or ""
        # 🔴 release_claim 已删除（D1）。认领一律不释放，只改 status。
        if (e.get("error_type") or "") == "BOUNCE":
            # 退信 = 该发送单元没送达 ⇒ 从 sent 退回池子，允许重发。
            # （forward_log 那一行已被 bounce.py 标 bounced=1，不参与「已发」判定。）
            try:
                set_status(e["message_id"], row_key, STATUS_UNRESOLVED, source="auto")
            except Exception as exc:
                _log.error(
                    f"Sweep bounce reopen failed | id={e['id']} "
                    f"msg_id={e['message_id'][:50]}: {type(exc).__name__}: {exc}"
                )
        try:
            result = processor.process_email(
                account, e.get("folder") or "", e["message_id"],
                e.get("uid") or 0, e.get("subject") or "",
                e.get("sender") or "", e.get("date") or "",
                raw_bytes,
            )
            # process_email 新契约返回布尔；行级明细挂在线程本地槽上供 sweep 决策。
            # 兼容：布尔 True + 有明细 → 用明细；裸 True（mock）→ 视为成功；dict（旧）→ 直接用。
            if isinstance(result, dict):
                outcome = result
            elif result is True:
                outcome = processor._get_last_outcome() or {"forwarded": 1}
            elif result is False:
                outcome = {"queued": 1}
            else:
                outcome = processor._get_last_outcome() or ({"forwarded": 1} if result else {"queued": 1})
        except Exception as exc:
            _log.error(f"Sweep replay crashed: id={e['id']} error={type(exc).__name__}: {exc}")
            outcome = {"queued": 1}
        stats["retried"] += 1
        if outcome.get("queued", 0) > 0:
            increment_attempt(e["id"])
            if e["attempt_count"] >= SWEEP_MAX_RETRY:
                mark_error_manual(e["id"])
                if not is_error_notified(e["id"]):
                    get_notifier().send_program_error(OPS_OWNER_EMAIL, e["error_id"], f"Max retries reached for {e['message_id']}")
                    set_error_notified(e["id"])
                stats["escalated"] += 1
            # 转池 + 一次告警（D3 折叠；同 key 24h 只发一条，重复只累加计数）。
            _pool_alarm(processor, e["message_id"], row_key,
                        subject=e.get("subject") or "",
                        reason="重放后仍未发出（留在未发出池）")
            continue
        if outcome.get("forwarded", 0) + outcome.get("alarm", 0) \
                + outcome.get("pending", 0) + outcome.get("manual", 0) \
                + outcome.get("skipped", 0) == 0:
            # Nothing was actually reprocessed (e.g. duplicate-claimed by a
            # concurrent pass): leave pending without burning an attempt.
            continue
        mark_error_resolved(e["id"])
        if (e.get("uid") or 0) and not has_pending_message(e["message_id"]):
            enqueue_mark_seen(account, e.get("folder") or "", e["uid"])

    for e in get_manual_errors(100):
        # Manual entries were already E1-alerted at escalation time; the daily
        # digest (not the 5-minute sweeper) carries the ongoing reminder.
        if not is_error_notified(e["id"]):
            get_notifier().send_program_error(OPS_OWNER_EMAIL, e["error_id"], f"Manual intervention needed: {e['message_id']} ({e['stage']})")
            set_error_notified(e["id"])
            stats["escalated"] += 1
    return stats


# ---------------------------------------------------------------- 任务 20：D2 未发出池重判


def _load_json_file(path):
    try:
        with open(Path(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def mark_repool_requested(now: Optional[datetime] = None) -> bool:
    """D2 触发器①：舱单导入**提交成功之后**写的脏标记（由 app.py 导入提交点一行调用）。

    只写文件、立即返回：**不许**在导入事务里同步跑重判（会把网页请求拖死，也会在
    数据还没落稳时重判）。serve 每轮消费一次并删掉这个文件。
    """
    try:
        _write_json_atomic(REPOOL_REQUEST_PATH, {
            "requested_at": (now or datetime.now()).isoformat(timespec="seconds"),
        })
        # 任务38：不在网页请求线程同步刷新——force_refresh 会读网络盘 SQLite，
        # conn.close() 可能无限挂起并占住全局锁，拖垮全站（504 根因）。
        # 只写脏标记，由机器人轮询线程 repool_once() 消费后自行刷新。
        return True
    except Exception as e:
        _log.warning(f"repool request marker failed: {type(e).__name__}: {e}")
        return False


def _consume_repool_request() -> bool:
    """消费脏标记（存在即返回 True 并**删除**文件，失败也不阻塞主链路）。"""
    path = Path(REPOOL_REQUEST_PATH)
    try:
        if not path.exists():
            return False
        path.unlink()
        _log.info(f"Repool request consumed: {path}")
        return True
    except OSError as e:
        _log.warning(f"repool request consume failed: {type(e).__name__}: {e}")
        return False


def _daily_repool_due(now: Optional[datetime] = None) -> bool:
    """每日一次：data/repool_state.json 的 last_daily_date 与今天不同才算到期。"""
    today = (now or datetime.now()).strftime("%Y-%m-%d")
    return _load_json_file(REPOOL_STATE_PATH).get("last_daily_date") != today


def _mark_daily_repool_done(now: Optional[datetime] = None) -> None:
    now = now or datetime.now()
    try:
        _write_json_atomic(REPOOL_STATE_PATH, {
            "last_daily_date": now.strftime("%Y-%m-%d"),
            "at": now.isoformat(timespec="seconds"),
        })
    except Exception as e:
        _log.warning(f"repool state write failed: {type(e).__name__}: {e}")


def _headers_from_raw(raw_bytes: bytes, subject: str = "", sender: str = "",
                      date_hdr: str = ""):
    """从原文补齐 subject / From / Date：IMAP 重取路径没有 error_queue 的元数据，
    缺元数据会让 _identify_type 判不出类型 ⇒ 重判必然走成 unclassified。"""
    if not raw_bytes or (subject and sender):
        return subject, sender, date_hdr
    try:
        from mailbots_next.core.act import decode_header_safe

        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        subject = subject or decode_header_safe(msg.get("Subject", "") or "")
        sender = sender or (msg.get("From", "") or "")
        date_hdr = date_hdr or (msg.get("Date", "") or "")
    except Exception as e:
        _log.warning(f"pool replay header parse failed: {type(e).__name__}: {e}")
    return subject, sender, date_hdr


def _pool_replay_payload(item):
    """池子重判的原文来源，**写死为两条**（02_TASK 2.2c）：

      ① error_queue 里同 (message_id, row_key) 的 raw_hex（优先）
      ② 按 dedup 的 (account, folder, uid) 重新 FETCH
    两者都取不到 ⇒ raw 为空，由调用方累计 dedup.retry_count。

    为什么需要第②条：pending / alarm 分支**不写** error_queue（走通知路径），
    它们的原文只能靠认领时落库的定位字段重新取回来。
    """
    mid = item.get("message_id") or ""
    row_key = item.get("row_key") or ""
    account = item.get("account") or ""
    folder = item.get("folder") or ""
    uid = int(item.get("uid") or 0)
    subject = sender = date_hdr = ""
    raw_bytes = b""

    try:
        from mailbots_next.core.dedup import get_connection

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT raw_hex, account, folder, uid, subject, sender, date "
                "  FROM error_queue "
                " WHERE message_id = ? AND COALESCE(row_key, '') = ? "
                "   AND COALESCE(raw_hex, '') <> '' "
                " ORDER BY id DESC LIMIT 1",
                (mid, row_key),
            ).fetchone()
        finally:
            conn.close()
    except Exception as e:
        _log.warning(f"pool payload lookup failed | msg={mid[:50]}: {type(e).__name__}: {e}")
        row = None

    if row is not None:
        try:
            raw_bytes = bytes.fromhex(row["raw_hex"] or "")
        except ValueError:
            raw_bytes = b""
        account = account or (row["account"] or "")
        folder = folder or (row["folder"] or "")
        uid = uid or int(row["uid"] or 0)
        subject = row["subject"] or ""
        sender = row["sender"] or ""
        date_hdr = row["date"] or ""

    if not raw_bytes and account and uid:
        from mailbots_next.core.ingest import fetch_raw_by_uid

        raw_bytes = fetch_raw_by_uid(account, folder, uid) or b""
        if not raw_bytes:
            increment_counter("repool_refetch_failed")

    if raw_bytes:
        subject, sender, date_hdr = _headers_from_raw(raw_bytes, subject, sender, date_hdr)
    return raw_bytes, subject, sender, date_hdr, account, folder, uid


def _pool_alarm(processor, message_id: str, row_key: str, subject: str = "",
                reason: str = "", recipients=None, days=None) -> bool:
    """「这件还在未发出池里」的唯一告警出口（D3 折叠：同 key 24h 只发 1 条）。

    文案必带**已在池天数**（02_TASK 2.2e：同一件 unresolved 超 N=2 天必报）。

    days 必须由调用方在**本轮认领之前**算好传进来：try_claim 对 unresolved 会刷新
    last_try_at，重判收尾再读 item_age_days 恒为 0，天数就永远是 0、超期告警
    也就永不成立。只有 sweep 侧（没有「本轮之前」这个概念）才允许省略。
    """
    if days is None:
        try:
            days = item_age_days(message_id, row_key)
        except Exception:
            days = 0
    stale = ""
    if int(days) >= int(POOL_STALE_DAYS):
        stale = f"｜超 {int(POOL_STALE_DAYS)} 天未发出，请人工确认"
    detail = (
        f"{reason}｜行键 {row_key or '-'}｜已在池 {int(days)} 天{stale}"
        + (f"｜{subject[:80]}" if subject else "")
    )
    content = (
        "🚨 未发出池（自动重判未成功）\n"
        f"{detail}\n"
        "已发出的不会重发；数据补全后下一轮重判会自动发出，也可人工处理。"
    )
    try:
        return processor._alarm_keyed(
            f"pool|{message_id}|{row_key}", recipients or [OPS_OWNER_EMAIL],
            content, kind="alarm", detail=detail, code="pool_unresolved",
        )
    except Exception as e:
        _log.error(
            f"pool alarm failed | msg={message_id[:50]}: {type(e).__name__}: {e}"
        )
        return False


def _repool_item(processor, item, stats=None) -> str:
    """重判单件：取原文 → process_email（**同一 route + decide 路径**）→ 按结果聚合。

    单封异常只影响该封（调用方 catch），绝不把整轮重判打断。
    """
    stats = stats if stats is not None else {}
    mid = item.get("message_id") or ""
    row_key = item.get("row_key") or ""
    if not mid:
        return STATUS_UNRESOLVED

    # 已在池天数必须在**本轮认领之前**取：try_claim 对 unresolved 会刷新 last_try_at，
    # 认领之后再取恒为 0，「超 2 天必报」就永远不成立（02_TASK 2.2e）。
    try:
        days_before = item_age_days(mid, row_key)
    except Exception:
        days_before = 0

    # 在途件不重判：另一个 poller 正在发这一件（租约未过期）。
    # 不挡的话这一轮会被判成 outcome["duplicate"]，命中下面「row_key 漂移」分支
    # 把**正在发的件**关成 closed(row_key_drift) —— 那边一旦发失败，这件就永久
    # 不再重判 = 漏件。约束：① 必须在 _pool_alarm 之前 return（在途件不是"重判失败"）；
    # ② 不许累加 stats["unresolved"]，只加 stats["inflight"] 让日志自解释；
    # ③ 返回 unresolved 只为满足返回类型，调用方不按返回值决策。
    if is_inflight(mid, row_key):
        stats["inflight"] = stats.get("inflight", 0) + 1
        return STATUS_UNRESOLVED

    raw_bytes, subject, sender, date_hdr, account, folder, uid = _pool_replay_payload(item)
    if not raw_bytes:
        n = bump_retry(mid, row_key)
        if n >= int(POOL_EMPTY_RETRY_MAX):
            # 连续 3 次取不到原文 ⇒ 认定邮件已删（留痕，不静默删行）。
            set_status(mid, row_key, STATUS_CLOSED, source="auto",
                       close_reason="mail_gone")
            stats["closed"] = stats.get("closed", 0) + 1
            _pool_alarm(processor, mid, row_key, subject=subject,
                        reason=f"原文连续 {n} 次取不到，转 closed(mail_gone)",
                        days=days_before)
            return STATUS_CLOSED
        stats["unresolved"] = stats.get("unresolved", 0) + 1
        _pool_alarm(processor, mid, row_key, subject=subject,
                    reason=f"原文取不到（连续第 {n} 次），保持 unresolved",
                    days=days_before)
        return STATUS_UNRESOLVED

    # 原文取到了 ⇒ 「连续取不到」计数归零（成功/失败都归零，只统计"连续空取"）
    try:
        reset_retry(mid, row_key)
    except Exception:
        pass

    processor._begin_pool_round()
    try:
        processor.process_email(account, folder, mid, uid, subject, sender,
                                date_hdr, raw_bytes)
    finally:
        processor._end_pool_round()

    status = get_status(mid, row_key) or STATUS_UNRESOLVED
    if status == STATUS_SENT:
        stats["sent"] = stats.get("sent", 0) + 1
        return status
    if status == STATUS_CLOSED:
        stats["closed"] = stats.get("closed", 0) + 1
        return status

    # 行键漂移兜底（02_TASK 2.2 的必然推论）：row_key = 行序号 + 箱号，提取结果变了
    # （箱号列被修正/换列）就会换成另一把键。新键被 try_claim 判成 duplicate，说明
    # 本封在这些新键上已经是终态；旧键再也没人写，会**永远**留在池子里每轮报警。
    # 只在这个条件下收口，别的情形一律留 unresolved（宁可多判一次，不许漏发）。
    try:
        outcome = processor._get_last_outcome() or {}
    except Exception:
        outcome = {}
    if outcome.get("duplicate") and not outcome.get("queued") \
            and not has_pending_error(mid, row_key):
        set_status(mid, row_key, STATUS_CLOSED, source="auto",
                   close_reason="row_key_drift")
        stats["closed"] = stats.get("closed", 0) + 1
        _log.info(
            f"Repool row_key drifted, old key closed | msg={mid[:50]} | row_key={row_key}"
        )
        return STATUS_CLOSED

    stats["unresolved"] = stats.get("unresolved", 0) + 1
    _pool_alarm(processor, mid, row_key, subject=subject,
                reason="重判后仍未发出（留在未发出池）", days=days_before)
    return status


def repool_once(processor=None) -> dict:
    """D2：未发出池自动重判（**唯一允许重判的入口**）。

    触发器只有两个（写死，不加「新增记录时实时触发」）：
      ① mailbots_next/data/repool_request.json 存在（舱单导入提交点写的脏标记）
         → 消费后删除该文件；
      ② 每日一次：data/repool_state.json 的 last_daily_date 与今天不同才跑。

    流程不做任何特殊排除：no_route / 数字段查不到 / 未分类 / pending /
    multi_company 全部可以进池；重判复用首次分发的 **同一套 route + decide**，
    结果分类与首次一致（仍 multi ⇒ 留池 + 报警；补全变唯一 ⇒ 自动发出）。
    """
    stats = {"requested": False, "daily": False, "scanned": 0,
             "sent": 0, "closed": 0, "unresolved": 0, "inflight": 0}
    requested = _consume_repool_request()
    daily = _daily_repool_due()
    stats["requested"], stats["daily"] = requested, daily
    if not (requested or daily):
        return stats

    # 任务38：机器人轮询线程里刷新，但必须非阻塞——web 请求线程绝不走到这里。
    if requested:
        _safe_force_refresh()
    if processor is None:
        processor = new_processor(snapshot())
    try:
        items = list_unresolved(limit=int(REPOOL_BATCH_MAX))
    except Exception as e:
        _log.error(f"repool list unresolved failed: {type(e).__name__}: {e}")
        return stats

    for item in items:
        stats["scanned"] += 1
        try:
            _repool_item(processor, item, stats)
        except Exception as e:
            # 单封异常只影响该封（重判期间不得阻塞轮询）
            stats["unresolved"] = stats.get("unresolved", 0) + 1
            _log.error(
                f"Repool item failed | msg={(item.get('message_id') or '')[:50]}: "
                f"{type(e).__name__}: {e}"
            )
    if daily:
        _mark_daily_repool_done()
    _log.info(f"Repool done | {stats}")
    return stats


def repool_key(processor, message_id: str, row_key: str = "") -> dict:
    """单件重判（--pool retry 用）：只处理这一件，不看触发器/日期。"""
    stats = {"requested": False, "daily": False, "scanned": 0,
             "sent": 0, "closed": 0, "unresolved": 0, "inflight": 0}
    item = {
        "message_id": message_id, "row_key": row_key,
        "account": "", "folder": "", "uid": 0,
    }
    # 定位字段从 dedup 补全（重判取原文要靠它们）
    for it in list_unresolved(limit=int(REPOOL_BATCH_MAX)):
        if it.get("message_id") == message_id and (it.get("row_key") or "") == (row_key or ""):
            item.update(it)
            break
    stats["scanned"] = 1
    _repool_item(processor, item, stats)
    return stats


def pool_cli(pool_args, row_key: str = "", operator: str = "cli") -> int:
    """`--pool list|close|retry` 的唯一实现（G4 的人工出口）。返回进程退出码。"""
    action = (pool_args[0] if pool_args else "").strip().lower()
    if action == "list":
        items = list_unresolved(limit=int(REPOOL_BATCH_MAX))
        print(f"未发出池：{count_unresolved()} 件（本次列出 {len(items)} 件）")
        for it in items:
            print(
                f"  {it['message_id']} | row_key={it['row_key'] or '-'} | "
                f"{it['status']} | retry={it['retry_count']} | "
                f"last_try={it['last_try_at'] or '-'} | source={it['source'] or '-'}"
            )
        return 0

    if action in ("close", "retry"):
        if len(pool_args) < 2 or not pool_args[1]:
            print("用法: --pool close <message_id> [--row-key K] | "
                  "--pool retry <message_id> [--row-key K]")
            return 2
        message_id = pool_args[1]
        if action == "close":
            set_status(message_id, row_key, STATUS_SENT, source="manual",
                       close_reason="")
            print(f"已置 sent（source=manual）：{message_id} | row_key={row_key or '-'}")
            return 0
        # retry：closed → 人工 reopen（unresolved）→ 立即重判一次；sent 一律拒绝
        status = get_status(message_id, row_key)
        if status == STATUS_SENT:
            print(f"已发出，永不重发：{message_id} | row_key={row_key or '-'}")
            return 1
        if not dedup_reopen(message_id, row_key, operator):
            print(f"reopen 失败（键不存在）：{message_id} | row_key={row_key or '-'}")
            return 1
        print(f"已 reopen：{message_id} | row_key={row_key or '-'} → unresolved")
        # 任务38：CLI 也加守护超时，避免网络盘 close 挂死把命令行钉住。
        _safe_force_refresh()
        processor = new_processor(snapshot())
        stats = repool_key(processor, message_id, row_key)
        print(f"重判完成：{stats}")
        return 0

    print("用法: --pool list | --pool close <message_id> [--row-key K] | "
          "--pool retry <message_id> [--row-key K]")
    return 2


def _flush_expired_alarms() -> int:
    """D3：折叠窗口到期补发一条「共 N 次」—— 折叠**不是静默**。

    返回补发条数；单条失败只记日志，绝不打断 sweeper。
    """
    sent = 0
    try:
        expired = list_expired_alarms(int(ALARM_FOLD_SEC))
    except Exception as e:
        _log.error(f"alarm window list failed: {type(e).__name__}: {e}")
        return 0
    for st in expired:
        key = st.get("key") or ""
        count = int(st.get("count") or 0)
        if count > 1:
            try:
                get_notifier().notify(
                    "alarm", [OPS_OWNER_EMAIL],
                    "🚨 告警汇总（折叠窗口已到期）\n"
                    f"同一件事在折叠窗口内共发生 {count} 次｜key={key}",
                )
                sent += 1
            except Exception as e:
                _log.error(f"alarm window flush failed | key={key}: "
                           f"{type(e).__name__}: {e}")
        try:
            delete_alarm_state(key)
        except Exception as e:
            _log.error(f"alarm window cleanup failed | key={key}: "
                       f"{type(e).__name__}: {e}")
    return sent


# ---------------------------------------------------------------- 任务 33 / 需求1：到期告警
def has_successful_forward(message_id: str, row_key: Optional[str] = None) -> bool:
    """forward_log 是否已有该 msg_id（可限定 row_key）的「未退信」落账（唯一撤销凭据）。

    🔴 到期复查必须按 **row_key** 查：一封多行的邮件里某一行发出去，不代表其它
    失败行也成功了（否则会把真失败吞掉）。不传 row_key 的整封级查询只用于
    group-covered 组合邮件的撤销路径。
    查询异常按「没发过」处理：宁可到期多发一条，也不能因读不到库把真失败吞掉。
    """
    if not message_id:
        return False
    try:
        from mailbots_next.core.store import get_bot_config_connection

        conn = get_bot_config_connection()
        try:
            sql = ("SELECT 1 FROM forward_log WHERE message_id=? "
                   "AND COALESCE(bounced, 0) = 0")
            params: list = [message_id]
            if row_key is not None:
                sql += " AND COALESCE(row_key, '') = ?"
                params.append(row_key or "")
            return conn.execute(sql + " LIMIT 1", tuple(params)).fetchone() is not None
        finally:
            conn.close()
    except Exception as e:
        _log.warning(
            f"forward_log success lookup failed, treated as not-sent | "
            f"msg={message_id[:50]} | {type(e).__name__}: {e}"
        )
        return False


def flush_due_alarms(processor=None, grace_sec=None, limit: int = 200) -> dict:
    """扫描到期 pending 告警并发送。全进程只有主循环调用（禁止 poller 各自扫描）。

    顺序写死：CAS pending→due → CAS due→sending → 发送前复查 forward_log /
    error_queue → 才调 `_alarm_keyed`（既有 24h 折叠机制原样保留）→ sent/suppressed。
    复查命中成功：due→cancelled，不发（验收9 情形②）。
    """
    grace = int(ALARM_GRACE_SEC if grace_sec is None else grace_sec)
    p = processor if processor is not None else new_processor(snapshot())
    stats = {"scanned": 0, "sent": 0, "suppressed": 0, "cancelled": 0, "failed": 0}

    try:
        due_rows = mark_due_alarms(grace, limit)
    except Exception as e:
        _log.error(f"alarm due scan failed: {type(e).__name__}: {e}")
        return stats

    for state in due_rows:
        msg_id = state.get("msg_id") or ""
        row_key = state.get("row_key") or ""
        stats["scanned"] += 1
        if not claim_alarm_for_send(msg_id, row_key):
            continue  # 并发已被别的扫描线程抢走
        # 发送前复查（ds P0 / 验收9）：到期前 1 秒刚成功也必须撤销。
        if has_successful_forward(msg_id, row_key) or is_error_resolved(msg_id, row_key):
            cancel_alarm(msg_id, row_key, "due_recheck_success_or_resolved")
            stats["cancelled"] += 1
            _log.info(
                f"alarm_cancelled_on_recheck | msg_id={msg_id[:50]} | row_key={row_key} | "
                f"stage=due_recheck | snapshot_version={state.get('snapshot_version') or '-'}"
            )
            continue
        try:
            try:
                detail = json.loads(state.get("detail_json") or "{}").get("detail") or ""
            except Exception:
                detail = ""
            try:
                recipients = json.loads(state.get("recipients_json") or "[]")
            except Exception:
                recipients = []
            sent = p._alarm_keyed(
                f"alarm|{msg_id}|{row_key}", recipients,
                "🚨 报警通知\n" + detail,
                kind="alarm", detail=detail, code="route_fail",
            )
            final_status = "sent" if sent else "suppressed"
            finish_alarm(msg_id, row_key, final_status)
            stats[final_status] += 1
            _log.info(
                f"alarm_due_fired | msg_id={msg_id[:50]} | row_key={row_key} | "
                f"grace_sec={grace} | alarm_status={final_status} | "
                f"snapshot_version={state.get('snapshot_version') or '-'}"
            )
        except Exception as e:
            # 发送失败回退到 due，下一轮主循环再试；不能永久停在 sending。
            finish_alarm(msg_id, row_key, "due")
            stats["failed"] += 1
            _log.error(
                f"alarm due fire failed | msg={msg_id[:50]} | row_key={row_key}: "
                f"{type(e).__name__}: {e}"
            )
    return stats


def _bounce_poll_due(now: float, last_ts: float) -> bool:
    """距上次轮询是否已达 BOUNCE_POLL_SEC。纯函数，便于直测。"""
    return (now - last_ts) >= BOUNCE_POLL_SEC


def run_sweeper():
    from mailbots_next.config import SWEEP_INTERVAL_SEC
    # 发送后自检开关（默认 0）。从 settings 直接取，避免扩大 config/__init__ 的导出面。
    from mailbots_next.config.settings import SEND_CHECK_ENABLED

    global _last_bounce_poll_ts

    while not _shutdown_event.is_set():
        time.sleep(SWEEP_INTERVAL_SEC)
        if _shutdown_event.is_set():
            break

        # Bounce polling runs before sweep to re-queue NDRs in the same cycle.
        # F4: honor BOUNCE_POLL_SEC (default = SWEEP_INTERVAL_SEC, so no
        # behavior change; set larger to reduce load).
        if BOUNCE_MONITOR_ENABLED:
            now = time.monotonic()
            if _bounce_poll_due(now, _last_bounce_poll_ts):
                _last_bounce_poll_ts = now
                try:
                    poll_bounces()
                except Exception as e:
                    _log.error(f"bounce poll tick failed: {e}")

        sweep_once()

        # 任务 20 / D3：折叠窗口到期的告警补发一条「共 N 次」（折叠 ≠ 静默）。
        try:
            _flush_expired_alarms()
        except Exception as e:
            _log.error(f"alarm window flush tick failed: {type(e).__name__}: {e}")

        # 任务 20 / D2：未发出池重判。触发器只有两个（导入脏标记 / 每日一次），
        # repool_once 自己判；没触发时只读一个标记文件 + 一个日期文件，空转返回。
        try:
            repool_once()
        except Exception as e:
            _log.error(f"repool tick failed: {type(e).__name__}: {e}")

        # 发送后自检：与 sweep 同节奏（默认 300s），默认关闭。
        # 函数内 import 避免循环导入；单次异常绝不能把 sweeper 线程打死。
        if SEND_CHECK_ENABLED:
            try:
                from mailbots_next.core.send_check import run_once
                run_once()
            except Exception as e:
                _log.error(f"send_check tick failed: {e}")
            # 任务14：首判 NONE 冷却后复核一次（独立 try，不能挡住补发）。
            try:
                from mailbots_next.core.send_check import recheck_once
                recheck_once()
            except Exception as e:
                _log.error(f"send_check recheck tick failed: {e}")
            # 任务 22-E：补发是独立的一步，两个独立 try —— 自检抛异常也不能挡住补发。
            # 补发刻意嵌在 SEND_CHECK_ENABLED 内（NONE 由自检写入；历史行已由运维封口）。
            try:
                from mailbots_next.core.send_check import resend_once
                resend_once()
            except Exception as e:
                _log.error(f"send_check resend tick failed: {e}")


def flush_and_notify() -> bool:
    """09:00：冲平当日计数器，并落地成当日 digest 快照。

    任务 16：**不再发企微 digest**（原计数改由 12:30 那封每日邮件第四节承载）。
    `flush_counters()` 仍然要调用 —— 但计数器被清零，所以必须先把这一段落地，
    否则邮件 12:30 读到的是空的。

    返回值语义保留：True = 这一段有计数，False = 空。
    """
    counts = flush_counters()
    write_digest_snapshot(counts)
    if counts:
        _log.info(f"Daily counters flushed to digest snapshot for the 12:30 report: {counts}")
        return True
    return False


def _next_digest_time(now: datetime) -> datetime:
    """Next 09:00 digest run at or after `now`. Plain date arithmetic rolls
    over month ends correctly (replace(day=+1) would explode on 1/31)."""
    from mailbots_next.config import DIGEST_HOUR
    next_run = now.replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
    if next_run <= now:
        next_run = next_run + timedelta(days=1)
    return next_run


def run_digest():
    while not _shutdown_event.is_set():
        now = datetime.now()
        next_run = _next_digest_time(now)
        wait_secs = (next_run - now).total_seconds()
        if wait_secs > 86400:
            wait_secs = 86400

        for _ in range(int(wait_secs)):
            if _shutdown_event.is_set():
                break
            time.sleep(1)

        if _shutdown_event.is_set():
            break

        flush_and_notify()
        # 任务 20 / D2：每日一次重判也挂在 digest 线程（sweeper 里也有一处，幂等：
        # 由 repool_state.json 的日期去重，同一天只跑一次）。
        try:
            repool_once()
        except Exception as e:
            _log.error(f"daily repool failed: {type(e).__name__}: {e}")


# 归档核对删除的每日小时（洋定 12:00，与 09:00 的日报错开）。
ARCHIVE_PURGE_HOUR = 12


def _next_purge_time(now: datetime) -> datetime:
    """下一个 12:00（当天还没到就是今天，否则明天）。照 _next_digest_time 的算法。"""
    next_run = now.replace(hour=ARCHIVE_PURGE_HOUR, minute=0, second=0, microsecond=0)
    if next_run <= now:
        next_run = next_run + timedelta(days=1)
    return next_run


def run_archive_purge():
    """每天 12:00 的归档核对删除线程（结构照 run_digest）。

    删除不可逆，所以这条链路有**三道闸**（时间 / 副本 / 新鲜），缺一不删；
    任何异常只记日志，绝不把线程打死（明天还要跑）。
    """
    while not _shutdown_event.is_set():
        now = datetime.now()
        next_run = _next_purge_time(now)
        wait_secs = (next_run - now).total_seconds()
        if wait_secs > 86400:
            wait_secs = 86400

        for _ in range(int(wait_secs)):
            if _shutdown_event.is_set():
                break
            time.sleep(1)

        if _shutdown_event.is_set():
            break

        try:
            stats = archive.purge_verified()
            _log.info(f"Archive purge done: {stats}")
        except Exception as e:
            _log.error(f"Archive purge failed: {type(e).__name__}: {e}")


# 每日一封汇总邮件的发送时点（12:30 —— 12:00 归档核对跑完之后，数据才齐）。
# 常量在 config/settings.py（DAILY_REPORT_HOUR / DAILY_REPORT_MINUTE），此处不重复写死。


def _next_daily_report_time(now: datetime) -> datetime:
    """下一个 12:30（当天还没到就是今天，否则明天）。照 _next_digest_time 的算法。"""
    next_run = now.replace(hour=DAILY_REPORT_HOUR, minute=DAILY_REPORT_MINUTE,
                           second=0, microsecond=0)
    if next_run <= now:
        next_run = next_run + timedelta(days=1)
    return next_run


def run_daily_report():
    """每天 12:30 发**当天唯一那封**汇总邮件（任务 16 / 06_EMAIL-DESIGN.md）。

    「一天一封」由三层保证：① 本线程每天只触发一次；② 发送函数内部有 12:30
    时点闸；③ 发完写当日「已发」标记 —— 旧系统的 8:00 计划任务若还没改时点，
    撞上来也只会被这个标记挡掉，不会出现第二封。
    """
    from mailbots_next.core import daily_report

    while not _shutdown_event.is_set():
        now = datetime.now()
        next_run = _next_daily_report_time(now)
        wait_secs = (next_run - now).total_seconds()
        if wait_secs > 86400:
            wait_secs = 86400

        for _ in range(int(wait_secs)):
            if _shutdown_event.is_set():
                break
            time.sleep(1)

        if _shutdown_event.is_set():
            break

        mode = os.environ.get("MAILBOT_MODE", "test").lower()
        if mode != "live":
            _log.info("Daily report skipped (test mode): 不发真实邮件")
            continue
        try:
            res = daily_report.send_daily_report()
            _log.info(f"Daily report: {res.get('reason')} | {res.get('subject')}")
        except Exception as e:
            # 邮件发不出去绝不能把线程打死（明天还要跑）
            _log.error(f"Daily report failed: {type(e).__name__}: {e}")


def main():
    # Argparse first: MAILBOT_MODE must be set before any runtime is_live()
    # check below can observe it (import-time MODE constants stay frozen).
    parser = argparse.ArgumentParser(description="MailBot Next - Unified Email Pipeline")
    parser.add_argument("--live", action="store_true", help="Run in LIVE mode (default: test)")
    parser.add_argument("--poll-secs", type=int, default=0, help="Poll interval seconds (unique ingest mechanism, default INGEST_POLL_SEC=30)")
    parser.add_argument("--once", action="store_true", help="Single scan and exit")
    parser.add_argument("--errors", choices=["list", "retry", "resolve"], help="Error queue management")
    parser.add_argument("--error-id", type=int, help="Error ID for retry/resolve")
    # 任务 20 / G4：未发出池的人工入口（风格照 --errors）
    #   python serve.py --pool list
    #   python serve.py --pool close <message_id> [--row-key <row_key>]
    #   python serve.py --pool retry <message_id> [--row-key <row_key>]
    parser.add_argument("--pool", nargs="+", metavar="ACTION",
                        help="Pool ops: list | close <message_id> | retry <message_id>")
    parser.add_argument("--row-key", default="", help="Row key for --pool close/retry")
    # 任务 24：人工待处理队列（下游回复草单）。风格照 --errors / --pool。
    #   python -m mailbots_next.serve --manual list
    #   python -m mailbots_next.serve --manual resolve --manual-id 3
    parser.add_argument("--manual", choices=["list", "resolve"],
                        help="Manual draft-reply queue: list | resolve <id>")
    parser.add_argument("--manual-id", type=int, help="ID for --manual resolve")
    args = parser.parse_args()

    os.environ["MAILBOT_MODE"] = "live" if args.live else "test"

    mode = os.environ.get("MAILBOT_MODE", "test").lower()
    if mode not in ("test", "live"):
        print("ERROR: MAILBOT_MODE must be 'test' or 'live'")
        sys.exit(1)

    # Live mode guard: FORWARD_SINCE must be set to prevent historical mail forwarding
    if mode == "live":
        from mailbots_next.config import FORWARD_SINCE
        if not FORWARD_SINCE:
            raise SystemExit(
                "Refusing to start in live mode without FORWARD_SINCE: "
                "set FORWARD_SINCE=YYYY-MM-DD (e.g. the go-live date) so historical "
                "unread mail is not forwarded to customers."
            )

    _log.info(f"Starting MailBot Next in {mode.upper()} mode")

    # CLI 分支顺序：manual → pool → errors，互不嵌套。
    if args.manual:
        from mailbots_next.core.dedup import list_manual, resolve_manual
        if args.manual == "list":
            items = list_manual(100, status="pending")
            print(f"待人工处理：{len(items)} 条")
            for it in items:
                print(f"  #{it['id']} | {it['arrived_at']} | {it['subject'][:80]} | "
                      f"from={it['sender']} | {it['account']}/{it['folder']} uid={it['uid']} | "
                      f"code={it['code'] or '-'} box={it['box'] or '-'}")
        elif args.manual == "resolve":
            if not args.manual_id:
                print("用法: --manual resolve --manual-id <id>")
                return 2
            print("已标记已处理" if resolve_manual(args.manual_id)
                  else "未找到该 id")
        return 0

    if args.pool:
        return pool_cli(args.pool, row_key=args.row_key or "")

    if args.errors:
        from mailbots_next.core.dedup import get_pending_errors, get_manual_errors, mark_error_resolved
        if args.errors == "list":
            pending = get_pending_errors(100)
            manual = get_manual_errors(100)
            print(f"Pending: {len(pending)}, Manual: {len(manual)}")
            for e in pending + manual:
                print(f"  #{e['id']} [{e['status']}] {e['message_id'][:30]} {e['stage']} attempts={e['attempt_count']}")
        elif args.errors == "retry" and args.error_id:
            mark_error_resolved(args.error_id)
            print(f"Marked #{args.error_id} as resolved (retry)")
        elif args.errors == "resolve" and args.error_id:
            mark_error_resolved(args.error_id)
            print(f"Marked #{args.error_id} as resolved")
        return

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    config = snapshot()
    # 需求3：主 processor 与所有旁路 processor 共用同一个 provider。
    provider = get_records_provider()
    processor = MailProcessor(config, provider=provider)

    # 启动自检（只读）：company 收件人缺失则 ERROR（绝不在启动期写行）
    from mailbots_next.core.store import check_company_recipients_configured
    check_company_recipients_configured()

    # --once：顺序跑一轮就退出（部署自检；不 start 线程、不循环、不起 sweeper/digest）
    if args.once:
        from mailbots_next.config import INGEST_POLL_SEC as _DEF_POLL
        _once_secs = args.poll_secs if (args.poll_secs and args.poll_secs > 0) else _DEF_POLL
        poll_once(processor, poll_secs=max(1, _clamp_poll_secs(_once_secs, "--once")))
        _log.info("Once scan complete, exiting")
        return

    from mailbots_next.core.ingest import get_batcher
    from mailbots_next.config import INGEST_POLL_SEC as _DEF_POLL
    get_batcher().start()

    # --poll-secs 是唯一真值：已解析但从未使用过的参数现在真正接上
    poll_secs = args.poll_secs if (args.poll_secs and args.poll_secs > 0) else _DEF_POLL
    poll_secs = max(1, _clamp_poll_secs(poll_secs, "--poll-secs/INGEST_POLL_SEC"))
    start_pollers(processor, poll_secs=poll_secs)
    start_inbound_server()

    from mailbots_next.core import inbox_watch
    threading.Thread(target=inbox_watch.run_watch_loop,
                     args=(_shutdown_event,), daemon=True, name="watch-notice").start()

    sweeper_thread = threading.Thread(target=run_sweeper, daemon=True)
    sweeper_thread.start()

    digest_thread = threading.Thread(target=run_digest, daemon=True)
    digest_thread.start()

    # 阶段三：专列聚合。建表 + 启动恢复（pending 与崩在 flush 中途的 flushing 都要救），
    # 然后起独立线程按 10 秒节奏扫到期批次。
    from mailbots_next.core import aggregate
    aggregate.init_release_tables()
    # 任务 12：archive_log（与 release_batch 同库 dedup.db）。启动期执行，不可抛异常。
    archive.init_table()
    try:
        _recovery = aggregate.flush_due_on_startup()
        _log.info(f"Release aggregate startup recovery: {_recovery}")
    except Exception as e:
        # 恢复失败不能拦住收信主链路
        _log.error(f"Release aggregate startup recovery failed: {type(e).__name__}: {e}")

    aggregator_thread = threading.Thread(target=aggregate.run_aggregator, daemon=True)
    aggregator_thread.start()

    # 任务 12：每天 12:00 核对副本确实存在后，才删源邮件（当天复制、次日再删）
    purge_thread = threading.Thread(target=run_archive_purge, daemon=True)
    purge_thread.start()

    # 任务 16：每天 12:30 发唯一那封汇总邮件（12:00 归档线程之后才起算，数据才齐）
    daily_report_thread = threading.Thread(target=run_daily_report, daemon=True)
    daily_report_thread.start()

    # 任务 33：主循环单线程负责两件事
    #   ① 每 SNAPSHOT_REFRESH_SEC 刷新共享 records 快照（默认 60s，硬上限 300s）；
    #   ② 每 min(60, ALARM_GRACE_SEC/3) 秒扫一次到期告警（默认 60s ⇒ 到期到发出 ≤90s）。
    # 12 条 poller 线程只 current() 读快照、不 reload、不各自扫告警。
    _last_alarm_flush = time.monotonic()
    try:
        while not _shutdown_event.is_set():
            time.sleep(1)
            now_ts = time.monotonic()
            try:
                if provider.refresh_if_due(now_ts):
                    _log.info(f"Records snapshot refreshed | version={provider.version} | "
                              f"refresh_sec={provider.refresh_sec}")
            except Exception as e:
                _log.error(f"records snapshot refresh failed: {type(e).__name__}: {e}")
            if now_ts - _last_alarm_flush >= ALARM_FLUSH_SEC:
                _last_alarm_flush = now_ts
                try:
                    flushed = flush_due_alarms(processor)
                    if flushed.get("scanned"):
                        _log.info(f"Alarm due flush | {flushed}")
                except Exception as e:
                    _log.error(f"alarm due flush tick failed: {type(e).__name__}: {e}")
    except KeyboardInterrupt:
        pass

    _log.info("Shutting down...")
    stop_pollers()
    stop_inbound_server()
    from mailbots_next.core.ingest import get_batcher
    get_batcher().stop()
    _log.info("Shutdown complete")


if __name__ == "__main__":
    # --pool 的退出码要能被 shell 看见（sent 件拒绝 retry ⇒ 1）；其它入口 main() 返回 None。
    sys.exit(main())