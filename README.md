# Echo Bridge (AirPlay → Amazon Echo)

Persönliche, selbst gehostete **AirPlay-2-zu-Amazon-Echo-Bridge** für Linux.  
Jedes kompatible Echo-Gerät aus deinem Amazon-Konto (`ECHO`, `KNIGHT`, `ROOK`) erscheint automatisch als eigener AirPlay-2-Lautsprecher im lokalen Netzwerk (Darstellung als HomePod `AudioAccessory5,1`). Audio wird in Echtzeit über FFmpeg nach MP3 transkodiert und ohne Sprachbefehl über einen eigenen Alexa Custom Skill über eine signierte HTTPS-URL abgespielt.

Wählst du am iPhone oder Mac **mehrere Echos gleichzeitig** aus, legt die Bridge automatisch eine **native Alexa-Multiroom-Gruppe** an und spielt darauf einen einzigen, von Alexa synchronisierten Stream.

---

## Inhaltsverzeichnis

- [Funktionen](#funktionen)
- [Architektur & Diagramme](#architektur--diagramme)
  - [1. Systemarchitektur & Netzwerk](#1-systemarchitektur--netzwerk)
  - [2. Einzelwiedergabe & automatische Kopplung](#2-einzelwiedergabe--automatische-kopplung)
  - [3. Dynamisches AirPlay-2-Multiroom](#3-dynamisches-airplay-2-multiroom)
  - [4. Bidirektionale Steuerung & Lautstärke](#4-bidirektionale-steuerung--lautstärke)
  - [5. Sicherheitsmodell](#5-sicherheitsmodell)
- [Voraussetzungen](#voraussetzungen)
- [Installation (Schritt für Schritt)](#installation-schritt-für-schritt)
- [Einrichtung in Web-UI & Alexa Developer Console](#einrichtung-in-web-ui--alexa-developer-console)
- [Bedienung](#bedienung)
- [Projektstruktur](#projektstruktur)
- [Latenz & technische Grenzen](#latenz--technische-grenzen)
- [Diagnose, Tests & Entwicklung](#diagnose-tests--entwicklung)
- [Hinweise zu Secrets & Datenschutz](#hinweise-zu-secrets--datenschutz)

---

## Funktionen

- **Automatische Geräteerkennung:** Online gemeldete Echos der Familien `ECHO`, `KNIGHT` und `ROOK` werden regelmäßig (Standard: `60 s`) aus dem Amazon-Konto abgerufen und erhalten dauerhaft denselben lokalen AirPlay-Port ab `7000`. Umbenennungen in der Alexa-App werden übernommen.
- **Start ohne Sprachbefehl:** Sobald ein Echo als AirPlay-Ziel gewählt wird, startet die Bridge den eigenen Alexa-Skill direkt per Skill-ID (`Alexa.Operation.SkillConnections.Launch`) auf dem Zielgerät. Noch nicht gekoppelte Echos werden dabei automatisch zugeordnet.
- **Dynamisches Multiroom:** Mehrere gleichzeitig gewählte AirPlay-2-Ziele desselben Senders (erkannt über `bgid`/`bend`-Metadaten eines gepatchten Shairport Sync 5.6) erzeugen oder aktualisieren eine temporäre Alexa-Gruppe `AirPlay xxxx`. Bestehende eigene Gruppen (z. B. *„Überall“*) bleiben unberührt. Nach Wiedergabeende bleibt die Gruppe konfigurierbar (`900 s`) für schnelles Wiederverwenden im Standby und wird anschließend automatisch gelöscht.
- **Steuerung über Alexa & AirPlay:** *„Alexa, Pause / Weiter / nächster / vorheriger Titel“* sowie Gerätetasten am Echo werden über den Skill und D-Bus (`org.gnome.ShairportSync.RemoteControl`) per DACP an den AirPlay-Sender weitergereicht – bei Einzelgeräten und Gruppen.
- **Bidirektionale Lautstärke:** AirPlay-Lautstärkeregler (`pvol`) steuern jedes Echo einzeln (auch innerhalb einer Gruppe, begrenzt durch `max_volume`, Standard `70 %`). Änderungen direkt am Echo oder in der Alexa-App werden über Amazons HTTP/2-Push-Kanal (`PUSH_VOLUME_CHANGE`) sofort an das iPhone/den Mac zurückgemeldet.
- **Zwei AirPlay-Modi je Gerät:** `airplay2` (Standard, startet erst nach ausgehandelter AirPlay-2-Sitzung `bgid`) und `classic` (AirPlay 1 für ältere Sender/Windows, startet bei TCP-Verbindungsaufbau).
- **Kein Chromecast-Empfang:** Cast-Sender verlangen ein von Google signiertes Gerätezertifikat; freie Linux-Empfänger lassen sich nicht ohne fremde Zugangsdaten betreiben.

---

## Architektur & Diagramme

### 1. Systemarchitektur & Netzwerk

```mermaid
flowchart LR
    subgraph LAN["Lokales Netzwerk (Multicast / mDNS / AirPlay)"]
        Sender["iPhone / Mac\n(AirPlay 2 / Classic)"]
        Avahi["avahi-daemon\n(mDNS UDP 5353)"]
        NQPTP["echo-bridge-nqptp\n(PTP Timing UDP 319/320)"]
        Shairport["shairport-sync 5.6\n(gepatcht: HomePod + bgid/bend,\nje Echo ein Prozess ab Port 7000)"]
        DBus["dbus-daemon\n(private Session je Receiver)"]
        Bridge["echo-bridge\n(FastAPI / Python, 127.0.0.1:8080)"]
        FFmpeg["FFmpeg\n(PCM S16_LE 44.1 kHz -> MP3 320k)"]
        Nginx["nginx (LAN TLS :443)\n/ und /amazon-auth/ nur LAN"]
        Echo["Amazon Echo(s)\n(Hardware im LAN)"]
    end

    subgraph DMZ["Öffentlicher Reverse Proxy"]
        Proxy["Caddy / nginx\n(Gültiges öffentliches TLS :443,\nnur /alexa/skill und /streams/*)"]
    end

    subgraph Cloud["Amazon / Alexa Cloud"]
        AlexaAPI["Alexa App API\n(eu-api-alexa.amazon.de\n+ HTTP/2 Push Directives)"]
        SkillEndpoint["Alexa Skill Service\n(signierte Skill-Requests)"]
    end

    Sender -- "mDNS Discovery" <--> Avahi
    Sender -- "AirPlay 2 Timing" <--> NQPTP
    Sender -- "RTSP / Audio (TCP >= 7000)" --> Shairport
    Shairport -- "PCM stdout + UDP Metadata (bgid/bend/pvol)" --> Bridge
    Bridge <--> DBus
    DBus <--> Shairport
    Bridge -- "PCM pipe" --> FFmpeg
    FFmpeg -- "MP3 Broadcast Buffer" --> Bridge
    Bridge <--> Nginx
    Nginx <--> Proxy
    Proxy <--> SkillEndpoint
    Proxy <-- "HTTPS MP3 Stream (/streams/*.mp3)" --> Echo
    Bridge <-- "Skill Launch / WHA Groups / Volume / HTTP2 Push" --> AlexaAPI
    AlexaAPI <--> Echo
```

### 2. Einzelwiedergabe & automatische Kopplung

In AirPlay 2 hält iOS bereits TCP-Verbindungen zu mehreren Receivern offen, solange nur das AirPlay-Menü geöffnet ist. Deshalb startet Echo Bridge den Stream im Modus `airplay2` **nicht** beim TCP-Connect, sondern erst dann, wenn Shairport nach dem `SETUP` die ausgehandelte Sitzungs-ID (`bgid`) meldet.

```mermaid
sequenceDiagram
    autonumber
    participant IOS as iPhone / Mac
    participant SH as shairport-sync (gepatcht)
    participant EB as Echo Bridge (bridge.py / skill.py)
    participant FF as FFmpeg (AudioSession)
    participant AMZ as Amazon API / Skill
    participant ECHO as Amazon Echo

    IOS->>SH: AirPlay SETUP (mit Gruppen-UUID)
    SH->>EB: UDP Metadata: bgid (conn, sender_ip, gid)
    Note over EB: Multiroom.selected() wartet 0,4 s (COLLECT_SECONDS)
    EB->>FF: AudioSession + FFmpeg starten (200 ms Stille als Vorlauf)
    IOS->>SH: Audiodaten (PCM 44,1 kHz Stereo)
    SH->>EB: PCM über stdout
    EB->>FF: PCM -> MP3 320 kbit/s in Broadcast-Ringpuffer

    alt Echo noch nicht gekoppelt (skill_device_id fehlt)
        EB->>AMZ: POST /api/behaviors/preview (SkillConnections.Launch)
        AMZ->>ECHO: Skill auf Echo öffnen
        ECHO->>EB: POST /alexa/skill (LaunchRequest)
        EB->>EB: take_claim("pair") -> bind() in SQLite speichern
        EB-->>ECHO: AudioPlayer.Play (signierte URL /streams/<id>.mp3)
    else Echo bereits gekoppelt
        EB->>AMZ: POST /api/behaviors/preview (SkillConnections.Launch)
        AMZ->>ECHO: Skill auf Echo öffnen
        ECHO->>EB: POST /alexa/skill (LaunchRequest)
        EB-->>ECHO: AudioPlayer.Play (signierte URL /streams/<id>.mp3)
    end

    ECHO->>EB: GET /streams/<id>.mp3?expires=...&signature=...
    EB-->>ECHO: Live-MP3-Chunk-Stream (Transfer-Encoding / unbuffered)
    ECHO->>EB: POST /alexa/skill (AudioPlayer.PlaybackStarted)
    EB->>EB: Session-Status = "playing"
```

### 3. Dynamisches AirPlay-2-Multiroom

Wenn iOS mehrere Ziele derselben Sender-IP auswählt, handelt iOS die Verbindungen schrittweise neu aus. `Multiroom` glättet diese Übergänge über Entprell- und Karenzzeiten (`SETTLE_SECONDS = 0.8 s`, `MAX_WAIT_SECONDS = 2.5 s`, `REMOVE_GRACE = 3.0 s`). Nur **ein** Mitglied (der *Leader*) füttert die gemeinsame `AudioSession`, während die übrigen Shairport-Instanzen stumm weiterlaufen, um den AirPlay-Taktsynchronismus zum Sender aufrechtzuerhalten.

```mermaid
flowchart TD
    A["bgid / bend von Shairport"] --> B{"Anzahl gewählter Ziele\npro Sender-IP >= 2?"}
    B -- "Nein (1 Ziel)" --> C["0,4 s warten\n-> Einzel-Stream auf Echo"]
    B -- "Ja (>= 2 Ziele)" --> D["Debounce 0,8 s\n(max. 2,5 s bei Serienänderungen)"]
    D --> E{"Standby-Gruppe vorhanden\n(< 900 s alt)?"}
    E -- "Ja" --> F["PUT /api/wholeHomeAudio/v1/groups/{id}\n(Mitglieder umbesetzen, ~1 s)"]
    E -- "Nein" --> G["POST /api/wholeHomeAudio/v1/groups\n(neue Gruppe 'AirPlay xxxx' anlegen)"]
    F --> H["wait_wha_device(): Pollen auf\nGET /api/devices-v2/device?cached=false"]
    G --> H
    H --> I["Laufende Einzel-Streams der Mitglieder stoppen\n+ gemeinsame AudioSession starten (Leader speist PCM)"]
    I --> J["Skill auf Gruppengerät (groupType A3C9PE6TNYLTCH) starten\n-> AudioPlayer.Play an Gruppe"]
    J --> K["Alle Echos der Gruppe spielen synchron über Alexa WHA"]
    K --> L{"Mitglieder geändert oder\nAuswahl beendet?"}
    L -- "Mitglieder geändert" --> F
    L -- "Beendet (< 2 Ziele nach 3 s)" --> M["Gruppe pausieren\n& für 900 s in Standby parken"]
    M --> N{"Innerhalb 900 s\nerneut benötigt?"}
    N -- "Ja" --> F
    N -- "Nein" --> O["DELETE /api/lemur/tail/{id}\n(Gruppe bei Amazon löschen)"]
```

### 4. Bidirektionale Steuerung & Lautstärke

```mermaid
flowchart LR
    subgraph Quelle["AirPlay-Sender (iPhone / Mac)"]
        Slider["Lautstärkeregler\n& Playback-Status"]
        DACP["DACP-Empfänger\n(Play/Pause/Next/Prev)"]
    end

    subgraph Bridge["Echo Bridge"]
        PVOL["Metadata pvol\n(dB -> 0..100 %,\nbegrenzt auf max_volume)"]
        DBusOut["D-Bus RemoteControl\nSetAirplayVolume / Commands"]
        Push["PushListener\n(HTTP/2 /v20160207/directives\n+ 15 s Fallback-Polling)"]
        VolQueue["schedule_volume()\n(2,5 s Schutzfenster gegen Schleifen)"]
    end

    subgraph Alexa["Amazon & Echo"]
        EchoCtrl["Echo Tasten / Sprache\n(Pause, Weiter, Skip, Lautstärke)"]
        VolAPI["Alexa.DeviceControls.Volume\n(mit HTTP-429-Backoff)"]
    end

    Slider -- "pvol" --> PVOL --> VolQueue --> VolAPI --> EchoCtrl
    EchoCtrl -- "PUSH_VOLUME_CHANGE" --> Push --> DBusOut -- "SetAirplayVolume" --> Slider
    EchoCtrl -- "Intent / PlaybackController" --> Bridge
    DBusOut -- "Play/Pause/Next/Previous" --> DACP
```

### 5. Sicherheitsmodell

- **Getrennte Angriffsflächen:**
  - **Öffentlich (via Reverse Proxy):** ausschließlich `POST /alexa/skill` und `GET|HEAD /streams/<session_id>.mp3`.
  - **Nur im LAN (via lokalem nginx):** die Web-Oberfläche (`/`), die REST-API (`/api/*`) sowie der lokale Amazon-Anmelde-Proxy (`/amazon-auth/*`). Die IP-Adresse des Reverse Proxys kann explizit gesperrt werden (`PROXY_IP`), sodass über das Internet niemals Zugriff auf Admin-UI oder Login-Proxy möglich ist.
- **Kryptografische Verifizierung:**
  - `/alexa/skill` prüft bei jeder Anfrage: TLS-Signatur-Zertifikat (`SignatureCertChainUrl` strikt auf `https://s3.amazonaws.com/echo.api/...`, Kette gegen `certifi`-Truststore, SAN `echo-api.amazon.com`), `Signature-256` (RSA PKCS#1 v1.5 SHA-256), `applicationId == skill_id` sowie Zeitstempel (`<= 150 s`).
  - `/streams/<session_id>.mp3` akzeptiert nur zeitlich befristete HMAC-SHA256-URLs (mit `kv.stream_secret` signiert) für aktive Sessions (max. 4 gleichzeitige Listener).
  - Der Browser-Login-Proxy (`is_allowed_browser_host`) lässt Anmeldungen nur über lokale/private Hosts (`localhost`, `*.local`, RFC-1918/Loopback-IPs oder explizit in `ECHO_BRIDGE_ALLOWED_HOSTS` hinterlegte Hostnamen) zu – niemals über die öffentliche Domain – und entfernt `Authorization`- und `Cookie`-Header der Bridge vor Weiterleitung an Amazon.

---

## Voraussetzungen

- **Betriebssystem:** Debian (getestet mit Python `>= 3.12`) oder Ubuntu in einer VM, einem LXC-Container oder direkt auf einem Linux-Host **im selben LAN/VLAN wie deine AirPlay-Sender und Echos** (mDNS/Multicast erforderlich).
- **Netzwerk & Ports:**
  - **Lokal im LAN:**
    - `5353/udp` (Avahi / mDNS)
    - `319/udp` & `320/udp` (NQPTP für AirPlay-2-Zeitsynchronisation)
    - `7000/tcp` aufwärts (ein Port pro aktivem Echo-Receiver für AirPlay RTSP) + dynamische UDP-Ports für AirPlay-Audio/Timing
    - `443/tcp` (nginx für Weboberfläche und interne Proxy-Terminierung)
  - **Öffentlich (Reverse Proxy → Bridge):**
    - `443/tcp` mit gültigem öffentlichem TLS-Zertifikat (z. B. Let's Encrypt über Caddy oder nginx), weitergeleitet auf `https://<BRIDGE_IP>:443` **nur für `/alexa/skill` und `/streams/*`**.
- **Amazon-Konto & Alexa Developer Account** (kostenlos mit demselben Amazon-Konto wie deine Echos).

---

## Installation (Schritt für Schritt)

### 1. Systemabhängigkeiten installieren

```sh
sudo apt-get update
sudo apt-get install -y build-essential git autoconf automake libtool pkg-config \
  libpopt-dev libconfig-dev libavahi-client-dev libssl-dev libsoxr-dev \
  libplist-dev libsodium-dev uuid-dev libgcrypt20-dev libglib2.0-dev \
  libavutil-dev libavcodec-dev libavformat-dev avahi-daemon avahi-utils \
  dbus python3-venv ffmpeg openssl nginx
```

### 2. Repository nach `/opt/echo-bridge` klonen

```sh
sudo git clone https://github.com/Gameplayer-1-8/alexa-airplay.git /opt/echo-bridge
cd /opt/echo-bridge
```

### 3. Gepatchtes Shairport Sync 5.6 + NQPTP bauen

> **Wichtig:** Installiere **nicht** das Standardpaket `shairport-sync` aus deiner Distribution. `deploy/build-audio.sh` kompiliert NQPTP sowie Shairport Sync 5.6 mit zwei essenziellen Anpassungen:
> 1. Gerätekennung als HomePod (`AudioAccessory5,1`), damit iOS volle AirPlay-2-Gruppierung anbietet.
> 2. Patch [`deploy/patch-airplay-groups.py`](deploy/patch-airplay-groups.py), der über das Metadaten-Interface `bgid` (ausgehandelte Gruppen-UUID + Sender-IP + Verbindungsnummer) und `bend` (Verbindungsabbau) sendet.

```sh
sudo sh deploy/build-audio.sh
```

Die Quellen werden in `/opt/echo-bridge-build` gebaut und die Binaries nach `/usr/local/bin/` installiert.

### 4. Bridge-Dienst und Python-Umgebung einrichten

```sh
sudo PUBLIC_URL="https://echo.example.com" sh deploy/install.sh
```

Dabei passiert Folgendes automatisch:
- Erstellt Systembenutzer `echo-bridge` und das Datenverzeichnis `/var/lib/echo-bridge` (Rechte `0700`).
- Legt `.venv` an und installiert `echo-bridge` editierbar inklusive Test-Abhängigkeiten (`pip install -e '.[test]'`).
- Initialisiert `/var/lib/echo-bridge/bridge.sqlite3` via `deploy/bootstrap.py` (erzeugt automatisch ein zufälliges `admin_password` und `stream_secret`).
- Installiert und aktiviert `echo-bridge-nqptp.service`, `echo-bridge.service` und `avahi-daemon`.

*(Optional)* Falls die Weboberfläche über einen eigenen internen DNS-Namen statt per IP/`*.local` aufgerufen wird, kannst du `/etc/echo-bridge/echo-bridge.env` nach Vorlage von [`.env.example`](.env.example) anlegen und `ECHO_BRIDGE_ALLOWED_HOSTS` setzen.

### 5. Lokales TLS-Zertifikat & nginx konfigurieren

Setze die passenden Variablen für dein Netzwerk:
- `BRIDGE_DOMAIN`: Deine öffentliche Domain für den Alexa-Skill (z. B. `echo.example.com`).
- `BRIDGE_IP`: Die LAN-IP dieses Servers (wird ohne Angabe automatisch erkannt).
- `PROXY_IP`: *(Empfohlen)* Die LAN-IP deines vorgeschalteten Reverse Proxys, damit Zugriffe auf `/` und `/amazon-auth/` vom Proxy ausdrücklich blockiert werden.

```sh
sudo BRIDGE_DOMAIN="echo.example.com" BRIDGE_IP="192.0.2.10" PROXY_IP="192.0.2.2" sh deploy/install-tls.sh
```

Dadurch wird ein selbstsigniertes Zertifikat unter `/etc/echo-bridge/tls/server.{key,crt}` erzeugt und `/etc/nginx/sites-available/echo-bridge` aktiviert.

### 6. Öffentlichen Reverse Proxy konfigurieren

Dein öffentlich erreichbarer Reverse Proxy (mit gültigem Let's-Encrypt-/ACME-Zertifikat auf Port 443) darf **ausschließlich** `/alexa/skill` und `/streams/*` an `https://<BRIDGE_IP>:443` durchreichen.

Eine fertige Vorlage für Caddy findest du in [`deploy/Caddyfile.example`](deploy/Caddyfile.example):

```caddy
echo.example.com {
    @bridge_public path /alexa/skill /streams/*
    handle @bridge_public {
        reverse_proxy https://<BRIDGE_IP>:443 {
            flush_interval -1
            transport http {
                tls_insecure_skip_verify
            }
        }
    }
    handle {
        respond "Not found" 404
    }
}
```

> **Hinweis zu nginx als öffentlichem Proxy:** Falls du statt Caddy einen externen nginx nutzt, deaktiviere dort zwingend `proxy_buffering off;` und `proxy_cache off;` für `/streams/` und setze großzügige Timeouts (`proxy_read_timeout 120s;`).

### 7. Initiales Admin-Passwort auslesen

Das Passwort für den Benutzer `admin` wird automatisch generiert und sicher in der lokalen Datenbank gespeichert:

```sh
sudo python3 -c 'import json, sqlite3; db=sqlite3.connect("/var/lib/echo-bridge/bridge.sqlite3"); print(json.loads(db.execute("SELECT value FROM kv WHERE key=\"admin_password\"").fetchone()[0]))'
```

### 8. Dienste prüfen

```sh
sudo systemctl status echo-bridge echo-bridge-nqptp avahi-daemon nginx
```

---

## Einrichtung in Web-UI & Alexa Developer Console

1. **Web-UI öffnen:** Rufe `https://<BRIDGE_IP>` im Browser auf, bestätige einmalig die Ausnahme für das selbstsignierte interne Zertifikat und melde dich mit `admin` und dem ausgelesenen Passwort an.
2. **Grundkonfiguration (Schritt 01):**
   - **Öffentliche HTTPS-Adresse:** `https://<DEINE_DOMAIN>` (ohne Pfad, Port 443).
   - **Amazon-E-Mail** und **Amazon-Region** (z. B. `amazon.de`) eintragen und speichern.
   - Optional `max_volume` (Standard `70 %`) und `invocation` (Standard `musikbrücke`) anpassen.
3. **Amazon verbinden (Schritt 02):**
   - Auf **Mit Amazon im Browser anmelden** klicken und die Amazon-Anmeldung (inkl. 2FA/CAPTCHA/App-Freigabe) durchlaufen. Gespeichert werden ausschließlich Cookies und OAuth-Tokens in `/var/lib/echo-bridge`, **nicht** dein Amazon-Passwort.
   - Alternativ lassen sich bestehende Amazon-Cookies (Netscape-Format oder JSON) importieren.
4. **Alexa Custom Skill anlegen (Schritt 03):**
   - Öffne die [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask) mit demselben Amazon-Konto.
   - Erstelle einen neuen Skill: Name z. B. **Echo Bridge**, Sprache **Deutsch (DE)**, Modell **Custom**, Hosting **Provision your own**, Vorlage **Start from Scratch**.
   - Lade in der Bridge-UI die Datei `de-DE.json` herunter (`/api/skill/model`), füge sie in der Console unter **Interaction Model → JSON Editor** ein, klicke **Save Model** und **Build Model** (Aufrufname: `musikbrücke`).
   - Aktiviere unter **Interfaces** die Option **Audio Player**.
   - Trage unter **Endpoint → HTTPS → Default Region** deine öffentliche Skill-URL `https://<DEINE_DOMAIN>/alexa/skill` ein und wähle die Zertifikatsoption passend zum öffentlichen Zertifikat deines Reverse Proxys (bei Let's Encrypt: *"My development endpoint is a subdomain of a domain that has a wildcard certificate from a certificate authority"* bzw. vertrauenswürdiges CA-Zertifikat).
   - Aktiviere unter **Test** den Modus **Development**.
   - Kopiere die **Skill-ID** (`amzn1.ask.skill.…`) zurück in die Bridge-UI unter Schritt 01 und speichere.
5. **Geräte suchen:** Nach erfolgreicher Verbindung erscheinen alle Online-Echos als AirPlay-2-Ziele. Beim ersten Stream koppelt sich jedes Echo automatisch mit dem Skill; über **Verbinden** in der UI lässt sich das vorab auslösen.

---

## Bedienung

- **Einzelnes Echo:** Am iPhone/Mac in der AirPlay-Auswahl auf das gewünschte Echo tippen und Wiedergabe starten.
- **Mehrere Echos (Multiroom):** In der iOS-AirPlay-Liste weitere Echos über den **Kreis rechts** dazuschalten (ein Tipp auf den Namen wechselt stattdessen das Ziel). Beim Dazuschalten pausiert der Stream kurz, während die Alexa-Gruppe `AirPlay xxxx` angelegt bzw. umbesetzt wird; danach spielen alle gewählten Echos synchron.
- **Steuerung:** Play/Pause/Weiter/Zurück sowie Lautstärke funktionieren sowohl vom Sender als auch per Sprache/Tasten am Echo.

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
│   ├── receiver.py        # Pro-Echo Shairport-Sync- + D-Bus-Prozessmanager
│   ├── audio.py           # FFmpeg-Subprozess (PCM -> MP3) & Broadcast-Ringpuffer
│   ├── push.py            # HTTP/2 Alexa Push Listener (PUSH_VOLUME_CHANGE)
│   ├── skill.py           # Alexa Skill Dispatch, AudioPlayer-Events, Interaction Model
│   ├── security.py        # Alexa Request-Signaturprüfung & HMAC-Stream-URLs
│   ├── login_proxy.py     # Lokaler Proxy für interaktiven Amazon-Browser-Login
│   ├── store.py           # SQLite-Persistenz (Einstellungen, Geräte, Secrets)
│   ├── adguard.py         # Hilfsklasse für AdGuard-DNS-Rewrite-Tests
│   ├── templates/         # HTML-Weboberfläche
│   └── static/            # CSS & JavaScript für die Weboberfläche
├── deploy/
│   ├── build-audio.sh               # Kompiliert NQPTP & gepatchtes Shairport Sync 5.6
│   ├── patch-airplay-groups.py      # Fügt bgid/bend-Metadaten zu Shairport Sync hinzu
│   ├── install.sh                   # Richtet Benutzer, venv, DB & systemd-Dienste ein
│   ├── install-tls.sh               # Erzeugt lokales TLS-Zertifikat & installiert nginx-Config
│   ├── bootstrap.py                 # Initialisiert Store & optionale PUBLIC_URL
│   ├── echo-bridge.service          # systemd-Unit für die Bridge
│   ├── echo-bridge-nqptp.service    # systemd-Unit für NQPTP
│   ├── nginx-echo-bridge.conf       # nginx-Konfiguration (LAN-Schutz + Streaming)
│   ├── Caddyfile.example            # Beispielkonfiguration für öffentlichen Reverse Proxy
│   ├── check.py                     # Lokaler Status- & Health-Check gegen 127.0.0.1:8080
│   ├── smoke-airplay.py             # End-to-End-Test über pyatv/atvremote
│   ├── diagnose-echo.py             # Liest aktuelle Bridge-Kommandos aus Alexa-Historie
│   ├── echo-bridge-api-probe.service # Optionaler mitmproxy-Debug-Service
│   └── probe-passthrough.conf       # Passthrough-Override für API-Probe
├── tools/
│   ├── capture_alexa_groups.py      # Sanitized mitmproxy-Addon zur API-Analyse
│   ├── probe_dns.py                 # Reversibler AdGuard-DNS-Test
│   └── remote.py                    # Paramiko-SSH-Upload/-Deploy-Helfer (nur über Env-Vars)
├── tests/                           # Umfangreiche pytest-Testsuite (78 Unit-Tests)
├── .env.example                     # Vorlage für optionale Umgebungsvariablen
├── .gitignore                       # Schließt DBs, Cookies, Zertifikate, venv & .env aus
└── pyproject.toml                   # Paketmetadaten und Python-Abhängigkeiten
```

---

## Latenz & technische Grenzen

Gemessene Richtwerte im Heimnetz (Oktober 2026):

| Abschnitt | Typische Dauer |
| --- | --- |
| Skill-Start → erste Skill-Anfrage vom Echo | `0,4 – 1,1 s` |
| Stream-Abruf → `PlaybackStarted` (Echo-Puffer) | `3,65 s` @ 128k · `2,98 s` @ 192k · **`2,11 s` @ 320k** |
| Neue Alexa-Gruppe anlegen → in Geräteliste sichtbar | `~1,2 s` + `~2,6 s` |
| Bestehende Gruppe umbesetzen (`PUT`) → sichtbar | `~0,9 s` + `~0,2 s` |

- **Pufferverhalten:** Echos puffern vor Wiedergabebeginn etwa `1 s + ~41 KB` (darum nutzt die Bridge standardmäßig `320 kbit/s`, damit der Puffer schneller gefüllt ist). Shairport Sync gibt PCM `1,8 s` vor dem eigentlichen Abspielzeitpunkt frei. Die Bridge ist daher optimal für Musik/Podcasts, aber **nicht lippensynchron für Video**.
- **Inoffizielle Amazon-Schnittstellen:** Gerätesuche, Skill-Launch, Lautstärke, HTTP/2-Push und Whole-Home-Audio-Gruppen basieren auf `alexapy` bzw. den Endpunkten der Alexa-App (`eu-api-alexa.amazon.de`) und können sich durch Amazon jederzeit ändern.
- **Gruppenwechsel starten neu:** Amazon fügt laufenden AudioPlayer-Streams keine neuen Gruppenmitglieder nahtlos hinzu; beim Hinzufügen/Entfernen eines Echos wird die Gruppe neu gestartet.
- **DACP-Rückkanal:** Ob Pause/Skip vom Echo das iPhone steuern kann, hängt vom Sender ab (sichtbar im Status unter `remote_control`).

---

## Diagnose, Tests & Entwicklung

### Unit-Tests ausführen

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

### Live-Diagnose auf dem Server

- **Logs verfolgen:**
  ```sh
  sudo journalctl -u echo-bridge -f
  ```
  Hilfreiche Log-Meldungen: `AirPlay bgid|bend …`, `Skill-Anfrage: …`, `Alexa-Gruppe …`, `Wiedergabe pausiert (source|skill|ui)`, `Alexa-Push …`, `Stream-Zuhörer zu langsam`.
- **On-Host-Statuscheck:**
  ```sh
  sudo /opt/echo-bridge/.venv/bin/python /opt/echo-bridge/deploy/check.py
  ```
- **API-Status (`GET /api/status`, Admin-Auth):** Zeigt pro Gerät den Session-Status, `remote_control`, `amazon.push`, erkannte `airplay_groups` sowie aktive/Standby-`alexa_groups`.
- **Multiroom-Metronom-Test (`POST /api/multiroom/test`, Admin-Auth):**
  Spielt ein taktbasiertes Testsignal auf einer temporären Gruppe, um Synchronität zu prüfen:
  ```json
  {
    "members": ["<SERIAL_1>", "<SERIAL_2>"],
    "seconds": 15,
    "launch": "skill",
    "amplitude": 0.06,
    "bitrate": "320k",
    "add_member": null,
    "relaunch": false
  }
  ```

---

## Hinweise zu Secrets & Datenschutz

Dieses Repository enthält **keine** Passwörter, Cookies, OAuth-Tokens, SQLite-Datenbanken, TLS-Schlüssel, Geräteseriennummern oder persönlichen Domain-/IP-Konfigurationen. Alle sensiblen Laufzeitdaten entstehen erst bei der Installation auf deinem Zielsystem unter `/var/lib/echo-bridge` und `/etc/echo-bridge/tls` und werden durch `.gitignore` vom Git-Tracking ausgeschlossen.
