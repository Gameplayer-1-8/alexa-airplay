import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import secrets
import shutil
import time
from html import escape
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from aiohttp import web as aiohttp_web

from .bridge import Bridge
from .security import AlexaVerifier
from .skill import Skill, interaction_model
from .store import Settings, Store

ROOT = Path(__file__).parent
basic = HTTPBasic()
templates = Jinja2Templates(directory=ROOT / "templates")
LOG = logging.getLogger(__name__)


class AuthInput(BaseModel):
    password: str = Field(default="", max_length=1000)
    code: str = Field(default="", max_length=100)
    cookies: str = Field(default="", max_length=200000)
    oauth: dict | None = None


class DeviceInput(BaseModel):
    airplay_mode: Literal["airplay2", "classic"] | None = None


class CommandInput(BaseModel):
    action: str


class VolumeInput(BaseModel):
    volume: int = Field(ge=0, le=100)


class MultiroomTestInput(BaseModel):
    members: list[str] = Field(min_length=2, max_length=8)
    seconds: int = Field(default=15, ge=5, le=60)
    launch: Literal["text", "skill"] = "text"
    amplitude: float = Field(default=0.06, ge=0.01, le=0.9)
    wait_visible: bool = True
    add_member: str | None = None
    relaunch: bool = False
    bitrate: Literal["128k", "192k", "256k", "320k"] = "192k"


def is_allowed_browser_host(host: str, public_url: str = "") -> bool:
    """Erlaubt den Amazon-Browser-Login nur über lokale/LAN-Hosts, niemals über die öffentliche URL."""
    if not host:
        return False
    parsed = urlparse("https://" + host)
    if parsed.netloc != host or parsed.username or parsed.password or not parsed.hostname:
        return False
    hostname = parsed.hostname.lower()
    if public_url:
        public_host = (urlparse(public_url).hostname or "").lower()
        if public_host and hostname == public_host:
            return False
    extra = {
        item.strip().lower()
        for item in os.environ.get("ECHO_BRIDGE_ALLOWED_HOSTS", "").split(",")
        if item.strip()
    }
    if hostname in {"localhost", "testserver"} or hostname.endswith(".local") or hostname in extra or host.lower() in extra:
        return True
    try:
        addr = ipaddress.ip_address(hostname)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


def create_app(data_dir=None, run_services=True):
    @asynccontextmanager
    async def lifespan(app):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        logging.getLogger("alexapy").setLevel(logging.WARNING)
        logging.getLogger("authcaptureproxy").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        directory = Path(data_dir or os.environ.get("ECHO_BRIDGE_DATA", "data"))
        app.state.store = Store(directory)
        app.state.bridge = Bridge(app.state.store)
        app.state.skill = Skill(app.state.bridge)
        app.state.verifier = AlexaVerifier()
        if run_services:
            await app.state.bridge.start()
        try:
            yield
        finally:
            await app.state.bridge.close()
            app.state.store.close()

    app = FastAPI(title="Echo Bridge", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def browser_protection(request, call_next):
        if request.method not in {"GET", "HEAD"} and request.url.path != "/alexa/skill":
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "Fremder Ursprung nicht erlaubt."}, status_code=403)
            if request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Fremder Ursprung nicht erlaubt."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Bei no-referrer senden Browser-Formular-POSTs "Origin: null", wodurch Amazons
        # Login-Formulare trotz lokaler Auslieferung abgelehnt würden.
        response.headers["Referrer-Policy"] = (
            "same-origin" if request.url.path.startswith("/amazon-auth/") else "no-referrer"
        )
        response.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith("/streams/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def admin(request: Request, credentials: HTTPBasicCredentials = Depends(basic)):
        if not (secrets.compare_digest(credentials.username, "admin") and
                secrets.compare_digest(credentials.password, request.app.state.store.get("admin_password"))):
            raise HTTPException(401, "Anmeldung erforderlich.", headers={"WWW-Authenticate": 'Basic realm="Echo Bridge"'})

    def bridge(request):
        return request.app.state.bridge

    def require_device(request, device_id):
        device = request.app.state.store.device(device_id)
        if not device:
            raise HTTPException(404, "Gerät nicht gefunden.")
        return device

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": "0.1.0"}

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(admin)])
    async def index(request: Request):
        return templates.TemplateResponse(request=request, name="index.html", context={})

    @app.get("/api/status", dependencies=[Depends(admin)])
    async def status(request: Request):
        b = bridge(request)
        devices = []
        for device in b.store.devices():
            item = {k: device[k] for k in ("id", "name", "family", "online", "port", "airplay_mode")}
            item["paired"] = bool(device["skill_device_id"])
            receiver = b.receivers.get(device["id"])
            session = b.current.get(device["id"])
            item["receiver"] = bool(receiver and receiver.available)
            item["remote_control"] = await receiver.remote_available() if receiver else None
            item["volume"] = b.volume_value.get(device["id"])
            item["session"] = None if not session else {
                "state": session.state, "error": session.error, "title": session.title,
                "artist": session.artist, "bytes": session.bytes_encoded,
                "listen_url": b.stream_path(session), "listeners": len(session.broadcast.listeners),
            }
            devices.append(item)
        return {"settings": b.store.settings.model_dump(), "amazon": {
            "ready": b.alexa.ready, "status": b.alexa.status, "push": b.push.connected,
        }, "devices": devices, "events": list(b.events),
            "multiroom": {"enabled": b.multiroom.enabled,
                          "selection_metadata_seen": b.airplay_selections.seen,
                          "airplay_groups": b.airplay_selections.groups(),
                          "alexa_groups": b.multiroom.status()},
            "binaries": {name: bool(shutil.which(name)) for name in ("ffmpeg", "shairport-sync", "nqptp", "dbus-daemon")},
            "chromecast": {"available": False, "status": "Experimentell geplant; kein universeller Cast-Empfänger."}}

    @app.put("/api/settings", dependencies=[Depends(admin)])
    async def settings(request: Request, value: Settings):
        old = request.app.state.store.settings
        request.app.state.store.set("settings", value.model_dump())
        b = bridge(request)
        if (old.email, old.amazon_domain) != (value.email, value.amazon_domain):
            await b.alexa.close()
            b.alexa.login = None
            b.alexa.ready = False
            b.alexa.status = "Bitte Amazon mit den neuen Kontodaten anmelden."
            b.store.set("amazon_oauth", {})
        return {"ok": True}

    @app.post("/api/amazon/login", dependencies=[Depends(admin)])
    async def login(request: Request, value: AuthInput):
        b = bridge(request)
        if not b.store.settings.email:
            raise HTTPException(400, "Bitte zuerst Amazon-E-Mail und Region speichern.")
        try:
            result = await b.alexa.authenticate(**value.model_dump())
            if result["ready"]:
                await b.refresh()
            return result
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            b.alexa.ready = False
            b.alexa.status = f"Anmeldung fehlgeschlagen ({type(exc).__name__})."
            raise HTTPException(502, b.alexa.status) from exc

    @app.post("/api/amazon/browser", dependencies=[Depends(admin)])
    async def browser_login(request: Request):
        b = bridge(request)
        if not b.store.settings.email:
            raise HTTPException(400, "Bitte zuerst Amazon-E-Mail und Region speichern.")
        # nginx terminiert HTTPS; Forwarded-Header werden bewusst nicht vertraut.
        host = request.headers.get("host", "")
        if not is_allowed_browser_host(host, b.store.settings.public_url):
            raise HTTPException(400, "Bitte die Bridge über eine lokale LAN-Adresse (HTTPS) öffnen.")
        path = await b.alexa.start_browser("https://" + host)
        return {"url": path}

    @app.api_route("/amazon-auth/{path:path}", methods=["GET", "POST"], dependencies=[Depends(admin)])
    async def browser_proxy(request: Request):
        b = bridge(request)
        if not b.alexa.browser:
            raise HTTPException(410, "Bitte die Amazon-Anmeldung in der Bridge neu starten.")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 1048576:
                raise HTTPException(413, "Anfrage zu groß.")
        try:
            result = await b.alexa.browser.handle(request, bytes(raw))
        except aiohttp_web.HTTPException as exc:
            return Response(content=exc.text, status_code=exc.status,
                            headers={"Location": exc.headers["Location"]} if "Location" in exc.headers else {})
        except Exception as exc:
            LOG.warning("Amazon browser login failed (%s)", type(exc).__name__)
            raise HTTPException(502, "Amazon-Seite nicht erreichbar. Bitte Anmeldung neu starten.") from exc
        headers = {k: v for k, v in result.headers.items() if k.lower() not in {
            "content-length", "content-encoding", "transfer-encoding", "connection", "set-cookie"
        }}
        return Response(content=result.body, status_code=result.status, headers=headers)

    @app.get("/api/amazon/browser/complete", response_class=HTMLResponse, dependencies=[Depends(admin)])
    async def browser_complete(request: Request):
        b = bridge(request)
        try:
            ready = await b.alexa.finish_browser()
            if ready:
                await b.refresh()
        except Exception as exc:
            LOG.warning("Amazon login completion failed (%s)", type(exc).__name__)
            b.alexa.status = "Amazon-Sitzung konnte nicht übernommen werden. Bitte erneut versuchen."
        return HTMLResponse("<!doctype html><html lang='de'><meta charset='utf-8'>"
                            "<title>Amazon-Anmeldung</title><body><h1>" +
                            escape(b.alexa.status) + "</h1><p><a href='/'>Zurück zur Echo Bridge</a></p></body></html>")

    @app.post("/api/discover", dependencies=[Depends(admin)])
    async def discover(request: Request):
        try:
            await bridge(request).refresh()
        except Exception as exc:
            raise HTTPException(502, f"Geräteabfrage nicht möglich: {type(exc).__name__}") from exc
        return {"ok": True}

    @app.put("/api/devices/{device_id}", dependencies=[Depends(admin)])
    async def device_settings(request: Request, device_id: str, value: DeviceInput):
        require_device(request, device_id)
        b = bridge(request)
        if value.airplay_mode is not None:
            b.store.airplay_mode(device_id, value.airplay_mode)
        await b.reconcile()
        return {"ok": True}

    @app.post("/api/devices/{device_id}/pair", dependencies=[Depends(admin)])
    async def pair(request: Request, device_id: str):
        require_device(request, device_id)
        b = bridge(request)
        code = b.pair_code(device_id)
        return {"code": code, "phrase": f"Alexa, sage {b.store.settings.invocation} verbinde {code}",
                "expires_seconds": 600}

    @app.post("/api/devices/{device_id}/connect", dependencies=[Depends(admin)])
    async def connect(request: Request, device_id: str):
        require_device(request, device_id)
        try:
            await bridge(request).auto_pair(device_id)
        except ValueError as exc:
            raise HTTPException(502, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Automatische Verbindung fehlgeschlagen ({type(exc).__name__}).") from exc
        return {"ok": True}

    @app.post("/api/devices/{device_id}/command", dependencies=[Depends(admin)])
    async def command(request: Request, device_id: str, value: CommandInput):
        require_device(request, device_id)
        try:
            await bridge(request).command(device_id, value.action)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Befehl fehlgeschlagen: {type(exc).__name__}") from exc
        return {"ok": True}

    @app.post("/api/devices/{device_id}/volume", dependencies=[Depends(admin)])
    async def volume(request: Request, device_id: str, value: VolumeInput):
        require_device(request, device_id)
        b = bridge(request)
        b.schedule_volume(device_id, value.volume)
        return {"ok": True, "requested": min(value.volume, b.store.settings.max_volume)}

    @app.post("/api/multiroom/test", dependencies=[Depends(admin)])
    async def multiroom_test(request: Request, value: MultiroomTestInput):
        try:
            return {"report": await bridge(request).multiroom_test(
                value.members, value.seconds, launch=value.launch, amplitude=value.amplitude,
                wait_visible=value.wait_visible, add_key=value.add_member,
                relaunch=value.relaunch, bitrate=value.bitrate)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Gruppentest fehlgeschlagen: {str(exc)[:300]}") from exc

    @app.get("/api/skill/model", dependencies=[Depends(admin)])
    async def model(request: Request):
        return JSONResponse(interaction_model(request.app.state.store.settings.invocation),
                            headers={"Content-Disposition": 'attachment; filename="de-DE.json"'})

    @app.get("/api/skill/manifest", dependencies=[Depends(admin)])
    async def manifest(request: Request):
        settings = request.app.state.store.settings
        return {"manifest": {
            "publishingInformation": {"locales": {"de-DE": {
                "name": "Echo Bridge", "summary": "Eigene AirPlay-Streams auf Echo abspielen",
                "description": "Persönliche Audio-Bridge für das eigene Netzwerk.",
                "examplePhrases": [f"Alexa, öffne {settings.invocation}"],
            }}, "isAvailableWorldwide": False, "distributionCountries": ["DE"],
                "category": "MUSIC_AND_AUDIO"},
            "apis": {"custom": {
                "endpoint": {"uri": settings.public_url + "/alexa/skill", "sslCertificateType": "Trusted"},
                "interfaces": [{"type": "AUDIO_PLAYER"}],
            }},
            "manifestVersion": "1.0",
        }}

    @app.post("/alexa/skill")
    async def alexa_skill(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 262144:
                raise HTTPException(413, "Request too large")
        try:
            envelope = json.loads(raw)
            await request.app.state.verifier.verify(
                request.headers, bytes(raw), envelope, request.app.state.store.settings.skill_id)
        except Exception as exc:
            LOG.warning("Rejected Alexa request (%s): %s", type(exc).__name__, str(exc)[:180])
            raise HTTPException(403, "Invalid Alexa request") from exc
        return await request.app.state.skill.handle(envelope)

    @app.api_route("/streams/{session_id}.mp3", methods=["GET", "HEAD"])
    async def stream(request: Request, session_id: str, expires: int, signature: str):
        b = bridge(request)
        if not b.signer.verify(session_id, expires, signature):
            raise HTTPException(403, "Invalid stream token")
        session = b.sessions.get(session_id)
        if not session or session.broadcast.closed:
            raise HTTPException(410, "Stream has ended")
        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Accept-Ranges": "none"}
        if request.method == "HEAD":
            return Response(media_type="audio/mpeg", headers=headers)
        if len(session.broadcast.listeners) >= 4:
            raise HTTPException(429, "Too many stream clients")
        if len(session.fetches) < 20:
            session.fetches.append({
                "at": time.monotonic(),
                "client": request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
                or (request.client.host if request.client else None),
                "agent": request.headers.get("user-agent", "")[:80]})
        try:
            await asyncio.wait_for(session.broadcast.ready.wait(), 35)
        except TimeoutError as exc:
            raise HTTPException(503, "Audio source has not started") from exc
        if session.broadcast.closed:
            raise HTTPException(410, "Stream has ended")
        return StreamingResponse(session.broadcast.iterate(), media_type="audio/mpeg", headers=headers)

    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    return app


app = create_app()
