import asyncio
import base64
import ctypes
import io
import math
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Coroutine, Generator

import mss
import pyautogui
import pygetwindow as gw
from PIL import Image
from pynput import mouse

from config import CONFIG

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.04

MAX_SCROLL_CLICKS = 20
MAX_TYPED_CHARACTERS = 1000
ALLOWED_HOTKEY_KEYS = frozenset(pyautogui.KEYBOARD_KEYS)


class HostSafetyState:
    def __init__(self) -> None:
        self._action_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._frozen = False
        self._generation = 0

    @property
    def frozen(self) -> bool:
        with self._state_lock:
            return self._frozen

    def set_frozen(self, frozen: bool) -> None:
        if frozen:
            with self._state_lock:
                self._generation += 1
                generation = self._generation
                self._frozen = True
            with self._action_lock:
                with self._state_lock:
                    if generation == self._generation:
                        self._frozen = True
        else:
            with self._action_lock:
                with self._state_lock:
                    self._generation += 1
                    self._frozen = False

    @contextmanager
    def action_guard(self) -> Generator[bool, None, None]:
        with self._action_lock:
            with self._state_lock:
                frozen = self._frozen
            yield frozen


def get_primary_screen_size() -> tuple[int, int]:
    user32 = ctypes.windll.user32
    width = max(1, int(user32.GetSystemMetrics(0)))
    height = max(1, int(user32.GetSystemMetrics(1)))
    return width, height


def get_active_window_title() -> str:
    try:
        active = gw.getActiveWindow()
        return (active.title if active and active.title else "").strip()
    except Exception:
        return ""


class ScreenCaptureService:
    def __init__(self, width: int, height: int, quality: int):
        self.width = max(1, width)
        self.height = max(1, height)
        self.quality = max(1, min(95, quality))

    def capture_jpeg_base64(self) -> dict[str, Any]:
        with mss.mss() as sct:
            monitor_index = 1 if len(sct.monitors) > 1 else 0
            monitor = sct.monitors[monitor_index]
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
                "active_window": get_active_window_title(),
                "data_b64": b64_data,
            }


class UiGroundingService:
    """Inspects the active Windows UI Automation tree for exact interactive coordinates."""

    INTERACTIVE_TYPES = frozenset(
        {
            "Button",
            "Edit",
            "Hyperlink",
            "MenuItem",
            "TabItem",
            "CheckBox",
            "RadioButton",
            "ComboBox",
            "ListItem",
            "Document",
            "TreeItem",
        }
    )

    def inspect_active_window(self, max_elements: int = 45) -> dict[str, Any]:
        window_title = get_active_window_title()
        try:
            from pywinauto import Desktop
        except ImportError:
            return {
                "type": "ui_elements",
                "window_title": window_title,
                "elements": [],
                "note": "pywinauto is not installed; use capture_screen for visual grounding.",
            }

        screen_w, screen_h = get_primary_screen_size()
        elements: list[dict[str, Any]] = []
        try:
            active_win = Desktop(backend="uia").get_active()
            if active_win is None:
                return {
                    "type": "ui_elements",
                    "window_title": window_title,
                    "elements": [],
                    "note": "No active UIA window detected.",
                }
            title = active_win.window_text() or window_title
            for ctrl in active_win.descendants():
                if len(elements) >= max_elements:
                    break
                try:
                    info = ctrl.element_info
                    ctrl_type = info.control_type or ""
                    if ctrl_type not in self.INTERACTIVE_TYPES:
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() <= 2 or rect.height() <= 2:
                        continue
                    cx = (rect.left + rect.right) / 2.0
                    cy = (rect.top + rect.bottom) / 2.0
                    if not (0 <= cx <= screen_w and 0 <= cy <= screen_h):
                        continue
                    name = (info.name or "").strip()
                    if not name and ctrl_type not in ("Edit", "Document", "ComboBox"):
                        continue
                    elements.append(
                        {
                            "type": ctrl_type,
                            "name": name[:80],
                            "x": round(cx / screen_w, 4),
                            "y": round(cy / screen_h, 4),
                        }
                    )
                except Exception:
                    continue
            return {
                "type": "ui_elements",
                "window_title": title,
                "count": len(elements),
                "elements": elements,
            }
        except Exception as exc:
            return {
                "type": "ui_elements",
                "window_title": window_title,
                "elements": [],
                "note": f"UIA unavailable for active window ({exc}); fall back to capture_screen.",
            }


class MouseStreamTracker:
    def __init__(self, fps: int):
        self.min_interval = 1.0 / max(1, fps)
        self.last_sent = 0.0
        self.last_pos: tuple[int, int] | None = None
        self.listener: mouse.Listener | None = None

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        broadcast_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
    ) -> None:
        def on_move(x: int, y: int) -> None:
            if loop.is_closed() or not loop.is_running():
                return
            now = time.monotonic()
            if now - self.last_sent < self.min_interval:
                return
            if self.last_pos is not None:
                if abs(x - self.last_pos[0]) < 3 and abs(y - self.last_pos[1]) < 3:
                    return
            self.last_sent = now
            self.last_pos = (x, y)

            screen_w, screen_h = get_primary_screen_size()
            norm_x = max(0.0, min(1.0, x / screen_w))
            norm_y = max(0.0, min(1.0, y / screen_h))
            payload = {
                "type": "mouse",
                "x": round(norm_x, 4),
                "y": round(norm_y, 4),
            }
            try:
                asyncio.run_coroutine_threadsafe(broadcast_fn(payload), loop)
            except RuntimeError:
                return

        self.listener = mouse.Listener(on_move=on_move)
        self.listener.start()

    def stop(self) -> None:
        if self.listener is not None:
            self.listener.stop()
            self.listener = None


class ActionExecutor:
    def __init__(self, safety_state: HostSafetyState | None = None):
        self.safety_state = safety_state or HostSafetyState()

    @staticmethod
    def _is_high_risk_context() -> tuple[bool, str]:
        try:
            active = gw.getActiveWindow()
            title = (active.title if active and active.title else "").lower()
        except Exception:
            return True, "<unknown active window>"

        for kw in CONFIG.destructive_window_keywords:
            if kw in title:
                return True, title
        return False, title

    def execute_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        with self.safety_state.action_guard() as frozen:
            if frozen:
                return {
                    "type": "action_result",
                    "status": "frozen",
                    "action": str(msg.get("action", "")),
                    "error": "Host is frozen; input actions are disabled.",
                }
            try:
                return self._execute_action(msg)
            except pyautogui.FailSafeException:
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": str(msg.get("action", "")),
                    "error": "PyAutoGUI fail-safe triggered (cursor is in a screen corner).",
                }

    def prepare_smooth_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        action = str(msg.get("action", ""))
        with self.safety_state.action_guard() as frozen:
            if frozen:
                return {
                    "type": "action_result",
                    "status": "frozen",
                    "action": action,
                    "error": "Host is frozen; input actions are disabled.",
                }
            approval = self._approval_result(msg)
            if approval is not None:
                return approval

            try:
                pyautogui.failSafeCheck()
            except pyautogui.FailSafeException:
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": action,
                    "error": "PyAutoGUI fail-safe triggered (cursor is in a screen corner).",
                }

            coords = self._parse_coords(msg, action)
            if isinstance(coords, dict):
                return coords
            x, y = coords
            return {
                "type": "action_preflight",
                "status": "ready",
                "action": action,
                "x": x,
                "y": y,
            }

    def _parse_coords(self, msg: dict[str, Any], action: str) -> tuple[int, int] | dict[str, Any]:
        screen_w, screen_h = get_primary_screen_size()
        try:
            norm_x = float(msg["x"])
            norm_y = float(msg["y"])
        except (KeyError, TypeError, ValueError):
            return {
                "type": "action_result",
                "status": "error",
                "action": action,
                "error": f"{action} requires numeric x and y between 0.0 and 1.0.",
            }
        if not math.isfinite(norm_x) or not math.isfinite(norm_y):
            return {
                "type": "action_result",
                "status": "error",
                "action": action,
                "error": f"{action} coordinates must be finite numbers.",
            }
        x = int(max(0.0, min(1.0, norm_x)) * max(0, screen_w - 1))
        y = int(max(0.0, min(1.0, norm_y)) * max(0, screen_h - 1))
        return x, y

    def _execute_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        action = msg.get("action")
        approval = self._approval_result(msg)
        if approval is not None:
            return approval

        if action in ("click", "double_click", "right_click"):
            coords = self._parse_coords(msg, action)
            if isinstance(coords, dict):
                return coords
            x, y = coords
            if action == "click":
                pyautogui.click(x=x, y=y)
            elif action == "double_click":
                pyautogui.doubleClick(x=x, y=y)
            else:
                pyautogui.rightClick(x=x, y=y)
            return {
                "type": "action_result",
                "status": "ok",
                "action": action,
                "x": x,
                "y": y,
            }

        if action == "type":
            raw_text = msg.get("text")
            if not isinstance(raw_text, str):
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": "type",
                    "error": "type requires a string 'text' argument.",
                }
            if len(raw_text) > MAX_TYPED_CHARACTERS:
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": "type",
                    "error": f"text exceeds {MAX_TYPED_CHARACTERS} characters.",
                }
            typed = 0
            for ch in raw_text:
                if self.safety_state.frozen:
                    return {
                        "type": "action_result",
                        "status": "frozen",
                        "action": "type",
                        "typed": typed,
                        "error": "Host froze mid-typing; remaining characters aborted.",
                    }
                if ch == "\n":
                    pyautogui.press("enter")
                elif ch == "\t":
                    pyautogui.press("tab")
                elif ch != "\r":
                    pyautogui.write(ch, interval=0.015)
                typed += 1
            return {
                "type": "action_result",
                "status": "ok",
                "action": "type",
                "length": len(raw_text),
            }

        if action == "hotkey":
            raw_keys = msg.get("keys")
            if not isinstance(raw_keys, list) or not raw_keys or len(raw_keys) > 4:
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": "hotkey",
                    "error": "hotkey requires a list of 1 to 4 key names (e.g. ['ctrl', 'c']).",
                }
            keys = [str(k).strip().lower() for k in raw_keys]
            invalid = [k for k in keys if k not in ALLOWED_HOTKEY_KEYS]
            if invalid:
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": "hotkey",
                    "error": f"Unsupported hotkey key(s): {', '.join(invalid)}",
                }
            pyautogui.hotkey(*keys)
            return {
                "type": "action_result",
                "status": "ok",
                "action": "hotkey",
                "keys": keys,
            }

        if action == "scroll":
            try:
                clicks = int(msg.get("clicks", -3))
            except (TypeError, ValueError):
                return {
                    "type": "action_result",
                    "status": "error",
                    "action": "scroll",
                    "error": "scroll requires an integer 'clicks' argument.",
                }
            clicks = max(-MAX_SCROLL_CLICKS, min(MAX_SCROLL_CLICKS, clicks))
            pyautogui.scroll(clicks)
            return {
                "type": "action_result",
                "status": "ok",
                "action": "scroll",
                "clicks": clicks,
            }

        return {
            "type": "action_result",
            "status": "error",
            "action": str(action or ""),
            "error": f"Unknown action: {action}",
        }

    def _approval_result(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        action = msg.get("action")
        if action in ("click", "double_click", "right_click", "type", "hotkey"):
            risky, win_title = self._is_high_risk_context()
            if risky and msg.get("confirmed") is not True:
                return {
                    "type": "action_result",
                    "status": "needs_confirmation",
                    "action": action,
                    "reason": f"Active window '{win_title}' requires explicit confirmation.",
                    "window_title": win_title,
                }
        return None