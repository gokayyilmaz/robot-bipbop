#!/usr/bin/env bash
TARGET_CONN="${1:-gokay-iphone}"
while true; do
    if ! nmcli -t -f NAME,DEVICE connection show --active | grep -q "^${TARGET_CONN}:wlan0$"; then
        logger -t wifi-keepalive "Not connected to ${TARGET_CONN}, retrying..."
        nmcli device wifi rescan ifname wlan0 >/dev/null 2>&1 || true
        sleep 1
        nmcli --wait 8 connection up "${TARGET_CONN}" >/dev/null 2>&1 || true
    fi
    sleep 5
done
