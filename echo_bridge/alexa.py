import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

from alexapy import AlexaAPI, AlexaLogin
from .login_proxy import BrowserLogin

# Gerätetyp nativer Alexa-Multiroom-Musikgruppen ("MRM_GROUP_TYPE" in der Alexa-App).
WHA_GROUP_TYPE = "A3C9PE6TNYLTCH"
# Von der Android-App genutzte Hosts; verifiziert gegen eu-api-alexa.amazon.de.
APP_API_HOSTS = {"amazon.de": "https://eu-api-alexa.amazon.de"}


class RawAPI(AlexaAPI):
    """alexapy wandelt manche Fehlerstatus in None um; Gruppenaufrufe brauchen den echten Status."""
    @classmethod
    async def _process_response(cls, response, login):
        return response


def wha_payload(group_id, name, members):
    return {"groupId": group_id, "groupType": WHA_GROUP_TYPE, "name": name,
            "spaceId": None, "spaceName": None, "isCustomName": True,
            "members": [{"dsn": serial, "deviceType": device_type, "speakerChannel": "all"}
                        for serial, device_type in members]}


class AlexaClient:
    def __init__(self, store):
        self.store = store
        self.login = None
        self.ready = False
        self.status = "Amazon-Anmeldung fehlt."
        self.lock = asyncio.Lock()
        self.command_lock = asyncio.Lock()
        self.apis = {}
        self.raw = None
        self.group_lock = asyncio.Lock()
        self.browser = None

    async def initialize(self, password="", oauth=None):
        if self.browser:
            await self.browser.close()
            self.browser = None
        if self.login:
            await self.login.close()
        settings = self.store.settings
        auth_dir = self.store.directory / "amazon"
        auth_dir.mkdir(mode=0o700, exist_ok=True)
        (auth_dir / ".storage").mkdir(mode=0o700, exist_ok=True)
        # Bibliotheks-Dateinamen werden in ein geschütztes Privatverzeichnis normalisiert.
        def output_path(name):
            return str(auth_dir / Path(name).name)
        self.login = AlexaLogin(
            settings.amazon_domain, settings.email, password, output_path,
            oauth=oauth or self.store.get("amazon_oauth", {}),
            uuid=self.store.get("amazon_uuid"),
        )
        self.store.set("amazon_uuid", self.login.uuid)
        self.apis.clear()
        self.raw = None

    async def start_browser(self, origin):
        async with self.lock:
            await self.initialize()
            self.ready = False
            self.browser = BrowserLogin(self.login, origin)
            self.status = "Amazon-Anmeldung im Browser geöffnet. Bitte dort abschließen."
            return self.browser.path

    async def finish_browser(self):
        async with self.lock:
            if not self.browser or not self.browser.captured:
                return False
            await asyncio.wait_for(self.login.test_loggedin(), 60)
            await self.update_status()
            await self.browser.close()
            self.browser = None
            return self.ready

    async def restore(self):
        if not self.store.settings.email:
            return
        try:
            async with self.lock:
                await self.initialize()
                cookies = await self.login.load_cookie()
                if not cookies and not self.login.refresh_token:
                    self.status = "Bitte Amazon anmelden oder Sitzung importieren."
                    return
                await asyncio.wait_for(self.login.login(cookies=cookies), 45)
                await self.update_status()
        except Exception as exc:
            self.ready = False
            self.status = f"Amazon-Sitzung erneuern ({type(exc).__name__})."

    async def authenticate(self, password="", code="", cookies="", oauth=None):
        async with self.lock:
            if not self.login or password or cookies or oauth:
                await self.initialize(password, oauth)
            data = {}
            if code:
                data["securitycode"] = code
            # Nur Text-Cookie-Formate akzeptieren; niemals hochgeladene Pickle-Dateien laden.
            cookie_dict = {}
            if cookies:
                if cookies.lstrip().startswith("{"):
                    raw = json.loads(cookies)
                    if not isinstance(raw, dict) or not all(
                        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
                    ):
                        raise ValueError("JSON muss Cookie-Namen auf Textwerte abbilden.")
                    cookie_dict = raw
                elif cookies.lstrip().startswith("# Netscape HTTP Cookie File"):
                    cookie_dict = await self.login.load_cookie(cookies_txt=cookies)
                else:
                    raise ValueError("Netscape-Cookies oder flaches JSON-Objekt erwartet.")
            await asyncio.wait_for(self.login.login(cookies=cookie_dict, data=data), 60)
            await self.update_status()
            return {"ready": self.ready, "status": self.status,
                    "challenge": {k: v for k, v in (self.login.status or {}).items()
                                  if k in {"securitycode_required", "captcha_required",
                                           "claimspicker_required", "authselect_required"}}}

    async def update_status(self):
        self.ready = bool((self.login.status or {}).get("login_successful"))
        if self.ready:
            await self.persist()
            self.status = "Amazon verbunden."
        else:
            status = self.login.status or {}
            if status.get("securitycode_required"):
                self.status = "Amazon verlangt einen Bestätigungscode. Code unten eingeben."
            elif status.get("captcha_required"):
                self.status = "Amazon verlangt CAPTCHA. Bitte die Browser-Anmeldung verwenden."
            elif status.get("action_required") or status.get("approval_status"):
                self.status = "Amazon verlangt eine Freigabe per App, E-Mail oder SMS. Bitte die Browser-Anmeldung verwenden."
            elif status.get("claimspicker_required") or status.get("authselect_required"):
                self.status = "Amazon verlangt die Auswahl einer Bestätigungsmethode. Bitte die Browser-Anmeldung verwenden."
            elif status.get("verificationcode_required"):
                self.status = "Amazon verlangt einen zusätzlichen Code. Bitte die Browser-Anmeldung verwenden."
            elif status.get("error_message"):
                self.status = "Amazon: " + str(status["error_message"])[:500]
            else:
                self.status = "Amazon hat die Anmeldung nicht abgeschlossen. Bitte die Browser-Anmeldung verwenden."

    async def persist(self):
        await self.login.save_cookiefile()
        self.store.set("amazon_oauth", {
            k: getattr(self.login, k, None)
            for k in ("access_token", "refresh_token", "mac_dms", "expires_in")
        })

    async def discover(self):
        if not self.ready:
            raise RuntimeError(self.status)
        async with self.lock:
            devices = await asyncio.wait_for(AlexaAPI.get_devices(self.login), 30)
            if devices is None:
                raise RuntimeError("Amazon lieferte keine gültige Geräteliste.")
            self.store.upsert_devices(devices)
            self.apis.clear()
            await self.persist()

    def api(self, device):
        if not self.ready:
            raise RuntimeError("Amazon-Anmeldung fehlt oder ist abgelaufen.")
        if device["id"] not in self.apis:
            raw = json.loads(device["raw"])
            obj = SimpleNamespace(device_serial_number=device["id"], _device_type=device["device_type"],
                                  _device_family=device["family"], _locale="de-DE",
                                  _cluster_members=raw.get("clusterMembers", []))
            self.apis[device["id"]] = AlexaAPI(obj, self.login)
        return self.apis[device["id"]]

    async def utter(self, device, text):
        # alexapy nutzt kontoweite Sequenz-Queues; Aufrufe geräteübergreifend serialisieren.
        async with self.command_lock:
            await asyncio.wait_for(self.api(device).run_custom(text, queue_delay=0.1), 20)

    async def launch(self, device):
        # Der direkte Skill-Start per ID ist schneller als eine virtuelle Sprachansage und benötigt
        # keine Spracherkennung; der Textbefehl bleibt als Fallback erhalten.
        if await self.launch_skill(device["id"], device["device_type"]) != 200:
            await self.utter(device, f"sage {self.store.settings.invocation} spiele audio")

    async def request(self, method, path, data=None, timeout=20):
        """Authentifizierter App-API-Aufruf; liefert (HTTP-Status, dekodierter Body)."""
        if not self.ready:
            raise RuntimeError("Amazon-Anmeldung fehlt oder ist abgelaufen.")
        if self.raw is None:
            obj = SimpleNamespace(device_serial_number="", _device_type="", _device_family="",
                                  _locale="de-DE", _cluster_members=[])
            self.raw = RawAPI(obj, self.login)
            host = APP_API_HOSTS.get(self.store.settings.amazon_domain)
            if host:
                self.raw._url = host
        response = await asyncio.wait_for(self.raw._request(method, path, data=data), timeout)
        text = await response.text()
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = text[:500]
        return response.status, body

    async def behavior(self, operation, payload):
        """Führt einen einzelnen Sequenz-Knoten aus und liefert den echten HTTP-Status von Amazon."""
        node = {"@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
                "type": operation, "operationPayload": {
                    "locale": "de-DE", "customerId": self.login.customer_id, **payload}}
        data = {"behaviorId": "PREVIEW", "status": "ENABLED", "sequenceJson": json.dumps(
            {"@type": "com.amazon.alexa.behaviors.model.Sequence", "startNode": node})}
        # Amazon drosselt schnelle Sequenz-Bursts (z. B. Lautstärke direkt nach Start) mit HTTP 429.
        for delay in (0.6, 1.2, 2.4, None):
            async with self.command_lock:
                status, _ = await self.request("post", "/api/behaviors/preview", data)
            if status != 429 or delay is None:
                return status
            await asyncio.sleep(delay)

    async def text_command(self, serial, device_type, text):
        return await self.behavior("Alexa.TextCommand", {
            "deviceType": device_type, "deviceSerialNumber": serial,
            "skillId": "amzn1.ask.1p.tellalexa", "text": text})

    async def launch_skill(self, serial, device_type):
        """Startet den Bridge-Skill direkt per Skill-ID auf dem Zielgerät – ohne Sprachbefehl."""
        return await self.behavior("Alexa.Operation.SkillConnections.Launch", {
            "targetDevice": {"deviceType": device_type, "deviceSerialNumber": serial},
            "connectionRequest": {"uri": "connection://AMAZON.Launch/" + self.store.settings.skill_id,
                                  "input": {}}})

    async def wha_groups(self):
        status, body = await self.request("get", "/api/wholeHomeAudio/v1/groups")
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"Alexa-Gruppen konnten nicht gelesen werden (HTTP {status}).")
        return body.get("groups") or []

    async def create_wha_group(self, name, members):
        """Legt eine Multiroom-Musikgruppe an; members sind (Serial, deviceType)-Tupel."""
        async with self.group_lock:
            status, _ = await self.request("post", "/api/wholeHomeAudio/v1/groups",
                                           wha_payload(None, name, members))
            if status != 200:
                raise RuntimeError(f"Alexa-Gruppe konnte nicht angelegt werden (HTTP {status}).")
            # Die Antwort enthält nur eine Request-ID; die Gruppe wird über den eindeutigen Namen gesucht.
            for group in await self.wha_groups():
                if group.get("name") == name:
                    return group
        raise RuntimeError("Angelegte Alexa-Gruppe ist nicht auffindbar.")

    async def update_wha_group(self, group_id, name, members):
        async with self.group_lock:
            status, _ = await self.request("put", f"/api/wholeHomeAudio/v1/groups/{group_id}",
                                           wha_payload(group_id, name, members))
        if status != 200:
            raise RuntimeError(f"Alexa-Gruppe konnte nicht geändert werden (HTTP {status}).")

    async def delete_wha_group(self, group):
        body = {"id": group["id"], "name": group["name"], "members": group["members"],
                "clusterType": group.get("clusterType", WHA_GROUP_TYPE),
                "requestContext": {"source": None, "metricUUID": str(uuid.uuid4()),
                                   "ingressMetadata": {"platform": "APP", "category": None}}}
        async with self.group_lock:
            status, _ = await self.request("delete", f"/api/lemur/tail/{group['id']}", body)
        if status != 200:
            raise RuntimeError(f"Alexa-Gruppe konnte nicht gelöscht werden (HTTP {status}).")

    async def wait_wha_device(self, group_id, timeout=20, members=None):
        """Neue Gruppen (und Mitgliederwechsel) erscheinen erst nach einigen Sekunden in der Geräteliste."""
        # Nicht AlexaAPI.get_devices verwenden: bei Drosselung liefert das still einen veralteten Cache.
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            status, body = await self.request("get", "/api/devices-v2/device?cached=false")
            devices = body.get("devices", []) if status == 200 and isinstance(body, dict) else []
            match = next((d for d in devices if d.get("serialNumber") == group_id), None)
            if match and match.get("clusterMembers") and (
                    members is None or set(match["clusterMembers"]) == set(members)):
                return match
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"Alexa-Gruppe erscheint nicht in der Geräteliste (HTTP {status}).")
            await asyncio.sleep(2.0 if status == 429 else 0.7)

    async def pause(self, device):
        async with self.command_lock:
            await asyncio.wait_for(self.api(device).pause(), 15)

    async def volume(self, device, level):
        # Immer ein Echo einzeln steuern (auch innerhalb einer Gruppe); alexapy würde gedrosselte
        # (429) Anfragen still verwerfen – behavior() wiederholt sie sauber mit Backoff.
        status = await asyncio.wait_for(self.behavior("Alexa.DeviceControls.Volume", {
            "deviceType": device["device_type"], "deviceSerialNumber": device["id"],
            "value": int(level)}), 15)
        if status != 200:
            raise RuntimeError(f"Lautstärke wurde abgelehnt (HTTP {status}).")

    async def read_volume(self, device):
        state = await asyncio.wait_for(self.api(device).get_state(), 10)
        if not state:
            return None
        return (state.get("playerInfo") or {}).get("volume", {}).get("volume")

    async def close(self):
        if self.browser:
            await self.browser.close()
            self.browser = None
        if self.login:
            await self.login.close()
