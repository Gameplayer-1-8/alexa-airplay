import json
import os
import secrets
import sqlite3
from pathlib import Path

from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    public_url: str = ""
    skill_id: str = ""
    invocation: str = "musikbrücke"
    amazon_domain: str = "amazon.de"
    email: str = ""
    discover_seconds: int = Field(default=60, ge=60, le=86400)
    max_volume: int = Field(default=70, ge=1, le=100)
    auto_start: bool = True
    # AirPlay-2-Mehrfachauswahl als native Alexa-Multiroom-Gruppe abbilden.
    multiroom: bool = True
    # Beendete Gruppe so lange im Standby halten und per PUT wiederverwenden statt neu anzulegen.
    multiroom_linger_seconds: int = Field(default=900, ge=0, le=86400)

    @field_validator("public_url")
    @classmethod
    def valid_url(cls, value):
        from urllib.parse import urlparse
        if value:
            url = urlparse(value)
            if url.scheme != "https" or not url.hostname or url.port not in (None, 443):
                raise ValueError("Öffentliche Adresse muss HTTPS auf Port 443 verwenden.")
            if url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
                raise ValueError("Bitte nur den HTTPS-Hostnamen ohne Pfad angeben.")
        return value.rstrip("/")

    @field_validator("amazon_domain")
    @classmethod
    def valid_region(cls, value):
        if value not in {"amazon.de", "amazon.com", "amazon.co.uk", "amazon.fr", "amazon.it",
                         "amazon.es", "amazon.ca", "amazon.com.au", "amazon.co.jp", "amazon.in"}:
            raise ValueError("Nicht unterstützte Amazon-Region.")
        return value

    @field_validator("invocation")
    @classmethod
    def valid_invocation(cls, value):
        if not value or len(value) > 60 or any(not (x.isalpha() or x == " ") for x in value):
            raise ValueError("Skill-Aufrufname darf nur Buchstaben und Leerzeichen enthalten.")
        if set(value.lower().split()) & {"alexa", "amazon", "echo", "skill", "app"}:
            raise ValueError("Alexa-Aufrufnamen dürfen keine Wake-Wörter wie Echo oder Alexa enthalten.")
        return value.lower()


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(directory / "bridge.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, device_type TEXT NOT NULL,
                family TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                online INTEGER NOT NULL DEFAULT 1, port INTEGER NOT NULL UNIQUE,
                skill_device_id TEXT UNIQUE, skill_user_id TEXT,
                raw TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(devices)")}
        if "airplay_mode" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE devices ADD COLUMN airplay_mode TEXT NOT NULL DEFAULT 'airplay2'")
        with self.db:
            self.db.execute("DELETE FROM devices WHERE family='TEST' OR id='local-preview'")
            self.db.execute("UPDATE devices SET enabled=1 WHERE family IN ('ECHO','KNIGHT','ROOK')")
        if self.get("admin_password") is None:
            self.set("admin_password", secrets.token_urlsafe(24))
        if self.get("stream_secret") is None:
            self.set("stream_secret", secrets.token_hex(32))
        settings = self.get("settings", {})
        if settings.get("discover_seconds") == 600:
            settings["discover_seconds"] = 60
            self.set("settings", settings)
        if settings.get("invocation") == "echo brücke":
            settings["invocation"] = "musikbrücke"
            self.set("settings", settings)

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(value, ensure_ascii=False)))

    @property
    def settings(self):
        return Settings.model_validate(self.get("settings", {}))

    def devices(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM devices ORDER BY port")]

    def device(self, device_id):
        row = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        return dict(row) if row else None

    def upsert_devices(self, devices):
        # Eine erfolgreiche Gerätesuche markiert fehlende Geräte nur offline, löscht aber keine Kopplungen.
        with self.db:
            self.db.execute("UPDATE devices SET online=0 WHERE family != 'TEST'")
            for device in devices:
                serial = device.get("serialNumber")
                family = device.get("deviceFamily", "")
                if not serial or family not in {"ECHO", "KNIGHT", "ROOK"}:
                    continue
                old = self.device(serial)
                port = old["port"] if old else self.db.execute(
                    "SELECT COALESCE(MAX(port),6999)+1 FROM devices").fetchone()[0]
                self.db.execute("""
                    INSERT INTO devices (id,name,device_type,family,online,port,raw,enabled)
                    VALUES (?,?,?,?,?,?,?,1)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                    device_type=excluded.device_type, family=excluded.family,
                    online=excluded.online,raw=excluded.raw,enabled=1
                """, (serial, device.get("accountName", serial), device.get("deviceType", ""),
                      family, int(device.get("online", True)), port, json.dumps(device)))

    def airplay_mode(self, device_id, mode):
        if mode not in {"airplay2", "classic"}:
            raise ValueError("Invalid AirPlay mode")
        with self.db:
            self.db.execute("UPDATE devices SET airplay_mode=? WHERE id=?", (mode, device_id))

    def bind(self, device_id, skill_device_id, skill_user_id):
        with self.db:
            self.db.execute("UPDATE devices SET skill_device_id=?,skill_user_id=? WHERE id=?",
                            (skill_device_id, skill_user_id, device_id))

    def close(self):
        self.db.close()
