import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from echo_bridge.bridge import Bridge
from echo_bridge.skill import Skill, interaction_model
from echo_bridge.store import Settings, Store


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path)
    store.set("settings", Settings(public_url="https://echo.example.com", skill_id="skill").model_dump())
    store.upsert_devices([{"serialNumber": "room1", "accountName": "Room",
                           "deviceFamily": "ECHO", "deviceType": "echo"}])
    bridge = Bridge(store)
    yield store, bridge, Skill(bridge)
    store.close()


def envelope(name, request_id="r1", device="d1", user="u1"):
    return {"context": {"System": {"device": {"deviceId": device}, "user": {"userId": user}}},
            "request": {"type": "IntentRequest", "requestId": request_id,
                        "intent": {"name": name}}}


@pytest.mark.parametrize("separator", ["", ".", ",", " "])
async def test_pairing_requires_valid_code_and_binds_opaque_ids(setup, separator):
    store, bridge, skill = setup
    code = bridge.pair_code("room1")
    data = envelope("PairDevice")
    formatted = code[:3] + separator + code[3:]
    data["request"]["intent"]["slots"] = {"code": {"value": formatted}}
    await skill.handle(data)
    assert store.device("room1")["skill_device_id"] == "d1"
    assert store.device("room1")["skill_user_id"] == "u1"
    assert code not in bridge.pairings
    other = envelope("PairDevice", request_id="r2", device="attacker", user="u2")
    other["request"]["intent"]["slots"] = {"code": {"value": code}}
    await skill.handle(other)
    assert store.device("room1")["skill_device_id"] == "d1"


async def test_duplicate_skip_executes_once(setup):
    store, bridge, skill = setup
    store.bind("room1", "d1", "u1")
    bridge.command = AsyncMock(return_value=None)
    data = envelope("AMAZON.NextIntent")
    result1, result2 = await asyncio.gather(skill.handle(data), skill.handle(data))
    assert result1 == result2
    bridge.command.assert_awaited_once_with("room1", "next", origin="skill")


async def test_wrong_user_cannot_control_a_paired_device(setup):
    store, bridge, skill = setup
    store.bind("room1", "d1", "u1")
    bridge.command = AsyncMock()
    await skill.handle(envelope("AMAZON.NextIntent", user="different"))
    bridge.command.assert_not_awaited()


async def test_stale_playback_event_cannot_change_new_session(setup):
    store, bridge, skill = setup
    store.bind("room1", "d1", "u1")
    session = SimpleNamespace(id="new", state="starting", error="")
    bridge.current["room1"] = session
    data = envelope("")
    data["request"] = {"type": "AudioPlayer.PlaybackStarted", "requestId": "event1", "token": "old"}
    await skill.handle(data)
    assert session.state == "starting"
    data["request"].update(requestId="event2", token="new")
    await skill.handle(data)
    assert session.state == "playing"


async def test_pause_returns_stop_directive(setup):
    store, bridge, skill = setup
    store.bind("room1", "d1", "u1")
    bridge.command = AsyncMock()
    result = await skill.handle(envelope("AMAZON.PauseIntent"))
    assert result["response"]["directives"] == [{"type": "AudioPlayer.Stop"}]
    bridge.command.assert_awaited_once_with("room1", "pause", origin="skill")


def test_model_contains_all_transport_intents():
    intents = {x["name"] for x in interaction_model()["interactionModel"]["languageModel"]["intents"]}
    assert {"AMAZON.NextIntent", "AMAZON.PreviousIntent", "AMAZON.PauseIntent",
            "AMAZON.ResumeIntent", "PairDevice", "PlayAudio"} <= intents
