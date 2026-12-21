#!/usr/bin/env bash
# pi-sensor-wifi-reconnect - bring the Wi-Fi link back up.
#
# Installed to /usr/local/sbin and run by the sensor logger via
# `sudo -n` (see /etc/sudoers.d/pi-sensor-logger). Works with either
# NetworkManager or netplan/wpa_supplicant (the Ubuntu defaults).

set -u

IFACE="$(for d in /sys/class/net/*/wireless; do [ -d "$d" ] && basename "$(dirname "$d")" && break; done)"
IFACE="${IFACE:-wlan0}"
echo "wifi interface: $IFACE"

# Wi-Fi may have been soft-blocked.
command -v rfkill >/dev/null 2>&1 && rfkill unblock wifi

if systemctl is-active --quiet NetworkManager 2>/dev/null; then
    echo "using NetworkManager"
    nmcli radio wifi on
    nmcli device connect "$IFACE" || {
        nmcli device disconnect "$IFACE" 2>/dev/null
        nmcli device connect "$IFACE"
    }
else
    echo "using wpa_supplicant / netplan"
    ip link set "$IFACE" up
    if systemctl list-unit-files "wpa_supplicant@${IFACE}.service" >/dev/null 2>&1 \
       && systemctl is-enabled --quiet "wpa_supplicant@${IFACE}.service" 2>/dev/null; then
        systemctl restart "wpa_supplicant@${IFACE}.service"
    else
        systemctl restart wpa_supplicant.service 2>/dev/null
    fi
    if command -v netplan >/dev/null 2>&1; then
        netplan apply
    elif systemctl is-active --quiet systemd-networkd 2>/dev/null; then
        systemctl restart systemd-networkd
    fi
fi

# Give DHCP a few seconds, then report.
for _ in 1 2 3 4 5 6 7 8 9 10; do
    ip -4 addr show dev "$IFACE" | grep -q 'inet ' && break
    sleep 1
done
ip -4 -brief addr show dev "$IFACE"
