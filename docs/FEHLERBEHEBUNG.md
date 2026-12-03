# Diagnose & Fehlerbehebung

Diese Übersicht hilft dir beim schnellen Eingrenzen und Lösen typischer Probleme im Betrieb.

---

## Schnellcheck auf dem Server

Führe auf dem Linux-Host zuerst diese vier Prüfungen aus:

```sh
# 1. Laufen alle Systemdienste?
sudo systemctl status echo-bridge echo-bridge-nqptp avahi-daemon nginx --no-pager

# 2. Sind alle Binaries vorhanden und was meldet /api/status?
sudo /opt/echo-bridge/.venv/bin/python /opt/echo-bridge/deploy/check.py

# 3. Werden AirPlay-Dienste im LAN angekündigt?
avahi-browse -rt _raop._tcp

# 4. Live-Log verfolgen
sudo journalctl -u echo-bridge -f
```

---

## Wichtige Log-Meldungen (`journalctl -u echo-bridge -f`)

| Log-Eintrag | Bedeutung |
| --- | --- |
| `AirPlay bereit: <Name>` | Receiver (Shairport Sync + D-Bus) erfolgreich gestartet |
| `AirPlay bgid <Echo>: ...` | iPhone/Mac hat eine AirPlay-2-Sitzung ausgehandelt |
| `AirPlay bend <Echo>: ...` | AirPlay-2-Verbindung wurde vom Sender beendet |
| `Skill-Anfrage: LaunchRequest ...` | Alexa hat deinen Skill-Endpunkt `/alexa/skill` erreicht |
| `Alexa-Gruppe für ... angelegt` | Temporäre Multiroom-Gruppe `AirPlay xxxx` wurde erstellt |
| `Echo bestätigt die Wiedergabe.` | Echo hat `AudioPlayer.PlaybackStarted` gesendet |
| `Alexa-Push verbunden.` | HTTP/2-Push-Kanal für Echtzeit-Lautstärke steht |
| `Stream-Zuhörer zu langsam` | Echo/Client konnte MP3-Chunks nicht schnell genug abnehmen; alte Blöcke wurden übersprungen (normal nach schnellen Gruppenwechseln) |

---

## Häufige Probleme & Lösungen

### 1. Echos erscheinen nicht auf dem iPhone / Mac

- **Ursache A (mDNS / Netzwerk):** Server und iPhone befinden sich nicht im selben Layer-2-Subnetz/VLAN oder `5353/udp` (Multicast) ist blockiert. Prüfe lokal auf dem Server mit `avahi-browse -at`.
- **Ursache B (Amazon meldet Echo offline):** In der Web-UI unter **Empfänger** steht `OFFLINE · NICHT IN AIRPLAY`. Nur online gemeldete `ECHO`/`KNIGHT`/`ROOK`-Geräte werden per AirPlay angekündigt.
- **Ursache C (Shairport-Fehler):** Prüfe in `/api/status` das Feld `binaries`. Fehlt `shairport-sync` oder `nqptp`, führe `sudo sh /opt/echo-bridge/deploy/build-audio.sh` erneut aus.

### 2. AirPlay verbindet, aber aus dem Echo kommt kein Ton

1. **Kommt `Skill-Anfrage: LaunchRequest` im Log?**
   - **Nein:** Prüfe in der [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask), ob unter **Test** der Modus **Development** aktiv ist, die **Skill-ID** in Echo Bridge exakt übereinstimmt und dein öffentlicher Reverse Proxy `POST https://<DEINE_DOMAIN>/alexa/skill` durchlässt.
   - **Ja, aber `AudioPlayer.PlaybackFailed`:** Das Echo konnte die MP3-URL unter `https://<DEINE_DOMAIN>/streams/...` nicht laden. Prüfe:
     - Besitzt dein öffentlicher Reverse Proxy ein gültiges öffentliches TLS-Zertifikat (kein selbstsigniertes Zertifikat nach außen)?
     - Ist beim Proxy **Buffering und Caching für `/streams/` deaktiviert**?
     - Stimmt die eingetragene `Öffentliche HTTPS-Adresse` exakt mit dem Zertifikat überein?

### 3. Multiroom funktioniert nicht (nur ein Echo spielt)

- Prüfe in `/api/status` das Feld `multiroom.selection_metadata_seen`:
  - Steht dort **`false`**, läuft auf dem Server möglicherweise eine **ungepatchte** `shairport-sync`-Version (z. B. aus `apt` statt über `deploy/build-audio.sh` gebaut).
- Achte auf die iOS-Bedienung: Zum Hinzufügen weiterer Echos auf den **Kreis rechts** tippen, nicht auf den Namen.
- Teste Multiroom isoliert mit dem eingebauten Metronom-Test (Admin-Auth nötig):
  ```sh
  curl -k -u admin:<PASSWORT> -X POST https://<BRIDGE_IP>/api/multiroom/test \
    -H 'Content-Type: application/json' \
    -d '{"members":["<SERIAL_1>","<SERIAL_2>"],"seconds":15,"launch":"skill","bitrate":"320k"}'
  ```
  Die JSON-Antwort liefert eine exakte Zeitleiste (`group_created`, `group_device_visible`, `launch_sent`, `stream_requests`, `group_deleted`).

### 4. Browser-Login schlägt mit HTTP 400 oder 403 fehl

- **`HTTP 400: Bitte die Bridge über eine lokale LAN-Adresse öffnen`:** Du hast die Weboberfläche vermutlich über die öffentliche Domain oder einen nicht erkannten Hostnamen geöffnet. Nutze `https://<BRIDGE_IP>` oder trage deinen internen Hostnamen in `/etc/echo-bridge/echo-bridge.env` unter `ECHO_BRIDGE_ALLOWED_HOSTS` ein.
- **`HTTP 403` von nginx:** Deine Client-IP liegt nicht in den privaten RFC-1918-Bereichen oder du greifst fälschlicherweise über die geblockte `PROXY_IP` zu.

### 5. Amazon-Sitzung ist abgelaufen oder erfordert CAPTCHA

- Öffne in der Web-UI **Einrichtung → 02 / AMAZON** und klicke auf **Mit Amazon im Browser anmelden**. Über den Browser-Proxy lassen sich 2FA-Codes, App-Freigaben und CAPTCHAs direkt lösen.

### 6. Sprachbefehle („Alexa, Pause / Nächster Titel“) steuern das iPhone nicht

- Prüfe in `/api/status` bei dem Gerät das Feld `remote_control`:
  - `true`: DACP-Rückkanal zum AirPlay-Sender aktiv.
  - `false` / `null`: Der Sender (z. B. bestimmte Apps oder Windows-Clients) stellt keinen DACP-Steuerkanal bereit.
