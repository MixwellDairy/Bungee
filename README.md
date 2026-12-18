# Host Agent (`host-agent`)

Control **Computer A** over your local Wi-Fi/LAN from **Computer B**—either using an **AI Agent** (Gemini or a local model) or **Direct Remote Control**—inside a clean, **OpenAI Skydive-inspired HUD** with a rounded blue cursor, AI cursor chat, live voice talk-through, and live keyboard.

All browser, OS, and outbound network actions run locally on Computer A.

---

## Quick Start (2 Minutes)

### 1. Install on Computer A (macOS / Linux)

```bash
git clone https://github.com/MixwellDairy/Bungee.git
cd Bungee
chmod +x install.sh start.sh
./install.sh
```

`./install.sh` automatically:
1. Finds Python 3.11+ and creates a `.venv`.
2. Installs all dependencies (`google-antigravity`, `fastapi`, `uvicorn`, `pyautogui`, etc.).
3. Creates `.env` from `.env.example` and generates a secure `HOST_AGENT_TOKEN` for you.

*(Optional)* If you want to use **AI Agent (`API Key`)** mode with Gemini, open `.env` and paste your `GEMINI_API_KEY`:
```bash
open -a TextEdit .env   # macOS (or: nano .env)
```
Leave `DRY_RUN=true` at first so you can test safely without moving the mouse or typing.

### 2. Start the Server

```bash
./start.sh
```

It prints your URLs, for example:
- **Local preview (Computer A):** `http://127.0.0.1:8765/`
- **From Computer B over LAN:** `http://192.168.1.42:8765/`

### 3. Open the Skydive HUD on Computer B

1. Open `http://<COMPUTER_A_LAN_IP>:8765/` in your browser.
2. Paste your `HOST_AGENT_TOKEN` from `.env` and click **Connect**.
3. Click **⚙ (Settings)** in the top-center pill. The **very first option** lets you switch modes while keeping the exact same HUD on screen:
   - **`API Key` (AI Agent):** Enter a Gemini API key (or point to Ollama/LM Studio) and tell the AI what to do.
   - **`Remote Computer` (LAN Control):** Control Computer A directly with clicks, live keyboard, and voice—no LLM API key required.

---

## Using the Skydive HUD

- **Top-Center Pill:** Type tasks or commands, double-click the left handle to snap the pill left/center/right, or click **Stop** (`Esc` twice).
- **Rounded Blue Cursor & AI Cursor Chat:**
  - In **API Key (AI)** mode, click the frosted-glass pill next to the blue cursor—or press **`/`**—to type instructions directly beside the cursor.
  - In **Remote Computer** mode, the AI cursor chat stays hidden so only the blue pointer tracks your clicks.
- **Move Mouse to Stop AI:** Moving your mouse while the AI is actively running automatically stops it (`"The Mouse Wins"`).
- **Live Keyboard (`⌨`):** Click **`⌨`** to send keystrokes and shortcuts (`Cmd`/`Ctrl`, `Enter`, `Backspace`, arrows) straight to Computer A.
- **Voice Talk-Through (`🎤`):**
  - In **Remote Computer** mode, click **`🎤`** to speak through Computer A's speakers so the person on the other end hears you.
  - In **API Key** mode, click **`🎤`** to dictate tasks to the AI.
  - *Browser note:* Chrome/Safari only allow microphone access on `https://` or `http://localhost` (`127.0.0.1`). If connecting from Computer B and you want the mic, tunnel port `8765` over SSH:
    ```bash
    ssh -L 8765:127.0.0.1:8765 <user>@<COMPUTER_A_LAN_IP>
    ```
    Then open `http://127.0.0.1:8765/` on Computer B.

---

## Going Live (`DRY_RUN=false`) & OS Permissions

Before toggling `DRY_RUN` off in Settings (or setting `DRY_RUN=false` in `.env`):

### macOS
Grant **Accessibility** and **Screen Recording** to your Terminal app (or IDE):
```bash
open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
open "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
```
After turning them on, quit and reopen Terminal (`Cmd + Q`).

*(Optional)* Set `ENABLE_OVERLAY=true` in `.env` (or toggle it in Settings) to show a translucent floating pill and blue cursor directly on Computer A's real screen.

### Windows
- Create a venv and install manually in PowerShell:
  ```powershell
  python -m venv .venv
  .venv\Scripts\Activate.ps1
  pip install -r requirements.txt
  copy .env.example .env
  python server.py
  ```
- Run at the same privilege level as the windows you want to control (UIPI blocks non-elevated apps from clicking Administrator windows).

### Linux
- Runs natively on X11 (`pyautogui`, `wmctrl`). Wayland restricts global synthetic mouse/keyboard input.

---

## Firewall Rules (Keep Port `8765` LAN-Only)

Never expose port `8765` to the public internet.

- **macOS (`pf`)** — allow only your LAN subnet (e.g. `192.168.1.0/24`) in an anchor rule:
  ```text
  pass in quick proto tcp from 192.168.1.0/24 to any port 8765 keep state
  pass in quick proto tcp from 127.0.0.1 to any port 8765 keep state
  block in quick proto tcp from any to any port 8765
  ```
- **Windows (Admin PowerShell):**
  ```powershell
  New-NetFirewallRule -DisplayName "Host Agent LAN Only" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Private -RemoteAddress LocalSubnet -Action Allow
  ```
- **Linux (`ufw`):**
  ```bash
  sudo ufw allow from 192.168.1.0/24 to any port 8765 proto tcp
  ```

---

## API & `curl` Reference (Computer B)

- **Health (unauthenticated):**
  ```bash
  curl http://192.168.1.42:8765/health
  ```
- **Run an AI task:**
  ```bash
  curl -X POST http://192.168.1.42:8765/task \
    -H "Authorization: Bearer $HOST_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"prompt": "Check host status and take a screenshot."}'
  ```
- **Confirm a sensitive action (`status == "confirmation_required"`):**
  ```bash
  curl -X POST http://192.168.1.42:8765/task \
    -H "Authorization: Bearer $HOST_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"prompt": "...", "confirm": true, "action_token": "<ACTION_TOKEN>"}'
  ```
- **Direct Remote Control (no LLM key needed):**
  ```bash
  curl -X POST http://192.168.1.42:8765/control \
    -H "Authorization: Bearer $HOST_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"action": "click", "args": {"x": 400, "y": 300, "button": "left"}}'
  ```
- **Emergency Stop:**
  ```bash
  curl -X POST http://192.168.1.42:8765/stop \
    -H "Authorization: Bearer $HOST_AGENT_TOKEN"
  ```

---

## Running Automated Tests

```bash
.venv/bin/pytest -v tests/
```
