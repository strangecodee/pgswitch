#!/bin/bash

echo "Installing pgSwitch..."

sudo mkdir -p /opt/pgswitch
sudo cp -r ../* /opt/pgswitch/

sudo ln -sf /opt/pgswitch/bin/pgswitch /usr/local/bin/pgswitch

sudo cp /opt/pgswitch/system/logrotate.conf \
/etc/logrotate.d/pgswitch

sudo chmod +x /usr/local/bin/pgswitch

echo "Installation complete"
echo ""
echo "Run:"
echo "pgswitch watch"