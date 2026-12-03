import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from echo_bridge.bridge import Bridge
from echo_bridge.store import Store
from echo_bridge.skill import Skill


async def test_stale_pause_does_not_stop_replacement_session(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    current = SimpleNamespace(id="new", state="playing", close=AsyncMock())
    bridge.current["room"] = current
    await bridge.pause("room", origin="skill", expected="old")
    current.close.assert_not_awaited()
    assert current.state == "playing"
    store.close()


async def test_airplay2_resume_reopens_paused_input(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    bridge.pause_until["room"] = float("inf")
    await bridge.metadata("room", b"ssnc", b"pres", b"")
    assert "room" not in bridge.pause_until
    store.close()


async def test_failed_echo_start_does_not_retry_for_every_pcm_chunk(tmp_path):
    store = Store(tmp_path)
    store.set("settings", {"public_url": "https://echo.example.com", "skill_id": "skill"})
    store.upsert_devices([{"serialNumber": "s1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    store.bind("s1", "d1", "u1")
    bridge = Bridge(store)
    ready = asyncio.Event()
    ready.set()
    session = SimpleNamespace(id="session", state="starting", error="", launch_requested=True,
                              broadcast=SimpleNamespace(ready=ready), feed=AsyncMock())
    bridge.current["s1"] = session
    bridge.alexa.volume = AsyncMock()
    bridge.alexa.launch = AsyncMock(side_effect=TimeoutError)
    await bridge.launch_when_ready("s1", session)
    assert session.state == "echo_error"
    for _ in range(10):
        await bridge.pcm("s1", b"audio")
    bridge.alexa.launch.assert_awaited_once()
    assert session.feed.await_count == 10
    assert bridge.current["s1"] is session
    store.close()


async def test_volume_updates_coalesce_without_cancelling_in_flight_command(tmp_path):
    store = Store(tmp_path)
    store.upsert_devices([{"serialNumber": "s1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    bridge = Bridge(store)
    bridge.alexa.ready = True
    bridge.alexa.volume = AsyncMock()
    for level in (20, 25, 40):
        bridge.schedule_volume("s1", level)
    await bridge.volume_tasks["s1"]
    bridge.alexa.volume.assert_awaited_once()
    assert bridge.alexa.volume.call_args.args[1] == 40
    store.close()


async def test_first_stream_pairs_and_starts_echo_without_spoken_command(tmp_path):
    store = Store(tmp_path)
    store.set("settings", {"public_url": "https://echo.example.com", "skill_id": "skill"})
    store.upsert_devices([{"serialNumber": "s1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    bridge = Bridge(store)
    skill = Skill(bridge)
    ready = asyncio.Event()
    ready.set()
    session = SimpleNamespace(id="audio", state="starting", error="", launch_requested=True,
                              created=time.time(), broadcast=SimpleNamespace(ready=ready))
    bridge.current["s1"] = session
    bridge.alexa.ready = True
    bridge.alexa.volume = AsyncMock()
    bridge.alexa.launch = AsyncMock()
    replies = []

    async def launch_skill(serial, device_type):
        # The skill launched by ID answers with an anonymous LaunchRequest.
        assert (serial, device_type) == ("s1", "echo")
        replies.append(await skill.handle({"context": {"System": {
            "device": {"deviceId": "opaque-device"}, "user": {"userId": "user"}}},
            "request": {"type": "LaunchRequest", "requestId": "auto-pair"}}))
        return 200

    bridge.alexa.launch_skill = AsyncMock(side_effect=launch_skill)
    await bridge.launch_when_ready("s1", session)
    assert store.device("s1")["skill_device_id"] == "opaque-device"
    assert session.state == "waiting_echo"
    assert replies[0]["response"]["directives"][0]["audioItem"]["stream"]["token"] == "audio"
    assert "outputSpeech" not in replies[0]["response"]
    bridge.alexa.launch.assert_not_awaited()
    assert bridge.pending_claim is None
    store.close()


async def test_concurrent_auto_connections_send_one_command(tmp_path):
    store = Store(tmp_path)
    store.set("settings", {"skill_id": "skill"})
    store.upsert_devices([{"serialNumber": "s1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    bridge = Bridge(store)
    bridge.alexa.ready = True

    async def launch_skill(serial, device_type):
        await asyncio.sleep(0.01)
        claim = bridge.take_claim("opaque")
        store.bind(claim["target"], "opaque", "user")
        return 200

    bridge.alexa.launch_skill = AsyncMock(side_effect=launch_skill)
    await asyncio.gather(bridge.auto_pair("s1"), bridge.auto_pair("s1"))
    bridge.alexa.launch_skill.assert_awaited_once()
    assert bridge.pending_claim is None and store.device("s1")["skill_device_id"] == "opaque"
    store.close()


def receiver(mode="airplay2"):
    return SimpleNamespace(connected=True, available=True, device={"airplay_mode": mode})


async def test_idle_airplay2_connection_does_not_start_an_echo(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    bridge.receivers["room"] = receiver()
    bridge.create_session = AsyncMock()
    await bridge.airplay_connection("room", True)
    bridge.create_session.assert_not_awaited()
    store.close()


async def test_negotiated_session_starts_and_departure_ends_it(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    bridge.receivers["room"] = receiver()
    bridge.pause_until["room"] = float("inf")
    bridge.source_selected = AsyncMock()
    bridge.multiroom.COLLECT_SECONDS = 0.01
    gid = "f2a1c7a0-3b7e-4d0c-9a51-1d2f7f5b9e10"
    await bridge.metadata("room", b"ssnc", b"bgid", f"4\n192.168.0.20\n{gid}".encode())
    await asyncio.sleep(0.05)  # a single selection starts after the collection window
    bridge.source_selected.assert_awaited_once_with("room")
    assert "room" not in bridge.pause_until
    session = SimpleNamespace(id="s", state="playing")
    bridge.current["room"] = session
    bridge.schedule_source_end = lambda key, session_id: ended.append((key, session_id))
    ended = []
    await bridge.metadata("room", b"ssnc", b"bend", b"4")
    assert ended == [("room", "s")]
    assert not bridge.source_active("room")
    store.close()


async def test_classic_receivers_still_start_on_connection(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    bridge.receivers["room"] = receiver("classic")
    bridge.source_selected = AsyncMock()
    await bridge.airplay_connection("room", True)
    bridge.source_selected.assert_awaited_once_with("room")
    store.close()
