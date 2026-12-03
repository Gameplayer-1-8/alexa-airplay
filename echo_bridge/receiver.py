import asyncio
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path

from .audio import terminate

LOG = logging.getLogger(__name__)


class MetadataProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue):
        self.queue = queue

    def datagram_received(self, data, addr):
        if len(data) >= 8 and not self.queue.full():
            self.queue.put_nowait((data[:4], data[4:8], data[8:]))


def has_established_client(port, proc_root="/proc/net"):
    """Prüft, ob auf diesem Port eine aktive AirPlay-Steuerverbindung besteht."""
    wanted = f":{int(port):04X}"
    for table in ("tcp", "tcp6"):
        try:
            lines = (Path(proc_root) / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            columns = line.split()
            if len(columns) > 3 and columns[1].upper().endswith(wanted) and columns[3] == "01":
                return True
    return False


class Receiver:
    def __init__(self, device, directory, on_pcm, on_metadata, on_connection=None):
        self.device = device
        self.directory = directory
        self.on_pcm = on_pcm
        self.on_metadata = on_metadata
        self.on_connection = on_connection
        self.connected = False
        self.process = None
        self.dbus_process = None
        self.bus = None
        self.remote = None
        self.properties = None
        self.transport = None
        self.tasks = []
        self.metadata = asyncio.Queue(256)
        self.stopping = False
        self.error = ""
        self.available = False

    async def start(self):
        from dbus_next.aio import MessageBus
        self.directory.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: MetadataProtocol(self.metadata), local_addr=("127.0.0.1", 0))
        metadata_port = self.transport.get_extra_info("sockname")[1]
        self.dbus_process = await asyncio.create_subprocess_exec(
            "dbus-daemon", "--session", "--nofork", "--print-address=1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        address = (await asyncio.wait_for(self.dbus_process.stdout.readline(), 5)).decode().strip()
        self.bus = await MessageBus(bus_address=address).connect()
        name = self.device["name"]
        # Ein Hash gibt jedem Receiver eine stabile PTP-Uhr, auch wenn der Gerätename geändert wird.
        clock = "/nqptp-eb-" + hashlib.sha256(self.device["id"].encode()).hexdigest()[:16]
        config = f"""
general = {{
  name = {json.dumps(name, ensure_ascii=False)};
  port = {int(self.device["port"])};
  service_type = "{self.device.get('airplay_mode', 'airplay2')}";
  output_backend = "stdout";
  airplay_device_id_offset = {int(self.device["port"])};
  ignore_volume_control = "yes";
  // Audio 1,8 s vor dem Abspielzeitpunkt freigeben (Standard 1,0 s): das Echo puffert ohnehin,
  // und AirPlay-Pakete treffen ca. 2 s im Voraus ein (lässt 0,2 s Reserve für Netz-Jitter).
  audio_backend_buffer_desired_length_in_seconds = 1.8;
  dbus_service_bus = "session";
  nqptp_shared_memory_interface_name = "{clock}";
}};
stdout = {{ output_rate = 44100; output_format = "S16_LE"; output_channels = 2; }};
metadata = {{
  enabled = "yes"; include_cover_art = "no";
  socket_address = "127.0.0.1"; socket_port = {metadata_port}; socket_msglength = 1400;
}};
sessioncontrol = {{ session_timeout = 120; }};
"""
        path = self.directory / "shairport.conf"
        path.write_text(config, encoding="utf-8")
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=address)
        self.process = await asyncio.create_subprocess_exec(
            "shairport-sync", "-c", str(path), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self.tasks = [
            asyncio.create_task(self.pump()),
            asyncio.create_task(self.read_errors()),
            asyncio.create_task(self.metadata_loop()),
            asyncio.create_task(self.watch_connection()),
        ]
        for _ in range(40):
            if self.process.returncode is not None:
                raise RuntimeError(self.error or "Shairport konnte nicht starten.")
            try:
                introspection = await self.bus.introspect("org.gnome.ShairportSync", "/org/gnome/ShairportSync")
                obj = self.bus.get_proxy_object("org.gnome.ShairportSync", "/org/gnome/ShairportSync", introspection)
                self.remote = obj.get_interface("org.gnome.ShairportSync.RemoteControl")
                self.properties = obj.get_interface("org.freedesktop.DBus.Properties")
                self.available = True
                return
            except Exception:
                await asyncio.sleep(0.25)
        raise RuntimeError("AirPlay-Steuerkanal konnte nicht gestartet werden.")

    async def watch_connection(self):
        while not self.stopping:
            connected = has_established_client(self.device["port"])
            if connected != self.connected:
                self.connected = connected
                if self.on_connection:
                    await self.on_connection(self.device["id"], connected)
            await asyncio.sleep(0.25)

    async def pump(self):
        failures = 0
        try:
            while data := await self.process.stdout.read(16384):
                try:
                    await self.on_pcm(self.device["id"], data)
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Eine fehlerhafte Echo-Sitzung darf den AirPlay-Empfänger nicht abbrechen;
                    # Shairports stdout weiter leeren und nur beim ersten Fehler in Folge loggen.
                    failures += 1
                    if failures == 1:
                        LOG.exception("Receiver PCM handler failure")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = f"Audioeingang: {type(exc).__name__}"
            LOG.exception("Receiver PCM failure")
        finally:
            self.available = False
            if not self.stopping:
                self.error = self.error or "AirPlay-Prozess wurde beendet."

    async def read_errors(self):
        while line := await self.process.stderr.readline():
            text = line.decode(errors="replace").strip()
            self.error = text[-240:]
            LOG.info("shairport[%s]: %s", self.device["port"], text)

    async def metadata_loop(self):
        while True:
            kind, code, data = await self.metadata.get()
            try:
                await self.on_metadata(self.device["id"], kind, code, data)
            except Exception:
                LOG.exception("Metadata handler failed")

    async def command(self, action):
        if not self.remote:
            raise RuntimeError("AirPlay-Steuerung ist noch nicht verfügbar.")
        methods = {
            "play": self.remote.call_play, "pause": self.remote.call_pause,
            "next": self.remote.call_next, "previous": self.remote.call_previous,
            "stop": self.remote.call_stop,
        }
        await asyncio.wait_for(methods[action](), 5)

    async def remote_available(self):
        """Zeigt, ob Shairport einen DACP-Rückkanal zum Sender hat (Pause/Skip erreichen das iPhone)."""
        if not self.remote:
            return None
        try:
            return bool(await asyncio.wait_for(self.remote.get_available(), 1))
        except Exception:
            return None

    async def set_volume(self, percent):
        if self.remote:
            # SetAirplayVolume informiert den Sender und dämpft nicht zusätzlich das PCM.
            value = -144.0 if percent == 0 else (percent / 100 * 30 - 30)
            await asyncio.wait_for(self.remote.call_set_airplay_volume(value), 5)

    async def close(self):
        self.stopping = True
        self.available = False
        await terminate(self.process)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.bus:
            self.bus.disconnect()
        await terminate(self.dbus_process)
        if self.transport:
            self.transport.close()
