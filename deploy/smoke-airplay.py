"""Send a generated tone through the real AirPlay receiver and decode its HTTPS stream.

Run on the target host as root after installing pyatv into a separate test venv.
Usage: BRIDGE_HOST=<bridge-lan-ip> python3 deploy/smoke-airplay.py
"""
import array
import atexit
import base64
import json
import math
import os
import sqlite3
import ssl
import subprocess
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

BRIDGE_HOST = os.environ.get("BRIDGE_HOST", "localhost")
DATA_DIR = Path(os.environ.get("ECHO_BRIDGE_DATA", "/var/lib/echo-bridge"))
TLS_CERT = os.environ.get("BRIDGE_TLS_CERT", "/etc/echo-bridge/tls/server.crt")
ATVREMOTE_BIN = os.environ.get("ATVREMOTE_BIN", "/opt/echo-bridge-test-venv/bin/atvremote")

db = sqlite3.connect(DATA_DIR / "bridge.sqlite3")
password = json.loads(db.execute("SELECT value FROM kv WHERE key='admin_password'").fetchone()[0])
auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
context = ssl.create_default_context(cafile=TLS_CERT)


def status():
    request = urllib.request.Request(f"https://{BRIDGE_HOST}/api/status", headers={"Authorization": auth})
    with urllib.request.urlopen(request, context=context, timeout=10) as r:
        return json.load(r)


device = next(d for d in status()["devices"] if d["id"] == "local-preview")
if device["session"] and device["session"]["state"] not in {"closed", "paused", "error"}:
    raise SystemExit("Preview is in use; refusing to interrupt it.")
original_mode = device["airplay_mode"]


def set_mode(mode):
    request = urllib.request.Request(
        f"https://{BRIDGE_HOST}/api/devices/local-preview", method="PUT",
        data=json.dumps({"airplay_mode": mode}).encode(),
        headers={"Authorization": auth, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        assert response.status == 200


atexit.register(set_mode, original_mode)
set_mode("classic")
with tempfile.TemporaryDirectory(prefix="echo-bridge-smoke-") as directory:
    tone = Path(directory) / "tone.wav"
    samples = array.array("h")
    for i in range(44100 * 15):
        value = int(math.sin(i * 2 * math.pi * 440 / 44100) * 3000)
        samples.extend([value, value])
    with wave.open(str(tone), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(44100)
        wav.writeframes(samples.tobytes())
    with open(Path(directory) / "sender.log", "w+") as log:
        sender_args = [
            ATVREMOTE_BIN,
            "--storage", "none", "--manual", "--address", BRIDGE_HOST,
            "--port", str(device["port"]), "--protocol", "raop", "--id", "echo-bridge-smoke",
        ]
        sender = subprocess.Popen(sender_args + [f"stream_file={tone}"], stdout=log, stderr=log)
        try:
            session = None
            for _ in range(30):
                devices = status()["devices"]
                session = next(d for d in devices if d["id"] == "local-preview")["session"]
                if session and session["bytes"] > 12000:
                    break
                if sender.poll() is not None:
                    log.seek(0)
                    raise RuntimeError("AirPlay sender exited: " + log.read()[-2000:])
                time.sleep(0.5)
            if not session or session["bytes"] < 12000:
                raise RuntimeError("Receiver did not produce audio")
            with urllib.request.urlopen(
                f"https://{BRIDGE_HOST}" + session["listen_url"], context=context, timeout=10
            ) as stream:
                assert stream.headers["Content-Type"].startswith("audio/mpeg")
                encoded = stream.read(32000)
            decoded = subprocess.run([
                "ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0",
                "-f", "s16le", "-ac", "1", "pipe:1",
            ], input=encoded, capture_output=True, check=True).stdout
            values = array.array("h", decoded)
            rms = math.sqrt(sum(v * v for v in values) / len(values))
            assert rms > 100, f"Audio unexpectedly silent: RMS={rms}"
            public_url = status()["settings"]["public_url"]
            public_bytes = 0
            if public_url:
                # Uses system trust, so this also checks the public proxy certificate.
                with urllib.request.urlopen(public_url + session["listen_url"], timeout=15) as stream:
                    assert stream.headers["Content-Type"].startswith("audio/mpeg")
                    public_bytes = len(stream.read(16000))
            print(json.dumps({"airplay_received": True, "https_stream_bytes": len(encoded),
                              "public_https_stream_bytes": public_bytes,
                              "decoded_samples": len(values), "rms": round(rms),
                              "state": session["state"]}))
            sender.wait(timeout=30)
            if sender.returncode:
                log.seek(0)
                raise RuntimeError(log.read()[-2000:])
        finally:
            if sender.poll() is None:
                sender.terminate()
                try:
                    sender.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    sender.kill()
                    sender.wait()
