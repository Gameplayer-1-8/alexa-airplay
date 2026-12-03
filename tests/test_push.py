import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from echo_bridge.bridge import Bridge
from echo_bridge.push import volume_changes
from echo_bridge.store import Store


def directive(command, payload):
    resource = {"command": command, "payload": json.dumps(payload)}
    return {"directive": {"payload": {"renderingUpdates": [{"resourceMetadata": json.dumps(resource)}]}}}


def test_volume_changes_are_parsed_and_mute_counts_as_zero():
    change = {"dopplerId": {"deviceSerialNumber": "s1", "deviceType": "t"}, "volumeSetting": 42, "isMuted": False}
    assert list(volume_changes(directive("PUSH_VOLUME_CHANGE", change))) == [("s1", 42)]
    assert list(volume_changes(directive("PUSH_VOLUME_CHANGE", {**change, "isMuted": True}))) == [("s1", 0)]
    assert list(volume_changes(directive("PUSH_AUDIO_PLAYER_STATE", change))) == []
    assert list(volume_changes({"directive": {"payload": {"renderingUpdates": [{"resourceMetadata": "{bad"}]}}})) == []


async def test_echo_volume_goes_to_airplay_but_own_writes_do_not_loop(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    receiver = SimpleNamespace(connected=True, device={"airplay_mode": "airplay2"}, set_volume=AsyncMock())
    bridge.receivers["s1"] = receiver
    bridge.airplay_selections.metadata("s1", b"bgid", b"1\n192.168.0.2\nf2a1c7a0-3b7e-4d0c-9a51-1d2f7f5b9e10")
    bridge.volume_value["s1"] = 30
    await bridge.echo_volume_changed("s1", 31)  # our own write echoed back with rounding
    receiver.set_volume.assert_not_awaited()
    await bridge.echo_volume_changed("s1", 55)
    receiver.set_volume.assert_awaited_once_with(55)
    assert bridge.volume_value["s1"] == 55
    store.close()


async def test_sender_echo_of_an_echo_volume_change_is_not_sent_back(tmp_path):
    store = Store(tmp_path)
    bridge = Bridge(store)
    receiver = SimpleNamespace(connected=True, device={"airplay_mode": "airplay2"}, set_volume=AsyncMock())
    bridge.receivers["s1"] = receiver
    bridge.airplay_selections.metadata("s1", b"bgid", b"1\n192.168.0.2\nf2a1c7a0-3b7e-4d0c-9a51-1d2f7f5b9e10")
    bridge.schedule_volume = lambda key, level: sent.append(level)
    sent = []
    await bridge.echo_volume_changed("s1", 7)
    # iOS answers with its own step (-27 dB = 10 %), which must not move the Echo again.
    await bridge.metadata("s1", b"ssnc", b"pvol", b"-27.00,0.00,0.00,0.00")
    assert sent == [] and bridge.volume_value["s1"] == 10
    store.close()
