"""Browserbasierter Amazon-Login, ausschließlich über authentifizierte LAN-Routen erreichbar."""
import json
import secrets
import time
from urllib.parse import parse_qsl

from aiohttp import web
from alexapy import AlexaProxy
from multidict import CIMultiDict, MultiDict
from yarl import URL


class BrowserRequest:
    """Stellt die Request-Felder bereit, die authcaptureproxy von aiohttp erwartet."""

    def __init__(self, request, body, origin):
        self.url = URL(origin + request.url.path)
        if request.url.query:
            self.url = self.url.with_query(request.url.query)
        self.query = self.url.query
        self.method = request.method
        self.scheme = self.url.scheme
        # Zugangsdaten der Bridge oder lokale Browser-Cookies niemals an Amazon weiterleiten.
        self.headers = CIMultiDict({
            k.title(): v for k, v in request.headers.items()
            if k.lower() not in {"authorization", "cookie", "host", "content-length",
                                 "connection", "proxy-authorization"}
        })
        self.content_type = self.headers.get("Content-Type", "").split(";")[0]
        self.has_body = bool(body)
        self.body = body

    async def read(self):
        return self.body

    async def post(self):
        if self.content_type == "application/x-www-form-urlencoded":
            return MultiDict(parse_qsl(self.body.decode(), keep_blank_values=True))
        return MultiDict()

    async def json(self):
        return json.loads(self.body)


class BrowserLogin:
    def __init__(self, login, origin):
        self.origin = origin
        self.path = "/amazon-auth/" + secrets.token_urlsafe(24)
        self.expires = time.monotonic() + 900
        self.captured = False
        self.proxy = AlexaProxy(login, origin + self.path)
        login.proxy_url = origin + self.path
        self.proxy.tests = {"amazon_complete": self.check_complete}

    async def check_complete(self, response, data, query):
        if URL(str(response.url)).path in {"/ap/maplanding", "/spa/index.html"}:
            await self.proxy.test_amazon_url(response, data, query)
            self.captured = True
            return URL(self.origin + "/api/amazon/browser/complete")
        return None

    async def handle(self, request, body):
        if time.monotonic() > self.expires or self.captured:
            raise web.HTTPGone(text="Anmeldung abgelaufen. Bitte in der Bridge neu starten.")
        if request.url.path != self.path and not request.url.path.startswith(self.path + "/"):
            raise web.HTTPNotFound()
        adapted = BrowserRequest(request, body, self.origin)
        if adapted.content_type == "multipart/form-data":
            raise web.HTTPUnsupportedMediaType()
        return await self.proxy.all_handler(adapted)

    async def close(self):
        await self.proxy.session.aclose()
        self.proxy.data.clear()
        self.proxy.query.clear()
        self.proxy.last_resp = None
