#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

echo "=== Host Agent · First-Time Installer ==="

# 1. Pick Python 3.11+ (prefer 3.11–3.14 for native wheel compatibility)
PYTHON_BIN=""
for candidate in python3.11 python3.12 python3.13 python3.14 python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    PYTHON_BIN="$candidate"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "Error: Python 3.10+ is required. Install Python from https://www.python.org or Homebrew (brew install python@3.11)."
  exit 1
fi

echo "Using Python: $($PYTHON_BIN --version)"

# 2. Create virtual environment & install dependencies
if [ ! -d ".venv" ]; then
  echo "Creating .venv..."
  "$PYTHON_BIN" -m venv .venv
fi

echo "Installing dependencies..."
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt

# 3. Create .env with an auto-generated HOST_AGENT_TOKEN if missing
if [ ! -f ".env" ]; then
  cp .env.example .env
  GENERATED_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
  .venv/bin/python -c "
from pathlib import Path
p = Path('.env')
text = p.read_text()
text = text.replace('HOST_AGENT_TOKEN=replace-with-long-random-secret', 'HOST_AGENT_TOKEN=${GENERATED_TOKEN}')
p.write_text(text)
"
  echo ""
  echo "Created .env with a fresh HOST_AGENT_TOKEN:"
  echo "  HOST_AGENT_TOKEN=$GENERATED_TOKEN"
else
  echo "Found existing .env (keeping your settings)."
fi

# 4. Helpful macOS permission reminder
if [ "$(uname -s)" = "Darwin" ]; then
  echo ""
  echo "macOS Permissions (required when DRY_RUN=false):"
  echo "  Open Privacy & Security -> Accessibility & Screen Recording and enable your Terminal app:"
  echo "    open \"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility\""
  echo "    open \"x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture\""
fi

echo ""
echo "Setup complete! Start the server anytime with:"
echo "  ./start.sh"
