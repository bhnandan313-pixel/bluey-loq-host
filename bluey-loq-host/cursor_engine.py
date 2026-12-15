import asyncio
import ctypes
import math
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Tuple

user32 = ctypes.windll.user32


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800


@dataclass
class CursorConfig:
    glide_duration_s: float = 0.42      # Smooth human-like movement duration
    glide_fps: int = 60                 # 60 Hz trajectory interpolation
    hover_settle_s: float = 0.11        # Let Windows/browser register hover before click
    click_hold_s: float = 0.055         # Natural mouse button press duration
    post_action_settle_s: float = 0.28  # Wait for window animation before next screenshot
    telemetry_hz: float = 25.0          # Smooth phone HUD cursor sync rate


class SmoothCursorEngine:
    def __init__(self, overlay=None, config: Optional[CursorConfig] = None):
        self.overlay = overlay
        self.cfg = config or CursorConfig()
        self._lock = asyncio.Lock()
        self._working = False
        self._working_label = ""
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
            round(max(0.0, min(1.0, x / w)), 4),
            round(max(0.0, min(1.0, y / h)), 4),
        )

    def norm_to_px(self, nx: float, ny: float) -> Tuple[int, int]:
        w, h = self.screen_size()
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        return int(round(cx * (w - 1))), int(round(cy * (h - 1)))

    def set_working(self, active: bool, label: str = "") -> None:
        """Shows or hides the background working spinner on the Windows blue ghost overlay."""
        self._working = active
        self._working_label = label
        if self.overlay is not None:
            if hasattr(self.overlay, "set_working_state"):
                self.overlay.set_working_state(active, label)
            elif hasattr(self.overlay, "set_hint"):
                self.overlay.set_hint(label if active else "")

    @staticmethod
    def _ease_in_out_cubic(t: float) -> float:
        if t < 0.5:
            return 4.0 * t * t * t
        return 1.0 - pow(-2.0 * t + 2.0, 3) / 2.0

    async def smooth_move_norm(
        self,
        nx: float,
        ny: float,
        hint: Optional[str] = None,
        broadcast_fn: Optional[Callable[[dict], Awaitable[None]]] = None,
        duration_s: Optional[float] = None,
    ) -> Tuple[float, float]:
        """Glides both the real Windows cursor and the blue ghost overlay together."""
        async with self._lock:
            target_x, target_y = self.norm_to_px(nx, ny)
            start_x, start_y = self.get_pos_px()
            w, h = self.screen_size()

            dist = math.hypot(target_x - start_x, target_y - start_y)
            dur = duration_s if duration_s is not None else self.cfg.glide_duration_s
            if dist < 8:
                dur = 0.08

            steps = max(4, int(dur * self.cfg.glide_fps))
            step_delay = dur / steps

            if self.overlay is not None and hasattr(self.overlay, "show"):
                self.overlay.show(start_x, start_y, hint or self._working_label)

            for i in range(1, steps + 1):
                t = self._ease_in_out_cubic(i / steps)
                ix = int(round(start_x + (target_x - start_x) * t))
                iy = int(round(start_y + (target_y - start_y) * t))

                user32.SetCursorPos(ix, iy)
                if self.overlay is not None and hasattr(self.overlay, "move_to"):
                    self.overlay.move_to(ix, iy, hint or self._working_label)

                if broadcast_fn is not None and (i % 2 == 0 or i == steps):
                    await broadcast_fn({
                        "type": "mouse",
                        "x": round(ix / w, 4),
                        "y": round(iy / h, 4),
                    })

                await asyncio.sleep(step_delay)

            final_norm = (round(target_x / w, 4), round(target_y / h, 4))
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
    ) -> dict:
        """Smoothly glides to target, waits for hover settle, clicks reliably, and settles."""
        if broadcast_fn is not None:
            await broadcast_fn({
                "type": "agent_update",
                "stage": "moving_cursor",
                "tool": f"{button}_click",
            })

        pos = await self.smooth_move_norm(
            nx, ny, hint=hint or "Target", broadcast_fn=broadcast_fn
        )

        # Hover settle ensures browser/OS buttons register WM_MOUSEMOVE before click
        await asyncio.sleep(self.cfg.hover_settle_s)

        if self.overlay is not None and hasattr(self.overlay, "pulse_click"):
            self.overlay.pulse_click()

        down_flag = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP

        for c in range(max(1, clicks)):
            user32.mouse_event(down_flag, 0, 0, 0, 0)
            await asyncio.sleep(self.cfg.click_hold_s)
            user32.mouse_event(up_flag, 0, 0, 0, 0)
            if c + 1 < clicks:
                await asyncio.sleep(0.08)

        # Allow UI animations (maximize/close/tab open) to finish before next capture
        await asyncio.sleep(self.cfg.post_action_settle_s)
        return {"status": "ok", "x": pos[0], "y": pos[1], "button": button, "clicks": clicks}

    async def smooth_scroll(self, clicks: int) -> dict:
        steps = max(1, min(12, abs(int(clicks))))
        direction = 1 if clicks >= 0 else -1
        for _ in range(steps):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, 120 * direction, 0)
            await asyncio.sleep(0.03)
        await asyncio.sleep(self.cfg.post_action_settle_s)
        return {"status": "ok", "clicks": clicks}

    async def run_telemetry_loop(
        self, broadcast_fn: Callable[[dict], Awaitable[None]]
    ) -> None:
        """Background 25 Hz loop keeping phone eyes and ghost cursor synced with real mouse."""
        interval = 1.0 / self.cfg.telemetry_hz
        while True:
            try:
                if not self._lock.locked():
                    nx, ny = self.get_pos_norm()
                    if (
                        abs(nx - self._last_norm[0]) > 0.0015
                        or abs(ny - self._last_norm[1]) > 0.0015
                    ):
                        self._last_norm = (nx, ny)
                        px, py = self.get_pos_px()
                        if self.overlay is not None and self._working and hasattr(self.overlay, "move_to"):
                            self.overlay.move_to(px, py, self._working_label)
                        await broadcast_fn({"type": "mouse", "x": nx, "y": ny})
            except Exception:
                pass
            await asyncio.sleep(interval)