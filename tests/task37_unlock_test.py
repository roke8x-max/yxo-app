#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 37：后台账号解锁（按用户名清全部 IP + 重置密码顺带解锁）。

命名刻意用 `*_test.py`：仓库 .gitignore 屏蔽了 `test_*.py`，
`*_test.py` 仍被 pytest 默认发现且不会被忽略。
"""
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

ADMIN = "t_admin"
MGR = "t_mgr"
PW = {ADMIN: "TestAa123456", MGR: "TestBb123456"}
NEW_PW = "ResetAa123456"
LOCK_UNTIL_MINUTES = 15


@pytest.fixture()
def client(tmp_path, monkeypatch):
    return _make_client(tmp_path, monkeypatch, auth_enabled=True)


@pytest.fixture()
def shadow_client(tmp_path, monkeypatch):
    return _make_client(tmp_path, monkeypatch, auth_enabled=False)


def _make_client(tmp_path, monkeypatch, auth_enabled):
    monkeypatch.setattr(config, "AUTH_DB_PATH", str(tmp_path / "auth.db"))
    monkeypatch.setattr(config, "AUTH_ENABLED", auth_enabled, raising=False)
    import app as appmod                    # 延迟导入：门禁每次请求都动态读 config.AUTH_DB_PATH
    monkeypatch.setattr(appmod, "DB", str(tmp_path / "yxo.db"))
    from auth import schema, service
    schema.init_db(strict=False)
    service.create_user(ADMIN, PW[ADMIN], role="admin", scope_type="all")
    service.create_user(MGR, PW[MGR], role="hanwenhao", scope_type="all")
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


def _csrf(c):
    r = c.get("/api/csrf")
    assert r.status_code == 200
    return r.get_json()["csrf_token"]


def _login(c, username, password, ip=None):
    kw = {}
    if ip is not None:
        kw["environ_overrides"] = {"REMOTE_ADDR": ip}
    return c.post("/api/login",
                  data=json.dumps({"username": username, "password": password}),
                  content_type="application/json",
                  headers={"X-CSRF-Token": _csrf(c)}, **kw)


def _authed(c, username):
    r = _login(c, username, PW[username])
    assert r.status_code == 200, r.get_data(as_text=True)
    return _csrf(c)


def _admin_post(c, path, body):
    return c.post(path, json=body, headers={"X-CSRF-Token": _csrf(c)})


def _lock(username, ip):
    """直接造一条未到期的锁定记录，避免每条用例等 5×0.3 秒的登录失败延迟。"""
    from auth import dao
    until = (datetime.now() + timedelta(minutes=LOCK_UNTIL_MINUTES)).isoformat(
        timespec="seconds")
    dao.save_attempt(username, ip, config.AUTH_MAX_FAILS, until)


# ---------------- T1–T5：恰好 5 条 ----------------

def test_unlock_clears_all_ips(client):
    """T1：按用户名一次解锁，同一用户的全部 IP 锁定都清掉。"""
    c = client
    _authed(c, ADMIN)
    ips = ("1.1.1.1", "2.2.2.2")
    for ip in ips:
        _lock(MGR, ip)
    from auth import dao, service
    assert all(service.is_locked(MGR, ip) for ip in ips)  # 前置：两 IP 确实都锁着

    r = _admin_post(c, "/api/admin/users/unlock", {"username": MGR})
    assert r.status_code == 200, r.get_data(as_text=True)
    j = r.get_json()
    assert j["ok"] is True and j["username"] == MGR
    assert all(not service.is_locked(MGR, ip) for ip in ips), "另一个 IP 仍锁"
    assert all(dao.get_attempt(MGR, ip) is None for ip in ips), "解锁后仍有残留记录"


def test_non_admin_unlock_403(client):
    """T2：无 user:manage 权限的普通用户调 unlock → 403。"""
    c = client
    _authed(c, MGR)
    r = _admin_post(c, "/api/admin/users/unlock", {"username": MGR})
    assert r.status_code == 403


def test_shadow_unlock_403(shadow_client):
    """T3：影子期（AUTH_ENABLED=False）调 unlock → 403。"""
    c = shadow_client
    r = c.post("/api/admin/users/unlock", json={"username": MGR})
    assert r.status_code == 403


def test_unlock_unknown_user_404(client):
    """T4：目标用户不存在 → 404。"""
    c = client
    _authed(c, ADMIN)
    r = _admin_post(c, "/api/admin/users/unlock", {"username": "nobody"})
    assert r.status_code == 404
    assert r.get_json()["error"] == "HTTP_404"


def test_reset_password_also_unlocks(client):
    """T5：重置密码顺带解锁，且新密码可正常登录。"""
    c = client
    _authed(c, ADMIN)
    ip = "127.0.0.1"
    _lock(MGR, ip)
    from auth import service
    assert service.is_locked(MGR, ip)  # 前置：确实锁着

    r = _admin_post(c, "/api/admin/users/reset_password",
                    {"username": MGR, "password": NEW_PW})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert not service.is_locked(MGR, ip), "重置密码后仍被锁"
    assert _login(c, MGR, NEW_PW).status_code == 200
