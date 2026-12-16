from cursor_engine import enable_dpi_awareness

enable_dpi_awareness()

import logging
import sys
import threading
import webbrowser

import uvicorn
from pynput import keyboard
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from config import CONFIG
from cursor_engine import SmoothCursorEngine
from overlay import BlueyWindowsOverlay
from screen_and_input import HostSafetyState
from server import BlueyHostRuntime, create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def _create_tray_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#0F172A"))
    painter.setPen(QColor("#38BDF8"))
    painter.drawEllipse(4, 4, 56, 56)
    painter.setBrush(QColor("#38BDF8"))
    painter.drawEllipse(20, 20, 24, 24)
    painter.end()
    return QIcon(pixmap)


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    safety_state = HostSafetyState()
    overlay = BlueyWindowsOverlay()
    cursor = SmoothCursorEngine(overlay=overlay)

    runtime = BlueyHostRuntime(
        overlay=overlay,
        safety_state=safety_state,
        cursor=cursor,
    )
    fastapi_app = create_app(runtime)

    ssl_kwargs: dict[str, str] = {}
    if CONFIG.tls_certfile and CONFIG.tls_keyfile:
        ssl_kwargs["ssl_certfile"] = CONFIG.tls_certfile
        ssl_kwargs["ssl_keyfile"] = CONFIG.tls_keyfile

    uv_config = uvicorn.Config(
        fastapi_app,
        host=CONFIG.bind_host,
        port=CONFIG.port,
        log_level="info",
        ws_ping_interval=20.0,
        ws_ping_timeout=30.0,
        ws_max_size=16 * 1024 * 1024,
        **ssl_kwargs,
    )
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None  # Managed by main thread

    server_thread = threading.Thread(target=uv_server.run, daemon=True)
    server_thread.start()

    scheme = "https" if ssl_kwargs else "http"
    dashboard_url = f"{scheme}://127.0.0.1:{CONFIG.port}/"
    print(f"[BLUEY] Web Dashboard: {dashboard_url}", flush=True)
    print(f"[BLUEY] Phone Pairing URL: {runtime.pairing_url()}", flush=True)
    print("[BLUEY] Press Ctrl+Alt+S anytime to freeze desktop input.", flush=True)

    # Lightweight system tray icon (replaces the old PySide6 settings window)
    tray = QSystemTrayIcon(_create_tray_icon(), app)
    tray.setToolTip("Bluey LOQ Host")
    menu = QMenu()

    open_action = QAction("Open Web Dashboard", menu)
    open_action.triggered.connect(lambda: webbrowser.open(dashboard_url))
    menu.addAction(open_action)

    freeze_action = QAction("Toggle Freeze Input", menu)
    freeze_action.triggered.connect(
        lambda: runtime.set_frozen_threadsafe(not safety_state.frozen, source="tray")
    )
    menu.addAction(freeze_action)

    menu.addSeparator()
    quit_action = QAction("Quit Bluey Host", menu)
    quit_action.triggered.connect(app.quit)
    menu.addAction(quit_action)

    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: webbrowser.open(dashboard_url)
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick
        else None
    )
    tray.show()

    if CONFIG.open_browser:
        QTimer.singleShot(900, lambda: webbrowser.open(dashboard_url))

    def emergency_freeze() -> None:
        runtime.set_frozen_threadsafe(True, source="hotkey")
        print("[SAFETY] Host frozen via Ctrl+Alt+S.", flush=True)

    hotkey_listener = keyboard.GlobalHotKeys({"<ctrl>+<alt>+s": emergency_freeze})
    hotkey_listener.start()

    try:
        exit_code = app.exec()
    finally:
        hotkey_listener.stop()
        uv_server.should_exit = True
        server_thread.join(timeout=3.0)
        tray.hide()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()