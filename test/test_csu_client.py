"""智慧学工客户端的 Cookie 和出口切换。"""
from __future__ import annotations

import pytest
import requests

from app import config as cfg
from app.csu.zhxg import ZhxgClient, load_cookies, new_session
from app.errors import ExitUnreachableError


def test_cookie_roundtrip():
    client = ZhxgClient()
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/authserver")
    client.session.cookies.set("JSESSIONID", "abc", domain="zhxg.csu.edu.cn", path="/")

    raw = client.cookies_json()
    restored = ZhxgClient(cookies=raw)
    assert restored.session.cookies.get("CASTGC", domain="ca.csu.edu.cn") == "TGT-1234"
    assert restored.session.cookies.get("JSESSIONID", domain="zhxg.csu.edu.cn") == "abc"


def test_cookie_domains_do_not_leak():
    client = ZhxgClient()
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/")
    restored = ZhxgClient(cookies=client.cookies_json())
    prepared = restored.session.prepare_request(__import__("requests").Request("GET", "https://zhxg.csu.edu.cn/"))
    assert "CASTGC" not in restored.session.cookies.get_dict(domain="zhxg.csu.edu.cn")
    assert prepared.headers.get("cookie", "").find("CASTGC") == -1


def test_invalid_cookie_data_is_ignored():
    session = __import__("requests").Session()
    load_cookies(session, '{"CASTGC": "x"}')
    assert session.cookies.get("CASTGC") is None
    load_cookies(session, "not json")
    assert session.cookies.get("CASTGC") is None


def test_submit_dk_includes_punch_nonce_protocol_fields():
    client = ZhxgClient()
    captured = {}

    def fake_post(path, payload):
        captured["path"] = path
        captured["payload"] = payload
        return {"code": "200", "data": None}

    client.post = fake_post
    client.submit_dk(
        jd=112.933675,
        wd=28.159553,
        dkbc="校内住宿打卡",
        dkdz="升华28栋南",
        dk_nonce="nonce-123",
        dwsj=1798555260000,
    )

    assert captured["path"] == "/qxj-padkglxx/xspadk"
    payload = captured["payload"]
    assert payload["jd"] == 112.933675
    assert payload["wd"] == 28.159553
    assert payload["dkbc"] == "校内住宿打卡"
    assert payload["dkNonce"] == "nonce-123"
    assert payload["dwsj"] == 1798555260000
    # 对齐官方 H5 的其余上报字段，缺省会触发「请刷新页面后重新打卡」。
    for key in ("dksf", "dkcs", "accuracy", "dwly", "wxCode", "sfwcdk"):
        assert key in payload
    assert payload["dwly"] == "navigator"


def test_switch_exit_preserves_cookies_and_rebuilds_proxies(monkeypatch):
    client = ZhxgClient()
    original = client.session
    client.session.cookies.set("CASTGC", "TGT-1234", domain="ca.csu.edu.cn", path="/authserver")
    monkeypatch.setattr("app.exits.current", lambda: "http://fallback:1091")

    client.switch_exit("http://fallback:1091")

    assert client.session is not original
    assert client.exit == "http://fallback:1091"
    assert client.session.proxies == {
        "http": "http://fallback:1091", "https": "http://fallback:1091",
    }
    assert client.session.cookies.get("CASTGC", domain="ca.csu.edu.cn") == "TGT-1234"


@pytest.mark.parametrize("stage", ["cas", "token", "business"])
def test_connection_failure_on_proxy_exit_cools_it_down(monkeypatch, stage):
    from app import exits

    monkeypatch.setattr(cfg, "config", cfg.config.model_copy(
        update={"outbound_proxies": ("http://127.0.0.1:1092",)}))
    exits.reset()
    client = ZhxgClient()
    error = requests.exceptions.ConnectionError("connection reset: /cas?ticket=private-ticket&token=private-token")
    events = []
    monkeypatch.setattr(exits, "log_event", lambda event, **fields: events.append((event, fields)))

    def disconnect(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(client.session, "request", disconnect)
    operations = {
        "cas": lambda: client.login("test-student", "test-password"),
        "token": lambda: client._exchange_callback("var uid = 'test-student';"),
        "business": client.dk_status,
    }
    with pytest.raises(ExitUnreachableError) as caught:
        operations[stage]()

    assert caught.value.__cause__ is error
    assert exits.summary() == {"healthy": 0, "total": 1}
    assert exits.current() == "http://127.0.0.1:1092"
    assert [event for event, _fields in events] == ["exit.unreachable"]
    for secret in ("private-ticket", "private-token"):
        assert secret not in str(caught.value)
        assert secret not in str(events)


def test_missing_proxy_prevents_session_creation(monkeypatch):
    from app import exits
    from app.errors import AppError

    monkeypatch.setattr(cfg, "config", cfg.config.model_copy(update={"outbound_proxies": ()}))
    exits.reset()
    with pytest.raises(AppError, match="未配置校园网代理"):
        ZhxgClient()
    with pytest.raises(ExitUnreachableError):
        new_session("")


def test_session_uses_configured_proxy_despite_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://untrusted:9999")
    monkeypatch.setenv("NO_PROXY", "*")
    session = new_session("http://127.0.0.1:1091")
    settings = session.merge_environment_settings("https://ca.csu.edu.cn/", {}, False, True, None)
    assert session.trust_env is False
    assert settings["proxies"] == {
        "http": "http://127.0.0.1:1091", "https": "http://127.0.0.1:1091",
    }
