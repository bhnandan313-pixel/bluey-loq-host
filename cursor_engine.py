import asyncio
import ctypes
import math
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Tuple


def enable_dpi_awareness() -> None:
    """Forces 1:1 physical pixel coordinates across Windows 11 125%/150% DPI displays."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


enable_dpi_awareness()

user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

CLOSE_INTENT_RE = re.compile(r"\b(close|exit|quit|dismiss|shut)\b", re.IGNORECASE)


@dataclass
class CursorConfig:
    glide_duration_s: float = 0.46
    glide_hz: int = 90
    hover_settle_s: float = 0.13
    click_hold_s: float = 0.055
    post_action_settle_s: float = 0.28
    telemetry_hz: float = 30.0
    snap_radius_px: int = 34


class SmoothCursorEngine:
    def __init__(self, overlay=None, config: Optional[CursorConfig] = None):
        enable_dpi_awareness()
        self.overlay = overlay
        self.cfg = config or CursorConfig()
        self._lock = asyncio.Lock()
        self._working = False
        self._working_label = ""
        self._active_goal = ""
        self._last_norm: Tuple[float, float] = (0.5, 0.5)

    def screen_size(self) -> Tuple[int, int]:
        w = max(1, int(user32.GetSystemMetrics(0)))
        h = max(1, int(user32.GetSystemMetrics(1)))
        return w, h

    def get_pos_px(self) -> Tuple[int, int]:
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def get_pos_norm(self) -> Tuple[float, float]:
        w, h = self.screen_size()
        x, y = self.get_pos_px()
        return (
            round(max(0.0, min(1.0, x / max(1, w - 1))), 4),
            round(max(0.0, min(1.0, y / max(1, h - 1))), 4),
        )

    def norm_to_px(self, nx: float, ny: float) -> Tuple[int, int]:
        w, h = self.screen_size()
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        return int(round(cx * (w - 1))), int(round(cy * (h - 1)))

    def set_active_goal(self, goal: str) -> None:
        """Stores the current user command so click guards know if Close was requested."""
        self._active_goal = (goal or "").strip()
        if self.overlay is not None and hasattr(self.overlay, "set_active_goal"):
            self.overlay.set_active_goal(self._active_goal)

    def set_working(self, active: bool, label: str = "") -> None:
        self._working = active
        self._working_label = label
        if not active:
            self._active_goal = ""
        if self.overlay is not None:
            if hasattr(self.overlay, "set_working_state"):
                self.overlay.set_working_state(active, label)
            elif hasattr(self.overlay, "set_working"):
                self.overlay.set_working(active, label)
            elif hasattr(self.overlay, "set_hint"):
                self.overlay.set_hint(label if active else "")

    @staticmethod
    def _ease_out_quint(t: float) -> float:
        return 1.0 - pow(1.0 - max(0.0, min(1.0, t)), 5)

    def _is_close_allowed(self, hint: Optional[str], allow_close: Optional[bool]) -> bool:
        if allow_close is not None:
            return bool(allow_close)
        combined = f"{self._active_goal} {hint or ''} {self._working_label}"
        return bool(CLOSE_INTENT_RE.search(combined))

    def _snap_to_ui_control_center(
        self, px: int, py: int, allow_close: bool = False
    ) -> Tuple[int, int]:
        """Refines vision coordinates to exact UI control centers and guards top-right Close."""
        screen_w, _ = self.screen_size()

        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            try:
                uia = comtypes.client.CreateObject(
                    "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                    interface=comtypes.gen.UIAutomationClient.IUIAutomation,
                )
                el = uia.ElementFromPoint(POINT(px, py))
                if el:
                    name = (el.CurrentName or "").strip().lower()
                    rect = el.CurrentBoundingRectangle
                    rw = rect.right - rect.left
                    rh = rect.bottom - rect.top
                    cy = int(round((rect.top + rect.bottom) / 2.0))

                    if not allow_close and name in ("close", "close window") and py < 75 and px > (screen_w - 200):
                        shifted_x = max(0, int(rect.left - max(24, rw // 2)))
                        max_el = uia.ElementFromPoint(POINT(shifted_x, cy))
                        if max_el:
                            mrect = max_el.CurrentBoundingRectangle
                            mcx = int(round((mrect.left + mrect.right) / 2.0))
                            mcy = int(round((mrect.top + mrect.bottom) / 2.0))
                            return mcx, mcy
                        return shifted_x, cy

                    if 12 <= rw <= 240 and 12 <= rh <= 120:
                        cx = int(round((rect.left + rect.right) / 2.0))
                        if math.hypot(cx - px, cy - py) <= self.cfg.snap_radius_px:
                            return cx, cy
            finally:
                comtypes.CoUninitialize()
        except Exception:
            pass

        if not allow_close and py < 56 and px > (screen_w - 62):
            return max(0, screen_w - 96), py

        return px, py

    async def smooth_move_norm(
        self,
        nx: float,
        ny: float,
        hint: Optional[str] = None,
        broadcast_fn: Optional[Callable[[dict], Awaitable[None]]] = None,
        duration_s: Optional[float] = None,
        snap_to_icon: bool = False,
        allow_close: Optional[bool] = None,
    ) -> Tuple[float, float]:
        async with self._lock:
            target_x, target_y = self.norm_to_px(nx, ny)
            if snap_to_icon:
                can_close = self._is_close_allowed(hint, allow_close)
                target_x, target_y = await asyncio.to_thread(
                    self._snap_to_ui_control_center, target_x, target_y, can_close
                )

            start_x, start_y = self.get_pos_px()
            w, h = self.screen_size()
            denom_w = max(1, w - 1)
            denom_h = max(1, h - 1)

            dist = math.hypot(target_x - start_x, target_y - start_y)
            dur = duration_s if duration_s is not None else self.cfg.glide_duration_s
            if dist < 10:
                dur = 0.09
            else:
                dur = max(0.24, min(0.62, dur * (0.65 + 0.55 * (dist / max(1, w)))))

            frame_interval = 1.0 / self.cfg.glide_hz
            label = hint or self._working_label

            if self.overlay is not None and hasattr(self.overlay, "show"):
                self.overlay.show(start_x, start_y, label)

            winmm.timeBeginPeriod(1)
            try:
                t0 = time.perf_counter()
                last_bcast = 0.0
                while True:
                    elapsed = time.perf_counter() - t0
                    raw_t = min(1.0, elapsed / dur)
                    eased = self._ease_out_quint(raw_t)

                    ix = int(round(start_x + (target_x - start_x) * eased))
                    iy = int(round(start_y + (target_y - start_y) * eased))

                    user32.SetCursorPos(ix, iy)
                    if self.overlay is not None and hasattr(self.overlay, "move_to"):
                        self.overlay.move_to(ix, iy, label)

                    now = time.perf_counter()
                    if broadcast_fn is not None and (now - last_bcast >= 0.032 or raw_t >= 1.0):
                        last_bcast = now
                        await broadcast_fn({
                            "type": "mouse",
                            "x": round(ix / denom_w, 4),
                            "y": round(iy / denom_h, 4),
                        })

                    if raw_t >= 1.0:
                        break
                    await asyncio.sleep(frame_interval)
            finally:
                winmm.timeEndPeriod(1)

            final_norm = (round(target_x / denom_w, 4), round(target_y / denom_h, 4))
            self._last_norm = final_norm
            return final_norm

    async def smooth_click_norm(
        self,
        nx: float,
        ny: float,
        button: str = "left",
        clicks: int = 1,
        hint: Optional[str] = None,
        broadcast_fn: Optional[Callable[[dict], Awaitable[None]]] = None,
        allow_close: Optional[bool] = None,
    ) -> dict:
        if broadcast_fn is not None:
            await broadcast_fn({
                "type": "agent_update",
                "stage": "moving_cursor",
                "tool": f"{button}_click",
            })

        pos = await self.smooth_move_norm(
            nx,
            ny,
            hint=hint or "Target",
            broadcast_fn=broadcast_fn,
            snap_to_icon=True,
            allow_close=allow_close,
        )

        if self.overlay is not None and hasattr(self.overlay, "set_hover_locked"):
            self.overlay.set_hover_locked(True)

        await asyncio.sleep(self.cfg.hover_settle_s)

        if self.overlay is not None and hasattr(self.overlay, "pulse_click"):
            self.overlay.pulse_click(button=button, clicks=clicks)

        down_flag = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP

        for c in range(max(1, clicks)):
            user32.mouse_event(down_flag, 0, 0, 0, 0)
            await asyncio.sleep(self.cfg.click_hold_s)
            user32.mouse_event(up_flag, 0, 0, 0, 0)
            if c + 1 < clicks:
                await asyncio.sleep(0.08)

        await asyncio.sleep(self.cfg.post_action_settle_s)
        return {"status": "ok", "x": pos[0], "y": pos[1], "button": button, "clicks": clicks}

    async def smooth_scroll(self, clicks: int) -> dict:
        steps = max(1, min(12, abs(int(clicks))))
        direction = 1 if clicks >= 0 else -1
        if self.overlay is not None and hasattr(self.overlay, "pulse_scroll"):
            self.overlay.pulse_scroll(direction)
        for _ in range(steps):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, 120 * direction, 0)
            await asyncio.sleep(0.025)
        await asyncio.sleep(self.cfg.post_action_settle_s)
        return {"status": "ok", "clicks": clicks}

    async def run_telemetry_loop(
        self, broadcast_fn: Callable[[dict], Awaitable[None]]
    ) -> None:
        interval = 1.0 / self.cfg.telemetry_hz
        while True:
            try:
                if not self._lock.locked():
                    nx, ny = self.get_pos_norm()
                    if (
                        abs(nx - self._last_norm[0]) > 0.0012
                        or abs(ny - self._last_norm[1]) > 0.0012
                    ):
                        self._last_norm = (nx, ny)
                        px, py = self.get_pos_px()
                        if self.overlay is not None and self._working and hasattr(self.overlay, "move_to"):
                            self.overlay.move_to(px, py, self._working_label)
                        await broadcast_fn({"type": "mouse", "x": nx, "y": ny})
            except Exception:
                pass
            await asyncio.sleep(interval)
