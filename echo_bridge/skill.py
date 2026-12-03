import asyncio
import time
import logging
import hashlib
from collections import OrderedDict

LOG = logging.getLogger(__name__)

ACTIONS = {
    "AMAZON.PauseIntent": "pause", "AMAZON.ResumeIntent": "play",
    "AMAZON.NextIntent": "next", "AMAZON.PreviousIntent": "previous",
    "AMAZON.StopIntent": "stop", "AMAZON.CancelIntent": "stop",
    "PlaybackController.PlayCommandIssued": "play",
    "PlaybackController.PauseCommandIssued": "pause",
    "PlaybackController.NextCommandIssued": "next",
    "PlaybackController.PreviousCommandIssued": "previous",
}


def response(directives=None, speech=None):
    value = {"shouldEndSession": True}
    if directives:
        value["directives"] = directives
    if speech:
        value["outputSpeech"] = {"type": "PlainText", "text": speech}
    return {"version": "1.0", "response": value}


def play_directive(bridge, session):
    return {
        "type": "AudioPlayer.Play", "playBehavior": "REPLACE_ALL",
        "audioItem": {"stream": {
            "url": bridge.store.settings.public_url + bridge.stream_path(session),
            "token": session.id, "offsetInMilliseconds": 0,
        }},
    }


def interaction_model(invocation="musikbrücke"):
    return {
        "interactionModel": {
            "languageModel": {
                "invocationName": invocation,
                "intents": [
                    {"name": "PlayAudio", "slots": [], "samples": [
                        "spiele audio", "starte audio", "starte die wiedergabe", "spiele musik"
                    ]},
                    {"name": "PairDevice", "slots": [{"name": "code", "type": "AMAZON.NUMBER"}],
                     "samples": ["verbinde {code}", "verbinde gerät {code}", "kopple {code}"]},
                    *[{"name": name, "samples": []} for name in (
                        "AMAZON.PauseIntent", "AMAZON.ResumeIntent", "AMAZON.NextIntent",
                        "AMAZON.PreviousIntent", "AMAZON.StopIntent", "AMAZON.CancelIntent",
                        "AMAZON.HelpIntent", "AMAZON.FallbackIntent",
                    )],
                ],
                "types": [],
            },
        },
    }


class Skill:
    def __init__(self, bridge):
        self.bridge = bridge
        self.lock = asyncio.Lock()
        self.replies = OrderedDict()

    async def handle(self, envelope):
        request = envelope["request"]
        request_id = request.get("requestId")
        if not request_id:
            raise ValueError("Missing request ID")
        # Deduplizierung erfolgt erst nach kryptografischer Validierung im HTTP-Endpunkt.
        async with self.lock:
            now = time.monotonic()
            for key, (deadline, _) in list(self.replies.items()):
                if deadline < now:
                    self.replies.pop(key)
            if request_id in self.replies:
                return self.replies[request_id][1]
            result = await self.dispatch(envelope)
            self.replies[request_id] = (now + 300, result)
            while len(self.replies) > 512:
                self.replies.popitem(last=False)
            return result

    async def dispatch(self, envelope):
        bridge = self.bridge
        request = envelope["request"]
        kind = request["type"]
        system = envelope.get("context", {}).get("System", {})
        skill_device = system.get("device", {}).get("deviceId", "")
        skill_user = system.get("user", {}).get("userId", "")
        intent = request.get("intent", {})
        name = intent.get("name", "")
        paired_name = next((d["name"] for d in bridge.store.devices()
                            if skill_device and d["skill_device_id"] == skill_device), None)
        LOG.info("Skill-Anfrage: %s%s von %s", kind, f" {name}" if name else "", paired_name or (
            "ungekoppelt:" + hashlib.sha256(skill_device.encode()).hexdigest()[:8]))

        if kind == "IntentRequest" and name == "PairDevice":
            raw_code = str(intent.get("slots", {}).get("code", {}).get("value", ""))
            code = "".join(c for c in raw_code if c.isdecimal())
            if not skill_device or not skill_user:
                return response(speech="Gerätekennung fehlt.")
            try:
                key = bridge.bind(code, skill_device, skill_user)
            except ValueError as exc:
                LOG.warning("Pairing rejected: slot_length=%s, separators=%r, code_digest=%s, pending=%s",
                            len(raw_code), "".join(sorted({c for c in raw_code if not c.isdecimal()})),
                            hashlib.sha256(code.encode()).hexdigest()[:8],
                            [hashlib.sha256(c.encode()).hexdigest()[:8] for c in bridge.pairings])
                return response(speech=str(exc))
            automatic = key in bridge.pair_events
            session = bridge.current.get(key)
            speech = None if automatic else "Dieses Echo ist jetzt mit Echo Bridge verbunden."
            if (session and session.state not in {"paused", "closed", "error", "finished"}
                    and session.broadcast.ready.is_set() and bridge.store.settings.public_url):
                session.launch_requested = True
                session.state = "waiting_echo"
                session.error = ""
                bridge.schedule_volume(key, min(bridge.volume_value.get(key, 30),
                                                bridge.store.settings.max_volume))
                return response([play_directive(bridge, session)], speech=speech)
            return response(speech=speech)

        if name in {"AMAZON.HelpIntent", "AMAZON.FallbackIntent"}:
            return response(speech="Wähle dieses Echo am iPhone als AirPlay Ziel. "
                            "Zum Verbinden sage: verbinde, gefolgt vom Code aus der Einrichtung.")
        if kind in {"SessionEndedRequest", "System.ExceptionEncountered"}:
            return response()

        # Ein Skill-Start auf einer nativen Alexa-Gruppe kann mit einer der Bridge unbekannten
        # deviceId eintreffen; nur ein explizit erwarteter Gruppenstart beansprucht sie.
        launch = bridge.group_launch
        if (launch and time.monotonic() < launch["deadline"]
                and (kind == "LaunchRequest" or name == "PlayAudio")):
            bridge.group_launch = None
            session = launch["session"]
            if session.note:
                session.note("skill_request", request=name or kind, device=paired_name or (
                    "ungekoppelt:" + hashlib.sha256(skill_device.encode()).hexdigest()[:8]))
            session.launch_requested = True
            return response([play_directive(bridge, session)])
        if kind.startswith("AudioPlayer."):
            session = bridge.sessions.get(request.get("token"))
            if session and session.device_id.startswith("group:"):
                if session.note:
                    session.note(kind, error=(request.get("error") or {}).get("type"))
                playback = bridge.multiroom.playback_for_session(session.id)
                if playback:
                    await bridge.multiroom.player_event(playback, kind)
                return response()

        launching = kind == "LaunchRequest" or name == "PlayAudio"
        if launching and skill_device and not paired_name:
            playback = bridge.multiroom.playback_for_device(skill_device)
            claim = None if playback else bridge.take_claim(skill_device)
            if claim and claim["kind"] == "group":
                playback = claim["target"]
                playback.skill_device = skill_device
                bridge.multiroom.skill_devices[skill_device] = playback
            if playback and playback.session:
                playback.session.launch_requested = True
                return response([play_directive(bridge, playback.session)])
            if claim and claim["kind"] == "pair":
                key = claim["target"]
                bridge.store.bind(key, skill_device, skill_user)
                bridge.event("Echo mit dem Skill verbunden.", key)
                session = bridge.current.get(key)
                if (session and session.state not in {"paused", "closed", "error", "finished"}
                        and session.broadcast.ready.is_set() and bridge.store.settings.public_url):
                    session.launch_requested = True
                    session.state = "waiting_echo"
                    session.error = ""
                    bridge.schedule_volume(key, min(bridge.volume_value.get(key, 30),
                                                    bridge.store.settings.max_volume))
                    return response([play_directive(bridge, session)])
                return response()

        playback = bridge.multiroom.playback_for_device(skill_device) if not paired_name else None
        if playback:
            # Sprach- und Tastensteuerung einer nativen Gruppe geht an deren AirPlay-Quelle.
            action = ACTIONS.get(name) or ACTIONS.get(kind)
            if action == "play" and kind.startswith("PlaybackController.") and \
                    bridge.multiroom.recently_launched(playback):
                return response()  # Alexa spiegelt unseren eigenen Gruppenstart als PlayCommandIssued zurück
            if action:
                was_paused = playback.state == "paused"
                await bridge.multiroom.command(playback, action, relaunch=False)
                if action in {"pause", "stop"}:
                    return response([{"type": "AudioPlayer.Stop"}])
                if action == "play" and was_paused and playback.session:
                    playback.session.launch_requested = True
                    return response([play_directive(bridge, playback.session)])
            return response()

        device = next((d for d in bridge.store.devices()
                       if d["skill_device_id"] == skill_device and d["skill_user_id"] == skill_user), None)
        if not device:
            if kind.startswith("AudioPlayer."):
                return response()
            return response(speech="Verbinde dieses Echo zuerst mit dem Code aus der Echo Bridge Einrichtung.")
        key = device["id"]
        session = bridge.current.get(key)

        if kind.startswith("AudioPlayer."):
            # Callbacks einer bereits abgelösten Session ignorieren.
            if not session or request.get("token") != session.id or session.state in {"closed", "paused"}:
                return response()
            if kind == "AudioPlayer.PlaybackStarted":
                session.state = "playing"
                session.error = ""
                pending_volume = bridge.pending_volumes.get(key)
                if pending_volume is not None:
                    bridge.schedule_volume(key, pending_volume)
                bridge.event("Echo bestätigt die Wiedergabe.", key)
            elif kind == "AudioPlayer.PlaybackFailed":
                session.state = "echo_error"
                session.error = "Alexa konnte den Stream nicht abspielen: " + str(
                    request.get("error", {}).get("type", "UNKNOWN"))[:100]
                bridge.event(session.error, key)
            elif kind == "AudioPlayer.PlaybackStopped":
                # Der Callback selbst darf keine Response-Directive enthalten.
                if key in bridge.multiroom.by_member:
                    # Das Echo ist in eine Multiroom-Gruppe gewechselt – kein Stopp durch den Nutzer.
                    bridge.spawn(bridge.end_session(key))
                elif session.state not in {"paused", "closed"}:
                    bridge.spawn(bridge.pause(key, origin="skill", expected=session.id))
            elif kind == "AudioPlayer.PlaybackFinished":
                session.state = "finished"
            return response()

        action = ACTIONS.get(name) or ACTIONS.get(kind)
        group = bridge.multiroom.by_member.get(key)
        if group:
            # Alexa sendet Gruppenbefehle mit der ID des Echos, das den Befehl gehört hat;
            # sie gelten für die gesamte Gruppe und deren AirPlay-Quelle, nicht für das Einzelgerät.
            if action:
                await bridge.multiroom.command(group, action)
                if action in {"pause", "stop"}:
                    return response([{"type": "AudioPlayer.Stop"}])
            # Auf einem Echo innerhalb einer laufenden Gruppe niemals einen Einzelstream starten.
            return response()
        if action:
            try:
                session = await bridge.command(key, action, origin="skill")
            except Exception:
                bridge.event("Sprachbefehl konnte die Quelle nicht erreichen.", key)
                # Audio-Controller-Callbacks ohne Sprachkontext dürfen kein outputSpeech enthalten.
                return response() if kind.startswith("PlaybackController.") else response(
                    speech="Die AirPlay Quelle ist gerade nicht erreichbar.")
            if action in {"pause", "stop"}:
                return response([{"type": "AudioPlayer.Stop"}])
            if action == "play" and session:
                return response([play_directive(bridge, session)])
            return response()

        if kind == "LaunchRequest" or name == "PlayAudio":
            if not bridge.store.settings.public_url:
                return response(speech="Bitte zuerst die öffentliche HTTPS Adresse einrichten.")
            if not session or session.state in {"paused", "closed", "error", "finished"}:
                return response(speech="Bitte starte zuerst Audio über AirPlay auf diesem Echo.")
            session.launch_requested = True
            return response([play_directive(bridge, session)])
        return response()
