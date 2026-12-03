<div align="center">

# Echo Bridge

**AirPlay 2 für Amazon Echo — selbst gehostet unter Linux**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.150-009688?logo=fastapi&logoColor=white)](echo_bridge/app.py)
[![AirPlay 2](https://img.shields.io/badge/AirPlay%202-Shairport%205.6-111111?logo=apple&logoColor=white)](deploy/build-audio.sh)
[![Tests](https://github.com/Gameplayer-1-8/alexa-airplay/actions/workflows/tests.yml/badge.svg)](https://github.com/Gameplayer-1-8/alexa-airplay/actions/workflows/tests.yml)

Jedes Echo-Gerät deines Amazon-Kontos erscheint automatisch als eigener AirPlay-2-Lautsprecher im Heimnetz.  
Audio wird live zu MP3 transkodiert und **ohne Sprachbefehl** über einen eigenen Alexa Custom Skill abgespielt – inklusive **dynamischer Alexa-Multiroom-Gruppen** bei Mehrfachauswahl am iPhone oder Mac.

[Überblick](#überblick) · [Wie es funktioniert](#wie-es-funktioniert) · [Schnellstart](#schnellstart) · [Handbücher](#ausführliche-anleitungen) · [Projektstruktur](#projektstruktur)

</div>

---

## Ausführliche Anleitungen

| Dokument | Inhalt |
| --- | --- |
| **[Installationsanleitung](docs/INSTALLATION.md)** | Voraussetzungen, Ports, Kompilieren von NQPTP & Shairport Sync 5.6, systemd-Dienste, lokales TLS/nginx, öffentlicher Reverse Proxy (Caddy & nginx), Updates |
| **[Alexa- & Web-UI-Einrichtung](docs/ALEXA_EINRICHTUNG.md)** | Weboberfläche, Amazon-Browser-Login, Schritt-für-Schritt-Anleitung für die Alexa Developer Console, Koppeln & Multiroom-Bedienung |
| **[Technische Architektur](docs/ARCHITEKTUR.md)** | Prozessmodell, Session-Zustandsautomat, `bgid`/`bend`-Patch, Multiroom-Timing, Amazon-API-Endpunkte & HTTP-API-Referenz |
| **[Diagnose & Fehlerbehebung](docs/FEHLERBEHEBUNG.md)** | Systemchecks, Log-Erklärung, Metronom-Gruppentest und Lösungen für typische Probleme |

---

## Überblick

| Funktion | Beschreibung |
| --- | --- |
| **Automatische Geräteerkennung** | Online-Echos (`ECHO`, `KNIGHT`, `ROOK`) werden alle 60 s aus dem Amazon-Konto geladen und erhalten stabile AirPlay-Ports ab `7000`. |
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

---

## Schnellstart

> [!IMPORTANT]
> Der Linux-Server (VM, LXC im Bridge-Modus oder Bare Metal) muss im selben LAN/VLAN wie deine AirPlay-Sender liegen (`mDNS UDP 5353`). Installiere **kein** ungepatchtes `shairport-sync` aus `apt`, sondern baue es zwingend über `deploy/build-audio.sh`.

```sh
# 1. Systempakete installieren (Debian / Ubuntu mit Python >= 3.12)
sudo apt-get update
sudo apt-get install -y build-essential git autoconf automake libtool pkg-config \
  libpopt-dev libconfig-dev libavahi-client-dev libssl-dev libsoxr-dev \
  libplist-dev libsodium-dev uuid-dev libgcrypt20-dev libglib2.0-dev \
  libavutil-dev libavcodec-dev libavformat-dev avahi-daemon avahi-utils \
  dbus python3-venv ffmpeg openssl nginx

# 2. Repository nach /opt/echo-bridge klonen
sudo git clone https://github.com/Gameplayer-1-8/alexa-airplay.git /opt/echo-bridge
cd /opt/echo-bridge

# 3. NQPTP & gepatchtes Shairport Sync 5.6 kompilieren
sudo sh deploy/build-audio.sh

# 4. Bridge-Dienst & Datenbank einrichten
sudo PUBLIC_URL="https://echo.example.com" sh deploy/install.sh

# 5. Lokales TLS & nginx konfigurieren (BRIDGE_IP & PROXY_IP anpassen)
sudo BRIDGE_DOMAIN="echo.example.com" BRIDGE_IP="192.0.2.10" PROXY_IP="192.0.2.2" sh deploy/install-tls.sh

# 6. Initiales Admin-Passwort auslesen
sudo python3 -c 'import json, sqlite3; db=sqlite3.connect("/var/lib/echo-bridge/bridge.sqlite3"); print(json.loads(db.execute("SELECT value FROM kv WHERE key=\"admin_password\"").fetchone()[0]))'
```

Anschließend auf deinem öffentlichen Reverse Proxy `/alexa/skill` und `/streams/*` an `https://<BRIDGE_IP>:443` weiterleiten (siehe [`deploy/Caddyfile.example`](deploy/Caddyfile.example)) und in `https://<BRIDGE_IP>` den Amazon-Login sowie den Alexa Custom Skill einrichten.

Alle Details und Erklärungen findest du in der **[vollständigen Installationsanleitung](docs/INSTALLATION.md)** und der **[Alexa-Einrichtung](docs/ALEXA_EINRICHTUNG.md)**.

---

## Projektstruktur

```text
.
├── docs/
│   ├── INSTALLATION.md              # Ausführliche Installations- & Reverse-Proxy-Anleitung
│   ├── ALEXA_EINRICHTUNG.md         # Web-UI, Amazon-Login & Alexa Developer Console
│   ├── ARCHITEKTUR.md               # Technik, Zustandsmaschine, Patches & API-Referenz
│   └── FEHLERBEHEBUNG.md            # Diagnose-Checkliste & häufige Probleme
├── echo_bridge/
│   ├── app.py                       # FastAPI-App, Auth/CSRF, Admin-API, /alexa/skill, /streams/*
│   ├── bridge.py                    # Zentrale Steuerung: Sessions, Auto-Pairing, Lautstärke, Monitor
│   ├── alexa.py                     # Amazon/alexapy-Client, Skill-Launch, WHA-Gruppen-API
│   ├── multiroom.py                 # AirPlay-2-Gruppenlogik, Debouncing, Leader-PCM, Metronom-Test
│   ├── airplay_groups.py            # Parser & Tracker für bgid/bend-Metadaten von Shairport
│   ├── receiver.py                  # Pro-Echo Shairport-Sync- & D-Bus-Prozessmanager
│   ├── audio.py                     # FFmpeg-Subprozess (PCM -> MP3) & Broadcast-Ringpuffer
│   ├── push.py                      # HTTP/2 Alexa Push Listener (PUSH_VOLUME_CHANGE)
│   ├── skill.py                     # Alexa Skill Dispatch, AudioPlayer-Events, Interaction Model
│   ├── security.py                  # Alexa-Signaturprüfung & HMAC-Stream-URLs
│   ├── login_proxy.py               # Lokaler Proxy für interaktiven Amazon-Browser-Login
│   ├── store.py                     # SQLite-Persistenz (Einstellungen, Geräte, Secrets)
│   ├── templates/                   # HTML-Weboberfläche
│   └── static/                      # CSS & JavaScript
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

## Latenz & Grenzen

- **Echo-Pufferzeit:** ca. `2,1 s` bei `320 kbit/s` MP3 (`3,65 s` @ 128k · `2,98 s` @ 192k), da Echos vor Start ~1 s + ~41 KB puffern. Optimal für Musik/Podcasts, **nicht lippensynchron für Video**.
- **Gruppenänderungen:** Alexa übernimmt neue Mitglieder nicht in einen laufenden `AudioPlayer`-Stream; beim Dazuschalten startet die Gruppe kurz neu.
- **Inoffizielle APIs:** Gerätesuche, Skill-Launch, Lautstärke, HTTP/2-Push und WHA-Gruppen nutzen `alexapy` bzw. Alexa-App-Endpunkte (`eu-api-alexa.amazon.de`).

---

## Entwicklung & Tests

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```
