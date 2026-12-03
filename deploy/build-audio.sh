#!/bin/sh
# Kompiliert NQPTP (AirPlay-2-Zeitsynchronisation) sowie Shairport Sync 5.6
# inklusive HomePod-Modellkennung (AudioAccessory5,1) und bgid/bend-Gruppen-Patch.
set -eu
DEPLOY_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive

mkdir -p /opt/echo-bridge-build
cd /opt/echo-bridge-build

# 1. NQPTP auf festem Commit bauen und nach /usr/local/bin installieren
if [ ! -d nqptp ]; then
    git clone https://github.com/mikebrady/nqptp.git
fi
cd nqptp
git checkout ab8fb67483411640fd7f1e193889482f2421c37c
autoreconf -fi
./configure
make -j2
make install
cd ..

# 2. Shairport Sync 5.6 mit AirPlay-2-Gruppen-Patch bauen
if [ ! -d shairport-sync ]; then
    git clone --depth 1 --branch 5.6 https://github.com/mikebrady/shairport-sync.git
fi
cd shairport-sync
# HomePod-Modellkennung setzen, damit iOS volle AirPlay-2-Gruppierung anbietet
sed -i 's/config.model = strdup("ShairportSync");/config.model = strdup("AudioAccessory5,1");/' shairport.c
# bgid/bend-Metadaten-Patch einspielen (erkennt ausgewählte Empfänger und Gruppen-UUIDs)
python3 "$DEPLOY_DIR/patch-airplay-groups.py" rtsp.c
autoreconf -fi
./configure --sysconfdir=/etc --with-stdout --with-soxr --with-avahi \
    --with-ssl=openssl --with-airplay-2 --with-dbus-interface --with-metadata \
    --with-metadata-multicast
make -j2
make install
/usr/local/bin/shairport-sync -V
