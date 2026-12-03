import time

from fastapi.testclient import TestClient

from echo_bridge.app import create_app, is_allowed_browser_host
from echo_bridge.store import Store


def test_admin_auth_csrf_and_public_skill_security(tmp_path):
    store = Store(tmp_path)
    password = store.get("admin_password")
    store.close()
    with TestClient(create_app(tmp_path, run_services=False)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 401
        assert client.get("/api/status").status_code == 401
        assert client.get("/amazon-auth/anything").status_code == 401
        assert client.post("/api/amazon/browser").status_code == 401
        client.auth = ("admin", password)
        expired_login = client.get("/amazon-auth/anything")
        assert expired_login.status_code == 410
        assert expired_login.headers["referrer-policy"] == "same-origin"
        page = client.get("/")
        assert page.status_code == 200
        assert "Echo Bridge" in page.text
        result = client.get("/api/status")
        assert result.status_code == 200
        assert "admin_password" not in result.text
        assert "stream_secret" not in result.text
        assert "amazon_oauth" not in result.text
        bad = client.put("/api/settings", json={}, headers={"Origin": "https://evil.example"})
        assert bad.status_code == 403
        assert client.post("/alexa/skill", json={"request": {}}).status_code == 403
        assert client.get("/streams/missing.mp3?expires=9999999999&signature=bad").status_code == 403
        body = client.get("/api/skill/model").json()
        assert body["interactionModel"]["languageModel"]["invocationName"] == "musikbrücke"


def test_old_stream_url_returns_gone(tmp_path):
    with TestClient(create_app(tmp_path, run_services=False)) as client:
        signer = client.app.state.bridge.signer
        expiry = int(time.time() + 60)
        signature = signer.sign("old-session", expiry)
        assert client.get(f"/streams/old-session.mp3?expires={expiry}&signature={signature}").status_code == 410


def test_allowed_browser_hosts(monkeypatch):
    assert is_allowed_browser_host("localhost")
    assert is_allowed_browser_host("10.0.0.10:443")
    assert is_allowed_browser_host("192.168.178.50")
    assert is_allowed_browser_host("bridge.local")
    assert not is_allowed_browser_host("echo.example.com", "https://echo.example.com")
    assert not is_allowed_browser_host("evil.example")
    assert not is_allowed_browser_host("user@localhost")
    monkeypatch.setenv("ECHO_BRIDGE_ALLOWED_HOSTS", "bridge.home.arpa")
    assert is_allowed_browser_host("bridge.home.arpa", "https://echo.example.com")
