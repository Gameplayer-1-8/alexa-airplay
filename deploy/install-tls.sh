#!/bin/sh
# Erzeugt ein selbstsigniertes lokales TLS-Zertifikat für die Bridge und
# aktiviert die lokale nginx-Konfiguration (Admin-UI nur im LAN).
set -eu
DEPLOY_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive

BRIDGE_DOMAIN=${BRIDGE_DOMAIN:-echo.example.com}
BRIDGE_IP=${BRIDGE_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}
BRIDGE_IP=${BRIDGE_IP:-127.0.0.1}
PROXY_IP=${PROXY_IP:-}

apt-get install -y --no-install-recommends nginx openssl
install -d -m 700 /etc/echo-bridge/tls

if [ ! -f /etc/echo-bridge/tls/server.key ]; then
    openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes \
        -keyout /etc/echo-bridge/tls/server.key \
        -out /etc/echo-bridge/tls/server.crt \
        -subj "/CN=${BRIDGE_DOMAIN}" \
        -addext "subjectAltName=DNS:${BRIDGE_DOMAIN},IP:${BRIDGE_IP}"
    chmod 600 /etc/echo-bridge/tls/server.key
fi

PROXY_DENY_LINE=""
if [ -n "$PROXY_IP" ]; then
    PROXY_DENY_LINE="        deny ${PROXY_IP};"
fi

# Platzhalter in der nginx-Vorlage durch aktuelle Host-/Proxy-Werte ersetzen
sed \
    -e "s|echo\.example\.com|${BRIDGE_DOMAIN}|g" \
    -e "s|192\.0\.2\.10|${BRIDGE_IP}|g" \
    -e "s|# __PROXY_DENY__|${PROXY_DENY_LINE}|g" \
    "$DEPLOY_DIR/nginx-echo-bridge.conf" > /etc/nginx/sites-available/echo-bridge
chmod 644 /etc/nginx/sites-available/echo-bridge

ln -sfn /etc/nginx/sites-available/echo-bridge /etc/nginx/sites-enabled/echo-bridge
if [ -L /etc/nginx/sites-enabled/default ]; then
    unlink /etc/nginx/sites-enabled/default
fi
nginx -t
systemctl enable nginx
systemctl reload-or-restart nginx
