import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from echo_bridge.alexa import WHA_GROUP_TYPE, wha_payload
from echo_bridge.bridge import Bridge
from echo_bridge.multiroom import CHUNK_SECONDS, RATE, GroupPlayback, chunks, metronome_bar
from echo_bridge.skill import Skill
from echo_bridge.store import Settings, Store


def test_wha_payload_matches_app_contract():
    payload = wha_payload(None, "Gruppe", [("s1", "t1"), ("s2", "t2")])
    assert payload == {"groupId": None, "groupType": WHA_GROUP_TYPE, "name": "Gruppe",
                       "spaceId": None, "spaceName": None, "isCustomName": True,
                       "members": [{"dsn": "s1", "deviceType": "t1", "speakerChannel": "all"},
                                   {"dsn": "s2", "deviceType": "t2", "speakerChannel": "all"}]}


def test_metronome_is_quiet_and_chunked_continuously():
    bar = metronome_bar()
    assert len(bar) == RATE * 2 * 4
    peak = max(abs(int.from_bytes(bar[i:i + 2], "little", signed=True)) for i in range(0, len(bar), 2))
    assert 0 < peak <= 0.06 * 32767
    source = chunks(bar)
    pieces = [next(source) for _ in range(11)]
    assert all(len(p) == int(RATE * CHUNK_SECONDS) * 4 for p in pieces)
    # Ten 200 ms chunks are exactly one bar, so the eleventh starts the next bar.
    assert b"".join(pieces[:10]) == bar and pieces[10] == pieces[0]


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path)
    store.set("settings", Settings(public_url="https://echo.example.com", skill_id="skill").model_dump())
    store.upsert_devices([{"serialNumber": "room1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    bridge = Bridge(store)
    yield store, bridge, Skill(bridge)
    store.close()


def launch_request(request_id="r1", device="group-device"):
    return {"context": {"System": {"device": {"deviceId": device}, "user": {"userId": "u1"}}},
            "request": {"type": "LaunchRequest", "requestId": request_id}}


def group_session(bridge, notes):
    session = SimpleNamespace(id="sess", device_id="group:g1", created=time.time(),
                              launch_requested=False, note=lambda event, **v: notes.append((event, v)))
    bridge.sessions[session.id] = session
    return session


async def test_pending_group_launch_claims_unpaired_launch_once(setup):
    store, bridge, skill = setup
    notes = []
    session = group_session(bridge, notes)
    bridge.group_launch = {"session": session, "deadline": time.monotonic() + 30}
    result = await skill.handle(launch_request())
    directive = result["response"]["directives"][0]
    assert directive["type"] == "AudioPlayer.Play"
    assert directive["audioItem"]["stream"]["token"] == "sess"
    assert bridge.group_launch is None and session.launch_requested
    assert notes[0][0] == "skill_request" and notes[0][1]["device"].startswith("ungekoppelt:")
    # A second launch is not hijacked once the pending launch was consumed.
    second = await skill.handle(launch_request("r2"))
    assert "directives" not in second["response"]


async def test_expired_group_launch_is_ignored(setup):
    store, bridge, skill = setup
    session = group_session(bridge, [])
    bridge.group_launch = {"session": session, "deadline": time.monotonic() - 1}
    result = await skill.handle(launch_request())
    assert "directives" not in result["response"]


async def test_group_audio_player_events_are_recorded_silently(setup):
    store, bridge, skill = setup
    notes = []
    group_session(bridge, notes)
    data = launch_request()
    data["request"] = {"type": "AudioPlayer.PlaybackStarted", "requestId": "r3", "token": "sess"}
    result = await skill.handle(data)
    assert result["response"] == {"shouldEndSession": True}
    assert notes == [("AudioPlayer.PlaybackStarted", {"error": None})]


async def test_pair_claim_binds_the_anonymous_launch(setup):
    store, bridge, skill = setup
    claim = {"kind": "pair", "target": "room1", "event": asyncio.Event(),
             "deadline": time.monotonic() + 10, "skill_device": None}
    bridge.pending_claim = claim
    result = await skill.handle(launch_request(device="new-echo"))
    assert store.device("room1")["skill_device_id"] == "new-echo"
    assert claim["event"].is_set() and claim["skill_device"] == "new-echo"
    assert "outputSpeech" not in result["response"]


async def test_group_claim_and_group_voice_control(setup):
    store, bridge, skill = setup
    playback = GroupPlayback(("ip", "uuid"))
    playback.session = SimpleNamespace(id="gs", created=time.time(), launch_requested=False)
    playback.state = "launching"
    bridge.pending_claim = {"kind": "group", "target": playback, "event": asyncio.Event(),
                            "deadline": time.monotonic() + 10, "skill_device": None}
    result = await skill.handle(launch_request(device="group-dev"))
    assert result["response"]["directives"][0]["audioItem"]["stream"]["token"] == "gs"
    assert bridge.multiroom.playback_for_device("group-dev") is playback
    bridge.multiroom.command = AsyncMock()
    pause = launch_request("r2", device="group-dev")
    pause["request"] = {"type": "IntentRequest", "requestId": "r2", "intent": {"name": "AMAZON.PauseIntent"}}
    result = await skill.handle(pause)
    bridge.multiroom.command.assert_awaited_once_with(playback, "pause", relaunch=False)
    assert result["response"]["directives"] == [{"type": "AudioPlayer.Stop"}]


def select(bridge, key, connection, gid="f2a1c7a0-3b7e-4d0c-9a51-1d2f7f5b9e10", ip="192.168.0.20"):
    bridge.airplay_selections.metadata(key, b"bgid", f"{connection}\n{ip}\n{gid}".encode())


async def test_single_selection_starts_alone_and_second_member_makes_a_group(setup):
    store, bridge, skill = setup
    bridge.receivers = {"a": object(), "b": object()}
    bridge.multiroom.COLLECT_SECONDS = 0.01
    bridge.multiroom.SETTLE_SECONDS = 0.01
    bridge.source_selected = AsyncMock()
    bridge.multiroom.reconcile = AsyncMock()
    select(bridge, "a", 1)
    bridge.multiroom.selected("a")
    await asyncio.sleep(0.05)
    bridge.source_selected.assert_awaited_once_with("a")
    select(bridge, "b", 2)
    bridge.multiroom.selected("b")
    await asyncio.sleep(0.05)
    bridge.multiroom.reconcile.assert_awaited_once()
    assert bridge.multiroom.desired() == {"192.168.0.20": ["a", "b"]}


async def test_only_the_leader_feeds_the_group_stream(setup):
    store, bridge, skill = setup
    playback = GroupPlayback(("ip", "uuid"))
    playback.session = SimpleNamespace(feed=AsyncMock())
    playback.state = "playing"
    bridge.multiroom.assign(playback, ["a", "b"])
    assert playback.leader == "a"
    assert await bridge.multiroom.pcm("a", b"x") and await bridge.multiroom.pcm("b", b"y")
    playback.session.feed.assert_awaited_once_with(b"x")
    assert not await bridge.multiroom.pcm("c", b"z")


class FakeSession:
    def __init__(self, device_id, bitrate=None):
        self.id, self.device_id, self.created = "gs", device_id, time.time()
        self.feed, self.close, self.state = AsyncMock(), AsyncMock(), "starting"

    async def start(self):
        pass


def confirm_launch(bridge, claimed):
    # Alexa answers a group start with a LaunchRequest and later PlaybackStarted.
    bridge.take_claim(claimed)
    for playback in bridge.multiroom.groups.values():
        playback.started.set()
    return 200


def receivers(*keys):
    return {k: SimpleNamespace(connected=True, device={"airplay_mode": "airplay2"}) for k in keys}


def fake_alexa(bridge, group, claimed="gdev"):
    alexa = bridge.alexa
    alexa.create_wha_group = AsyncMock(return_value=group)
    alexa.update_wha_group = AsyncMock()
    alexa.wait_wha_device = AsyncMock()
    alexa.launch_skill = AsyncMock(side_effect=lambda *a: confirm_launch(bridge, claimed))
    bridge.multiroom.REMOVE_GRACE = 0
    alexa.wha_groups = AsyncMock(return_value=[group])
    alexa.delete_wha_group = AsyncMock()
    alexa.pause = AsyncMock()
    return alexa


async def test_ended_group_is_kept_and_restaffed_instead_of_recreated(setup, monkeypatch):
    store, bridge, skill = setup
    store.upsert_devices([{"serialNumber": s, "accountName": s, "deviceFamily": "ECHO", "deviceType": "t"}
                          for s in ("a", "b", "c")])
    monkeypatch.setattr("echo_bridge.multiroom.AudioSession", FakeSession)
    group = {"id": "g1", "name": "AirPlay x", "members": [], "clusterType": "A3C9PE6TNYLTCH"}
    alexa = fake_alexa(bridge, group)
    bridge.receivers = receivers("a", "b", "c")
    bridge.source_selected = AsyncMock()
    select(bridge, "a", 1)
    select(bridge, "b", 2)
    await bridge.multiroom.reconcile()
    for key, connection in (("a", "1"), ("b", "2")):
        bridge.airplay_selections.metadata(key, b"bend", connection.encode())
    await bridge.multiroom.reconcile()
    alexa.delete_wha_group.assert_not_awaited()
    assert bridge.multiroom.standby["group"] is group
    # A new selection with other members re-staffs the kept group and needs no claim.
    other = "0b8e4c1e-6a43-4f43-9d4e-7c3d2b1a0f99"
    select(bridge, "b", 3, gid=other)
    select(bridge, "c", 4, gid=other)
    await bridge.multiroom.reconcile()
    alexa.create_wha_group.assert_awaited_once()
    alexa.update_wha_group.assert_awaited_once_with("g1", "AirPlay x", [("b", "t"), ("c", "t")])
    assert bridge.multiroom.standby is None
    assert bridge.multiroom.playback_for_device("gdev").members == ["b", "c"]
    assert alexa.launch_skill.await_count == 2


async def test_group_start_creates_launches_and_cleans_up(setup, monkeypatch):
    store, bridge, skill = setup
    store.set("settings", {**store.settings.model_dump(), "multiroom_linger_seconds": 0})
    store.upsert_devices([{"serialNumber": s, "accountName": s, "deviceFamily": "ECHO", "deviceType": "t"}
                          for s in ("a", "b")])
    monkeypatch.setattr("echo_bridge.multiroom.AudioSession", FakeSession)
    group = {"id": "g1", "name": "AirPlay x", "members": [], "clusterType": "A3C9PE6TNYLTCH"}
    alexa = fake_alexa(bridge, group)
    bridge.receivers = receivers("a", "b")
    select(bridge, "a", 1)
    select(bridge, "b", 2)
    await bridge.multiroom.reconcile()
    playback = bridge.multiroom.groups["192.168.0.20"]
    assert playback.skill_device == "gdev" and store.get("multiroom_groups") == ["g1"]
    alexa.launch_skill.assert_awaited_once_with("g1", WHA_GROUP_TYPE)
    bridge.airplay_selections.metadata("b", b"bend", b"2")
    bridge.multiroom.departed["b"] = 0  # departed long ago
    bridge.source_selected = AsyncMock()
    await bridge.multiroom.reconcile()
    alexa.delete_wha_group.assert_awaited_once_with(group)
    assert store.get("multiroom_groups") == [] and not bridge.multiroom.groups
    # The member that stays selected continues as a single Echo.
    bridge.source_selected.assert_awaited_once_with("a")


async def test_flapping_member_and_new_group_uuid_keep_the_group(setup, monkeypatch):
    """iOS renegotiates sessions (bend, new connection, new UUID) while regrouping."""
    store, bridge, skill = setup
    store.upsert_devices([{"serialNumber": s, "accountName": s, "deviceFamily": "ECHO", "deviceType": "t"}
                          for s in ("a", "b")])
    monkeypatch.setattr("echo_bridge.multiroom.AudioSession", FakeSession)
    group = {"id": "g1", "name": "AirPlay x", "members": [], "clusterType": "A3C9PE6TNYLTCH"}
    alexa = fake_alexa(bridge, group)
    bridge.multiroom.REMOVE_GRACE = 3.0
    bridge.receivers = receivers("a", "b")
    select(bridge, "a", 1)
    select(bridge, "b", 2)
    await bridge.multiroom.reconcile()
    bridge.airplay_selections.metadata("a", b"bend", b"1")
    bridge.multiroom.departed["a"] = time.monotonic()
    await bridge.multiroom.reconcile()  # "a" briefly gone: group stays as it is
    other = "0b8e4c1e-6a43-4f43-9d4e-7c3d2b1a0f99"
    select(bridge, "a", 3, gid=other)  # back with a new connection and a new group UUID
    bridge.multiroom.selected("a")
    await bridge.multiroom.reconcile()
    assert list(bridge.multiroom.groups) == ["192.168.0.20"]
    assert bridge.multiroom.groups["192.168.0.20"].members == ["a", "b"]
    alexa.create_wha_group.assert_awaited_once()
    alexa.update_wha_group.assert_not_awaited()
    alexa.launch_skill.assert_awaited_once()


async def test_member_echo_never_starts_a_single_stream(setup):
    store, bridge, skill = setup
    store.bind("room1", "d1", "u1")
    playback = GroupPlayback("192.168.0.20")
    playback.state = "playing"
    bridge.multiroom.assign(playback, ["room1", "other"])
    bridge.multiroom.command = AsyncMock()
    result = await skill.handle(launch_request(device="d1"))
    assert result["response"] == {"shouldEndSession": True}
    pause = launch_request("r2", device="d1")
    pause["request"] = {"type": "IntentRequest", "requestId": "r2", "intent": {"name": "AMAZON.PauseIntent"}}
    result = await skill.handle(pause)
    # The pause heard by a member Echo goes to the whole group and its iPhone.
    bridge.multiroom.command.assert_awaited_once_with(playback, "pause")
    assert result["response"]["directives"] == [{"type": "AudioPlayer.Stop"}]


async def test_alexa_echo_of_own_group_start_is_ignored(setup):
    store, bridge, skill = setup
    playback = GroupPlayback("192.168.0.20")
    playback.state = "launching"
    playback.relaunched_at = time.monotonic()
    bridge.multiroom.skill_devices["gdev"] = playback
    bridge.multiroom.command = AsyncMock()
    request = launch_request(device="gdev")
    request["request"] = {"type": "PlaybackController.PlayCommandIssued", "requestId": "r9"}
    result = await skill.handle(request)
    assert result["response"] == {"shouldEndSession": True}
    bridge.multiroom.command.assert_not_awaited()


async def test_iphone_pause_pauses_group_and_resume_relaunches(setup):
    store, bridge, skill = setup
    multiroom = bridge.multiroom
    multiroom.PAUSE_GRACE = 0.01
    playback = GroupPlayback(("ip", "uuid"))
    playback.group = {"id": "g1", "name": "AirPlay x", "members": []}
    playback.session = SimpleNamespace(feed=AsyncMock())
    playback.state = "playing"
    multiroom.assign(playback, ["a", "b"])
    bridge.alexa.pause = AsyncMock()
    multiroom.launch = AsyncMock()
    assert multiroom.source_event("b", b"paus")  # non-leader: belongs to the group, ignored
    assert playback.pause_task is None
    multiroom.source_event("a", b"paus")
    await asyncio.sleep(0.05)
    assert playback.state == "paused" and playback.paused_by == "source"
    bridge.alexa.pause.assert_awaited_once()
    multiroom.source_event("a", b"prsm")
    await asyncio.sleep(0.01)
    multiroom.launch.assert_awaited_once_with(playback)


async def test_short_track_change_pause_does_not_stop_the_group(setup):
    store, bridge, skill = setup
    multiroom = bridge.multiroom
    multiroom.PAUSE_GRACE = 0.05
    playback = GroupPlayback(("ip", "uuid"))
    playback.group = {"id": "g1", "name": "AirPlay x", "members": []}
    playback.state = "playing"
    multiroom.assign(playback, ["a", "b"])
    bridge.alexa.pause = AsyncMock()
    multiroom.source_event("a", b"pend")
    multiroom.source_event("a", b"pbeg")
    await asyncio.sleep(0.1)
    assert playback.state == "playing"
    bridge.alexa.pause.assert_not_awaited()


async def test_alexa_pause_is_not_undone_by_ongoing_iphone_audio(setup):
    store, bridge, skill = setup
    multiroom = bridge.multiroom
    playback = GroupPlayback(("ip", "uuid"))
    playback.session = SimpleNamespace(feed=AsyncMock())
    playback.state = "playing"
    multiroom.assign(playback, ["a", "b"])
    multiroom.launch = AsyncMock()
    await multiroom.command(playback, "pause")
    await multiroom.pcm("a", b"still streaming")
    await asyncio.sleep(0.01)
    assert playback.state == "paused"
    multiroom.launch.assert_not_awaited()


async def test_volume_goes_to_exactly_one_echo(setup):
    store, bridge, skill = setup
    bridge.alexa.behavior = AsyncMock(return_value=200)
    await bridge.alexa.volume({"id": "s1", "device_type": "t"}, 35)
    bridge.alexa.behavior.assert_awaited_once_with(
        "Alexa.DeviceControls.Volume", {"deviceType": "t", "deviceSerialNumber": "s1", "value": 35})
