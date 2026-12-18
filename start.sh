#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "Virtual environment not found. Running ./install.sh first..."
  ./install.sh
fi

if [ ! -f ".env" ]; then
  echo "Missing .env file. Run ./install.sh first to generate one."
  exit 1
fi

LAN_IP=""
if [ "$(uname -s)" = "Darwin" ]; then
  LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
elif command -v hostname >/dev/null 2>&1; then
  LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
fi

echo "=========================================="
echo " Host Agent · Skydive HUD"
echo " Local preview: http://127.0.0.1:8765/"
if [ -n "$LAN_IP" ]; then
  echo " LAN (Computer B): http://${LAN_IP}:8765/"
fi
echo " Press Ctrl+C here to stop the server."
echo "=========================================="

exec .venv/bin/python server.py
