import asyncio
import base64
import io
import time
import ctypes
from typing import Any, Callable, Coroutine

import mss
import pyautogui
import pygetwindow as gw
from PIL import Image
from pynput import mouse

from config import CONFIG

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05


def get_primary_screen_size() -> tuple[int, int]:
    user32 = ctypes.windll.user32
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


class ScreenCaptureService:
    def __init__(self, width: int, height: int, quality: int):
        self.width = width
        self.height = height
        self.quality = quality

    def capture_jpeg_base64(self) -> dict[str, Any]:
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            resized = img.resize((self.width, self.height), Image.Resampling.BILINEAR)

            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=self.quality, optimize=True)
            b64_data = base64.b64encode(buf.getvalue()).decode("ascii")

            return {
                "type": "screen_frame",
                "mime": "image/jpeg",
                "width": self.width,
                "height": self.height,
                "data_b64": b64_data,
            }


class MouseStreamTracker:
    def __init__(self, fps: int):
        self.min_interval = 1.0 / max(1, fps)
        self.last_sent = 0.0
        self.listener: mouse.Listener | None = None

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        broadcast_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
    ):
        screen_w, screen_h = get_primary_screen_size()

        def on_move(x: int, y: int):
            now = time.monotonic()
            if now - self.last_sent < self.min_interval:
                return
            self.last_sent = now

            norm_x = max(0.0, min(1.0, x / max(1, screen_w)))
            norm_y = max(0.0, min(1.0, y / max(1, screen_h)))

            payload = {
                "type": "mouse",
                "x": round(norm_x, 4),
                "y": round(norm_y, 4),
            }
            asyncio.run_coroutine_threadsafe(broadcast_fn(payload), loop)

        self.listener = mouse.Listener(on_move=on_move)
        self.listener.start()

    def stop(self):
        if self.listener is not None:
            self.listener.stop()
            self.listener = None


class ActionExecutor:
    @staticmethod
    def _is_high_risk_context() -> tuple[bool, str]:
        try:
            active = gw.getActiveWindow()
            title = (active.title if active and active.title else "").lower()
        except Exception:
            title = ""

        for kw in CONFIG.destructive_window_keywords:
            if kw in title:
                return True, title
        return False, title

    def execute_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        action = msg.get("action")
        confirmed = bool(msg.get("confirmed", False))
        screen_w, screen_h = get_primary_screen_size()

        if action in ("click", "type", "hotkey"):
            risky, win_title = self._is_high_risk_context()
            if risky and not confirmed:
                return {
                    "type": "action_result",
                    "status": "needs_confirmation",
                    "reason": f"Active window '{win_title}' requires explicit confirmation.",
                }

        if action == "click":
            x = int(max(0.0, min(1.0, float(msg.get("x", 0.5)))) * screen_w)
            y = int(max(0.0, min(1.0, float(msg.get("y", 0.5)))) * screen_h)
            pyautogui.click(x=x, y=y)
            return {"type": "action_result", "status": "ok", "action": "click", "x": x, "y": y}

        if action == "type":
            text = str(msg.get("text", ""))
            pyautogui.write(text, interval=0.02)
            return {"type": "action_result", "status": "ok", "action": "type", "length": len(text)}

        if action == "scroll":
            clicks = int(msg.get("clicks", -3))
            pyautogui.scroll(clicks)
            return {"type": "action_result", "status": "ok", "action": "scroll", "clicks": clicks}

        return {"type": "action_result", "status": "error", "error": f"Unknown action: {action}"}