# Technische Architektur & Protokolldetails

Dieses Dokument beschreibt die internen Abläufe, Zustandsmaschinen, verwendeten Amazon-Schnittstellen und Sicherheitsmechanismen von **Echo Bridge**.

---

## 1. Prozess- & Komponentenmodell

Für jedes online gemeldete Amazon Echo (`ECHO`, `KNIGHT`, `ROOK`) verwaltet `Bridge` ([`echo_bridge/bridge.py`](../echo_bridge/bridge.py)) genau einen `Receiver` ([`echo_bridge/receiver.py`](../echo_bridge/receiver.py)):

- **Eigener `shairport-sync`-Prozess:** Lauscht auf einem dauerhaft in SQLite (`devices.port`) vergebenen TCP-Port ab `7000`. Die Hardware-Adresse / AirPlay-ID wird über `airplay_device_id_offset` versetzt, und `nqptp_shared_memory_interface_name` erhält einen stabilen Hash aus der Echo-Seriennummer (`/nqptp-eb-<sha256[:16]>`), sodass auch Umbenennungen des Echos keine Konflikte verursachen.
- **Eigener `dbus-daemon` (`--session`):** Jede Shairport-Instanz läuft in einer isolierten D-Bus-Session, damit mehrere parallele Receiver niemals um den festen Namen `org.gnome.ShairportSync` kollidieren. Über D-Bus empfängt/sendet Echo Bridge Steuerkommandos (`Play`, `Pause`, `Next`, `Previous`, `Stop`) und Lautstärke (`SetAirplayVolume`).
- **UDP-Metadaten-Kanal:** Jeder Receiver bindet einen ephemeren lokalen UDP-Socket (`127.0.0.1:0`), an den Shairport Sync SSNC-/Core-Metadaten schickt (`bgid`, `bend`, `pvol`, `paus`, `pend`, `pbeg`, `prsm`, `pres`, `minm`, `asar`).
- **PCM → FFmpeg → Broadcast:** Eingehendes PCM (`s16le`, `44100 Hz`, Stereo) wird in eine `AudioSession` ([`echo_bridge/audio.py`](../echo_bridge/audio.py)) übergeben. FFmpeg kodiert live nach MP3 (`libmp3lame`, `320k`, `-reservoir 0`, `-write_xing 0`, `-id3v2_version 0`, `-flush_packets 1`) in ein begrenztes `Broadcast`-Ringfenster (`max_bytes = 4096`), sodass langsame Clients niemals den Audio-Produzenten blockieren.

---

## 2. Zustandsautomat einer `AudioSession`

```mermaid
stateDiagram-v2
    [*] --> starting : AudioSession.start()
    starting --> connecting : skill_device_id fehlt
    connecting --> waiting_echo : auto_pair() -> AudioPlayer.Play
    starting --> waiting_echo : SkillConnections.Launch gesendet
    starting --> waiting_setup : public_url oder skill_id fehlt
    waiting_echo --> playing : AudioPlayer.PlaybackStarted
    waiting_echo --> echo_error : AudioPlayer.PlaybackFailed oder Launch-Fehler
    playing --> paused : Pause durch Quelle (1,5 s Karenz) / Skill / UI
    paused --> starting : Resume (neue AudioSession)
    playing --> finished : AudioPlayer.PlaybackFinished
    playing --> closed : Quelle getrennt / Multiroom übernimmt
    paused --> closed : Timeout (600 s) oder Ende
    echo_error --> closed : Session beendet
    finished --> closed : Session beendet
    closed --> [*]
```

---

## 3. Der AirPlay-2-Gruppen-Patch (`bgid` / `bend`)

In AirPlay 2 öffnen iOS-Geräte vorausschauend TCP-Verbindungen zu mehreren verfügbaren Receivern, ohne dass diese tatsächlich für die Wiedergabe ausgewählt wurden. Ungepatchtes Shairport Sync meldet solche reinen UI-Verbindungen nicht getrennt von aktiv ausgehandelten Audio-Sitzungen.

[`deploy/patch-airplay-groups.py`](../deploy/patch-airplay-groups.py) ergänzt in `rtsp.c` von Shairport Sync 5.6 zwei eigene `ssnc`-Metadaten-Codes:

1. **`bgid`** (beim erfolgreichen AirPlay-`SETUP` wenn `conn->airplay_gid` gesetzt ist):  
   Payload: `"<connection_number>\n<client_ip_string>\n<airplay_gid>"`
2. **`bend`** (beim Aufräumen einer RTSP-Konversation in `rtsp_conversation_thread_func_cleanup_function`):  
   Payload: `"<connection_number>"`

[`AirPlaySelections`](../echo_bridge/airplay_groups.py) ordnet diese Meldungen pro Echo-Gerät:
- Verspätete Pakete einer älteren `connection_number` oder bereits per `bend` beendeter Verbindungen werden verworfen.
- Alle aktiven Geräte mit derselben `sender`-IP bilden zusammen die aktuelle Zielauswahl eines Senders.
- Im Modus `classic` (AirPlay 1) existiert kein `bgid`; hier greift weiterhin `has_established_client(port)` über `/proc/net/tcp{,6}`.

---

## 4. Multiroom-Timing & Leader-Prinzip

[`Multiroom`](../echo_bridge/multiroom.py) beobachtet alle Auswahlen pro Sender-IP:

- **Sammelzeit (`COLLECT_SECONDS = 0.4 s`):** Wählt der Nutzer ein einzelnes Ziel, wartet die Bridge kurz, ob direkt ein zweites Ziel nachkommt, bevor ein Einzel-Stream gestartet wird.
- **Entprellung (`SETTLE_SECONDS = 0.8 s`, `MAX_WAIT_SECONDS = 2.5 s`):** Da iOS beim Hinzufügen eines Lautsprechers bestehende Sitzungen kurz neu aushandelt, werden Änderungen gesammelt und erst angewendet, wenn 0,8 s Ruhe herrscht (spätestens nach 2,5 s).
- **Austritts-Karenz (`REMOVE_GRACE = 3.0 s`):** Ein kurzzeitig getrenntes Mitglied bleibt 3 Sekunden lang Mitglied, damit iOS-Re-Negotiations eine Gruppe nicht abreißen.
- **Leader-PCM:** Da alle ausgewählten Shairport-Instanzen denselben AirPlay-2-Stream vom iPhone erhalten, speist genau **ein** Gerät (`playback.leader`) die gemeinsame `AudioSession`. Die übrigen Shairport-Prozesse laufen als Stille-Senken weiter, damit der Sender seinen Zeitplan behält.
- **Standby & Cleanup:** Nach dem Ende bleibt die Alexa-Gruppe `multiroom_linger_seconds` (Standard `900 s`) geparkt, um beim nächsten Start per `PUT` (~1 s) statt Neuanlage (~4 s) sofort bereit zu sein. Alle selbst angelegten Gruppen-IDs werden in `kv.multiroom_groups` protokolliert; beim Neustart der Bridge löscht `Multiroom.cleanup()` eventuell verbliebene verwaiste Gruppen automatisch.

---

## 5. Verwendete Amazon-Schnittstellen (`eu-api-alexa.amazon.de`)

| Zweck | HTTP-Aufruf & Nutzlast |
| --- | --- |
| Geräteliste laden | `GET /api/devices-v2/device?cached=false` |
| Gruppen auflisten | `GET /api/wholeHomeAudio/v1/groups` |
| Gruppe anlegen | `POST /api/wholeHomeAudio/v1/groups` mit `groupType: "A3C9PE6TNYLTCH"`, `name: "AirPlay xxxx"`, `members: [{dsn, deviceType, speakerChannel: "all"}]` |
| Gruppe umbesetzen | `PUT /api/wholeHomeAudio/v1/groups/<id>` mit gleicher Struktur inkl. `groupId` |
| Gruppe löschen | `DELETE /api/lemur/tail/<id>` mit Gruppenobjekt + `requestContext` |
| Skill starten | `POST /api/behaviors/preview` mit Knoten `Alexa.Operation.SkillConnections.Launch` (`connection://AMAZON.Launch/<Skill-ID>`) |
| Lautstärke setzen | `POST /api/behaviors/preview` mit Knoten `Alexa.DeviceControls.Volume` (inkl. Retry bei HTTP 429: `0,6 s`, `1,2 s`, `2,4 s`) |
| Push-Ereignisse | HTTP/2-Stream auf `/v20160207/directives` (`PUSH_VOLUME_CHANGE`) |

---

## 6. Interne & öffentliche HTTP-Endpunkte (`echo_bridge/app.py`)

| Route | Zugang | Zweck |
| --- | --- | --- |
| `GET /health` | Lokal / Healthcheck | Liefert `{"status": "ok", "version": "0.1.0"}` |
| `GET /` | Admin (LAN) | Weboberfläche (`index.html`) |
| `GET /api/status` | Admin (LAN) | Gesamtstatus: Amazon, Binaries, Geräte, Sessions, Multiroom, Events |
| `PUT /api/settings` | Admin (LAN) | Speichert Einstellungen (`Settings`) |
| `POST /api/amazon/browser` | Admin (LAN) | Startet lokalen `BrowserLogin` (prüft `is_allowed_browser_host`) |
| `GET, POST /amazon-auth/{path}` | Admin (LAN) | Proxy für Amazons Login-Formulare |
| `POST /api/amazon/login` | Admin (LAN) | Direkter Login / Cookie-Import |
| `POST /api/discover` | Admin (LAN) | Startet sofortige Gerätesuche & Receiver-Abgleich |
| `PUT /api/devices/{id}` | Admin (LAN) | Wechselt `airplay_mode` (`airplay2` / `classic`) |
| `POST /api/devices/{id}/connect` | Admin (LAN) | Führt sofortiges Auto-Pairing mit dem Skill aus |
| `POST /api/devices/{id}/command` | Admin (LAN) | Sendet `play`, `pause`, `next`, `previous`, `stop` |
| `POST /api/devices/{id}/volume` | Admin (LAN) | Setzt Echo-Lautstärke (gedeckelt durch `max_volume`) |
| `POST /api/multiroom/test` | Admin (LAN) | Spielt ein Metronom-Testsignal auf einer temporären Gruppe |
| `GET /api/skill/model` | Admin (LAN) | Exportiert `de-DE.json` für die Alexa Developer Console |
| `POST /alexa/skill` | **Öffentlich** | Empfängt kryptografisch signierte Alexa-Skill-Anfragen |
| `GET, HEAD /streams/{id}.mp3` | **Öffentlich** | Liefert Live-MP3-Stream nach HMAC-SHA256-Prüfung |
