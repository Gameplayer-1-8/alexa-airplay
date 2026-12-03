#!/bin/sh
# Richtet den Systembenutzer, die Python-Umgebung, die SQLite-Datenbank sowie
# die systemd-Dienste (echo-bridge, echo-bridge-nqptp, avahi-daemon) ein.
set -eu
DEPLOY_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
APP_DIR=$(CDPATH= cd -- "$DEPLOY_DIR/.." && pwd)
cd "$APP_DIR"

# Systembenutzer ohne Login-Shell anlegen
getent passwd echo-bridge >/dev/null || useradd --system --home-dir /var/lib/echo-bridge --create-home --shell /usr/sbin/nologin echo-bridge
install -d -m 700 -o echo-bridge -g echo-bridge /var/lib/echo-bridge
install -d -m 755 /etc/echo-bridge

# Python-venv anlegen und Paket editierbar installieren
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'

# SQLite-Datenbank und zufällige Secrets initialisieren
runuser -u echo-bridge -- env ECHO_BRIDGE_DATA=/var/lib/echo-bridge PUBLIC_URL="${PUBLIC_URL:-}" .venv/bin/python deploy/bootstrap.py

# systemd-Units installieren (Pfade auf aktuelles Installationsverzeichnis anpassen)
sed "s|/opt/echo-bridge|$APP_DIR|g" "$DEPLOY_DIR/echo-bridge.service" > /etc/systemd/system/echo-bridge.service
chmod 644 /etc/systemd/system/echo-bridge.service
install -m 644 "$DEPLOY_DIR/echo-bridge-nqptp.service" /etc/systemd/system/echo-bridge-nqptp.service

systemctl daemon-reload
systemctl enable --now avahi-daemon echo-bridge-nqptp
systemctl enable echo-bridge
systemctl restart echo-bridge
