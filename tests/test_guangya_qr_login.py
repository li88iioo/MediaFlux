"""设备授权的真实 SDK 设备身份、Web 会话和持久化边界；只替换云端响应。"""
import base64
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from time import time
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from guangyaclient import GuangyaClient as Raw

from app.clients.guangya import GuangYaClient, read_guangya_credential_generation
from app.config import web_credentials
from app.main import create_app
from app.modules import guangya_login as login
from tests.support import initialized_web_runtime


def _reply(data, status=200):
    return httpx.Response(status, json=data, request=httpx.Request("POST", "https://example.invalid"))


_CODE = {
    "verification_uri_complete": "https://www.guangyapan.com/verify?user_code=secret-user-code",
    "device_code": "secret-device", "expires_in": 120, "interval": 2,
}
_GRANT = {"access_token": "secret-access", "refresh_token": "secret-refresh", "expires_in": 3600}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    path = tmp_path / "guangya_token.json"
    path.write_text('{"access_token":"original"}', encoding="utf-8")

    class Client(GuangYaClient):
        def __init__(self):
            super().__init__(token_file=path)

    clock = Mock(return_value=10)
    post = Mock(return_value=_reply(_CODE))
    clear = Mock()
    files = Mock(return_value={"files": []})
    monkeypatch.setattr(login, "_attempts", {})
    monkeypatch.setattr(login, "monotonic", clock)
    monkeypatch.setattr(login, "GuangYaClient", Client)
    monkeypatch.setattr(login, "read_guangya_credential_generation", lambda: read_guangya_credential_generation(path))
    monkeypatch.setattr(login, "clear_signed_url_caches", clear)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr("guangyaclient.client.post", post)
    monkeypatch.setattr(Raw, "fs_files", files)
    return path, clock, post, clear, files


def _poll(ticket, owner="web:test", authorized=lambda: True):
    return login.poll(owner, ticket.login_id, authorized=authorized)["status"]


@pytest.fixture
def web():
    with initialized_web_runtime():
        app = create_app()

        def browser():
            client = TestClient(app)
            username, password = web_credentials()
            def token(url):
                return re.findall(r'name="csrf_token" (?:content|value)="([^"]+)"', client.get(url).text)[0]
            response = client.post("/login", data={
                "csrf_token": token("/login"), "username": username, "password": password,
            }, follow_redirects=False)
            assert response.status_code == 302
            client.headers["X-CSRF-Token"] = token("/guangya")
            return client

        yield app, browser


def test_logout_invalidates_browser_poll_already_in_flight(flow, web):
    path, clock, post, clear, files = flow
    app, browser = web
    original = browser()
    tab = TestClient(app, cookies=original.cookies, headers={"X-CSRF-Token": original.headers["X-CSRF-Token"]})
    issued = original.post("/api/guangya/qr/start", json={}).json()
    clock.return_value += 2
    post.return_value = _reply(_GRANT)

    def logout(**kwargs):
        assert tab.post("/logout", follow_redirects=False).status_code == 302
        return {"files": []}

    files.side_effect = logout
    result = original.post("/api/guangya/qr/poll", json={"login_id": issued["login_id"]})
    assert result.json()["status"] == "stale"
    files.assert_called_once()
    assert json.loads(path.read_text()) == {"access_token": "original"}
    clear.assert_not_called()


def test_web_grant_binds_browser_and_persists_only_after_confirmed_read(flow, web):
    path, clock, post, clear, files = flow
    app, browser = web
    prefix = "/api/guangya/qr/"
    first, other = browser(), browser()
    assert TestClient(app).post(prefix + "start", json={}).status_code in (401, 403)
    assert first.post(prefix + "start", headers={"X-CSRF-Token": "invalid"}).status_code == 403
    post.assert_not_called()
    issued = first.post(prefix + "start", json={})
    assert issued.status_code == 200 and "no-store" in issued.headers["cache-control"]
    payload = issued.json()
    assert set(payload) == {"image", "login_id", "expires_in", "interval", "status"}
    assert payload["status"] == "waiting" and payload["expires_in"] == 120
    assert base64.b64decode(payload["image"].split(",")[1]).startswith(b"\x89PNG")
    assert "secret-" not in issued.text
    device = post.call_args.kwargs["headers"]["x-device-id"]
    ticket = {"login_id": payload["login_id"]}
    for action in ("poll", "cancel"):
        assert other.post(prefix + action, json=ticket).json()["status"] == "stale"
    assert first.post(prefix + "poll", json=ticket).json()["status"] == "waiting"
    assert post.call_count == 1
    clock.return_value += 2
    post.return_value = _reply({"error": "authorization_pending"}, 400)
    assert first.post(prefix + "poll", json=ticket).json()["status"] == "waiting"
    assert json.loads(path.read_text()) == {"access_token": "original"}
    post.return_value = _reply(_GRANT)
    clock.return_value += 2
    for action in ("poll", "poll", "cancel"):
        receipt = first.post(prefix + action, json=ticket)
        assert receipt.json()["status"] == "completed" and "secret-" not in receipt.text
    assert post.call_count == 3
    assert post.call_args.kwargs["headers"]["x-device-id"] == device
    assert post.call_args.kwargs["json"]["device_code"] == _CODE["device_code"]
    files.assert_called_once_with(parent_id=None, page=0, page_size=1)
    clear.assert_called_once_with()
    assert read_guangya_credential_generation(path) == 1
    reopened = GuangYaClient(token_file=path)
    try:
        assert reopened.raw.token == _GRANT["access_token"]
        assert reopened.raw.refresh_token_value == _GRANT["refresh_token"]
        assert reopened.raw.device_id == device
        assert reopened.raw.token_expires_at > time()
        post.return_value = _reply(dict(_GRANT, access_token="new-access"))
        reopened.refresh_now()
        assert post.call_args.kwargs["json"]["grant_type"] == "refresh_token"
        assert post.call_args.kwargs["headers"]["x-device-id"] == device
        assert json.loads(path.read_text())["access_token"] == "new-access"
        assert read_guangya_credential_generation(path) == 1
    finally:
        reopened.close()


def test_throttling_and_provider_expiry(flow):
    path, clock, post, clear, files = flow
    ticket = login.start("web:test")
    clock.return_value += 2
    post.return_value = _reply({"error": "slow_down"}, 400)
    assert login.poll("web:test", ticket.login_id, authorized=lambda: True)["interval"] == 7
    clock.return_value += 6
    assert _poll(ticket) == "waiting"
    assert post.call_count == 2
    clock.return_value += 1
    post.side_effect = httpx.ReadTimeout("secret-timeout")
    assert _poll(ticket) == "waiting"
    clock.return_value += 111
    assert _poll(ticket) == "expired"
    assert post.call_count == 3
    assert json.loads(path.read_text()) == {"access_token": "original"}
    clear.assert_not_called()
    files.assert_not_called()


@pytest.mark.parametrize("failure", ["denied", "expired", "missing_refresh", "probe", "probe_timeout", "wrong_origin", "revoked"])
def test_rejected_login_does_not_replace_account(flow, failure):
    path, clock, post, clear, files = flow
    if failure == "wrong_origin":
        post.return_value = _reply(dict(_CODE, verification_uri_complete="https://www.guangyapan.com@invalid.test/"))
        with pytest.raises(ValueError):
            login.start("web:test")
    else:
        ticket = login.start("web:test")
        clock.return_value += 2
        post.return_value = _reply(_GRANT)
        if failure == "denied":
            post.return_value = _reply({"error": "access_denied"}, 400)
        if failure == "expired":
            post.return_value = _reply({"error": "expired_token"}, 400)
        if failure == "missing_refresh":
            post.return_value = _reply(dict(_GRANT, refresh_token=""))
        if failure == "probe":
            files.return_value = {"code": 401, "files": []}
        if failure == "probe_timeout":
            files.side_effect = httpx.ReadTimeout("secret-timeout")
        auth = Mock(side_effect=[True, failure != "revoked"])
        assert _poll(ticket, authorized=auth) == {
            "denied": "denied", "expired": "expired", "revoked": "stale",
        }.get(failure, "failed")
    assert json.loads(path.read_text()) == {"access_token": "original"}
    assert read_guangya_credential_generation(path) == 0
    clear.assert_not_called()


@pytest.mark.parametrize("before_write", [True, False])
def test_failed_storage_preserves_previous_login_and_cache_failure_preserves_success(flow, monkeypatch, before_write):
    path, clock, post, clear, files = flow
    ticket = login.start("web:test")
    clock.return_value += 2
    post.return_value = _reply(_GRANT)
    if before_write:
        monkeypatch.setattr("app.clients.guangya.os.fsync", Mock(side_effect=OSError("disk full")))
    else:
        clear.side_effect = RuntimeError("cache unavailable")
    for _ in range(2):
        assert _poll(ticket) == ("failed" if before_write else "completed")
    assert json.loads(path.read_text())["access_token"] == ("original" if before_write else _GRANT["access_token"])
    assert read_guangya_credential_generation(path) == int(not before_write)
    assert clear.call_count == int(not before_write)
    assert files.call_count == 1


@pytest.mark.parametrize("change", ["cancel", "renew", "clear", "other_login", "timeout"])
def test_late_confirmation_never_overwrites_a_new_decision(flow, change):
    path, clock, post, clear, files = flow
    first = login.start("web:test")
    second = login.start("tg:7:7")
    clock.return_value += 2
    entered, release = threading.Event(), threading.Event()

    def probe(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"files": []}

    files.side_effect = probe
    post.return_value = _reply(_GRANT)
    with ThreadPoolExecutor(max_workers=1) as executor:
        response = executor.submit(_poll, first)
        try:
            assert entered.wait(5)
            assert _poll(first) == "waiting"
            assert files.call_count == 1
            if change == "cancel":
                assert login.cancel("web:test", first.login_id)["status"] == "cancelled"
            elif change == "renew":
                post.return_value = _reply(_CODE)
                assert login.start("web:test").login_id != first.login_id
            elif change == "clear":
                client = GuangYaClient(token_file=path)
                try:
                    client.clear_tokens()
                finally:
                    client.close()
            elif change == "other_login":
                files.side_effect = None
                post.return_value = _reply(dict(_GRANT, access_token="winning-account"))
                assert _poll(second, "tg:7:7") == "completed"
            else:
                clock.return_value += 120
        finally:
            release.set()
        assert response.result() == {"cancel": "cancelled", "timeout": "expired"}.get(change, "stale")
    if change == "clear":
        assert not path.exists()
    else:
        expected = "winning-account" if change == "other_login" else "original"
        assert json.loads(path.read_text())["access_token"] == expected
    assert clear.call_count == int(change == "other_login")
