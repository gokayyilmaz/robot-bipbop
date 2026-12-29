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

if [ ! -s "$MODEL_DIR/$MODEL_NAME" ] || [ "$(stat -c%s "$MODEL_DIR/$MODEL_NAME")" -lt 10000000 ]; then
    curl -fL --retry 5 --retry-delay 2 "$MODEL_URL" -o "$MODEL_DIR/$MODEL_NAME"
fi
if [ ! -s "$MODEL_DIR/$MODEL_NAME.json" ] || [ "$(stat -c%s "$MODEL_DIR/$MODEL_NAME.json")" -lt 1000 ]; then
    curl -fL --retry 5 --retry-delay 2 "$CONFIG_URL" -o "$MODEL_DIR/$MODEL_NAME.json"
fi

echo "Model size: $(ls -lh "$MODEL_DIR/$MODEL_NAME" | awk '{print $5}')"

echo "=== Verifying imports ==="
"$VENV_DIR/bin/python" -c "import sense_hat, edge_tts, piper, requests, numpy; print('ALL IMPORTS OK')"

echo "=== Installing systemd user service ==="
cp "$PI_DIR/robot-bipbop.service" "$SYSTEMD_DIR/robot-bipbop.service"
systemctl --user daemon-reload
systemctl --user enable robot-bipbop.service
systemctl --user restart robot-bipbop.service

echo "=== Enabling user linger (requires sudo) ==="
if [ -n "${SUDO_PASS:-}" ]; then
    echo "$SUDO_PASS" | sudo -S loginctl enable-linger "$USER" || true
else
    loginctl enable-linger "$USER" 2>/dev/null || true
fi

echo "=== Install complete ==="
systemctl --user status robot-bipbop.service --no-pager || true
