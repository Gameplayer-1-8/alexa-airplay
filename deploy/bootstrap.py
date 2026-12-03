"""Initialisiert die lokale SQLite-Datenbank und setzt optional PUBLIC_URL aus der Umgebung."""
import os
from pathlib import Path
from echo_bridge.store import Settings, Store

data_dir = Path(os.environ.get("ECHO_BRIDGE_DATA", "/var/lib/echo-bridge"))
store = Store(data_dir)
public_url = os.environ.get("PUBLIC_URL", "").strip()
if public_url:
    settings = store.settings
    if not settings.public_url:
        validated = Settings.model_validate({**settings.model_dump(), "public_url": public_url})
        store.set("settings", validated.model_dump())
store.close()
