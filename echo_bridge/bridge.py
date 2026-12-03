import asyncio
import contextlib
import hashlib
import logging
import secrets
import time
from collections import deque

from . import multiroom
from .alexa import AlexaClient
from .airplay_groups import AirPlaySelections
from .audio import AudioSession
from .push import PushListener
from .receiver import Receiver
from .security import StreamSigner

LOG = logging.getLogger(__name__)


class Bridge:
    def __init__(self, store):
        self.store = store
        self.alexa = AlexaClient(store)
        self.airplay_selections = AirPlaySelections()
        self.signer = StreamSigner(store.get("stream_secret"))
        self.receivers = {}
        self.sessions = {}
        self.current = {}
        self.tasks = set()
        self.locks = {}
        self.pause_until = {}
        self.suppress_pause = {}
        self.volume_tasks = {}
        self.pending_volumes = {}
        self.pending_end = {}
        self.connection_silence = {}
        self.volume_value = {}
        self.volume_written = {}
        self.echo_volume_at = {}
        self.pairings = {}
        self.pair_events = {}
        self.pair_tasks = {}
        self.events = deque(maxlen=100)
        self.reconcile_lock = asyncio.Lock()
        self.stopping = False
        self.encoder_failures = {}
        # Ausstehender Skill-Start auf einer nativen Alexa-Gruppe: {"session", "deadline"}.
        self.group_launch = None
        self.multiroom_lock = asyncio.Lock()
        # Es darf immer nur ein Skill-Start auf einen anonymen LaunchRequest warten.
        self.claim_lock = asyncio.Lock()
        self.pending_claim = None
        self.multiroom = multiroom.Multiroom(self)
        self.push = PushListener(self.alexa, self.echo_volume_changed)

    def event(self, message, device_id=None):
        self.events.appendleft({"time": time.time(), "message": message, "device": device_id})
        LOG.info("%s", message)

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self.task_done)
        return task

    def task_done(self, task):
        if not task.cancelled() and task.exception():
            self.event(f"Vorgang fehlgeschlagen: {type(task.exception()).__name__}")
            LOG.error("Background task failed", exc_info=task.exception())

    async def start(self):
        self.spawn(self.startup())
        self.spawn(self.monitor())

    async def startup(self):
        await self.alexa.restore()
        self.push.start()
        if self.alexa.ready:
            with contextlib.suppress(Exception):
                await self.alexa.discover()
            with contextlib.suppress(Exception):
                await self.multiroom.cleanup()
        await self.reconcile()

    async def reconcile(self):
        async with self.reconcile_lock:
            devices = {d["id"]: d for d in self.store.devices()
                       if d["family"] in {"ECHO", "KNIGHT", "ROOK"} and d["online"]}
            for key in list(self.receivers):
                receiver = self.receivers[key]
                changed = key in devices and any(
                    devices[key].get(field) != receiver.device.get(field)
                    for field in ("name", "airplay_mode")
                )
                if key not in devices or not receiver.available or changed:
                    await receiver.close()
                    self.receivers.pop(key)
                    self.airplay_selections.forget(key)
                    self.multiroom.schedule()
                    await self.end_session(key)
            for key, device in devices.items():
                if key not in self.receivers:
                    directory = self.store.directory / "receivers" / hashlib.sha256(key.encode()).hexdigest()[:16]
                    receiver = Receiver(device, directory, self.pcm, self.metadata, self.airplay_connection)
                    try:
                        await receiver.start()
                    except Exception as exc:
                        await receiver.close()
                        self.event(f"Receiver konnte nicht starten: {str(exc)[:180]}", key)
                    else:
                        self.receivers[key] = receiver
                        self.event(f"AirPlay bereit: {device['name']}", key)
                        if receiver.connected:
                            await self.airplay_connection(key, True)

    async def refresh(self):
        await self.alexa.discover()
        await self.reconcile()
        self.event("Alexa-Geräteliste aktualisiert.")

    def lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    async def multiroom_test(self, member_keys, seconds, **options):
        if self.multiroom_lock.locked():
            raise ValueError("Ein Gruppentest läuft bereits.")
        if not self.alexa.ready or not self.store.settings.public_url:
            raise ValueError("Amazon-Anmeldung und öffentliche HTTPS-Adresse sind nötig.")
        async with self.multiroom_lock:
            return await multiroom.group_test(self, member_keys, seconds, **options)

    async def create_session(self, key):
        old = self.current.get(key)
        if old:
            await old.close()
            self.sessions.pop(old.id, None)
        session = AudioSession(key)
        await session.start()
        self.sessions[session.id] = session
        self.current[key] = session
        self.event("Neue Audiositzung gestartet.", key)
        return session

    async def pcm(self, key, data):
        if await self.multiroom.pcm(key, data):
            return
        if key in self.pause_until:
            return
        silence = self.connection_silence.pop(key, None)
        if silence:
            silence.cancel()
        async with self.lock(key):
            session = self.current.get(key)
            if session and session.state == "error":
                failures, retry_at = self.encoder_failures.get(key, (0, 0))
                if failures >= 3 or time.monotonic() < retry_at:
                    return
                self.encoder_failures[key] = (failures + 1, time.monotonic() + 5 * 2**failures)
            if not session or session.state in {"closed", "error", "paused"}:
                session = await self.create_session(key)
            await session.feed(data)
            if not session.launch_requested:
                session.launch_requested = True
                self.spawn(self.launch_when_ready(key, session))

    def airplay2(self, key):
        receiver = self.receivers.get(key)
        return bool(receiver) and receiver.device.get("airplay_mode", "airplay2") == "airplay2"

    def source_active(self, key):
        receiver = self.receivers.get(key)
        if not receiver or not receiver.connected:
            return False
        # iOS hält die TCP-Verbindung nach dem Abwählen offen; nur die ausgehandelte Sitzung zählt.
        return not self.airplay2(key) or key in self.airplay_selections.members

    async def airplay_connection(self, key, connected):
        if not connected:
            self.airplay_selections.forget(key)
        if key not in self.receivers or key in self.pause_until:
            return
        if connected:
            # AirPlay-2-Sender halten Leerlaufverbindungen zu jedem Empfänger im Picker offen;
            # erst eine ausgehandelte Sitzung (bgid) bedeutet, dass dieses Echo gewählt wurde.
            if not self.airplay2(key):
                await self.source_selected(key)
        else:
            self.multiroom.deselected(key)

    async def source_selected(self, key):
        if key in self.multiroom.by_member:
            return  # Dieses Echo spielt bereits in einer Alexa-Gruppe
        pending = self.pending_end.pop(key, None)
        if pending:
            pending.cancel()
        session = self.current.get(key)
        if not session or session.state in {"closed", "error", "paused", "finished"}:
            session = await self.create_session(key)
        if not session.launch_requested:
            session.launch_requested = True
            self.spawn(self.launch_when_ready(key, session))
        task = self.connection_silence.get(key)
        if not task or task.done():
            self.connection_silence[key] = self.spawn(self.feed_connection_silence(key, session))
        self.event("AirPlay-Ziel gewählt; Echo-Stream startet.", key)

    def source_deselected(self, key):
        session = self.current.get(key)
        if session and session.state not in {"paused", "closed"}:
            self.schedule_source_end(key, session.id)

    async def feed_connection_silence(self, key, session):
        silence = bytes(44100 * 2 * 2 // 5)  # 200 ms Stereo-16-Bit-PCM bei 44,1 kHz.
        try:
            while (self.current.get(key) is session and self.source_active(key)
                   and session.state not in {"paused", "closed", "error"}):
                await session.feed(silence)
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise

    async def launch_when_ready(self, key, session):
        await asyncio.wait_for(session.broadcast.ready.wait(), 15)
        if (session is not self.current.get(key) or session.state in {"paused", "closed", "error"}
                or key in self.multiroom.by_member):
            return
        device = self.store.device(key)
        settings = self.store.settings
        if not settings.auto_start or not settings.public_url or not settings.skill_id:
            session.state = "waiting_setup"
            session.error = "Für Echo-Wiedergabe HTTPS, Skill und automatischen Start einrichten."
            return
        try:
            level = min(self.volume_value.get(key, 30), settings.max_volume)
            if not device["skill_device_id"]:
                session.state = "connecting"
                self.event("Echo wird automatisch dem Skill zugeordnet.", key)
                await self.auto_pair(key)
                # Die Kopplungsantwort kann den laufenden Stream sofort starten.
                if session is not self.current.get(key) or session.state in {"playing", "waiting_echo", "paused", "closed"}:
                    return
                device = self.store.device(key)
            session.state = "starting"
            session.error = ""
            await self.alexa.launch(device)
            self.schedule_volume(key, level)
            # Ein erfolgreicher API-Aufruf beweist noch nicht, dass das Echo tatsächlich spielt.
            if session.state == "starting":
                session.state = "waiting_echo"
            self.event("Wiedergabestart beim Echo angefordert.", key)
        except Exception as exc:
            session.error = str(exc) if isinstance(exc, ValueError) else f"Echo-Start fehlgeschlagen ({type(exc).__name__})."
            session.state = "echo_error"
            self.event(session.error, key)

    async def auto_pair(self, key):
        if self.store.device(key)["skill_device_id"]:
            return
        task = self.pair_tasks.get(key)
        if task is None or task.done():
            task = self.spawn(self._auto_pair(key))
            self.pair_tasks[key] = task
        await asyncio.shield(task)

    async def _auto_pair(self, key):
        device = self.store.device(key)
        if not self.alexa.ready:
            raise ValueError("Bitte Amazon zuerst anmelden.")
        if not self.store.settings.skill_id:
            raise ValueError("Bitte zuerst die Alexa-Skill-ID speichern.")

        async def request():
            status = await self.alexa.launch_skill(device["id"], device["device_type"])
            if status != 200:
                raise ValueError(f"Skill-Start auf dem Echo abgelehnt (HTTP {status}).")

        # Der Skill-Start per ID braucht keine Spracherkennung für einen Code;
        # der anonyme LaunchRequest des Echos wird direkt an diesen Empfänger gebunden.
        try:
            await self.await_claim("pair", key, request)
        except TimeoutError as exc:
            raise ValueError("Keine Rückmeldung vom Alexa-Skill. Development-Modus, Skill-ID und HTTPS-Endpoint prüfen.") from exc

    async def await_claim(self, kind, target, request, timeout=12):
        """Startet den Skill und liefert die Skill-Geräte-ID des eingehenden LaunchRequest."""
        async with self.claim_lock:
            claim = {"kind": kind, "target": target, "event": asyncio.Event(),
                     "deadline": time.monotonic() + timeout, "skill_device": None}
            self.pending_claim = claim
            try:
                await request()
                await asyncio.wait_for(claim["event"].wait(), timeout)
                return claim["skill_device"]
            finally:
                if self.pending_claim is claim:
                    self.pending_claim = None

    def take_claim(self, skill_device):
        claim = self.pending_claim
        if not claim or time.monotonic() > claim["deadline"]:
            return None
        self.pending_claim = None
        claim["skill_device"] = skill_device
        claim["event"].set()
        return claim

    async def metadata(self, key, kind, code, data):
        session = self.current.get(key)
        if kind == b"ssnc":
            if code in {b"bgid", b"bend"}:
                LOG.info("AirPlay %s %s: %s", code.decode(), key[-6:],
                         " | ".join(data.decode(errors="replace").split("\n"))[:160])
                if not self.airplay_selections.metadata(key, code, data):
                    return
                self.event("AirPlay-Gruppenauswahl aktualisiert.", key)
                if key not in self.receivers:
                    return
                if key in self.airplay_selections.members:
                    # Eine neu ausgehandelte Sitzung ist eine explizite Auswahl, auch nach einer Pause.
                    self.pause_until.pop(key, None)
                    self.multiroom.selected(key)
                else:
                    self.multiroom.deselected(key)
                return
            if code == b"pvol":
                try:
                    db = float(data.decode().split(",")[0])
                    percent = 0 if db <= -100 else round((db + 30) / 30 * 100)
                    if not 0 <= percent <= 100:
                        return
                    previous = self.volume_value.get(key)
                    self.volume_value[key] = percent
                    # Nach einer Lautstärkeänderung am Echo antwortet der Sender mit seinem eigenen
                    # quantisierten Schritt; ein Zurücksenden würde beide Seiten aufschwingen lassen.
                    if previous != percent and time.monotonic() - self.echo_volume_at.get(key, 0) > 2.5:
                        self.schedule_volume(key, percent)
                except (ValueError, UnicodeError):
                    pass
            elif (code in {b"paus", b"pend", b"pbeg", b"prsm", b"pres"}
                  and self.multiroom.source_event(key, code)):
                return
            elif code == b"paus":
                # iOS pausiert AirPlay beim Titelwechsel oft kurz. Alexa-Stream am Leben halten,
                # falls die Wiedergabe innerhalb der Karenzzeit fortgesetzt wird.
                if session and session.state not in {"paused", "closed"} and time.monotonic() >= self.suppress_pause.get(key, 0):
                    self.schedule_source_end(key, session.id)
            elif code == b"pend":
                # AirPlay sendet pend auch bei Titelübergängen. Kurz auf den nächsten Titel warten,
                # bevor der kontinuierliche Alexa-Stream gestoppt wird.
                if session and session.state not in {"paused", "closed"} and time.monotonic() >= self.suppress_pause.get(key, 0):
                    self.schedule_source_end(key, session.id)
            elif code in {b"pbeg", b"prsm", b"pres"}:
                pending = self.pending_end.pop(key, None)
                if pending:
                    pending.cancel()
                self.pause_until.pop(key, None)
                self.encoder_failures.pop(key, None)
        elif kind == b"core" and session:
            text = data.decode(errors="replace")[:250]
            if code == b"minm":
                session.title = text
            elif code == b"asar":
                session.artist = text

    def schedule_source_end(self, key, session_id):
        old = self.pending_end.pop(key, None)
        if old:
            old.cancel()
        self.pending_end[key] = self.spawn(self.end_after_gap(key, session_id))

    async def end_after_gap(self, key, session_id):
        try:
            await asyncio.sleep(1.5)
            if self.pending_end.get(key) is not asyncio.current_task():
                return
            self.pending_end.pop(key, None)
            await self.pause(key, origin="source", expected=session_id)
        except asyncio.CancelledError:
            raise

    async def echo_volume_changed(self, serial, volume):
        """Lautstärke direkt am Echo geändert (Sprache, Tasten, App): an AirPlay-Sender spiegeln."""
        receiver = self.receivers.get(serial)
        if not receiver or not self.source_active(serial):
            return
        previous = self.volume_value.get(serial)
        # Eigene Schreibvorgänge kommen als Push zurück; ±1 deckt dB/Prozent-Rundung ab.
        if previous is not None and abs(previous - volume) <= 1:
            return
        self.volume_value[serial] = volume
        self.echo_volume_at[serial] = time.monotonic()
        self.pending_volumes.pop(serial, None)
        try:
            await receiver.set_volume(volume)
            self.event(f"Lautstärke am Echo auf {volume} % → AirPlay übernommen.", serial)
        except Exception:
            pass

    def schedule_volume(self, key, level):
        self.pending_volumes[key] = level
        session = self.current.get(key)
        if session and session.state in {"starting", "connecting", "waiting_echo", "waiting_setup"}:
            return
        existing = self.volume_tasks.get(key)
        if not existing or existing.done():
            self.volume_tasks[key] = self.spawn(self.send_volume(key))

    async def send_volume(self, key):
        while key in self.pending_volumes:
            await asyncio.sleep(0.5)
            session = self.current.get(key)
            if session and session.state in {"starting", "connecting", "waiting_echo", "waiting_setup"}:
                return
            # Eine Änderung am Echo kann den ausstehenden Wert inzwischen übernommen haben.
            level = self.pending_volumes.pop(key, None)
            if level is None:
                return
            device = self.store.device(key)
            if not self.alexa.ready:
                continue
            level = min(max(level, 0), self.store.settings.max_volume)
            await self.alexa.volume(device, level)
            self.volume_written[key] = time.monotonic()
            self.volume_value[key] = level

    async def pause(self, key, origin="ui", expected=None):
        silence = self.connection_silence.pop(key, None)
        if silence:
            silence.cancel()
        async with self.lock(key):
            session = self.current.get(key)
            if not session or session.state == "paused":
                return
            if expected is not None and session.id != expected:
                return
            self.pause_until[key] = time.monotonic() + 600
            self.suppress_pause[key] = time.monotonic() + 3
            await session.close()
            session.state = "paused"
        if origin != "source" and key in self.receivers:
            with contextlib.suppress(Exception):
                await self.receivers[key].command("pause")
        if origin != "skill" and self.alexa.ready:
            await self.alexa.pause(self.store.device(key))
        self.event(f"Wiedergabe pausiert ({origin}).", key)

    async def resume(self, key, origin="ui"):
        async with self.lock(key):
            self.pause_until.pop(key, None)
            session = await self.create_session(key)
            # Der Skill liefert selbst die AudioPlayer.Play-Directive; nicht erneut starten.
            session.launch_requested = origin == "skill"
            self.suppress_pause[key] = time.monotonic() + 3
        if key in self.receivers:
            await self.receivers[key].command("play")
        return session

    async def command(self, key, action, origin="ui"):
        if key not in self.receivers:
            raise ValueError("Bitte den AirPlay-Empfänger zuerst aktivieren.")
        if action == "pause":
            await self.pause(key, origin)
        elif action == "play":
            return await self.resume(key, origin)
        elif action in {"next", "previous"}:
            await self.receivers[key].command(action)
            self.event("Titelsprung an die AirPlay-Quelle gesendet.", key)
            return self.current.get(key)
        elif action == "stop":
            await self.pause(key, origin)
            with contextlib.suppress(Exception):
                await self.receivers[key].command("stop")
        else:
            raise ValueError("Unbekannter Befehl.")
        return self.current.get(key)

    async def end_session(self, key):
        silence = self.connection_silence.pop(key, None)
        if silence:
            silence.cancel()
        session = self.current.pop(key, None)
        if session:
            await session.close()
            self.sessions.pop(session.id, None)
        self.pause_until.pop(key, None)

    def stream_path(self, session):
        # Gültig für die maximale Lebensdauer der Sitzung; bei Austausch sofort ungültig.
        expiry = int(session.created + 86400)
        return f"/streams/{session.id}.mp3?expires={expiry}&signature={self.signer.sign(session.id, expiry)}"

    def pair_code(self, key):
        now = time.monotonic()
        self.pairings = {c: p for c, p in self.pairings.items() if p[1] > now and p[0] != key}
        code = str(secrets.randbelow(900000) + 100000)
        while code in self.pairings:
            code = str(secrets.randbelow(900000) + 100000)
        self.pairings[code] = (key, now + 600)
        return code

    def bind(self, code, skill_device_id, skill_user_id):
        match = self.pairings.get(code)
        if not match or match[1] < time.monotonic():
            raise ValueError("Dieser Verbindungscode ist ungültig oder abgelaufen.")
        self.store.bind(match[0], skill_device_id, skill_user_id)
        self.pairings.pop(code, None)
        self.event("Echo mit dem Skill verbunden.", match[0])
        event = self.pair_events.get(match[0])
        if event:
            event.set()
        return match[0]

    async def monitor(self):
        discovered = time.monotonic()
        volumes_at = 0
        while not self.stopping:
            await asyncio.sleep(10)
            now = time.monotonic()
            if self.alexa.ready and now - discovered > self.store.settings.discover_seconds:
                discovered = now
                try:
                    await self.refresh()
                except Exception as exc:
                    self.event(f"Geräteabfrage fehlgeschlagen ({type(exc).__name__}).")
            await self.reconcile()
            for key, session in list(self.current.items()):
                if session.state not in {"paused", "closed"} and now - session.last_pcm > 120:
                    await self.end_session(key)
                elif session.state == "paused" and now > self.pause_until.get(key, 0):
                    await self.end_session(key)
                    # Ein unkooperativer Sender darf die Wiedergabe nach Timeout nicht neu starten.
                    self.pause_until[key] = float("inf")
                elif time.time() - session.created > 86400:
                    await self.end_session(key)
            if self.alexa.ready and now - volumes_at > 15:
                volumes_at = now
                for key, session in list(self.current.items()):
                    if session.state not in {"playing", "waiting_echo"}:
                        continue
                    if now - self.volume_written.get(key, 0) < 3:
                        continue
                    try:
                        volume = await self.alexa.read_volume(self.store.device(key))
                        if volume is not None and volume != self.volume_value.get(key):
                            self.volume_value[key] = volume
                            await self.receivers[key].set_volume(volume)
                    except Exception:
                        pass

    async def close(self):
        self.stopping = True
        await self.push.close()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        for receiver in list(self.receivers.values()):
            await receiver.close()
        for key in list(self.current):
            await self.end_session(key)
        await self.alexa.close()
