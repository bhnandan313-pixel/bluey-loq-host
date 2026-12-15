import asyncio
import sys
import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config import CONFIG, get_lan_ipv4
from overlay import GhostPointerOverlay
from ws_server import BlueyHostServer


class ControlPanel(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Bluey LOQ Host")
        self.setMinimumWidth(520)

        lan_url = f"ws://{get_lan_ipv4()}:{CONFIG.port}?token={CONFIG.auth_token}"
        usb_url = f"ws://127.0.0.1:{CONFIG.port}?token={CONFIG.auth_token}"
        adb_command = f"adb reverse tcp:{CONFIG.port} tcp:{CONFIG.port}"

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.addWidget(QLabel("Host server status and QR code are printed in the terminal."))
        layout.addWidget(QLabel("Connect your companion using one of these URLs:"))
        layout.addWidget(self._copy_row("LAN", lan_url))
        layout.addWidget(self._copy_row("USB URL", usb_url))
        layout.addWidget(self._copy_row("ADB command", adb_command))

        self.copy_status = QLabel("")
        layout.addWidget(self.copy_status)
        self.setCentralWidget(content)

    def _copy_row(self, label: str, text: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(label))

        value = QLabel(text)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(value, 1)

        button = QPushButton("Copy")
        button.clicked.connect(lambda: self._copy_text(text))
        layout.addWidget(button)
        return row

    def _copy_text(self, text: str):
        QApplication.clipboard().setText(text)
        self.copy_status.setText("Copied to clipboard.")

    def closeEvent(self, event):
        QApplication.quit()
        super().closeEvent(event)


def start_ws_thread(server: BlueyHostServer):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(server.run_async())
    except RuntimeError:
        pass


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    overlay = GhostPointerOverlay()
    overlay.show()

    window = ControlPanel()
    window.show()

    server = BlueyHostServer(overlay=overlay)
    ws_thread = threading.Thread(target=start_ws_thread, args=(server,), daemon=True)
    ws_thread.start()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()