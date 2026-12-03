import asyncio
import shutil
import sys

import pytest

from echo_bridge.receiver import Receiver


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("shairport-sync"),
                    reason="Requires Linux with installed Shairport Sync and Avahi")
async def test_two_receivers_have_independent_control_buses_and_release_ports(tmp_path):
    async def noop(*args):
        pass
    receivers = [
        Receiver({"id": f"integration-{i}", "name": f"Bridge Integration {i}", "port": 17800+i,
                  "airplay_mode": "classic"}, tmp_path / str(i), noop, noop)
        for i in range(2)
    ]
    try:
        for receiver in receivers:
            await receiver.start()
        assert all(r.available for r in receivers)
        assert receivers[0].dbus_process.pid != receivers[1].dbus_process.pid
        for i, receiver in enumerate(receivers):
            name = await receiver.properties.call_get("org.gnome.ShairportSync", "ServiceName")
            assert f"Bridge Integration {i}" in name.value
            reader, writer = await asyncio.open_connection("127.0.0.1", 17800+i)
            writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
            await writer.drain()
            result = await asyncio.wait_for(reader.read(4096), 5)
            assert b"200 OK" in result
            writer.close()
            await writer.wait_closed()
        await receivers[0].close()
        assert receivers[1].process.returncode is None
        name = await receivers[1].properties.call_get("org.gnome.ShairportSync", "ServiceName")
        assert "Bridge Integration 1" in name.value
    finally:
        for receiver in receivers:
            await receiver.close()
    assert all(r.process.returncode is not None and r.dbus_process.returncode is not None for r in receivers)
