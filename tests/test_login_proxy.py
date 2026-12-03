from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from starlette.requests import Request

from echo_bridge.login_proxy import BrowserLogin


def request(path, method="GET", extra=()):
    return Request({"type": "http", "method": method, "scheme": "https",
                    "path": path, "query_string": b"", "server": ("10.0.0.10", 443),
                    "headers": [(b"authorization", b"Basic BRIDGE_SECRET"),
                                (b"cookie", b"private=BRIDGE_COOKIE"),
                                (b"sec-fetch-mode", b"navigate"), *extra]})


async def test_browser_rewrites_amazon_form_and_never_forwards_bridge_credentials():
    login = SimpleNamespace(start_url="https://www.amazon.de/ap/signin", email="test@example.com",
                            password="", get_totp_token=lambda: "", _debug=False)
    flow = BrowserLogin(login, "https://10.0.0.10")
    seen = []

    def upstream(req):
        seen.append(req)
        return httpx.Response(200, headers={"content-type": "text/html"},
                              text='<html><form action="/ap/signin"><input name="email"></form></html>')

    await flow.proxy.session.aclose()
    flow.proxy.session = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    result = await flow.handle(request(flow.path), b"")
    assert result.status == 200
    assert flow.path.encode() + b"/ap/signin" in result.body
    assert b"test@example.com" in result.body
    assert seen[0].url.host == "www.amazon.de"
    assert "authorization" not in seen[0].headers
    assert "cookie" not in seen[0].headers
    result = await flow.handle(request(flow.path + "/ap/signin", "POST", [
        (b"content-type", b"application/x-www-form-urlencoded"),
        (b"origin", b"https://10.0.0.10"),
    ]), b"email=user%40example.com&password=TEST_ONLY&otpCode=123456")
    assert seen[-1].headers["origin"] == "https://www.amazon.de"
    assert b"otpCode=123456" in seen[-1].content
    await flow.close()


async def test_browser_rejects_expired_and_wrong_session():
    login = SimpleNamespace(start_url="https://www.amazon.de/ap/signin", email="test@example.com",
                            password="", get_totp_token=lambda: "", _debug=False)
    flow = BrowserLogin(login, "https://10.0.0.10")
    with pytest.raises(web.HTTPNotFound):
        await flow.handle(request("/amazon-auth/invalid"), b"")
    flow.expires = 0
    with pytest.raises(web.HTTPGone):
        await flow.handle(request(flow.path), b"")
    await flow.close()


async def test_callback_cannot_be_redirected_by_query():
    login = SimpleNamespace(start_url="https://www.amazon.de/ap/signin", email="test@example.com",
                            password="", get_totp_token=lambda: "", _debug=False)
    flow = BrowserLogin(login, "https://10.0.0.10")
    flow.proxy.test_amazon_url = AsyncMock(return_value="https://evil.example")
    result = await flow.check_complete(
        httpx.Response(200, request=httpx.Request("GET", "https://www.amazon.de/ap/maplanding")),
        {}, {"callback_url": "https://evil.example"})
    assert str(result) == "https://10.0.0.10/api/amazon/browser/complete"
    assert flow.captured
    await flow.close()
