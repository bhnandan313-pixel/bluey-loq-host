import asyncio
import json
from typing import Any

import qrcode
import websockets
from websockets.server import ServerConnection

from config import CONFIG, get_lan_ipv4
from overlay import GhostPointerOverlay
from screen_and_input import ActionExecutor, MouseStreamTracker, ScreenCaptureService


class BlueyHostServer:
    def __init__(self, overlay: GhostPointerOverlay):
        self.overlay = overlay
        self.clients: set[ServerConnection] = set()
        self.screen_service = ScreenCaptureService(
            width=CONFIG.capture_width,
            height=CONFIG.capture_height,
            quality=CONFIG.jpeg_quality,
        )
        self.action_executor = ActionExecutor()
        self.mouse_tracker = MouseStreamTracker(fps=CONFIG.mouse_fps)

    def print_pairing_qr(self):
        lan_ip = get_lan_ipv4()
        uri = f"ws://{lan_ip}:{CONFIG.port}?token={CONFIG.auth_token}"
        print("\n=== BLUEY WINDOWS HOST READY ===")
        print(f"Pair URL : {uri}")
        print("USB ADB  : adb reverse tcp:8765 tcp:8765 -> ws://127.0.0.1:8765\n")

        qr = qrcode.QRCode(border=1)
        qr.add_data(uri)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        for row in matrix:
            print("".join("##" if cell else "  " for cell in row))

    async def broadcast(self, payload: dict[str, Any]):
        if not self.clients:
            return
        raw = json.dumps(payload)
        stale: list[ServerConnection] = []
        for ws in list(self.clients):
            try:
                await ws.send(raw)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.clients.discard(ws)

    async def handle_client(self, websocket: ServerConnection):
        # Simple query/header token check
        query = websocket.request.path if websocket.request else ""
        if f"token={CONFIG.auth_token}" not in query:
            await websocket.close(code=4001, reason="Unauthorized")
            return

        self.clients.add(websocket)
        print(f"[WS] Companion connected ({len(self.clients)} active)")
        try:
            async for raw_msg in websocket:
                data = json.loads(raw_msg)
                cmd = data.get("cmd")

                if cmd == "point_to":
                    x = float(data.get("x", 0.5))
                    y = float(data.get("y", 0.5))
                    hint = str(data.get("hint", ""))
                    self.overlay.move_requested.emit(x, y, hint)
                    await websocket.send(json.dumps({"type": "ack", "cmd": "point_to"}))

                elif cmd == "hide_pointer":
                    self.overlay.hide_requested.emit()
                    await websocket.send(json.dumps({"type": "ack", "cmd": "hide_pointer"}))

                elif cmd == "capture_screen":
                    frame = await asyncio.to_thread(self.screen_service.capture_jpeg_base64)
                    await websocket.send(json.dumps(frame))

                elif cmd == "action":
                    result = await asyncio.to_thread(self.action_executor.execute_action, data)
                    await websocket.send(json.dumps(result))

                else:
                    await websocket.send(json.dumps({"type": "error", "error": f"Unknown cmd: {cmd}"}))
        except websockets.ConnectionClosed:
            pass
        finally:
            self.clients.discard(websocket)
            print(f"[WS] Companion disconnected ({len(self.clients)} active)")

    async def run_async(self):
        loop = asyncio.get_running_loop()
        self.mouse_tracker.start(loop=loop, broadcast_fn=self.broadcast)
        self.print_pairing_qr()

        try:
            async with websockets.serve(
                self.handle_client,
                CONFIG.bind_host,
                CONFIG.port,
                max_size=10 * 1024 * 1024,
            ):
                await asyncio.Future()  # Run forever until stopped
        finally:
            self.mouse_tracker.stop()