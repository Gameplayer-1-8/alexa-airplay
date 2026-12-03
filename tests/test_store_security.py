import time
from datetime import datetime, timedelta, timezone

import pytest

from echo_bridge.security import AlexaVerifier, StreamSigner
from echo_bridge.store import Settings, Store


def test_discovery_preserves_identity_enablement_and_pairing(tmp_path):
    store = Store(tmp_path)
    first = {"serialNumber": "s1", "accountName": "Küche", "deviceType": "echo",
             "deviceFamily": "ECHO", "online": True}
    store.upsert_devices([first])
    assert store.device("s1")["enabled"] == 1
    port = store.device("s1")["port"]
    store.bind("s1", "opaque-device", "opaque-user")
    store.upsert_devices([{**first, "accountName": "Wohnzimmer"}])
    result = store.device("s1")
    assert result["name"] == "Wohnzimmer"
    assert result["port"] == port
    assert result["enabled"] == 1
    assert result["skill_device_id"] == "opaque-device"
    store.upsert_devices([])
    assert store.device("s1")["online"] == 0
    assert store.device("s1")["enabled"] == 1
    store.close()


def test_stream_urls_are_session_bound_and_expire():
    signer = StreamSigner("test-secret")
    expiry = int(time.time() + 60)
    signature = signer.sign("room-a", expiry)
    assert signer.verify("room-a", expiry, signature)
    assert not signer.verify("room-b", expiry, signature)
    assert not signer.verify("room-a", expiry + 1, signature)
    assert not signer.verify("room-a", int(time.time() - 1), signer.sign("room-a", int(time.time() - 1)))


@pytest.mark.parametrize("url", [
    "http://s3.amazonaws.com/echo.api/cert.pem",
    "https://s3.amazonaws.com.evil.example/echo.api/cert.pem",
    "https://s3.amazonaws.com:444/echo.api/cert.pem",
    "https://s3.amazonaws.com/echo.api/../private.pem",
    "https://s3.amazonaws.com/echo.api/%2e%2e/private.pem",
    "https://user@s3.amazonaws.com/echo.api/cert.pem",
    "https://127.0.0.1/echo.api/cert.pem",
])
def test_certificate_url_rejects_untrusted_locations(url):
    with pytest.raises(ValueError):
        AlexaVerifier.validate_url(url)


def test_certificate_url_accepts_amazon():
    AlexaVerifier.validate_url("https://s3.amazonaws.com/echo.api/echo-api-cert-1.pem")


@pytest.mark.parametrize("url", ["http://example.com", "https://example.com:8443", "https://example.com/path",
                               "https://user:password@example.com", "https://example.com?x=1"])
def test_public_url_must_be_valid_https_origin(url):
    with pytest.raises(ValueError):
        Settings(public_url=url)


async def test_unsigned_and_wrong_skill_requests_rejected():
    verifier = AlexaVerifier()
    env = {"context": {"System": {"application": {"applicationId": "expected"}}},
           "request": {"timestamp": datetime.now(timezone.utc).isoformat()}}
    with pytest.raises(ValueError):
        await verifier.verify({}, b"{}", env, "different")
    with pytest.raises(ValueError):
        await verifier.verify({}, b"{}", env, "expected")
    env["request"]["timestamp"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    with pytest.raises(ValueError, match="Expired"):
        await verifier.verify({}, b"{}", env, "expected")
