import asyncio
import sys
import threading

from PySide6.QtWidgets import QApplication

from overlay import GhostPointerOverlay
from ws_server import BlueyHostServer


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

    server = BlueyHostServer(overlay=overlay)
    ws_thread = threading.Thread(target=start_ws_thread, args=(server,), daemon=True)
    ws_thread.start()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()