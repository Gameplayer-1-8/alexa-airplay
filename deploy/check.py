"""On-host deployment checks. Does not print account credentials."""
import json
import sqlite3
import urllib.request
import base64

db = sqlite3.connect("/var/lib/echo-bridge/bridge.sqlite3")
password = json.loads(db.execute("SELECT value FROM kv WHERE key='admin_password'").fetchone()[0])
authorization = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()


def request(path, method="GET"):
    req = urllib.request.Request(
        "http://127.0.0.1:8080" + path, method=method,
        headers={"Authorization": authorization},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


print("health", request("/health"))
print("preview", request("/api/preview", "POST"))
result = request("/api/status")
print("amazon", result["amazon"])
print("binaries", result["binaries"])
print("devices", result["devices"])
print("events", result["events"][:5])
