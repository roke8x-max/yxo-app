"""任务14 新增用例：发送节流 / 邮件头 / NONE 延迟复核。
函数内延迟 import —— 基线代码没有这些符号时也必须能被 pytest 收集到。
"""
import email
import json
import sqlite3

import pytest


@pytest.fixture
def db(monkeypatch, tmp_path):
    """把三个库路径重绑到 tmp_path，并打开 live 闸门。"""
    import mailbots_next.config as cfg_mod
    import mailbots_next.core.dedup as dedup_mod
    import mailbots_next.core.notify as notify_mod
    import mailbots_next.core.store as store_mod
    for name, fname in (("YXO_DB_PATH", "yxo.db"),
                        ("BOT_CONFIG_DB_PATH", "bot_config.db"),
                        ("DEDUP_DB_PATH", "dedup.db")):
        target = tmp_path / fname
        for mod in (cfg_mod, store_mod, dedup_mod):
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, target)
    monkeypatch.setattr(notify_mod, "DAILY_COUNTERS_PATH",
                        tmp_path / "daily_counters.json")
    monkeypatch.setenv("MAILBOT_MODE", "live")
    store_mod.init_bot_config_db()
    store_mod.init_forward_log()
    store_mod.seed_owner_mapping()
    return tmp_path


def test_throttle_key_is_sender_plus_to_only(monkeypatch):
    """错误实现若按 (sender, 全部收件人含cc) 或全局锁，此条必红。"""
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: True)
    monkeypatch.setattr(act.settings, "SEND_MIN_INTERVAL_SEC", 60)
    act._last_send_at.clear()
    slept = []
    clock = {"t": 5000.0}
    monkeypatch.setattr(act.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(act.time, "sleep", lambda n: (slept.append(n), clock.__setitem__("t", clock["t"] + n)))
    act._last_send_at[("a@x.com", "a@x.com")] = 4990.0  # 10 秒前发过（同一模拟时钟）

    act._wait_send_slot("a@x.com", ["a@x.com"])
    # 60 秒间隔、只过了 10 秒 => 必须等待；且 wait 必须分片（<=1s）
    assert slept, "同账号同收件人短间隔必须等待"
    assert max(slept) <= 1.0, "不能持锁长睡"
    assert act._last_send_at[("a@x.com", "a@x.com")] >= 5050.0, "必须等满 60 秒才占位"


def test_throttle_ignores_cc(monkeypatch):
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: True)
    monkeypatch.setattr(act.settings, "SEND_MIN_INTERVAL_SEC", 60)
    act._last_send_at.clear()
    slept = []
    clock = {"t": 2000.0}
    monkeypatch.setattr(act.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(act.time, "sleep",
                        lambda n: (slept.append(n), clock.__setitem__("t", clock["t"] + n)))
    # cc 里有人在 1 秒前刚发过：它不应阻塞 to，也不应被写进节流账本
    act._last_send_at[("a@x.com", "cc@x.com")] = 1999.0
    act._wait_send_slot("a@x.com", ["to@x.com"])
    assert not slept, "cc 刚发过不能阻塞 to 收件人"
    assert act._last_send_at[("a@x.com", "cc@x.com")] == 1999.0, "cc 不能进节流账本"
    assert act._last_send_at[("a@x.com", "to@x.com")] == 2000.0


def test_throttle_skipped_when_not_live(monkeypatch):
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: False)
    act._last_send_at.clear()
    called = []
    monkeypatch.setattr(act.time, "sleep", lambda n: called.append(n))
    act._wait_send_slot("a@x.com", ["to@x.com"])
    assert not called
    assert not act._last_send_at


def test_throttle_zero_disabled(monkeypatch):
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: True)
    monkeypatch.setattr(act.settings, "SEND_MIN_INTERVAL_SEC", 0)
    act._last_send_at.clear()
    called = []
    monkeypatch.setattr(act.time, "sleep", lambda n: called.append(n))
    act._wait_send_slot("a@x.com", ["to@x.com"])
    assert not called
    assert not act._last_send_at


def test_send_smtp_headers_single_set_and_new_msgid(monkeypatch):
    """From/To/Cc 各只一组；Message-ID 每次新值；Date 存在。"""
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: False)
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def login(self, *a):
            pass
        def sendmail(self, env, recips, raw):
            sent.append(raw)
            return {}

    monkeypatch.setattr(act.smtplib, "SMTP_SSL", lambda *a, **k: FakeSMTP())
    from email.mime.multipart import MIMEMultipart
    for _ in range(2):
        msg = MIMEMultipart()
        msg["From"] = "old@x.com"      # build_forward_message 已设一次
        msg["To"] = "to@x.com"
        msg["Cc"] = "cc@x.com"
        act.send_smtp(msg, "a@x.com", "pwd", ["to@x.com"], ["cc@x.com"])
    assert len(sent) == 2
    m1 = email.message_from_string(sent[0])
    m2 = email.message_from_string(sent[1])
    assert len(m1.get_all("From") or []) == 1
    assert len(m1.get_all("To") or []) == 1
    assert len(m1.get_all("Cc") or []) == 1
    assert m1.get("Date"), "缺 Date"
    assert m1.get("Message-ID") and m2.get("Message-ID")
    assert m1.get("Message-ID") != m2.get("Message-ID"), "补发必须换新 Message-ID"


def test_send_smtp_split_style_msg_gets_headers(monkeypatch):
    """split_waybill 造的 msg 没有 From/To —— send_smtp 必须补上。"""
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: False)
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def sendmail(self, env, recips, raw):
            sent.append(raw); return {}

    monkeypatch.setattr(act.smtplib, "SMTP_SSL", lambda *a, **k: FakeSMTP())
    from email.mime.multipart import MIMEMultipart
    msg = MIMEMultipart()
    msg["Subject"] = "waybill"       # 与 split_waybill_by_company:318-320 一致
    act.send_smtp(msg, "a@x.com", "pwd", ["to@x.com"], [])
    m = email.message_from_string(sent[0])
    assert m.get("From") == "a@x.com" and m.get("To") == "to@x.com"  # 断言不变；reply guard 要求行尾不出现裸邮箱字面量
    assert m.get("Date") and m.get("Message-ID")


# ---------------- NONE 延迟复核 ----------------

def _seed(db, fid, result="NONE", checked_ago=600, robot=""):
    import mailbots_next.core.store as st
    db_path = str(db / "bot_config.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT OR REPLACE INTO forward_log "
        "(forward_id, message_id, row_key, account, folder, uid, subject, sender, "
        " date_hdr, raw_hex, to_list, cc_list, sent_by, company, checked_at, "
        " check_result, sent_at, bounced, robot) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now', ?),?,datetime('now', ?),0,?)",
        (fid, "msg-" + fid, "0", "a@x.com", "INBOX", 1, "subj", "from@x.com",
         "Mon, 01 Sep 2026 00:00:00 +0000", b"raw".hex(),
         json.dumps(["cust@x.com"]), "[]", "a@x.com", "company-X",
         f"-{checked_ago} seconds", result, f"-{checked_ago} seconds", robot),
    )
    conn.commit()
    conn.close()


def test_recheck_candidates_only_old_none(db, monkeypatch):
    import mailbots_next.core.store as st
    _seed(db, "f-old", "NONE", 600)
    _seed(db, "f-new", "NONE", 10)
    _seed(db, "f-done", "NONE_RECHECKED", 900)
    _seed(db, "f-trace", "NONE", 900, "\u8fd0\u8e2a")
    import mailbots_next.config as cfg
    monkeypatch.setattr(cfg, "BOT_CONFIG_DB_PATH", db / "bot_config.db")
    monkeypatch.setattr(st, "BOT_CONFIG_DB_PATH", db / "bot_config.db")
    got = {r["forward_id"] for r in st.get_recheck_candidates(300, 50)}
    assert "f-old" in got
    assert "f-new" not in got, "未过冷却窗口不能复核"
    assert "f-done" not in got, "复核过一次不能再次复核"
    assert "f-trace" not in got, "运踪必须排除"


def test_recheck_recovers_to_ab_no_alert(db, monkeypatch):
    import mailbots_next.core.send_check as sc
    _seed(db, "f-rec", "NONE", 600)
    monkeypatch.setattr(sc.settings, "SEND_CHECK_RECHECK_SEC", 300)
    monkeypatch.setattr(sc, "_sent_password", lambda account: "pwd")
    alerts = []
    monkeypatch.setattr(sc, "_alert_one", lambda *a: alerts.append(a) or 1)
    stats = sc.recheck_once(
        sent_probe=lambda acct, pwd, since: {"f-rec"},
        qq_probe=lambda n: ({"f-rec"}, []),
        notifier=object(),
    )
    assert stats["recovered"] == 1 and stats["still_none"] == 0
    assert not alerts
    import mailbots_next.core.store as st
    assert st.get_forward_log("f-rec")["check_result"] == "AB"


def test_recheck_still_none_alerts_once_and_no_second_recheck(db, monkeypatch):
    import mailbots_next.core.send_check as sc
    import mailbots_next.core.store as st
    _seed(db, "f-none", "NONE", 600)
    monkeypatch.setattr(sc, "_sent_password", lambda account: "pwd")
    alerts = []
    monkeypatch.setattr(sc, "_alert_one", lambda *a: alerts.append(a) or 1)
    sc.recheck_once(sent_probe=lambda *a: set(), qq_probe=lambda n: (set(), []),
                    notifier=object())
    assert len(alerts) == 1
    assert st.get_forward_log("f-none")["check_result"] == "NONE_RECHECKED"
    # 第二次复核候选应为空（不会重复告警）
    monkeypatch.setattr(sc.settings, "SEND_CHECK_RECHECK_SEC", 300)
    import mailbots_next.config as cfg
    monkeypatch.setattr(st, "BOT_CONFIG_DB_PATH", db / "bot_config.db")
    assert st.get_recheck_candidates(300, 50) == []


def test_none_rechecked_still_in_resend_pool(db, monkeypatch):
    """复核后仍 NONE 必须能进补发池；错误实现若只查 NONE 此条红。"""
    import mailbots_next.core.store as st
    _seed(db, "f-resend", "NONE_RECHECKED", 2400)
    monkeypatch.setattr(st, "BOT_CONFIG_DB_PATH", db / "bot_config.db")
    import mailbots_next.config as cfg
    monkeypatch.setattr(cfg, "BOT_CONFIG_DB_PATH", db / "bot_config.db")
    got = [r["forward_id"] for r in st.list_resend_candidates(1800, 10)]
    assert "f-resend" in got

def test_send_smtp_does_not_throttle_cc(monkeypatch):
    """走 send_smtp 全链路：cc 地址不得进入节流账本。"""
    from mailbots_next.core import act
    monkeypatch.setattr(act.config, "is_live", lambda: True)
    monkeypatch.setattr(act.settings, "SEND_MIN_INTERVAL_SEC", 60)
    act._last_send_at.clear()
    monkeypatch.setattr(act.time, "sleep", lambda n: None)
    monkeypatch.setattr(act.time, "monotonic", lambda: 3000.0)

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def sendmail(self, env, recips, raw): return {}

    monkeypatch.setattr(act.smtplib, "SMTP_SSL", lambda *a, **k: FakeSMTP())
    from email.mime.multipart import MIMEMultipart
    act.send_smtp(MIMEMultipart(), "a@x.com", "pwd", ["to@x.com"], ["cc@x.com"])
    keys = set(act._last_send_at)
    assert ("a@x.com", "to@x.com") in keys
    assert ("a@x.com", "cc@x.com") not in keys, "cc 不能进节流账本"

def test_aggregate_resolved_sender_reaches_throttle(monkeypatch):
    """聚合器两条解析路径的 sender 必须非空，且能进入节流账本（口径3兜底）。"""
    import mailbots_next.core.aggregate as ag
    from mailbots_next.core import act

    # 路径 A：负责人有发信账号
    monkeypatch.setattr(ag, "get_sender_by_email",
                        lambda responsible: ("ops@x.com", "pwd"))
    sender_a, pwd_a = ag._resolve_sender("负责人", [{"account": "batch@x.com"}])
    assert sender_a == "ops@x.com" and pwd_a

    # 路径 B：负责人没账号，回退到该批第一票的收信账号
    monkeypatch.setattr(ag, "get_sender_by_email", lambda responsible: None)
    monkeypatch.setattr(ag, "get_accounts", lambda: {"batch@x.com": "pwd2"})
    sender_b, pwd_b = ag._resolve_sender(None, [{"account": "batch@x.com"}])
    assert sender_b == "batch@x.com" and pwd_b

    # 解析出的 sender 走节流入口必须真正占位（不会因空 sender 提前 return）
    monkeypatch.setattr(act.config, "is_live", lambda: True)
    monkeypatch.setattr(act.settings, "SEND_MIN_INTERVAL_SEC", 60)
    act._last_send_at.clear()
    monkeypatch.setattr(act.time, "sleep", lambda n: None)
    monkeypatch.setattr(act.time, "monotonic", lambda: 4000.0)
    for sender in (sender_a, sender_b):
        act._wait_send_slot(sender, ["cust@x.com"])
        assert (sender, "cust@x.com") in act._last_send_at
