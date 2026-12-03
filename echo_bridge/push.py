"""Alexa-Push-Benachrichtigungen (HTTP/2-Directives-Stream) für sofortige Echo-Statusänderungen."""
import asyncio
import json
import logging
import time

from alexapy.alexahttp2 import HTTP2EchoClient

LOG = logging.getLogger(__name__)


def push_commands(message):
    """Liefert (command, payload)-Paare aus einer Directive des Push-Streams."""
    payload = ((message or {}).get("directive") or {}).get("payload") or {}
    for item in payload.get("renderingUpdates") or []:
        try:
            resource = json.loads(item.get("resourceMetadata") or "{}")
            data = resource.get("payload")
            yield resource.get("command"), json.loads(data) if isinstance(data, str) else (data or {})
        except (ValueError, TypeError, AttributeError):
            continue


def volume_changes(message):
    """Liefert (Seriennummer, Lautstärke 0–100) für PUSH_VOLUME_CHANGE; Stummschaltung zählt als 0."""
    for command, payload in push_commands(message):
        if command != "PUSH_VOLUME_CHANGE":
            continue
        serial = (payload.get("dopplerId") or {}).get("deviceSerialNumber")
        volume = payload.get("volumeSetting")
        if serial and isinstance(volume, int) and 0 <= volume <= 100:
            yield serial, 0 if payload.get("isMuted") else volume


class PushListener:
    """Hält den Push-Stream offen und verbindet bei Abbrüchen mit Backoff neu."""

    def __init__(self, alexa, on_volume):
        self.alexa = alexa
        self.on_volume = on_volume
        self.task = None
        self.client = None
        self.connected = False
        self.closed = asyncio.Event()
        self.seen = set()

    def start(self):
        if not self.task:
            self.task = asyncio.create_task(self.run())

    async def run(self):
        delay = 5
        while True:
            try:
                login = self.alexa.login
                if self.alexa.ready and login and login.access_token:
                    if login.expires_in and login.expires_in - time.time() < 120:
                        await login.refresh_access_token()
                    self.closed.clear()
                    self.client = HTTP2EchoClient(login, self.message, self.opened,
                                                  self.lost, self.error)
                    await self.client.async_run()
                    delay = 5
                    await self.closed.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.info("Alexa-Push nicht verbunden (%s).", type(exc).__name__)
            self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    async def message(self, message):
        for command, _ in push_commands(message):
            # Jeden Befehlstyp einmal protokollieren, um Amazon-Events nachvollziehen zu können.
            if command and command not in self.seen and len(self.seen) < 50:
                self.seen.add(command)
                LOG.info("Alexa-Push: erstes %s", command)
        for serial, volume in volume_changes(message):
            await self.on_volume(serial, volume)

    async def opened(self):
        self.connected = True
        LOG.info("Alexa-Push verbunden.")

    async def lost(self):
        self.connected = False
        self.closed.set()

    async def error(self, text):
        LOG.info("Alexa-Push meldet: %s", str(text)[:160])

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.client:
            self.client.on_close()
