#!/usr/bin/env bash
# Removes Daybreak. Bluetooth programs from the system's own store stay installed.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run it with sudo:  sudo ./uninstall.sh"; exit 1; }
systemctl disable --now daybreak.service daybreak-bt-repair.path 2>/dev/null || true
rm -f /etc/systemd/system/daybreak.service /etc/systemd/system/daybreak-bt-repair.{service,path}
rm -f /etc/wireplumber/wireplumber.conf.d/90-daybreak.conf /etc/wireplumber/bluetooth.lua.d/90-daybreak.lua
systemctl daemon-reload
rm -rf /opt/daybreak
answer=n
if [ -t 0 ]; then read -r -p "Also delete your alarm settings and the saved Tapo account? [y/N] " answer || true; fi
case "$answer" in
    [Yy]*) rm -rf /var/lib/daybreak /etc/daybreak.env; userdel daybreak 2>/dev/null || true; echo "Daybreak and its settings are gone." ;;
    *) echo "Daybreak is gone. Your settings are kept in /var/lib/daybreak and /etc/daybreak.env." ;;
esac
