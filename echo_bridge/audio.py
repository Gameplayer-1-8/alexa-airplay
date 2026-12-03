import asyncio
import contextlib
import logging
import secrets
import time
from collections import deque

LOG = logging.getLogger(__name__)


async def terminate(process):
    if process and process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 4)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


class Broadcast:
    """Begrenztes Live-Fenster. Ein langsamer Zuhörer kann den Audio-Produzenten nie blockieren."""
    # Nur einen Bruchteil einer Sekunde puffern, damit späte Alexa-Abrufe direkt am Live-Rand einsteigen.
    def __init__(self, max_bytes=4096, listener_chunks=8):
        self.window = deque()
        self.size = 0
        self.max_bytes = max_bytes
        self.listener_chunks = listener_chunks
        self.listeners = set()
        self.ready = asyncio.Event()
        self.closed = False
        self.overflows = 0

    def publish(self, data):
        if self.closed:
            return
        self.window.append(data)
        self.size += len(data)
        while self.size > self.max_bytes and len(self.window) > 1:
            self.size -= len(self.window.popleft())
        self.ready.set()
        for listener in tuple(self.listeners):
            if listener.full():
                # Ein Burst (z. B. nach Gruppenwechsel) darf den Echo-Stream nicht abbrechen:
                # älteste Blöcke verwerfen; der MP3-Decoder synchronisiert sich neu.
                listener.get_nowait()
                self.overflows += 1
                if self.overflows in (1, 10, 100):
                    LOG.warning("Stream-Zuhörer zu langsam; %d Blöcke übersprungen.", self.overflows)
            listener.put_nowait(data)

    def close(self):
        self.closed = True
        self.ready.set()
        for listener in tuple(self.listeners):
            while not listener.empty():
                listener.get_nowait()
            listener.put_nowait(None)
        self.listeners.clear()
        self.window.clear()
        self.size = 0

    async def iterate(self):
        if self.closed:
            return
        queue = asyncio.Queue(self.listener_chunks)
        # Kein await zwischen Snapshot und Abo: keine verlorenen oder doppelten Bytes.
        snapshot = list(self.window)
        self.listeners.add(queue)
        # Zuhörer nah am Live-Rand halten; ein Chunk entspricht ca. 0,17 Sekunden.
        self.max_bytes = min(self.max_bytes, 4096)
        try:
            for chunk in snapshot:
                yield chunk
            while not self.closed:
                try:
                    chunk = await asyncio.wait_for(queue.get(), 45)
                except TimeoutError:
                    break
                if chunk is None:
                    break
                yield chunk
        finally:
            self.listeners.discard(queue)


class AudioSession:
    def __init__(self, device_id, bitrate="320k"):
        self.id = secrets.token_urlsafe(24)
        self.bitrate = bitrate
        self.device_id = device_id
        self.created = time.time()
        self.state = "starting"
        self.broadcast = Broadcast()
        self.encoder = None
        self.tasks = []
        self.last_pcm = time.monotonic()
        self.bytes_encoded = 0
        self.launch_requested = False
        self.error = ""
        self.title = ""
        self.artist = ""
        self.feed_lock = asyncio.Lock()
        self.fetches = []  # Protokollierte Stream-Abrufe (Zeit, Client) für die Diagnose.
        self.note = None

    async def start(self):
        self.encoder = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", "44100", "-ac", "2",
            "-probesize", "32", "-analyzeduration", "0", "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", self.bitrate, "-reservoir", "0",
            "-write_xing", "0", "-id3v2_version", "0",
            "-flush_packets", "1", "-f", "mp3", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.tasks = [asyncio.create_task(self.read_encoded()), asyncio.create_task(self.read_errors())]

    async def read_encoded(self):
        while data := await self.encoder.stdout.read(4096):
            self.bytes_encoded += len(data)
            self.broadcast.publish(data)
        if self.state not in {"closed", "paused"}:
            self.error = self.error or "Audio-Encoder wurde beendet."
            self.state = "error"
        self.broadcast.close()

    async def read_errors(self):
        while line := await self.encoder.stderr.readline():
            self.error = line.decode(errors="replace").strip()[:200]

    async def feed(self, pcm):
        if self.state in {"closed", "paused", "error"}:
            return
        async with self.feed_lock:
            if self.state in {"closed", "paused", "error"}:
                return
            self.last_pcm = time.monotonic()
            try:
                self.encoder.stdin.write(pcm)
                await self.encoder.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                # close() kann den Encoder zwischen Statusprüfung und Schreibvorgang beendet haben.
                if self.state not in {"closed", "paused"}:
                    self.error = self.error or "Audio-Encoder wurde beendet."
                    self.state = "error"

    async def close(self):
        self.state = "closed"
        self.broadcast.close()
        await terminate(self.encoder)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
