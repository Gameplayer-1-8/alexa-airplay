#!/bin/sh
set -eu
DEPLOY_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive
mkdir -p /opt/echo-bridge-build
cd /opt/echo-bridge-build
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
if [ ! -d shairport-sync ]; then
    git clone --depth 1 --branch 5.6 https://github.com/mikebrady/shairport-sync.git
fi
cd shairport-sync
sed -i 's/config.model = strdup("ShairportSync");/config.model = strdup("AudioAccessory5,1");/' shairport.c
python3 "$DEPLOY_DIR/patch-airplay-groups.py" rtsp.c
autoreconf -fi
./configure --sysconfdir=/etc --with-stdout --with-soxr --with-avahi \
    --with-ssl=openssl --with-airplay-2 --with-dbus-interface --with-metadata \
    --with-metadata-multicast
make -j2
make install
/usr/local/bin/shairport-sync -V
