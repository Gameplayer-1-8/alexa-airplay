<div align="center">

# Echo Bridge

**AirPlay 2 für Amazon Echo — selbst gehostet unter Linux**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.150-009688?logo=fastapi&logoColor=white)](echo_bridge/app.py)
[![AirPlay 2](https://img.shields.io/badge/AirPlay%202-Shairport%205.6-111111?logo=apple&logoColor=white)](deploy/build-audio.sh)
[![Tests](https://github.com/Gameplayer-1-8/alexa-airplay/actions/workflows/tests.yml/badge.svg)](https://github.com/Gameplayer-1-8/alexa-airplay/actions/workflows/tests.yml)

Jedes Echo-Gerät deines Amazon-Kontos erscheint automatisch als eigener AirPlay-2-Lautsprecher im Heimnetz.  
Audio wird live zu MP3 transkodiert und **ohne Sprachbefehl** über einen eigenen Alexa Custom Skill abgespielt – inklusive **dynamischer Alexa-Multiroom-Gruppen** bei Mehrfachauswahl am iPhone oder Mac.

[Überblick](#überblick) · [Wie es funktioniert](#wie-es-funktioniert) · [Installation](#installation) · [Einrichtung](#einrichtung-web-ui--alexa-skill) · [Bedienung](#bedienung) · [Fehlerbehebung](#fehlerbehebung)

</div>

---

## Überblick

| Feature | Beschreibung |
| --- | --- |
| **Automatische Erkennung** | Online-Echos (`ECHO`, `KNIGHT`, `ROOK`) werden alle 60 s aus dem Amazon-Konto geladen und erhalten stabile AirPlay-Ports ab `7000`. |
| **Start ohne Sprachbefehl** | Ein Tipp in der AirPlay-Auswahl startet den Skill direkt per Skill-ID (`SkillConnections.Launch`). Neue Echos koppeln sich beim ersten Stream selbst. |
| **Dynamisches Multiroom** | Werden am iPhone/Mac mehrere Echos gleichzeitig gewählt, legt die Bridge temporär eine native Alexa-Gruppe `AirPlay xxxx` an und liefert einen synchronisierten Gruppen-Stream. |
| **Steuerung in beide Richtungen** | „Alexa, Pause / Weiter / nächster / vorheriger Titel“ sowie Echo-Tasten steuern via D-Bus & DACP direkt deine AirPlay-Quelle. |
| **Lautstärke je Gerät** | AirPlay-Regler steuern jedes Echo einzeln (inkl. Schutzlimit `max_volume`, Standard `70 %`); Änderungen am Echo gehen per HTTP/2-Push sofort ans iPhone zurück. |
| **Privatsphäre & Sicherheit** | Web-UI & Amazon-Login sind auf das LAN beschränkt; öffentlich sind nur `/alexa/skill` (signaturgeprüft) und zeitlich signierte `/streams/*.mp3`-URLs. |

> [!NOTE]
> **Kein Chromecast-Empfang:** Google-Cast-Sender verlangen ein von Google signiertes Gerätezertifikat; ein universeller Open-Source-Cast-Empfänger lässt sich unter Linux nicht ohne fremde Zugangsdaten betreiben.

---

## Wie es funktioniert

### 1. Systemarchitektur & Netzwerk

```mermaid
flowchart LR
    subgraph LAN["Lokales Netzwerk (Multicast / mDNS / AirPlay)"]
        Sender["iPhone / Mac\n(AirPlay 2 / Classic)"]
        Avahi["avahi-daemon\n(mDNS UDP 5353)"]
        NQPTP["echo-bridge-nqptp\n(PTP Timing UDP 319/320)"]
        Shairport["shairport-sync 5.6\n(gepatcht: HomePod + bgid/bend,\nje Echo ab Port 7000)"]
        DBus["dbus-daemon\n(private Session je Echo)"]
        Bridge["echo-bridge\n(FastAPI, 127.0.0.1:8080)"]
        FFmpeg["FFmpeg\n(PCM 44.1 kHz -> MP3 320k)"]
        Nginx["nginx (LAN TLS :443)\nAdmin-UI + /amazon-auth/ nur LAN"]
        Echo["Amazon Echo(s)\n(Hardware im LAN)"]
    end

    subgraph Public["Öffentlicher Reverse Proxy"]
        Proxy["Caddy / nginx\n(Gültiges TLS :443,\nnur /alexa/skill und /streams/*)"]
    end

    subgraph Cloud["Amazon / Alexa Cloud"]
        AlexaAPI["Alexa App API\n(eu-api-alexa.amazon.de\n+ HTTP/2 Push)"]
        SkillSvc["Alexa Skill Service\n(signierte Skill-Requests)"]
    end

    Sender <--> Avahi
    Sender <--> NQPTP
    Sender --> Shairport
    Shairport --> Bridge
    Bridge <--> DBus
    DBus <--> Shairport
    Bridge --> FFmpeg
    FFmpeg --> Bridge
    Bridge <--> Nginx
    Nginx <--> Proxy
    Proxy <--> SkillSvc
    Proxy <-- "HTTPS MP3-Stream" --> Echo
    Bridge <-- "Skill Launch / WHA / Volume / Push" --> AlexaAPI
    AlexaAPI <--> Echo
```

### 2. Einzelwiedergabe & automatische Kopplung

In AirPlay 2 baut iOS bereits TCP-Verbindungen zu allen sichtbaren Zielen auf, sobald nur das AirPlay-Menü geöffnet wird. Echo Bridge startet die Wiedergabe im Standardmodus `airplay2` daher **nicht** beim TCP-Connect, sondern erst dann, wenn der gepatchte Shairport-Receiver nach dem `SETUP` die ausgehandelte Sitzungs-ID (`bgid`) meldet.

```mermaid
sequenceDiagram
    autonumber
    participant IOS as iPhone / Mac
    participant SH as shairport-sync (gepatcht)
    participant EB as Echo Bridge
    participant FF as FFmpeg (AudioSession)
    participant AMZ as Amazon API / Skill
    participant ECHO as Amazon Echo

    IOS->>SH: AirPlay SETUP (mit Gruppen-UUID)
    SH->>EB: UDP Metadata bgid (conn, sender_ip, gid)
    Note over EB: 0,4 s Sammelzeit (COLLECT_SECONDS)
    EB->>FF: AudioSession + FFmpeg starten (200 ms Stille als Vorlauf)
    IOS->>SH: PCM-Audiodaten (44,1 kHz / 16-bit Stereo)
    SH->>EB: PCM über stdout
    EB->>FF: PCM -> MP3 320 kbit/s in Broadcast-Ringpuffer

    alt Echo noch nicht gekoppelt
        EB->>AMZ: SkillConnections.Launch (Skill-ID)
        AMZ->>ECHO: Skill auf Echo öffnen
        ECHO->>EB: POST /alexa/skill (LaunchRequest)
        EB->>EB: bind() speichert skill_device_id in SQLite
        EB-->>ECHO: AudioPlayer.Play (signierte URL)
    else Echo bereits gekoppelt
        EB->>AMZ: SkillConnections.Launch (Skill-ID)
        AMZ->>ECHO: Skill auf Echo öffnen
        ECHO->>EB: POST /alexa/skill (LaunchRequest)
        EB-->>ECHO: AudioPlayer.Play (signierte URL)
    end

    ECHO->>EB: GET /streams/{session_id}.mp3?expires=...&signature=...
    EB-->>ECHO: Live-MP3-Stream (unbuffered)
    ECHO->>EB: POST /alexa/skill (AudioPlayer.PlaybackStarted)
```

### 3. Dynamisches AirPlay-2-Multiroom

Beim Hinzufügen oder Entfernen von Lautsprechern handelt iOS die AirPlay-Verbindungen kurzzeitig neu aus. `Multiroom` glättet dies über Entprell- und Karenzzeiten (`SETTLE_SECONDS = 0.8 s`, `MAX_WAIT_SECONDS = 2.5 s`, `REMOVE_GRACE = 3.0 s`). Nur **ein** Mitglied (der *Leader*) füttert die gemeinsame `AudioSession`, während die übrigen Receiver stumm weiterlaufen, um synchron mit dem Sender zu bleiben.

```mermaid
flowchart TD
    A["bgid / bend von Shairport"] --> B{"Gewählte Ziele\npro Sender-IP >= 2?"}
    B -- "Nein (1 Ziel)" --> C["0,4 s warten\n-> Einzel-Stream auf Echo"]
    B -- "Ja (>= 2 Ziele)" --> D["Debounce 0,8 s\n(max. 2,5 s bei Serienänderungen)"]
    D --> E{"Standby-Gruppe vorhanden\n(unter 900 s alt)?"}
    E -- "Ja" --> F["PUT /api/wholeHomeAudio/v1/groups/{id}\n(Mitglieder umbesetzen, ca. 1 s)"]
    E -- "Nein" --> G["POST /api/wholeHomeAudio/v1/groups\n(neue Gruppe 'AirPlay xxxx' anlegen)"]
    F --> H["wait_wha_device(): Pollen bis Gruppe\nin Geräteliste sichtbar ist"]
    G --> H
    H --> I["Einzel-Streams stoppen + gemeinsame AudioSession\n(Leader speist PCM)"]
    I --> J["Skill auf Gruppengerät (A3C9PE6TNYLTCH) starten\n-> AudioPlayer.Play an Gruppe"]
    J --> K["Synchronisierte Alexa-Multiroom-Wiedergabe"]
    K --> L{"Änderung oder Ende?"}
    L -- "Mitglieder geändert" --> F
    L -- "Beendet (unter 2 Ziele nach 3 s)" --> M["Gruppe pausieren & für 900 s\nim Standby parken"]
    M --> N{"Innerhalb 900 s\nerneut benötigt?"}
    N -- "Ja" --> F
    N -- "Nein" --> O["DELETE /api/lemur/tail/{id}\n(Gruppe bei Amazon löschen)"]
```

### 4. Bidirektionale Steuerung & Lautstärke

```mermaid
flowchart LR
    subgraph Quelle["AirPlay-Sender (iPhone / Mac)"]
        Slider["Lautstärkeregler"]
        DACP["DACP-Steuerung\n(Play / Pause / Next / Prev)"]
    end

    subgraph Bridge["Echo Bridge"]
        PVOL["Metadata pvol\n(dB -> 0..100 %,\nLimit max_volume)"]
        DBusOut["D-Bus RemoteControl"]
        Push["PushListener\n(HTTP/2 + 15 s Fallback)"]
        Guard["2,5 s Echo-Guard\n(verhindert Oszillation)"]
    end

    subgraph Alexa["Amazon & Echo"]
        EchoCtrl["Echo Sprache / Tasten"]
        VolAPI["Alexa.DeviceControls.Volume\n(mit HTTP-429-Retry)"]
    end

    Slider -- "pvol" --> PVOL --> VolAPI --> EchoCtrl
    EchoCtrl -- "PUSH_VOLUME_CHANGE" --> Push --> Guard --> DBusOut -- "SetAirplayVolume" --> Slider
    EchoCtrl -- "Skill Intents / PlaybackController" --> Bridge
    DBusOut -- "Play / Pause / Next / Previous" --> DACP
```

### 5. Sicherheitsmodell

- **Öffentlich erreichbar** (über deinen Reverse Proxy): **nur** `POST /alexa/skill` und `GET|HEAD /streams/<session_id>.mp3`.
- **Nur im LAN** (über lokales `nginx`): Web-UI (`/`), Admin-API (`/api/*`, geschützt durch HTTP Basic Auth + CSRF-/Origin-Prüfung) und der lokale Amazon-Browser-Login (`/amazon-auth/*`, schützt zusätzlich durch `is_allowed_browser_host()` und optionale Sperrung von `PROXY_IP`).
- **Signatur- & Token-Prüfung:**
  - `/alexa/skill` verifiziert bei jeder Anfrage das Amazon-Signaturzertifikat (`https://s3.amazonaws.com/echo.api/...`, Vertrauen gegen `certifi`, SAN `echo-api.amazon.com`), `Signature-256`, `applicationId == skill_id` sowie den Zeitstempel (`<= 150 s`).
  - `/streams/<session_id>.mp3` akzeptiert nur zeitlich befristete HMAC-SHA256-URLs (mit `kv.stream_secret` signiert) für aktive Sessions (max. 4 gleichzeitige Zuhörer).

---

## Voraussetzungen

- **Host / OS:** Debian (getestet mit Python `>= 3.12`) oder Ubuntu – direkt auf Linux, in einer VM oder in einem **LXC-Container im Bridge-/LAN-Modus**.
- **Wichtig für Docker/VLANs:** Der Host **muss** im selben L2-Netz/VLAN wie deine iOS-/macOS-Geräte liegen, damit mDNS/Bonjour (`224.0.0.251:5353`) funktioniert.
- **Netzwerk & Ports:**

| Port / Protokoll | Richtung | Zweck |
| --- | --- | --- |
| `5353/udp` | LAN (Multicast) | Avahi / mDNS (AirPlay-Geräteerkennung) |
| `319/udp`, `320/udp` | LAN | NQPTP (AirPlay-2-Zeitsynchronisation) |
| `7000/tcp` aufwärts | LAN | Je ein RTSP-/AirPlay-Port pro Echo + ephemere UDP-Audio-Ports |
| `443/tcp` | LAN (+ Proxy) | Lokales `nginx` für Web-UI (nur LAN) & Reverse-Proxy-Ziel |
| `443/tcp` (öffentlich) | Internet → Reverse Proxy | Gültiges öffentliches TLS-Zertifikat für `/alexa/skill` und `/streams/*` |

- **Konten:** Amazon-Konto (Standard `amazon.de`, unterstützt auch `amazon.com`, `amazon.co.uk`, `amazon.fr`, `amazon.it`, `amazon.es`, `amazon.ca`, `amazon.com.au`, `amazon.co.jp`, `amazon.in`) + kostenloser Zugang zur [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask).

---

## Installation

### Schritt 1: Systempakete installieren

```sh
sudo apt-get update
sudo apt-get install -y build-essential git autoconf automake libtool pkg-config \
  libpopt-dev libconfig-dev libavahi-client-dev libssl-dev libsoxr-dev \
  libplist-dev libsodium-dev uuid-dev libgcrypt20-dev libglib2.0-dev \
  libavutil-dev libavcodec-dev libavformat-dev avahi-daemon avahi-utils \
  dbus python3-venv ffmpeg openssl nginx
```

### Schritt 2: Repository klonen

```sh
sudo git clone https://github.com/Gameplayer-1-8/alexa-airplay.git /opt/echo-bridge
cd /opt/echo-bridge
```

### Schritt 3: Gepatchtes Shairport Sync 5.6 + NQPTP bauen

> [!IMPORTANT]
> Installiere **nicht** das Standardpaket `shairport-sync` aus den Debian-/Ubuntu-Quellen. [`deploy/build-audio.sh`](deploy/build-audio.sh) kompiliert NQPTP und Shairport Sync 5.6 mit zwei notwendigen Patches:
> 1. Gerätekennung als HomePod (`AudioAccessory5,1`) für AirPlay-2-Gruppierung.
> 2. [`deploy/patch-airplay-groups.py`](deploy/patch-airplay-groups.py) ergänzt die Metadaten `bgid` (Verbindung, Sender-IP, Gruppen-UUID) und `bend` (Verbindungsabbau).

```sh
sudo sh deploy/build-audio.sh
```

### Schritt 4: Bridge & systemd-Dienste einrichten

```sh
sudo PUBLIC_URL="https://echo.example.com" sh deploy/install.sh
```

Das Skript:
- legt den Systembenutzer `echo-bridge` und das geschützte Datenverzeichnis `/var/lib/echo-bridge` (`0700`) an,
- erstellt `.venv` und installiert `echo-bridge` (`pip install -e '.[test]'`),
- initialisiert `/var/lib/echo-bridge/bridge.sqlite3` via [`deploy/bootstrap.py`](deploy/bootstrap.py) (erzeugt automatisch zufällige Secrets `admin_password` und `stream_secret`),
- aktiviert und startet `avahi-daemon`, `echo-bridge-nqptp` und `echo-bridge`.

<details>
<summary>Optional: Zusätzliche Umgebungsvariablen via /etc/echo-bridge/echo-bridge.env</summary>

Falls du die Weboberfläche im LAN über einen eigenen internen DNS-Namen (statt IP, `localhost` oder `*.local`) aufrufst, kopiere [`.env.example`](.env.example) nach `/etc/echo-bridge/echo-bridge.env` und trage dort `ECHO_BRIDGE_ALLOWED_HOSTS=bridge.home.arpa` ein. Anschließend `sudo systemctl restart echo-bridge` ausführen.

</details>

### Schritt 5: Lokales TLS & nginx einrichten

Passe die Variablen an dein Netzwerk an:
- `BRIDGE_DOMAIN`: Deine öffentliche Domain für den Alexa-Skill.
- `BRIDGE_IP`: Die LAN-IP dieses Servers (wird ohne Angabe automatisch erkannt).
- `PROXY_IP`: *(Empfohlen)* Die LAN-IP deines vorgeschalteten Reverse Proxys, damit Zugriffe vom Proxy auf `/` und `/amazon-auth/` blockiert bleiben.

```sh
sudo BRIDGE_DOMAIN="echo.example.com" BRIDGE_IP="192.0.2.10" PROXY_IP="192.0.2.2" sh deploy/install-tls.sh
```

### Schritt 6: Öffentlichen Reverse Proxy konfigurieren

Dein öffentlicher Reverse Proxy (mit gültigem Let's-Encrypt-/ACME-Zertifikat auf Port `443`) darf **ausschließlich** `/alexa/skill` und `/streams/*` an `https://<BRIDGE_IP>:443` weiterleiten.

<details>
<summary>Variante A: Caddy (empfohlen, Vorlage in deploy/Caddyfile.example)</summary>

```caddy
echo.example.com {
    @bridge_public path /alexa/skill /streams/*
    handle @bridge_public {
        reverse_proxy https://<BRIDGE_IP>:443 {
            flush_interval -1
            transport http {
                # Internes Upstream-Zertifikat der Bridge ist selbstsigniert
                tls_insecure_skip_verify
            }
        }
    }
    handle {
        respond "Not found" 404
    }
}
```

</details>

<details>
<summary>Variante B: nginx als öffentlicher Reverse Proxy</summary>

```nginx
server {
    listen 443 ssl http2;
    server_name echo.example.com;

    ssl_certificate /etc/letsencrypt/live/echo.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/echo.example.com/privkey.pem;

    location = /alexa/skill {
        proxy_pass https://<BRIDGE_IP>:443;
        proxy_ssl_verify off;
        proxy_set_header Host $host;
        proxy_read_timeout 30s;
    }

    location /streams/ {
        proxy_pass https://<BRIDGE_IP>:443;
        proxy_ssl_verify off;
        proxy_set_header Host $host;
        proxy_buffering off;
        proxy_cache off;
        proxy_request_buffering off;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
    }

    location / {
        return 404;
    }
}
```

</details>

### Schritt 7: Admin-Passwort auslesen & Dienste prüfen

```sh
sudo python3 -c 'import json, sqlite3; db=sqlite3.connect("/var/lib/echo-bridge/bridge.sqlite3"); print(json.loads(db.execute("SELECT value FROM kv WHERE key=\"admin_password\"").fetchone()[0]))'
```

Dienste und lokalen Check prüfen:

```sh
sudo systemctl status echo-bridge echo-bridge-nqptp avahi-daemon nginx
sudo /opt/echo-bridge/.venv/bin/python /opt/echo-bridge/deploy/check.py
```

---

## Einrichtung (Web-UI & Alexa Skill)

1. **Web-UI öffnen:** Öffne `https://<BRIDGE_IP>` im Browser, bestätige einmalig das selbstsignierte interne Zertifikat und melde dich als `admin` mit dem ausgelesenen Passwort an.
2. **Bridge konfigurieren (Tab „Einrichtung“ → 01):**
   - **Öffentliche HTTPS-Adresse:** `https://<DEINE_DOMAIN>` (ohne Pfad, Port 443).
   - **Amazon-E-Mail** und **Amazon-Region** speichern.
3. **Amazon verbinden (02):**
   - Klicke auf **Mit Amazon im Browser anmelden** und schließe den Login (inkl. 2FA/CAPTCHA/App-Freigabe) ab. Gespeichert werden nur Cookies und OAuth-Tokens in `/var/lib/echo-bridge`, nicht dein Passwort.
   - Alternativ lassen sich Cookies (Netscape-Text oder JSON) importieren.
4. **Alexa Custom Skill erstellen (03):**
   - Öffne die [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask) mit dem Amazon-Konto deiner Echos.
   - Klicke auf **Create Skill**: Name `Echo Bridge`, Sprache **Deutsch (DE)**, Modell **Custom**, Hosting **Provision your own**, Vorlage **Start from Scratch**.
   - Lade in der Bridge-UI `de-DE.json` herunter (`/api/skill/model`), füge sie in der Console unter **Interaction Model → JSON Editor** ein und klicke **Save Model** → **Build Model** (Aufrufname: `musikbrücke`).
   - Aktiviere unter **Interfaces** die Option **Audio Player**.
   - Trage unter **Endpoint → HTTPS → Default Region** deine öffentliche Skill-Adresse `https://<DEINE_DOMAIN>/alexa/skill` ein und wähle die Zertifikatsoption passend zum öffentlichen Zertifikat deines Reverse Proxys.
   - Aktiviere unter **Test** den Modus **Development**.
   - Kopiere die **Skill-ID** (`amzn1.ask.skill.…`) zurück in die Bridge-UI (Schritt 01) und speichere.
5. **Echos nutzen:** Nach dem Klick auf **Geräte suchen** erscheinen alle Online-Echos als AirPlay-Ziele. Beim ersten Stream koppelt sich jedes Echo automatisch (alternativ vorab über **Verbinden**).

---

## Bedienung

- **Einzel-Echo:** In der AirPlay-Auswahl auf dem iPhone/Mac auf das Echo tippen und Audio abspielen.
- **Multiroom:** In der iOS-AirPlay-Liste weitere Echos über das **Kreis-Symbol rechts** dazuschalten (ein Tipp auf den Namen wechselt stattdessen das Ziel). Beim Dazuschalten pausiert das laufende Echo kurz, während Alexa die Gruppe `AirPlay xxxx` startet.
- **Sprach- und Tastensteuerung:** Pause, Weiter, nächster/vorheriger Titel und Lautstärke funktionieren sowohl am Sender als auch am Echo.

> [!TIP]
> Ältere AirPlay-1-Sender (z. B. manche Windows-Tools) senden keine AirPlay-2-Gruppen-Metadaten (`bgid`). Stelle das betroffene Echo in der Weboberfläche einfach auf den Modus **Classic** um.

---

## Fehlerbehebung

<details>
<summary>Echos erscheinen nicht in der AirPlay-Auswahl auf dem iPhone/Mac</summary>

1. Prüfe `sudo systemctl status avahi-daemon echo-bridge echo-bridge-nqptp`.
2. Stelle sicher, dass der Server im selben Subnetz/VLAN liegt wie iPhone/Mac und `5353/udp` (Multicast) nicht durch Firewall oder Docker-Bridge blockiert wird.
3. Prüfe in der Web-UI unter **Empfänger**, ob das Echo von Amazon als `online` gemeldet wird und `AIRPLAY BEREIT` zeigt.

</details>

<details>
<summary>AirPlay verbindet, aber das Echo bleibt stumm</summary>

1. Prüfe mit `sudo journalctl -u echo-bridge -f`, ob `Skill-Anfrage: LaunchRequest` und danach `AudioPlayer.PlaybackStarted` erscheinen.
2. Falls kein `LaunchRequest` ankommt: Ist der Skill in der Alexa Developer Console unter **Test** auf **Development** geschaltet? Stimmen Skill-ID und `https://<DEINE_DOMAIN>/alexa/skill`?
3. Falls `PlaybackFailed` erscheint: Prüfe, ob dein öffentlicher Reverse Proxy `/streams/*` ohne Buffering an `https://<BRIDGE_IP>:443` durchreicht (`curl -I https://<DEINE_DOMAIN>/health` darf **nicht** öffentlich erreichbar sein, wohl aber `/alexa/skill` via `POST` bzw. `/streams/...` für gültige Signaturen).

</details>

<details>
<summary>Browser-Login bricht mit „Bitte die Bridge über eine lokale LAN-Adresse öffnen“ ab</summary>

Rufe die Weboberfläche direkt über ihre lokale IP (`https://<BRIDGE_IP>`), `https://localhost` oder `*.local` auf – niemals über die öffentliche Domain. Nutzt du einen eigenen internen DNS-Namen, trage ihn in `/etc/echo-bridge/echo-bridge.env` unter `ECHO_BRIDGE_ALLOWED_HOSTS` ein.

</details>

<details>
<summary>Pause / nächster Titel vom Echo steuert das iPhone nicht</summary>

Prüfe in `/api/status` das Feld `remote_control` beim betroffenen Receiver. Nur wenn der AirPlay-Sender einen aktiven DACP-Rückkanal bereitstellt, kann Shairport Steuerbefehle zurückmelden.

</details>

---

## Projektstruktur

```text
.
├── echo_bridge/
│   ├── app.py             # FastAPI-App, Auth/CSRF, Admin-API, /alexa/skill, /streams/*
│   ├── bridge.py          # Zentrale Steuerung: Sessions, Auto-Pairing, Lautstärke, Monitor
│   ├── alexa.py           # Amazon/alexapy-Client, Skill-Launch, WHA-Gruppen-API
│   ├── multiroom.py       # AirPlay-2-Gruppenlogik, Debouncing, Leader-PCM, Metronom-Test
│   ├── airplay_groups.py  # Parser & Tracker für bgid/bend-Metadaten von Shairport
│   ├── receiver.py        # Pro-Echo Shairport-Sync- & D-Bus-Prozessmanager
│   ├── audio.py           # FFmpeg-Subprozess (PCM -> MP3) & Broadcast-Ringpuffer
│   ├── push.py            # HTTP/2 Alexa Push Listener (PUSH_VOLUME_CHANGE)
│   ├── skill.py           # Alexa Skill Dispatch, AudioPlayer-Events, Interaction Model
│   ├── security.py        # Alexa-Signaturprüfung & HMAC-Stream-URLs
│   ├── login_proxy.py     # Lokaler Proxy für interaktiven Amazon-Browser-Login
│   ├── store.py           # SQLite-Persistenz (Einstellungen, Geräte, Secrets)
│   ├── templates/         # HTML-Weboberfläche
│   └── static/            # CSS & JavaScript
├── deploy/
│   ├── build-audio.sh               # Kompiliert NQPTP & gepatchtes Shairport Sync 5.6
│   ├── patch-airplay-groups.py      # Fügt bgid/bend-Metadaten zu Shairport Sync hinzu
│   ├── install.sh                   # Richtet Benutzer, venv, DB & systemd-Dienste ein
│   ├── install-tls.sh               # Erzeugt lokales TLS-Zertifikat & nginx-Config
│   ├── bootstrap.py                 # Initialisiert Store & optionale PUBLIC_URL
│   ├── check.py                     # Lokaler Status- & Health-Check gegen 127.0.0.1:8080
│   ├── echo-bridge.service          # systemd-Unit für die Bridge
│   ├── echo-bridge-nqptp.service    # systemd-Unit für NQPTP
│   ├── nginx-echo-bridge.conf       # nginx-Konfiguration (LAN-Schutz + Streaming)
│   └── Caddyfile.example            # Beispielkonfiguration für öffentlichen Reverse Proxy
├── tests/                           # Automatisierte pytest-Testsuite (73 Unit-Tests)
├── .github/workflows/tests.yml      # GitHub Actions CI für Python 3.12 & 3.13
├── .env.example                     # Vorlage für optionale Umgebungsvariablen
├── .gitignore                       # Schließt DBs, Cookies, Zertifikate, venv & .env aus
└── pyproject.toml                   # Paketmetadaten & Abhängigkeiten
```

---

## Latenz & technische Grenzen

Gemessene Richtwerte im Heimnetz (Oktober 2026):

| Abschnitt | Typische Dauer |
| --- | --- |
| Skill-Start → erste Skill-Anfrage vom Echo | `0,4 – 1,1 s` |
| Stream-Abruf → `PlaybackStarted` (Echo-Puffer) | `3,65 s` @ 128k · `2,98 s` @ 192k · **`2,11 s` @ 320k** |
| Neue Alexa-Gruppe anlegen → sichtbar in Geräteliste | `~1,2 s` + `~2,6 s` |
| Bestehende Gruppe umbesetzen (`PUT`) → sichtbar | `~0,9 s` + `~0,2 s` |

- **Nicht lippensynchron für Video:** Echos puffern vor dem Start ca. `1 s + ~41 KB` (deshalb nutzt die Bridge `320 kbit/s`). Shairport Sync gibt Audio `1,8 s` vor dem Abspielzeitpunkt frei.
- **Gruppenänderungen starten neu:** Alexa fügt laufenden `AudioPlayer`-Streams keine neuen Mitglieder nahtlos hinzu; beim Dazuschalten startet die Gruppe kurz neu.
- **Inoffizielle Amazon-Schnittstellen:** Geräteerkennung, Skill-Launch, Lautstärke, HTTP/2-Push und WHA-Gruppen basieren auf `alexapy` bzw. Alexa-App-Endpunkten (`eu-api-alexa.amazon.de`) und können von Amazon jederzeit geändert werden.

---

## Entwicklung & Tests

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

Live-Diagnose auf dem Server:

```sh
# Live-Logs verfolgen
sudo journalctl -u echo-bridge -f

# Multiroom-Metronom-Test (Admin-Auth erforderlich)
curl -k -u admin:<PASSWORT> -X POST https://<BRIDGE_IP>/api/multiroom/test \
  -H 'Content-Type: application/json' \
  -d '{"members":["<SERIAL_1>","<SERIAL_2>"],"seconds":15,"launch":"skill","bitrate":"320k"}'
```
