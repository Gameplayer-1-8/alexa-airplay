"""Native Alexa multi-room playback (experimental): group test with a metronome."""
import asyncio
import contextlib
import json
import logging
import math
import secrets
import struct
import time

from .alexa import WHA_GROUP_TYPE
from .audio import AudioSession

LOG = logging.getLogger(__name__)
RATE = 44100
CHUNK_SECONDS = 0.2


def metronome_bar(amplitude=0.06, interval=0.5, beats=4):
    """One bar of quiet clicks (stereo s16le); the accented first beat makes room offsets audible."""
    beat_frames = int(RATE * interval)
    click_frames = int(RATE * 0.025)
    bar = bytearray(beat_frames * beats * 4)
    for beat in range(beats):
        frequency = 1760 if beat == 0 else 880
        for i in range(click_frames):
            window = 0.5 - 0.5 * math.cos(2 * math.pi * i / click_frames)
            value = int(amplitude * 32767 * window * math.sin(2 * math.pi * frequency * i / RATE))
            struct.pack_into("<hh", bar, (beat * beat_frames + i) * 4, value, value)
    return bytes(bar)


def chunks(bar, chunk_bytes=int(RATE * CHUNK_SECONDS) * 4):
    position = 0
    while True:
        chunk = bar[position:position + chunk_bytes]
        if len(chunk) < chunk_bytes:
            chunk += bar[:chunk_bytes - len(chunk)]
        position = (position + chunk_bytes) % len(bar)
        yield chunk


async def feed_realtime(session, source):
    """Feed PCM at wall-clock rate without accumulating sleep drift."""
    started = time.monotonic()
    for index, chunk in enumerate(source):
        if session.state in {"closed", "error"}:
            return
        await session.feed(chunk)
        await asyncio.sleep(max(0, started + (index + 1) * CHUNK_SECONDS - time.monotonic()))


async def group_test(bridge, member_keys, seconds, launch="text", amplitude=0.06,
                     wait_visible=True, add_key=None, relaunch=False, bitrate="192k"):
    """Create a temporary group, start the skill stream on it, then remove everything again.

    Optionally launch before the group shows up in the device list, and add one
    more Echo while playing. Returns a timeline. Nothing here is proof of audible
    or synchronous playback; the listener has to confirm that.
    """
    started = time.monotonic()
    report = []

    def note(event, **values):
        entry = {"t": round(time.monotonic() - started, 2), "event": event, **values}
        report.append(entry)
        LOG.info("Gruppentest: %s", json.dumps(entry, ensure_ascii=False))

    def echo(key):
        device = bridge.store.device(key)
        if not device or device["family"] not in {"ECHO", "KNIGHT", "ROOK"}:
            raise ValueError("Unbekanntes oder ungeeignetes Echo: " + str(key)[:40])
        return device

    devices = [echo(key) for key in member_keys]
    extra = echo(add_key) if add_key else None
    if len({d["id"] for d in devices}) < 2 or (extra and extra["id"] in {d["id"] for d in devices}):
        raise ValueError("Mindestens zwei verschiedene Echos auswählen; Zusatz-Echo nicht doppelt.")
    name = "Bridgetest" + secrets.token_hex(2)
    group = await bridge.alexa.create_wha_group(name, [(d["id"], d["device_type"]) for d in devices])
    note("group_created", name=name, members=[d["name"] for d in devices])
    session = feeder = None
    group_device = {"id": group["id"], "device_type": WHA_GROUP_TYPE, "family": "WHA",
                    "raw": json.dumps({"clusterMembers": [d["id"] for d in devices]})}

    async def start(timeout):
        before = len(session.fetches)
        bridge.group_launch = {"session": session, "deadline": time.monotonic() + 30}
        if launch == "skill":
            status = await bridge.alexa.launch_skill(group["id"], WHA_GROUP_TYPE)
        else:
            status = await bridge.alexa.text_command(
                group["id"], WHA_GROUP_TYPE, f"sage {bridge.store.settings.invocation} spiele audio")
        note("launch_sent", mode=launch, target="group", status=status)
        deadline = time.monotonic() + timeout
        while len(session.fetches) == before and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        return len(session.fetches) > before

    try:
        if wait_visible:
            await bridge.alexa.wait_wha_device(group["id"])
            note("group_device_visible")
        session = AudioSession("group:" + group["id"], bitrate)
        session.note = note
        await session.start()
        bridge.sessions[session.id] = session
        feeder = asyncio.create_task(feed_realtime(session, chunks(metronome_bar(amplitude))))
        await asyncio.wait_for(session.broadcast.ready.wait(), 10)
        playing = await start(30 if wait_visible else 8)
        if not playing and not wait_visible:
            await bridge.alexa.wait_wha_device(group["id"])
            note("retry_after_group_device_visible")
            playing = await start(30)
        if not playing:
            note("no_stream_request")
        elif extra:
            await asyncio.sleep(8)
            devices.append(extra)
            await bridge.alexa.update_wha_group(group["id"], name, [(d["id"], d["device_type"]) for d in devices])
            note("member_added", name=extra["name"])
            if relaunch:
                await bridge.alexa.wait_wha_device(group["id"], members=[d["id"] for d in devices])
                note("membership_visible")
                note("relaunched", ok=await start(30))
            await asyncio.sleep(seconds)
        else:
            await asyncio.sleep(seconds)
    finally:
        bridge.group_launch = None
        if session:
            with contextlib.suppress(Exception):
                await bridge.alexa.pause(group_device)
                note("pause_sent")
            note("stream_requests", requests=[
                {**f, "t": round(f["at"] - started, 2)} for f in session.fetches], bitrate=bitrate)
            if feeder:
                feeder.cancel()
            await session.close()
            bridge.sessions.pop(session.id, None)
        try:
            # Delete with the current membership, which may differ after an update.
            current = next((g for g in await bridge.alexa.wha_groups() if g.get("id") == group["id"]), group)
            await bridge.alexa.delete_wha_group(current)
            remaining = [g for g in await bridge.alexa.wha_groups() if g.get("id") == group["id"]]
            note("group_deleted", verified=not remaining)
        except Exception as exc:
            note("group_delete_failed", error=str(exc)[:200], group=name)
    return report


class GroupPlayback:
    """One AirPlay multi-selection mirrored as a native Alexa multi-room group."""

    def __init__(self, selection):
        self.selection = selection          # sender IP: one phone plays one stream to all its targets
        self.members = []                   # receiver keys (Amazon serial numbers)
        self.group = None                   # WHA group as returned by Amazon
        self.session = None                 # the one shared AudioSession
        self.leader = None                  # receiver whose PCM feeds the session
        self.skill_device = None            # opaque skill device ID of the group
        self.state = "starting"             # starting, launching, playing, paused, ended
        self.started = asyncio.Event()      # set by the group's PlaybackStarted
        self.pcm_seen = False
        self.last_pcm = 0.0
        self.failed = False
        self.paused_by = None               # "source" (iPhone) or "alexa"
        self.pause_task = None
        self.relaunched_at = 0.0
        self.task = None


class Multiroom:
    """Turn AirPlay 2 multi-selections into native Alexa groups with one shared stream.

    Per sender: create (or re-staff) the group, wait until Amazon lists it, start
    the bridge skill on the group device and answer its LaunchRequest with the
    shared stream. Membership changes are written in place and need a relaunch,
    because Alexa does not add members to a running playback.

    iOS renegotiates every session (new connection, often a new group UUID) while
    speakers are added, so selections are grouped by sender, changes are applied
    once they settle, and departures only count after a grace period.
    """

    COLLECT_SECONDS = 0.4  # a lone selection waits this long for companions
    SETTLE_SECONDS = 0.8   # apply membership changes once no new event came for this long
    MAX_WAIT_SECONDS = 2.5
    REMOVE_GRACE = 3.0     # a member that left must stay away this long before it is removed
    PAUSE_GRACE = 2.0      # iOS pauses briefly around track changes and regrouping
    START_TIMEOUT = 10.0   # wait this long for the group's PlaybackStarted

    def __init__(self, bridge):
        self.bridge = bridge
        self.groups = {}
        self.by_member = {}
        self.skill_devices = {}
        self.departed = {}
        self.lock = asyncio.Lock()
        self.reconcile_task = None
        self.dirty_since = None
        self.individual = {}
        self.standby = None  # an ended group kept for re-staffing: {"group", "skill_device", "task"}

    @property
    def enabled(self):
        return self.bridge.store.settings.multiroom

    def sender_of(self, key):
        member = self.bridge.airplay_selections.members.get(key)
        return member.sender if member else None

    def peers(self, key):
        sender = self.sender_of(key)
        return [k for k, m in self.bridge.airplay_selections.members.items()
                if sender and m.sender == sender and k in self.bridge.receivers]

    # --- selection events -------------------------------------------------

    def selected(self, key):
        """A receiver was chosen; decide between a single Echo and a group."""
        task = self.individual.pop(key, None)
        if task:
            task.cancel()
        self.departed.pop(key, None)
        if not self.enabled:
            self.individual[key] = self.bridge.spawn(self.bridge.source_selected(key))
        elif len(self.peers(key)) >= 2 or key in self.by_member or self.sender_of(key) in self.groups:
            self.schedule()
        else:
            self.individual[key] = self.bridge.spawn(self.start_individual(key))

    def deselected(self, key):
        task = self.individual.pop(key, None)
        if task:
            task.cancel()
        if key in self.by_member:
            self.departed[key] = time.monotonic()
            self.schedule()
            self.bridge.spawn(self.recheck(self.REMOVE_GRACE + 0.2))
        else:
            self.bridge.source_deselected(key)

    async def start_individual(self, key):
        await asyncio.sleep(self.COLLECT_SECONDS)
        self.individual.pop(key, None)
        if (key in self.bridge.airplay_selections.members and len(self.peers(key)) < 2
                and key not in self.by_member and self.sender_of(key) not in self.groups):
            await self.bridge.source_selected(key)

    def schedule(self, delay=None):
        now = time.monotonic()
        if self.dirty_since is None:
            self.dirty_since = now
        if self.reconcile_task and not self.reconcile_task.done():
            if now - self.dirty_since >= self.MAX_WAIT_SECONDS:
                return  # changes keep coming: let the pending run fire
            self.reconcile_task.cancel()
        self.reconcile_task = self.bridge.spawn(
            self.debounced(self.SETTLE_SECONDS if delay is None else delay))

    async def debounced(self, delay):
        await asyncio.sleep(delay)
        self.dirty_since = None
        # Shielded: a later selection event must not cancel an Amazon call halfway.
        await asyncio.shield(self.reconcile())

    async def recheck(self, delay):
        await asyncio.sleep(delay)
        self.schedule(0)

    # --- reconciliation -----------------------------------------------------

    def desired(self):
        now = time.monotonic()
        wanted = {}
        for key, member in self.bridge.airplay_selections.members.items():
            if key in self.bridge.receivers:
                wanted.setdefault(member.sender, []).append(key)
        # A member that just left stays for a moment: iOS renegotiates sessions while
        # regrouping, and a flapping member must not tear the group down.
        for key, since in list(self.departed.items()):
            playback = self.by_member.get(key)
            if now - since > self.REMOVE_GRACE or not playback or key not in self.bridge.receivers:
                if now - since > self.REMOVE_GRACE:
                    self.departed.pop(key, None)
                continue
            members = wanted.setdefault(playback.selection, [])
            if key not in members:
                members.append(key)
        return {sender: sorted(members) for sender, members in wanted.items() if len(members) >= 2}

    async def reconcile(self):
        async with self.lock:
            wanted = self.desired() if self.enabled else {}
            for sender, playback in list(self.groups.items()):
                if sender not in wanted:
                    await self.end(playback)
            for sender, members in wanted.items():
                playback = self.groups.get(sender)
                if playback is None:
                    playback = GroupPlayback(sender)
                    self.groups[sender] = playback
                    await self.start(playback, members)
                elif set(members) != set(playback.members):
                    await self.change(playback, members)

    def assign(self, playback, members):
        for key in playback.members:
            if self.by_member.get(key) is playback:
                self.by_member.pop(key)
        playback.members = list(members)
        for key in members:
            self.by_member[key] = playback
            task = self.individual.pop(key, None)
            if task:
                task.cancel()
        if playback.leader not in members:
            # Prefer a member that already delivers audio to a running single Echo.
            playing = [k for k in members
                       if (s := self.bridge.current.get(k)) and s.state == "playing"]
            playback.leader = (playing or members)[0]

    def amazon_members(self, playback):
        return [(key, self.bridge.store.device(key)["device_type"]) for key in playback.members]

    def names(self, playback):
        return [self.bridge.store.device(k)["name"] for k in playback.members]

    async def start(self, playback, members):
        bridge = self.bridge
        self.assign(playback, members)
        standby, self.standby = self.standby, None
        try:
            if standby:
                # Re-staffing a kept group takes ~1 s instead of ~4 s for a new one,
                # and its skill identity is already known.
                standby["task"].cancel()
                playback.group = standby["group"]
                playback.skill_device = standby["skill_device"]
                if playback.skill_device:
                    self.skill_devices[playback.skill_device] = playback
                await self.restaff(playback)
                bridge.event(f"Alexa-Gruppe wiederverwendet für {', '.join(self.names(playback))}.")
            else:
                name = "AirPlay " + secrets.token_hex(2)
                playback.group = await bridge.alexa.create_wha_group(name, self.amazon_members(playback))
                self.remember(playback.group["id"])
                bridge.event(f"Alexa-Gruppe für {', '.join(self.names(playback))} angelegt.")
            session = AudioSession("group:" + playback.group["id"])
            await session.start()
            # Only a started session may receive the leader's PCM.
            playback.session = session
            bridge.sessions[session.id] = session
            playback.task = bridge.spawn(self.prime(playback))
            await bridge.alexa.wait_wha_device(playback.group["id"], members=playback.members)
            await self.launch(playback)
        except Exception as exc:
            bridge.event(f"Gruppenwiedergabe fehlgeschlagen: {str(exc)[:160]}")
            LOG.exception("Group start failed")
            playback.failed = True
            await self.end(playback)

    async def restaff(self, playback):
        await self.bridge.alexa.update_wha_group(playback.group["id"], playback.group["name"],
                                                 self.amazon_members(playback))
        playback.group["members"] = [{"dsn": k, "deviceType": t, "speakerChannel": "all"}
                                     for k, t in self.amazon_members(playback)]

    async def change(self, playback, members):
        bridge = self.bridge
        self.assign(playback, members)
        try:
            await self.restaff(playback)
            await bridge.alexa.wait_wha_device(playback.group["id"], members=playback.members)
            bridge.event(f"Alexa-Gruppe geändert: {', '.join(self.names(playback))}.")
            if playback.state not in {"paused", "ended"}:
                await self.launch(playback)
        except Exception as exc:
            bridge.event(f"Gruppenänderung fehlgeschlagen: {str(exc)[:160]}")
            LOG.exception("Group change failed")

    async def stop_members(self, playback):
        """Stop single-Echo playback of members: Alexa ignores a group launch otherwise."""
        bridge = self.bridge
        for key in playback.members:
            session = bridge.current.get(key)
            if session and session.state not in {"closed", "paused", "error", "finished"}:
                with contextlib.suppress(Exception):
                    await bridge.alexa.pause(bridge.store.device(key))
                await bridge.end_session(key)

    async def request_launch(self, playback):
        status = await self.bridge.alexa.launch_skill(playback.group["id"], WHA_GROUP_TYPE)
        if status != 200:
            raise RuntimeError(f"Gruppenstart abgelehnt (HTTP {status}).")

    async def launch(self, playback):
        """Start the skill on the group and wait until Alexa confirms playback."""
        bridge = self.bridge
        for attempt in range(2):
            if playback.state == "ended" or (attempt and playback.state == "paused"):
                return
            playback.state = "launching"
            playback.started.clear()
            await self.stop_members(playback)
            playback.relaunched_at = time.monotonic()
            if playback.skill_device:
                await self.request_launch(playback)
            else:
                # The first LaunchRequest of a group comes from an unknown skill device ID.
                try:
                    device = await bridge.await_claim(
                        "group", playback, lambda: self.request_launch(playback), timeout=7)
                except TimeoutError:
                    bridge.event("Keine Skill-Anfrage von der Alexa-Gruppe – neuer Versuch.")
                    continue
                playback.skill_device = device
                self.skill_devices[device] = playback
            bridge.event("Wiedergabestart auf der Alexa-Gruppe angefordert.")
            try:
                await asyncio.wait_for(playback.started.wait(), self.START_TIMEOUT)
                return
            except TimeoutError:
                if playback.state in {"paused", "ended"}:
                    return
                bridge.event("Alexa-Gruppe bestätigt die Wiedergabe nicht – neuer Versuch.")
        raise RuntimeError("Alexa-Gruppe hat die Wiedergabe nicht bestätigt.")

    def recently_launched(self, playback, seconds=6):
        return time.monotonic() - playback.relaunched_at < seconds

    async def prime(self, playback):
        """Feed silence until the leader delivers PCM, so the Echos can connect early."""
        silence = bytes(int(RATE * CHUNK_SECONDS) * 4)
        while playback.state != "ended" and not playback.pcm_seen:
            await playback.session.feed(silence)
            await asyncio.sleep(CHUNK_SECONDS)

    async def end(self, playback):
        bridge = self.bridge
        if playback.state == "ended":
            return
        playback.state = "ended"
        playback.started.set()
        self.groups.pop(playback.selection, None)
        if playback.task:
            playback.task.cancel()
        self.skill_devices = {d: p for d, p in self.skill_devices.items() if p is not playback}
        remaining = [k for k in playback.members if self.by_member.get(k) is playback]
        for key in remaining:
            self.by_member.pop(key, None)
            self.departed.pop(key, None)
        if playback.pause_task:
            playback.pause_task.cancel()
        if playback.group:
            with contextlib.suppress(Exception):
                await bridge.alexa.pause(self.group_device(playback))
        if playback.session:
            await playback.session.close()
            bridge.sessions.pop(playback.session.id, None)
        if playback.group:
            linger = bridge.store.settings.multiroom_linger_seconds
            if linger and not playback.failed:
                self.park(playback, linger)
            else:
                await self.delete(playback.group)
        bridge.event("Alexa-Gruppenwiedergabe beendet.")
        # Receivers that stay selected on their own continue as single Echos.
        for key in remaining:
            if key in bridge.airplay_selections.members and key not in self.by_member:
                await bridge.source_selected(key)

    def park(self, playback, seconds):
        old = self.standby
        self.standby = {"group": playback.group, "skill_device": playback.skill_device}
        self.standby["task"] = self.bridge.spawn(self.expire(self.standby, seconds))
        if old:
            old["task"].cancel()
            self.bridge.spawn(self.delete(old["group"]))

    async def expire(self, standby, seconds):
        await asyncio.sleep(seconds)
        if self.standby is standby:
            self.standby = None
            await self.delete(standby["group"])

    @staticmethod
    def group_device(playback):
        return {"id": playback.group["id"], "device_type": WHA_GROUP_TYPE, "family": "WHA",
                "raw": json.dumps({"clusterMembers": playback.members})}

    # --- pause and resume -------------------------------------------------

    def source_event(self, key, code):
        """Handle paus/pend/pbeg/prsm/pres of a group member; True if it belongs to a group."""
        playback = self.by_member.get(key)
        if not playback or playback.state == "ended":
            return False
        if key != playback.leader:
            return True  # every member reports the same source state; follow the leader
        if code in {b"paus", b"pend"}:
            # While (re)launching, iOS is regrouping; such pauses are not the user pausing.
            if playback.state == "playing" and not (
                    playback.pause_task and not playback.pause_task.done()):
                playback.pause_task = self.bridge.spawn(self.pause_after_grace(playback))
        else:
            if playback.pause_task:
                playback.pause_task.cancel()
                playback.pause_task = None
            if playback.state == "paused" and playback.paused_by == "source":
                self.resume(playback)
        return True

    async def pause_after_grace(self, playback):
        await asyncio.sleep(self.PAUSE_GRACE)
        # The audio decides: a pause message while PCM keeps flowing is no pause.
        if playback.state != "playing" or time.monotonic() - playback.last_pcm < self.PAUSE_GRACE - 0.3:
            return
        playback.state = "paused"
        playback.paused_by = "source"
        with contextlib.suppress(Exception):
            await self.bridge.alexa.pause(self.group_device(playback))
        self.bridge.event("AirPlay pausiert – Alexa-Gruppe pausiert.")

    def resume(self, playback):
        if playback.state != "paused":
            return
        playback.state = "launching"
        playback.paused_by = None
        self.bridge.spawn(self.relaunch(playback))

    async def relaunch(self, playback):
        async with self.lock:
            if playback.state in {"ended", "paused"}:
                return  # ended meanwhile, or paused again before the lock was free
            try:
                await self.launch(playback)
            except Exception as exc:
                self.bridge.event(f"Gruppe konnte nicht fortgesetzt werden: {str(exc)[:120]}")

    async def delete(self, group):
        try:
            groups = await self.bridge.alexa.wha_groups()
            current = next((g for g in groups if g.get("id") == group["id"]), None)
            if current:
                await self.bridge.alexa.delete_wha_group(current)
            self.forget(group["id"])
        except Exception as exc:
            self.bridge.event(f"Alexa-Gruppe konnte nicht gelöscht werden: {str(exc)[:120]}")

    # --- ownership journal ------------------------------------------------

    def remember(self, group_id):
        owned = self.bridge.store.get("multiroom_groups", [])
        if group_id not in owned:
            self.bridge.store.set("multiroom_groups", owned + [group_id])

    def forget(self, group_id):
        owned = self.bridge.store.get("multiroom_groups", [])
        self.bridge.store.set("multiroom_groups", [g for g in owned if g != group_id])

    async def cleanup(self):
        """Delete groups that an earlier run created but could not remove (crash, restart)."""
        owned = self.bridge.store.get("multiroom_groups", [])
        if not owned or not self.bridge.alexa.ready:
            return
        for group in await self.bridge.alexa.wha_groups():
            if group.get("id") in owned:
                with contextlib.suppress(Exception):
                    await self.bridge.alexa.delete_wha_group(group)
        self.bridge.store.set("multiroom_groups", [])

    # --- audio and skill routing --------------------------------------------

    async def pcm(self, key, data):
        """Return True if the PCM belongs to a group playback (only the leader feeds it)."""
        playback = self.by_member.get(key)
        if not playback:
            return False
        if key == playback.leader and playback.session and playback.state != "ended":
            playback.pcm_seen = True
            playback.last_pcm = time.monotonic()
            if playback.state == "paused" and playback.paused_by == "source":
                # Audio again without a resume message: the iPhone plays again.
                self.resume(playback)
            await playback.session.feed(data)
        individual = self.bridge.current.get(key)
        # Until the group plays, an already running single Echo keeps its own stream.
        return not (playback.state != "playing" and individual
                    and individual.state not in {"closed", "paused", "error", "finished"})

    def playback_for_device(self, skill_device):
        playback = self.skill_devices.get(skill_device)
        return playback if playback and playback.state != "ended" else None

    def playback_for_session(self, session_id):
        return next((p for p in self.groups.values() if p.session and p.session.id == session_id), None)

    async def player_event(self, playback, kind):
        bridge = self.bridge
        if kind == "AudioPlayer.PlaybackStarted":
            playback.state = "playing"
            playback.started.set()
            bridge.event("Alexa-Gruppe spielt.")
            # Members now play the group stream; their single streams can end silently.
            for key in playback.members:
                if key in bridge.current:
                    await bridge.end_session(key)
        elif (kind == "AudioPlayer.PlaybackStopped" and playback.state == "playing"
              and not self.recently_launched(playback)):
            await self.command(playback, "pause")
        elif kind == "AudioPlayer.PlaybackFailed":
            bridge.event("Alexa-Gruppe konnte den Stream nicht abspielen.")

    async def command(self, playback, action, relaunch=True):
        """Pause, resume or skip from Alexa (group or member Echo): act on group and iPhone.

        relaunch=False: the caller answers the group's own request with a play directive.
        """
        bridge = self.bridge
        receiver = bridge.receivers.get(playback.leader)
        if action in {"pause", "stop"}:
            if playback.pause_task:
                playback.pause_task.cancel()
            playback.state = "paused"
            # Only an explicit resume restarts: without a back channel the iPhone keeps streaming.
            playback.paused_by = "alexa"
            with contextlib.suppress(Exception):
                await bridge.alexa.pause(self.group_device(playback))
        if receiver:
            with contextlib.suppress(Exception):
                await receiver.command("pause" if action == "stop" else action)
        if action == "play" and playback.state == "paused":
            playback.paused_by = None
            playback.state = "launching"
            playback.relaunched_at = time.monotonic()
            if relaunch:
                bridge.spawn(self.relaunch(playback))
        if action in {"next", "previous"}:
            bridge.event("Titelsprung an die AirPlay-Quelle gesendet.")

    def status(self):
        return [{"members": self.names(p), "state": p.state, "leader": p.leader and
                 self.bridge.store.device(p.leader)["name"],
                 "group": p.group and p.group.get("name")} for p in self.groups.values()] + (
            [{"members": [], "state": "standby", "leader": None, "group": self.standby["group"]["name"]}]
            if self.standby else [])
