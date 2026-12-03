# Einrichtung: Web-UI, Amazon-Login & Alexa Custom Skill

Nach der Server-Installation verbindet diese Anleitung deine Bridge mit deinem Amazon-Konto und richtet den persönlichen Alexa Custom Skill ein, damit deine Echos Audio direkt und ohne Sprachbefehl abspielen können.

---

## 1. Weboberfläche öffnen & Grundeinstellungen speichern

1. Öffne im Browser (aus deinem lokalen Netzwerk) die Adresse **`https://<BRIDGE_IP>`**.
2. Bestätige einmalig die Sicherheitswarnung für das selbstsignierte lokale Zertifikat (`/etc/echo-bridge/tls/server.crt`).
3. Melde dich mit Benutzername **`admin`** und dem ausgelesenen Passwort aus `/var/lib/echo-bridge/bridge.sqlite3` an.
4. Wechsle in den Tab **Einrichtung** → Karte **01 / VERBINDUNG**:
   - **Öffentliche HTTPS-Adresse:** Deine öffentliche Domain ohne Pfad (z. B. `https://echo.example.com`).
   - **Skill-Aufrufname:** Standard ist `musikbrücke` (darf keine Wake-Wörter wie *Alexa*, *Amazon* oder *Echo* enthalten).
   - **Amazon-E-Mail:** Die E-Mail-Adresse des Amazon-Kontos, auf dem deine Echo-Geräte registriert sind.
   - **Amazon-Region:** z. B. `Deutschland · amazon.de`.
   - **Maximale Echo-Lautstärke (%):** Schutzobergrenze (Standard `70`), damit ein versehentliches Hochziehen am iPhone das Echo nicht auf 100 % stellt.
   - **Echo bei AirPlay-Eingang automatisch starten:** Aktiviert lassen.
5. Klicke auf **Einstellungen speichern**.

---

## 2. Amazon-Konto verbinden

In der Karte **02 / AMAZON** stehen dir drei Wege zur Verfügung (empfohlen ist der Browser-Login):

### Empfohlen: Mit Amazon im Browser anmelden

1. Klicke auf **Mit Amazon im Browser anmelden**.
2. Du wirst über den lokalen Proxy (`/amazon-auth/...`) durch Amazons echte Login-Maske geführt – inklusive 2FA-Code, App-Freigabe oder CAPTCHA.
3. Nach erfolgreichem Abschluss wirst du automatisch auf `/api/amazon/browser/complete` zurückgeleitet.
4. Gespeichert werden ausschließlich Session-Cookies (`amazon/*.cookies`) und OAuth-Daten (`kv.amazon_oauth`) in `/var/lib/echo-bridge`, **niemals** dein Amazon-Passwort.

> [!NOTE]
> Der Browser-Login funktioniert aus Sicherheitsgründen **nur** über deine lokale Adresse (`https://<BRIDGE_IP>`, `https://localhost` oder `*.local`), niemals über die öffentliche Domain.

### Alternativen

- **Direkte Anmeldung:** Passwort und ggf. Bestätigungscode direkt über das ausklappbare Formular senden (scheitert oft, wenn Amazon ein CAPTCHA verlangt).
- **Bestehende Sitzung importieren:** Cookies im **Netscape-HTTP-Cookie-Format** oder als flaches **JSON-Objekt** (`{"cookie_name": "wert"}`) einfügen.

Sobald Amazon verbunden ist, zeigt der Statuspunkt oben in der Weboberfläche grün **„Amazon verbunden.“** und im Tab **Empfänger** erscheinen deine kompatiblen Online-Echos (`ECHO`, `KNIGHT`, `ROOK`).

---

## 3. Persönlichen Alexa Custom Skill anlegen

Damit deine Echos den Audio-Stream von deiner Bridge abspielen können, benötigst du einen eigenen (privaten, **nicht** veröffentlichten) Skill in deinem Developer-Konto.

1. Öffne die **[Alexa Developer Console](https://developer.amazon.com/alexa/console/ask)** und melde dich mit **demselben Amazon-Konto** wie deine Echos an.
2. Klicke auf **Create Skill**:
   - **Skill name:** `Echo Bridge`
   - **Primary locale:** `German (DE)` (bzw. passend zu deinem `invocation`/Modell)
   - **Choose a model:** `Custom`
   - **Hosting services:** `Provision your own`
   - **Template:** `Start from Scratch`
3. **Sprachmodell importieren:**
   - Lade in deiner Echo-Bridge-Weboberfläche (Schritt 03) die Datei **`de-DE.json`** herunter (alternativ `/api/skill/model`).
   - Öffne in der Alexa Developer Console links **Interaction Model → JSON Editor**.
   - Ersetze den gesamten Inhalt durch den Inhalt deiner `de-DE.json` (Aufrufname: `musikbrücke`).
   - Klicke oben auf **Save Model** und danach auf **Build Model** (warten, bis das Modell fertig gebaut ist).
4. **Audio Player aktivieren:**
   - Öffne links **Interfaces**.
   - Aktiviere den Schalter bei **Audio Player** und speichere mit **Save Interfaces**.
5. **HTTPS-Endpoint hinterlegen:**
   - Öffne links **Endpoint** und wähle **HTTPS**.
   - Trage unter **Default Region** exakt ein:  
     `https://<DEINE_DOMAIN>/alexa/skill`
   - Wähle unter **Select SSL certificate type**:
     - Bei Let's Encrypt / regulärem Zertifikat auf deiner Subdomain:  
       *„My development endpoint is a subdomain of a domain that has a wildcard certificate from a certificate authority“* (oder falls passend *„trusted certificate authority“*).
   - Klicke auf **Save Endpoints**.
6. **Skill für dein Konto aktivieren (Development-Modus):**
   - Wechsle oben im Reiter auf **Test**.
   - Stelle das Dropdown *„Skill testing is enabled in:“* von **Off** auf **Development**.
   - *(Hinweis: Der Skill bleibt dadurch dauerhaft privat nur für dein eigenes Amazon-Konto aktiv – eine Zertifizierung oder Veröffentlichung im Skill Store ist nicht nötig.)*
7. **Skill-ID in Echo Bridge speichern:**
   - Kopiere die **Skill ID** (Format `amzn1.ask.skill.xxxxxxxx-...`, zu finden in der Alexa Developer Console unter *Endpoint* bzw. in der URL / Skill-Übersicht).
   - Füge sie in der Echo-Bridge-Weboberfläche unter **01 / VERBINDUNG → Alexa-Skill-ID** ein und klicke **Einstellungen speichern**.

---

## 4. Echos koppeln & ersten Test starten

1. Wechsle in der Bridge-UI in den Tab **Empfänger** und klicke auf **Geräte suchen**.
2. Jedes erkannte Online-Echo zeigt den Status **`AIRPLAY BEREIT`**.
3. **Kopplung:**
   - Entweder passiert das beim allerersten AirPlay-Start **vollautomatisch** (die Bridge startet den Skill per ID auf dem Echo und ordnet den eingehenden `LaunchRequest` zu),
   - oder du klickst bei einem Gerät vorab auf **Verbinden** (Status wechselt auf *„Mit Alexa-Skill verbunden“*).
4. Öffne nun auf deinem iPhone, iPad oder Mac das **AirPlay-Menü**, wähle dein Echo und starte Musik. Nach ca. 2 Sekunden Echo-Pufferzeit beginnt die Wiedergabe.

> [!TIP]
> **Multiroom auf iOS / iPadOS:**
> Tippe in der AirPlay-Auswahl auf den **kleinen Kreis rechts** neben weiteren Echos, um sie zur laufenden Wiedergabe hinzuzuschalten (ein Tipp direkt auf den Gerätenamen *wechselt* dagegen das Ziel).
