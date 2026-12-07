"""任务 39：MBN_TYPE_*_ENABLED 覆盖默认值（含非法值回落反证）。"""


def _apply():
    from mailbots_next.config.types import _apply_type_enabled_env
    return _apply_type_enabled_env


def _routes():
    from mailbots_next.config.types import EmailType
    return [
        {"type": EmailType.RELEASE, "enabled": False, "priority": 6, "match": {}},
        {"type": EmailType.WAYBILL, "enabled": True, "priority": 10, "match": {}},
        {"type": EmailType.DRAFT, "enabled": True, "priority": 50, "match": {}},
        {"type": EmailType.DRAFT, "enabled": True, "priority": 60, "match": {}},
    ]


def test_no_env_keeps_defaults(monkeypatch):
    for name in ("MBN_TYPE_RELEASE_ENABLED", "MBN_TYPE_WAYBILL_ENABLED", "MBN_TYPE_DRAFT_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    out = _apply()(_routes())
    assert [r["enabled"] for r in out] == [False, True, True, True]


def test_enable_three_types(monkeypatch):
    monkeypatch.setenv("MBN_TYPE_RELEASE_ENABLED", "1")
    monkeypatch.setenv("MBN_TYPE_RELEASE_CANCEL_ENABLED", "1")
    monkeypatch.setenv("MBN_TYPE_RETBOX_ENABLED", "1")
    from mailbots_next.config.types import EmailType
    routes = _routes() + [
        {"type": EmailType.RELEASE_CANCEL, "enabled": False, "priority": 5, "match": {}},
        {"type": EmailType.RETBOX, "enabled": False, "priority": 7, "match": {}},
    ]
    out = _apply()(routes)
    assert out[0]["enabled"] is True
    assert out[4]["enabled"] is True
    assert out[5]["enabled"] is True


def test_disable_dsk(monkeypatch):
    monkeypatch.setenv("MBN_TYPE_DSK_ENABLED", "0")
    from mailbots_next.config.types import EmailType
    out = _apply()([{"type": EmailType.DSK, "enabled": True, "priority": 30, "match": {}}])
    assert out[0]["enabled"] is False


def test_draft_two_rules_share_one_switch(monkeypatch):
    monkeypatch.setenv("MBN_TYPE_DRAFT_ENABLED", "Off")
    out = _apply()(_routes())
    assert out[2]["enabled"] is False
    assert out[3]["enabled"] is False


def test_case_and_space_insensitive(monkeypatch):
    monkeypatch.setenv("MBN_TYPE_WAYBILL_ENABLED", "  TRUE  ")
    monkeypatch.setenv("MBN_TYPE_RELEASE_ENABLED", "YeS")
    out = _apply()(_routes())
    assert out[1]["enabled"] is True
    assert out[0]["enabled"] is True


def test_empty_value_keeps_default(monkeypatch):
    monkeypatch.setenv("MBN_TYPE_WAYBILL_ENABLED", "")
    monkeypatch.setenv("MBN_TYPE_RELEASE_ENABLED", "   ")
    out = _apply()(_routes())
    assert out[1]["enabled"] is True
    assert out[0]["enabled"] is False


def test_invalid_value_falls_back_to_source_default(monkeypatch):
    """🔴 反证：写成 `raw.lower() in ("1","true","yes","on")` 会把 waybill 变 False，本条必红。"""
    monkeypatch.setenv("MBN_TYPE_WAYBILL_ENABLED", "garbage")
    monkeypatch.setenv("MBN_TYPE_RELEASE_ENABLED", "garbage")
    out = _apply()(_routes())
    assert out[1]["enabled"] is True    # 默认 True 的类型，非法 env 后仍须 True
    assert out[0]["enabled"] is False   # 默认 False 的类型，非法 env 后仍须 False


def test_source_defaults_untouched_without_env(monkeypatch):
    for name in (
        "MBN_TYPE_WAYBILL_ENABLED", "MBN_TYPE_ATB_ENABLED", "MBN_TYPE_DSK_ENABLED",
        "MBN_TYPE_TRACING_ENABLED", "MBN_TYPE_DRAFT_ENABLED", "MBN_TYPE_RELEASE_ENABLED",
        "MBN_TYPE_RELEASE_CANCEL_ENABLED", "MBN_TYPE_RETBOX_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    from mailbots_next.config.types import TYPE_ROUTES
    assert len(TYPE_ROUTES) == 9
    assert [r["enabled"] for r in TYPE_ROUTES[:8]] == [False, False, False, True, True, True, True, True]
    assert TYPE_ROUTES[-1]["enabled"] is True
