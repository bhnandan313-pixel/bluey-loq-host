# Bluey Host

Desktop AI-agent host app (`bluey-loq-host`): a Python/PySide6 system-tray application with a FastAPI backend (`server.py`), a smooth cursor engine, a Windows screen overlay, and safety/supervisor layers that let an AI agent see the screen, reason, and act â€” controllably.

## âœ¨ Features

- System-tray host app (`main.py`) with global hotkeys (pynput)
- Agent pipeline & runner (`agent_pipeline.py`, `agent_runner.py`) with smart supervisor (`smart_supervisor.py`)
- Smooth cursor engine (`cursor_engine.py`) + Windows overlay UI (`overlay.py`)
- Screen capture & input safety state (`screen_and_input.py`)
- API keys stored securely via OS keyring (NVIDIA / OpenRouter / GitHub Models)

## ðŸ› ï¸ Tech Stack

- Python 3.10+ Â· PySide6 (Qt UI), FastAPI + Uvicorn
- mss (screen capture), pywinauto, pygetwindow, pynput
- keyring for secrets, qrcode for pairing

## ðŸš€ Setup Guide

### Prerequisites

- Python 3.10+
- API keys for the providers you use (NVIDIA / OpenRouter / GitHub Models) â€” set them in `.env` (see `.env.example`) or via the app's keyring storage

### Run locally

```powershell
git clone https://github.com/bhnandan313-pixel/bluey-loq-host.git
cd bluey-loq-host
python -m venv venv
venv\Scripts\activate        # Windows; on macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
Copy-Item .env.example .env   # then fill in your API keys / settings
python main.py
```

The tray icon appears in the Windows tray; open the web UI from the tray menu (the FastAPI server in `server.py` serves it).

## ðŸ“ Project Structure

```
main.py               # Entry point â€” tray app, cursor engine, overlay, server
server.py             # FastAPI host runtime (BlueyHostRuntime)
agent_pipeline.py     # Agent pipeline
agent_runner.py       # Agent execution
smart_supervisor.py   # Safety supervisor
cursor_engine.py      # Smooth cursor control (+ DPI awareness)
overlay.py            # Windows overlay UI
screen_and_input.py   # Screen capture & HostSafetyState
router.py             # Model/provider routing
providers.py          # LLM provider clients
config.py             # Settings, keyring secrets, lanes
web/                  # Web UI assets
```

---

*Made by [Nandan B H](https://github.com/bhnandan313-pixel)*
