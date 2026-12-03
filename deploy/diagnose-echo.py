"""Read recent bridge-command results for a selected Echo (or all); omit unrelated history."""
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from alexapy import AlexaAPI
from echo_bridge.alexa import AlexaClient
from echo_bridge.store import Store


async def main():
    logging.getLogger("alexapy").setLevel(logging.WARNING)
    target_serial = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("ECHO_DEVICE_SERIAL", "")).strip()
    data_dir = Path(os.environ.get("ECHO_BRIDGE_DATA", "/var/lib/echo-bridge"))
    store = Store(data_dir)
    client = AlexaClient(store)
    try:
        await client.restore()
        print("amazon_ready", client.ready, flush=True)
        records = await AlexaAPI.get_customer_history_records(
            client.login, start_time=int((time.time() - 600) * 1000),
            end_time=int(time.time() * 1000), max_record_size=30)
        if records is None:
            print("history_unavailable")
            return
        relevant = []
        for record in records:
            if target_serial and record.get("deviceSerialNumber") != target_serial:
                continue
            summary = (record.get("description") or {}).get("summary", "")
            if any(word in summary.lower() for word in ("bridge", "verbinde", "musikbrücke")):
                relevant.append({
                    "device": record.get("deviceSerialNumber"),
                    "command": summary,
                    "answer": record.get("alexaResponse", ""),
                    "time": record.get("creationTimestamp"),
                })
        print(json.dumps({"bridge_commands": relevant}, ensure_ascii=True))
    finally:
        await client.close()
        store.close()


asyncio.run(main())
