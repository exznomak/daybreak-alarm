#!/usr/bin/env bash
# Installs Daybreak on a Raspberry Pi or another Debian/Ubuntu computer. Safe to run again: that updates it
# and keeps your alarm, speaker and lamps. Remove it with: sudo ./uninstall.sh
set -euo pipefail
umask 022

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
app=/opt/daybreak
data=/var/lib/daybreak
settings=/etc/daybreak.env
port=8765

say()  { printf '\n==> %s\n' "$*"; }
stop() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
# ask QUESTION DEFAULT(y/n): true for yes. Uses the default when nobody is there to answer.
ask() {
    local answer=""
    if [ -t 0 ]; then read -r -p "$1 " answer || true; fi
    case "${answer:-$2}" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

[ "$(id -u)" -eq 0 ] || stop "Run it with sudo:  sudo ./install.sh"
command -v apt-get >/dev/null || stop "This installer needs Raspberry Pi OS, Debian or Ubuntu."
[ -d /run/systemd/system ] || stop "This computer does not use systemd, which Daybreak needs to start by itself."

say "Checking this computer"
apt-get update -qq || stop "Could not reach the software servers. Check the internet connection."
candidate() { apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/ {print $2}'; }
case "$(candidate bluez-alsa-utils)" in
    ""|"(none)") stop "This system is too old. Use Raspberry Pi OS or Debian from 2023 or later (12 or newer), or Ubuntu 24.04 or newer." ;;
esac

say "Installing the programs Daybreak needs (this can take a few minutes)"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq --no-install-recommends \
    bluez bluez-alsa-utils libasound2-plugin-bluez ffmpeg python3 python3-venv rfkill iproute2 >/dev/null \
    || stop "Installing programs failed. The lines above say why."
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || stop "Python 3.11 or newer is needed. Use a newer system version."

# A desktop's own Bluetooth sound and Daybreak cannot both hold the speaker.
if dpkg-query -W -f='${Status}' libspa-0.2-bluetooth 2>/dev/null | grep -q 'ok installed'; then
    say "This computer has a desktop that uses Bluetooth sound itself"
    echo "Only one of them can use a Bluetooth speaker. Sound over HDMI or the headphone socket is not affected."
    if ask "Let Daybreak have the Bluetooth speaker? [Y/n]" y; then
        install -d /etc/wireplumber/wireplumber.conf.d /etc/wireplumber/bluetooth.lua.d
        install -m 0644 "$here/system/wireplumber.conf" /etc/wireplumber/wireplumber.conf.d/90-daybreak.conf
        install -m 0644 "$here/system/wireplumber.lua" /etc/wireplumber/bluetooth.lua.d/90-daybreak.lua
        desktop_note=yes
    else
        stop "Nothing else was changed. Daybreak needs the Bluetooth speaker for itself."
    fi
fi

say "Copying Daybreak to $app"
if ! id daybreak >/dev/null 2>&1; then
    useradd --system --home-dir "$data" --no-create-home --shell /usr/sbin/nologin daybreak
fi
usermod -a -G audio daybreak
if getent group bluetooth >/dev/null; then usermod -a -G bluetooth daybreak; fi
systemctl stop daybreak.service 2>/dev/null || true
install -d -o daybreak -g daybreak -m 0700 "$data"
rm -rf "$app/code.new"
install -d "$app/code.new/static"
install -m 0644 "$here"/*.py "$app/code.new/"
install -m 0644 "$here"/static/* "$app/code.new/static/"
rm -rf "$app/code"
mv "$app/code.new" "$app/code"
[ -x "$app/venv/bin/python" ] && "$app/venv/bin/python" -c '' 2>/dev/null || { rm -rf "$app/venv"; python3 -m venv "$app/venv"; }
"$app/venv/bin/pip" install --quiet --disable-pip-version-check -r "$here/requirements.txt" \
    || stop "Downloading the Python parts failed. Check the internet connection and run this again."

# Tapo account: asked here, not on the web page, so the password never travels over your Wi-Fi unprotected.
if [ -t 0 ]; then
    say "Sunrise lamps"
    if [ -f "$settings" ] && grep -q '^TAPO_USERNAME=.' "$settings"; then
        question="A Tapo account is already saved. Change it? [y/N]"
    else
        question="The sunrise uses TP-Link Tapo lamps. Do you have Tapo lamps or plugs? [y/N]"
    fi
    if ask "$question" n; then
        read -r -p "Tapo account email: " tapo_user
        read -r -s -p "Tapo account password (nothing shows while you type): " tapo_pass; echo
        if [ -n "$tapo_user" ] && [ -n "$tapo_pass" ]; then
            # Passed through the environment, not the command line, where other programs could read it.
            # The subshell keeps the temporary file private from the start.
            (umask 077; TU="$tapo_user" TP="$tapo_pass" python3 -c \
                'import os; print("TAPO_USERNAME=" + repr(os.environ["TU"])); print("TAPO_PASSWORD=" + repr(os.environ["TP"]))' \
                > "$settings.new")
            { [ -f "$settings" ] && grep -vE '^TAPO_(USERNAME|PASSWORD)=' "$settings" || true; } >> "$settings.new"
            mv "$settings.new" "$settings"
        else
            echo "Nothing entered, so lamps stay as they were."
        fi
        unset tapo_user tapo_pass
    fi
fi
[ -f "$settings" ] || (umask 077; echo "# Daybreak settings. See docs/DETAILS.md." > "$settings")
chown root:daybreak "$settings"
chmod 0640 "$settings"

say "Starting Daybreak"
for unit in daybreak.service daybreak-bt-repair.service daybreak-bt-repair.path; do
    install -m 0644 "$here/system/$unit" "/etc/systemd/system/$unit"
done
rfkill unblock bluetooth 2>/dev/null || true
systemctl daemon-reload
systemctl enable --quiet --now bluetooth.service bluealsa.service 2>/dev/null || true
systemctl enable --quiet --now daybreak-bt-repair.path
systemctl enable --quiet daybreak.service
systemctl restart daybreak.service

healthy=no
for _ in $(seq 1 30); do
    if "$app/venv/bin/python" -c "import urllib.request as u; u.urlopen('http://127.0.0.1:$port/api/health', timeout=2)" 2>/dev/null; then
        healthy=yes
        break
    fi
    sleep 1
done
if [ "$healthy" != yes ]; then
    journalctl -u daybreak.service -n 15 --no-pager || true
    stop "Daybreak did not start. The lines above say why."
fi

if ! ls -d /sys/class/bluetooth/hci* >/dev/null 2>&1; then
    printf '\nNOTE: no Bluetooth found on this computer. Plug in a USB Bluetooth adapter and restart it,\n'
    echo "      or Daybreak cannot use a speaker."
fi

address="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)"
say "Done. Daybreak is running and starts by itself after a power cut."
echo
echo "    On your phone, on the same Wi-Fi, open:"
[ -n "$address" ] && echo "        http://$address:$port"
if systemctl is-active --quiet avahi-daemon 2>/dev/null; then echo "    or  http://$(hostname).local:$port"; fi
echo
if [ "${desktop_note:-no}" = yes ]; then echo "    Restart this computer once now, so its desktop lets go of Bluetooth sound:  sudo reboot"; echo; fi
