# Bluey LOQ Host

A lightweight Windows companion host server built with Python, PySide6, and WebSockets. **Bluey LOQ Host** allows an Android companion device (such as a Moto G64 over LAN or USB ADB) to view live screen captures, stream real-time mouse telemetry, control desktop actions, and display a click-through visual ghost pointer overlay on your Windows screen.

---

## ✨ Features

* **Click-Through Ghost Pointer Overlay (`overlay.py`):** Renders a transparent, frameless, always-on-top PySide6 overlay using Win32 extended window styles (`WS_EX_LAYERED`, `WS_EX_TRANSPARENT`, `WS_EX_NOACTIVATE`). Smoothly animates a custom pointer with optional floating hint tooltips without stealing focus or blocking user clicks.
* **WebSocket Host & QR Pairing (`ws_server.py`):** Runs an asynchronous WebSocket server with token authentication and automatically prints a terminal ASCII QR code for quick LAN pairing, alongside instructions for USB ADB reverse tunneling.
* **Fast Screen Capture (`screen_and_input.py`):** Captures the primary display using `mss`, resizes frames with Pillow, and encodes them as Base64 JPEG payloads on demand.
* **Real-Time Mouse Telemetry (`screen_and_input.py`):** Streams normalized `(x, y)` cursor coordinates at 30 FPS to connected clients using `pynput`.
* **Remote Input Execution & Safety Guardrails (`screen_and_input.py`):** Executes normalized mouse clicks, keyboard typing, and scroll events via `pyautogui`. Includes a built-in safety check that pauses execution and requests explicit confirmation if a high-risk active window (e.g., PowerShell, Command Prompt, banking, or checkout pages) is detected.

---

## 🛠️ Project Structure

```text
bluey-loq-host/
├── main.py               # Entry point: initializes the PySide6 overlay and background WebSocket thread
├── config.py             # Environment-backed configuration and local LAN IPv4 detection
├── overlay.py            # Transparent Win32 click-through ghost pointer & tooltip widget
├── ws_server.py          # Async WebSocket server, token auth, QR pairing, and command router
├── screen_and_input.py   # Screen capture (mss), mouse tracking (pynput), and input actions (pyautogui)
├── test_host.py          # End-to-end WebSocket integration test suite
├── requirements.txt      # Python dependencies
├── settings.json         # VS Code workspace Python interpreter & formatting settings
└── .gitignore            # Git ignore rules
```

---

## 📋 Prerequisites

* **Operating System:** Windows 10 / Windows 11 (required for Win32 `ctypes` window styles and display metrics)
* **Python:** Python 3.10+

---

## 🚀 Setup & Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/bhnandan313-pixel/bluey-loq-host.git
   cd bluey-loq-host
   ```

2. **Create and activate a virtual environment:**
   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```

---

## ⚙️ Configuration

The host reads configuration values from environment variables (or uses sensible defaults defined in `config.py`). You can set these in your shell or a `.env` file:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `BLUEY_HOST` | `0.0.0.0` | Network interface to bind the WebSocket server to |
| `BLUEY_PORT` | `8765` | WebSocket server port |
| `BLUEY_AUTH_TOKEN` | `bluey-loq-dev-token` | Authentication token required in the connection query string |
| `BLUEY_CAPTURE_WIDTH` | `1280` | Output width (in pixels) for captured JPEG screen frames |
| `BLUEY_CAPTURE_HEIGHT` | `720` | Output height (in pixels) for captured JPEG screen frames |
| `BLUEY_JPEG_QUALITY` | `75` | JPEG compression quality (`1`–`100`) |

---

## 🖥️ Usage

### Starting the Host
Run `main.py` to launch the transparent overlay and start the WebSocket server:

```powershell
python main.py
```

Upon startup, the terminal will display your pairing URL and an ASCII QR code:

```text
=== BLUEY WINDOWS HOST READY ===
Pair URL : ws://192.168.x.x:8765?token=bluey-loq-dev-token
USB ADB  : adb reverse tcp:8765 tcp:8765 -> ws://127.0.0.1:8765
```

### Connecting via USB (ADB)
If connecting an Android device over USB instead of Wi-Fi LAN, forward the port using ADB:

```powershell
adb reverse tcp:8765 tcp:8765
```
Your companion app can then connect directly to `ws://127.0.0.1:8765?token=bluey-loq-dev-token`.

---

## 📡 WebSocket Protocol

All client connections must include `?token=<BLUEY_AUTH_TOKEN>` in the WebSocket URI. Unauthorized connections are closed with code `4001`.

### Client → Host Commands

* **Move Ghost Pointer:**
  ```json
  { "cmd": "point_to", "x": 0.5, "y": 0.5, "hint": "Click here" }
  ```
* **Hide Ghost Pointer:**
  ```json
  { "cmd": "hide_pointer" }
  ```
* **Request Screen Frame:**
  ```json
  { "cmd": "capture_screen" }
  ```
* **Execute Input Action (`click`, `type`, `scroll`):**
  ```json
  { "cmd": "action", "action": "click", "x": 0.25, "y": 0.75, "confirmed": false }
  { "cmd": "action", "action": "type", "text": "Hello world", "confirmed": false }
  { "cmd": "action", "action": "scroll", "clicks": -3 }
  ```

### Host → Client Messages

* **Command Acknowledgment:** `{"type": "ack", "cmd": "point_to"}`
* **Live Mouse Stream (30 FPS):** `{"type": "mouse", "x": 0.4123, "y": 0.6812}`
* **Screen Frame:** `{"type": "screen_frame", "mime": "image/jpeg", "width": 1280, "height": 720, "data_b64": "..."}`
* **Action Result:** `{"type": "action_result", "status": "ok", ...}` (or `"status": "needs_confirmation"` when targeting protected windows)

---

## 🧪 Running Tests

With `main.py` running in one terminal, run the integration test suite in another terminal to verify pointer movement, screen capture (`test_frame.jpg`), scrolling, and pointer hiding:

```powershell
python test_host.py
```