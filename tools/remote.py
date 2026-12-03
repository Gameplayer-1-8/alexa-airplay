"""Deployment helper. Credentials and host details are read from the environment, never persisted."""
import argparse
import os
import posixpath
import sys
import time
from pathlib import Path

import paramiko

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def require_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


parser = argparse.ArgumentParser()
parser.add_argument("command", nargs="?")
parser.add_argument("--upload", action="store_true")
parser.add_argument("--script", type=Path, help="Run a local Python script as the bridge service user")
args = parser.parse_args()
if args.script and args.command:
    parser.error("Choose command or --script")

expected_fingerprint = require_env("BRIDGE_SSH_FINGERPRINT")
ssh_host = require_env("BRIDGE_SSH_HOST")
ssh_password = require_env("BRIDGE_SSH_PASSWORD")
ssh_user = os.environ.get("BRIDGE_SSH_USER", "root")

client = paramiko.SSHClient()


class PinnedHost(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        if key.get_fingerprint().hex() != expected_fingerprint:
            raise RuntimeError("SSH host key does not match BRIDGE_SSH_FINGERPRINT")


client.set_missing_host_key_policy(PinnedHost())
client.connect(
    ssh_host,
    username=ssh_user,
    password=ssh_password,
    timeout=15,
    look_for_keys=False,
    allow_agent=False,
)
try:
    if args.upload:
        root = Path(__file__).resolve().parents[1]
        sftp = client.open_sftp()
        target = os.environ.get("BRIDGE_REMOTE_DIR", "/opt/echo-bridge")
        excluded = {".git", ".venv", ".research", "__pycache__", ".pytest_cache", ".ruff_cache", "data", "build", "dist"}
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if any(p in excluded or p.endswith(".egg-info") for p in relative.parts):
                continue
            if (not path.is_file() or path.name == ".env" or path.name.startswith(".env.")
                    or path.suffix in {".pyc", ".sqlite3", ".db", ".cookies", ".pem", ".key", ".crt"}
                    or path.name.casefold() == "aktueller-stand.md"):
                continue
            destination = target + "/" + relative.as_posix()
            parent = posixpath.dirname(destination)
            pieces = parent.strip("/").split("/")
            current = ""
            for piece in pieces:
                current += "/" + piece
                try:
                    sftp.stat(current)
                except FileNotFoundError:
                    sftp.mkdir(current)
            sftp.put(str(path), destination)
        sftp.close()
        print("Uploaded application files to", target)
    if args.command or args.script:
        command = args.command or "cd /opt/echo-bridge && runuser -u echo-bridge -- /opt/echo-bridge/.venv/bin/python -"
        stdin, stdout, stderr = client.exec_command(command)
        if args.script:
            stdin.write(args.script.read_text(encoding="utf-8"))
            stdin.flush()
            stdin.channel.shutdown_write()
        channel = stdout.channel
        while True:
            if channel.recv_ready():
                print(channel.recv(65536).decode(errors="replace"), end="", flush=True)
            if channel.recv_stderr_ready():
                print(channel.recv_stderr(65536).decode(errors="replace"), end="", flush=True)
            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                break
            time.sleep(0.1)
        raise SystemExit(channel.recv_exit_status())
finally:
    client.close()
