#!/usr/bin/env bash
set -u

TARGET_CONN="${1:-YOUR_WIFI_CONNECTION}"
IFACE="${WIFI_IFACE:-wlan0}"
CHECK_INTERVAL="${WIFI_CHECK_INTERVAL:-5}"
RETRY_COOLDOWN="${WIFI_RETRY_COOLDOWN:-15}"
LOG_COOLDOWN="${WIFI_LOG_COOLDOWN:-60}"

# Escape colons and backslashes for exact comparison against `nmcli -t` output
escaped_conn="${TARGET_CONN//\\/\\\\}"
escaped_conn="${escaped_conn//:/\\:}"
expected_line="${escaped_conn}:${IFACE}"

last_attempt=0
last_log=0

while true; do
    active="$(nmcli -t -f NAME,DEVICE connection show --active 2>/dev/null || true)"
    if printf '%s\n' "$active" | grep -Fqx "$expected_line"; then
        sleep "$CHECK_INTERVAL"
        continue
    fi

    # Avoid kicking wlan0 if already connected to another Wi-Fi network unless explicitly requested
    if [ "${WIFI_FORCE_TARGET:-0}" != "1" ] && printf '%s\n' "$active" | grep -Fq ":${IFACE}"; then
        sleep "$CHECK_INTERVAL"
        continue
    fi

    now="$(date +%s)"
    if (( now - last_attempt >= RETRY_COOLDOWN )); then
        last_attempt="$now"
        if (( now - last_log >= LOG_COOLDOWN )); then
            last_log="$now"
            logger -t wifi-keepalive "Not connected to ${TARGET_CONN} on ${IFACE}, retrying..."
        fi
        nmcli device wifi rescan ifname "$IFACE" >/dev/null 2>&1 || true
        sleep 1
        nmcli --wait 8 connection up "$TARGET_CONN" >/dev/null 2>&1 || true
    fi
    sleep "$CHECK_INTERVAL"
done
