# Installationsanleitung (Schritt für Schritt)

Diese Anleitung führt dich vollständig durch die Installation von **Echo Bridge** auf einem Linux-Server – von der Wahl der richtigen Umgebung bis zum laufenden Dienst hinter einem öffentlichen Reverse Proxy.

---

## Inhaltsverzeichnis

1. [Systemvoraussetzungen & Netzwerkplanung](#1-systemvoraussetzungen--netzwerkplanung)
2. [Port-Übersicht & Firewall](#2-port-übersicht--firewall)
3. [Systemabhängigkeiten installieren](#3-systemabhängigkeiten-installieren)
4. [Repository klonen](#4-repository-klonen)
5. [NQPTP & gepatchtes Shairport Sync 5.6 kompilieren](#5-nqptp--gepatchtes-shairport-sync-56-kompilieren)
6. [Bridge-Dienst & Python-Umgebung installieren](#6-bridge-dienst--python-umgebung-installieren)
7. [Lokales TLS-Zertifikat & nginx einrichten](#7-lokales-tls-zertifikat--nginx-einrichten)
8. [Öffentlichen Reverse Proxy einrichten](#8-öffentlichen-reverse-proxy-einrichten)
9. [Admin-Passwort auslesen & Installation prüfen](#9-admin-passwort-auslesen--installation-prüfen)
10. [Updates & Deinstallation](#10-updates--deinstallation)

---

## 1. Systemvoraussetzungen & Netzwerkplanung

- **Betriebssystem:** Debian 12/13 oder Ubuntu 24.04+ mit **Python ≥ 3.12** und `systemd`.
- **Virtualisierung:**
  - **Empfohlen:** Dedizierte VM, Bare-Metal-Host (z. B. Raspberry Pi / Mini-PC) oder **LXC-Container im Bridge-Modus** (z. B. unter Proxmox) mit eigener LAN-IP.
  - **Wichtig für Docker / VLANs:** AirPlay nutzt **mDNS/Bonjour (`224.0.0.251:5353/udp`)** und **PTP (`319/320/udp`)**. Der Server muss im selben Layer-2-Netz wie deine iPhones/Macs hängen (oder dein Router/Switch leitet mDNS-Reflektion sauber weiter). Ein klassischer Docker-Container im `bridge`-Netzwerk funktioniert ohne `--network=host` und getrennte Avahi-Konfiguration nicht.
- **Öffentliche HTTPS-Domain:** Alexa-Echos streamen Audio nicht direkt aus dem lokalen LAN, sondern rufen deine Bridge über eine öffentlich erreichbare HTTPS-URL (Port `443`) mit gültigem, vertrauenswürdigem TLS-Zertifikat (z. B. Let's Encrypt) auf.

> [!IMPORTANT]
> **Trennung von LAN und Internet:**
> Dein öffentlicher Reverse Proxy darf **ausschließlich** `/alexa/skill` und `/streams/*` weiterleiten. Die Weboberfläche (`/`), die API (`/api/*`) und der Amazon-Login-Proxy (`/amazon-auth/*`) dürfen **niemals** aus dem Internet erreichbar sein.

---

## 2. Port-Übersicht & Firewall

### Lokal im Heimnetz (LAN → Bridge-Server)

| Port | Protokoll | Dienst | Zweck |
| --- | --- | --- | --- |
| `5353` | UDP (Multicast) | `avahi-daemon` | Ankündigung der Echos als AirPlay-2-Ziele im LAN |
| `319`, `320` | UDP | `echo-bridge-nqptp` | AirPlay-2-Zeitsynchronisation (PTP) |
| `7000` aufwärts | TCP | `shairport-sync` | Je ein AirPlay-RTSP-Port pro aktivem Echo (automatisch ab `7000`) |
| Ephemere Ports | UDP | `shairport-sync` | AirPlay-Audio-, Timing- und Control-Streams |
| `443` | TCP | `nginx` | Lokale Weboberfläche (HTTPS) & Reverse-Proxy-Ziel |

### Öffentlich (Internet → Öffentlicher Reverse Proxy → Bridge-Server)

| Quelle | Ziel | Protokoll | Erlaubte Pfade |
| --- | --- | --- | --- |
| Amazon / Echo Cloud | Öffentlicher Reverse Proxy `:443` | HTTPS | Nur `/alexa/skill` und `/streams/*` |
| Öffentlicher Reverse Proxy | Bridge-Server `<BRIDGE_IP>:443` | HTTPS | Nur `/alexa/skill` und `/streams/*` |

> [!WARNING]
> Öffne auf deinem Router **niemals** mDNS (`5353`), NQPTP (`319/320`) oder Shairport (`7000+`) ins Internet!

---

## 3. Systemabhängigkeiten installieren

Melde dich per SSH auf deinem Zielserver an und installiere Build-Werkzeuge, Bibliotheken für Shairport Sync, `avahi-daemon`, `dbus`, `ffmpeg`, `openssl` und `nginx`:

```sh
sudo apt-get update
sudo apt-get install -y build-essential git autoconf automake libtool pkg-config \
  libpopt-dev libconfig-dev libavahi-client-dev libssl-dev libsoxr-dev \
  libplist-dev libsodium-dev uuid-dev libgcrypt20-dev libglib2.0-dev \
  libavutil-dev libavcodec-dev libavformat-dev avahi-daemon avahi-utils \
  dbus python3-venv ffmpeg openssl nginx
```

Prüfe anschließend die Python-Version (mindestens `3.12`):

```sh
python3 --version
```

---

## 4. Repository klonen

Klone das Projekt nach `/opt/echo-bridge` (Standardpfad aller System-Konfigurationen):

```sh
sudo git clone https://github.com/Gameplayer-1-8/alexa-airplay.git /opt/echo-bridge
cd /opt/echo-bridge
```

---

## 5. NQPTP & gepatchtes Shairport Sync 5.6 kompilieren

> [!IMPORTANT]
> Installiere **nicht** das Distributionspaket `apt install shairport-sync`! Dem Standardpaket fehlen zwei essenzielle Anpassungen:
> 1. **HomePod-Modellkennung (`AudioAccessory5,1`):** Dadurch behandelt iOS die Empfänger als vollwertige AirPlay-2-Geräte inklusive Multiroom-Auswahl.
> 2. **Gruppen-Metadaten-Patch ([`deploy/patch-airplay-groups.py`](../deploy/patch-airplay-groups.py)):** Sendet bei jedem `SETUP` die ausgehandelte Gruppen-UUID (`bgid`) sowie beim Abbau `bend` per UDP an Echo Bridge. Ohne diesen Patch erkennt die Bridge weder die AirPlay-2-Auswahl noch Gruppen.

Führe das Build-Skript aus:

```sh
sudo sh deploy/build-audio.sh
```

Das Skript:
- klont und baut `nqptp` auf einem getesteten Commit nach `/usr/local/bin/nqptp`,
- klont `shairport-sync` in Version `5.6` nach `/opt/echo-bridge-build/shairport-sync`,
- wendet die Modell- und Gruppen-Patches an und installiert `/usr/local/bin/shairport-sync`.

Am Ende sollte `/usr/local/bin/shairport-sync -V` erfolgreich die Version inklusive `AirPlay2`, `dbus`, `metadata` und `stdout` ausgeben.

---

## 6. Bridge-Dienst & Python-Umgebung installieren

Starte das Installationsskript (optional direkt mit deiner öffentlichen HTTPS-Domain):

```sh
sudo PUBLIC_URL="https://echo.example.com" sh deploy/install.sh
```

Dabei passiert Folgendes:
1. Systembenutzer `echo-bridge` (ohne Login-Shell) und geschütztes Datenverzeichnis `/var/lib/echo-bridge` (Rechte `0700`) werden angelegt.
2. In `/opt/echo-bridge/.venv` werden alle Python-Abhängigkeiten installiert.
3. [`deploy/bootstrap.py`](../deploy/bootstrap.py) initialisiert `/var/lib/echo-bridge/bridge.sqlite3` und erzeugt dabei ein zufälliges `admin_password` sowie ein HMAC-`stream_secret`.
4. [`deploy/echo-bridge-nqptp.service`](../deploy/echo-bridge-nqptp.service) und [`deploy/echo-bridge.service`](../deploy/echo-bridge.service) werden nach `/etc/systemd/system/` installiert und gemeinsam mit `avahi-daemon` aktiviert.

### Optional: Zusätzliche Umgebungsvariablen

Falls du die Weboberfläche im LAN über einen eigenen internen DNS-Namen (z. B. `bridge.home.arpa`) statt per IP, `localhost` oder `*.local` öffnen möchtest, lege `/etc/echo-bridge/echo-bridge.env` nach Vorlage von [`.env.example`](../.env.example) an:

```sh
sudo cp /opt/echo-bridge/.env.example /etc/echo-bridge/echo-bridge.env
sudo chmod 600 /etc/echo-bridge/echo-bridge.env
# Dort ECHO_BRIDGE_ALLOWED_HOSTS=bridge.home.arpa setzen und Dienst neu starten:
sudo systemctl restart echo-bridge
```

---

## 7. Lokales TLS-Zertifikat & nginx einrichten

Die Python-Anwendung selbst lauscht ausschließlich lokal auf `127.0.0.1:8080`. Davor terminiert ein lokales `nginx` auf Port `443` TLS mit einem selbstsignierten Zertifikat unter `/etc/echo-bridge/tls/` und trennt LAN-Routen von öffentlichen Routen.

Setze die passenden Werte für dein Netzwerk:
- `BRIDGE_DOMAIN`: Deine öffentliche Domain (z. B. `echo.example.com`).
- `BRIDGE_IP`: Die LAN-IP-Adresse dieses Bridge-Servers.
- `PROXY_IP`: *(Dringend empfohlen)* Die LAN-IP-Adresse deines vorgeschalteten Reverse Proxys. Diese IP erhält in `nginx` ein explizites `deny`, sodass über den Proxy niemals die Admin-UI oder `/amazon-auth/` erreichbar ist – selbst wenn der Proxy im selben Subnetz steht.

```sh
sudo BRIDGE_DOMAIN="echo.example.com" BRIDGE_IP="192.0.2.10" PROXY_IP="192.0.2.2" sh deploy/install-tls.sh
```

---

## 8. Öffentlichen Reverse Proxy einrichten

Auf deinem öffentlich erreichbaren Reverse Proxy (mit gültigem Let's-Encrypt-/ACME-Zertifikat auf Port `443`) musst du **ausschließlich** `/alexa/skill` und `/streams/*` an `https://<BRIDGE_IP>:443` durchleiten.

### Option A: Caddy (Vorlage: [`deploy/Caddyfile.example`](../deploy/Caddyfile.example))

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

### Option B: nginx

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

> [!TIP]
> **Falls Cloudflare oder ein CDN vorgeschaltet ist:** Deaktiviere dort Caching für `/streams/*` (oder nutze *DNS only* ohne Proxy-Schicht), damit MP3-Live-Streams nicht gepuffert oder abgebrochen werden und Alexa die Signatur-Header unverändert zustellt.

---

## 9. Admin-Passwort auslesen & Installation prüfen

Das Passwort für den Benutzer `admin` wurde automatisch generiert und liegt lokal in der SQLite-Datenbank:

```sh
sudo python3 -c 'import json, sqlite3; db=sqlite3.connect("/var/lib/echo-bridge/bridge.sqlite3"); print(json.loads(db.execute("SELECT value FROM kv WHERE key=\"admin_password\"").fetchone()[0]))'
```

Prüfe anschließend alle Dienste und führe den lokalen Selbsttest aus:

```sh
sudo systemctl status echo-bridge echo-bridge-nqptp avahi-daemon nginx
sudo /opt/echo-bridge/.venv/bin/python /opt/echo-bridge/deploy/check.py
```

In der Ausgabe sollten unter `binaries` alle vier Werkzeuge (`ffmpeg`, `shairport-sync`, `nqptp`, `dbus-daemon`) mit `True` erscheinen.

Weiter geht es mit: **[Einrichtung von Web-UI, Amazon-Konto & Alexa Skill](ALEXA_EINRICHTUNG.md)**.

---

## 10. Updates & Deinstallation

### Bridge aktualisieren

```sh
cd /opt/echo-bridge
sudo git pull --ff-only
sudo .venv/bin/pip install -e '.[test]'
sudo systemctl restart echo-bridge
```

*(Die Datenbank, Amazon-Sitzung und Kopplungen unter `/var/lib/echo-bridge` bleiben dabei vollständig erhalten.)*

### Sauber deinstallieren

```sh
sudo systemctl disable --now echo-bridge echo-bridge-nqptp
sudo rm -f /etc/systemd/system/echo-bridge.service /etc/systemd/system/echo-bridge-nqptp.service
sudo systemctl daemon-reload
sudo rm -f /etc/nginx/sites-enabled/echo-bridge /etc/nginx/sites-available/echo-bridge
sudo systemctl reload nginx
# Optional auch Daten, TLS-Schlüssel, Build-Ordner und Code entfernen:
# sudo rm -rf /opt/echo-bridge /opt/echo-bridge-build /var/lib/echo-bridge /etc/echo-bridge
```
