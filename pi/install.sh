#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$HOME/robot-bipbop"
PI_DIR="$BASE_DIR/pi"
VENV_DIR="$BASE_DIR/venv"
MODEL_DIR="$BASE_DIR/models"
CACHE_DIR="$BASE_DIR/cache"
SFX_DIR="$BASE_DIR/sfx"
SYSTEMD_DIR="$HOME/.config/systemd/user"

mkdir -p "$MODEL_DIR" "$CACHE_DIR" "$SFX_DIR" "$SYSTEMD_DIR"

echo "=== Checking required system binaries ==="
MISSING_BINS=()
for bin in ffmpeg pw-play wpctl bluetoothctl nmcli; do
    if ! command -v "$bin" >/dev/null 2>&1; then
        MISSING_BINS+=("$bin")
    fi
done
if [ "${#MISSING_BINS[@]}" -gt 0 ]; then
    echo "WARNING: Missing system binaries: ${MISSING_BINS[*]}"
    echo "Install required packages (e.g., ffmpeg pipewire-bin wireplumber bluez network-manager) before running the service."
fi

if [ ! -f "$PI_DIR/config.json" ] && [ ! -f "$BASE_DIR/config.json" ]; then
    echo "WARNING: config.json not found! Copy $PI_DIR/config.example.json to $PI_DIR/config.json and fill in your values."
fi

echo "=== Creating Python venv (--system-site-packages) ==="
if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv --system-site-packages "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install -r "$PI_DIR/requirements.txt"

echo "=== Downloading Turkish Piper TTS model ==="
MODEL_NAME="tr_TR-dfki-medium.onnx"
MODEL_URL="https://huggingface.co/rhasspy/piper-voices/resolve/main/tr/tr_TR/dfki/medium/tr_TR-dfki-medium.onnx"
CONFIG_URL="https://huggingface.co/rhasspy/piper-voices/resolve/main/tr/tr_TR/dfki/medium/tr_TR-dfki-medium.onnx.json"

download_atomic() {
    local url="$1"
    local dst="$2"
    local min_bytes="$3"
    local tmp="${dst}.tmp"
    rm -f "$tmp"
    curl -fL --retry 5 --retry-delay 2 "$url" -o "$tmp"
    local size
    size="$(stat -c%s "$tmp")"
    if [ "$size" -lt "$min_bytes" ]; then
        rm -f "$tmp"
        echo "ERROR: Downloaded file too small ($size bytes): $url" >&2
        exit 1
    fi
    mv -f "$tmp" "$dst"
}

if [ ! -s "$MODEL_DIR/$MODEL_NAME" ] || [ "$(stat -c%s "$MODEL_DIR/$MODEL_NAME")" -lt 10000000 ]; then
    download_atomic "$MODEL_URL" "$MODEL_DIR/$MODEL_NAME" 10000000
fi
if [ ! -s "$MODEL_DIR/$MODEL_NAME.json" ] || [ "$(stat -c%s "$MODEL_DIR/$MODEL_NAME.json")" -lt 1000 ]; then
    download_atomic "$CONFIG_URL" "$MODEL_DIR/$MODEL_NAME.json" 1000
fi

# Integrity sanity checks (ONNX size + valid JSON config)
python3 -m json.tool "$MODEL_DIR/$MODEL_NAME.json" >/dev/null
echo "Model size: $(ls -lh "$MODEL_DIR/$MODEL_NAME" | awk '{print $5}')"
echo "Model SHA-256: $(sha256sum "$MODEL_DIR/$MODEL_NAME" | awk '{print $1}')"

echo "=== Verifying imports ==="
"$VENV_DIR/bin/python" -c "import sense_hat, edge_tts, piper, requests, numpy; print('ALL IMPORTS OK')"

echo "=== Installing systemd user service ==="
cp "$PI_DIR/robot-bipbop.service" "$SYSTEMD_DIR/robot-bipbop.service"
systemctl --user daemon-reload
systemctl --user enable robot-bipbop.service
if [ -f "$PI_DIR/config.json" ] || [ -f "$BASE_DIR/config.json" ]; then
    systemctl --user restart robot-bipbop.service
else
    echo "WARNING: Skipping service restart because config.json was not found."
    echo "Create $PI_DIR/config.json (from $PI_DIR/config.example.json) and run:"
    echo "  systemctl --user enable --now robot-bipbop.service"
fi

echo "=== Enabling user linger (requires sudo) ==="
if [ -n "${SUDO_PASS:-}" ]; then
    printf '%s\n' "$SUDO_PASS" | sudo -S loginctl enable-linger "$USER" || true
elif sudo -n true 2>/dev/null; then
    sudo loginctl enable-linger "$USER" || true
else
    loginctl enable-linger "$USER" 2>/dev/null || echo "WARNING: Run 'sudo loginctl enable-linger $USER' manually so the service starts at boot."
fi

echo "=== Optional: wifi-keepalive installation ==="
echo "To auto-reconnect a hotspot profile on wlan0, install pi/wifi-keepalive.sh and pi/wifi-keepalive.service as documented in README.md."

echo "=== Install complete ==="
systemctl --user status robot-bipbop.service --no-pager || true
