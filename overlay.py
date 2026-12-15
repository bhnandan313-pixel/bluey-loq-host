import ctypes
import math
import threading
import time
import tkinter as tk
from dataclasses import dataclass

user32 = ctypes.windll.user32

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

TRANSPARENT_KEY = "#010203"
WIN_W = 310
WIN_H = 76
HOTSPOT_X = 38
HOTSPOT_Y = 38


@dataclass
class _OverlayState:
    visible: bool = False
    working: bool = False
    x: int = 960
    y: int = 540
    hint: str = ""
    working_label: str = ""
    click_pulse_until: float = 0.0


class BlueyWindowsOverlay:
    """Zero-flicker, click-through 60 FPS Windows floating blue cursor & thinking loader."""

    def __init__(self) -> None:
        self._state = _OverlayState()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._hwnd: int = 0
        self._thread = threading.Thread(target=self._run_ui_thread, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def _sync_window_pos(self, x: int, y: int) -> None:
        if self._hwnd:
            user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                int(x - HOTSPOT_X),
                int(y - HOTSPOT_Y),
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def show(self, x: int, y: int, hint: str = "") -> None:
        with self._lock:
            self._state.visible = True
            self._state.x = int(x)
            self._state.y = int(y)
            if hint:
                self._state.hint = hint
        self._sync_window_pos(x, y)

    def move_to(self, x: int, y: int, hint: str = "") -> None:
        with self._lock:
            self._state.visible = True
            self._state.x = int(x)
            self._state.y = int(y)
            if hint is not None:
                self._state.hint = hint
        self._sync_window_pos(x, y)

    def set_hint(self, hint: str) -> None:
        with self._lock:
            self._state.hint = hint or ""

    def set_working_state(self, active: bool, label: str = "") -> None:
        with self._lock:
            self._state.working = bool(active)
            if active:
                self._state.visible = True
                self._state.working_label = label or "Bluey: Working…"
                x, y = self._state.x, self._state.y
            else:
                self._state.working_label = ""
                if not self._state.hint:
                    self._state.visible = False
                x, y = self._state.x, self._state.y
        if active:
            self._sync_window_pos(x, y)

    def pulse_click(self) -> None:
        with self._lock:
            self._state.click_pulse_until = time.monotonic() + 0.36

    def hide(self) -> None:
        with self._lock:
            self._state.visible = False
            self._state.working = False
            self._state.hint = ""
            self._state.working_label = ""

    def _init_win32_window(self, root: tk.Tk) -> int:
        root.update_idletasks()
        wid = root.winfo_id()
        parent = user32.GetParent(wid)
        hwnd = parent if parent else wid
        try:
            get_long = user32.GetWindowLongPtrW
            set_long = user32.SetWindowLongPtrW
        except AttributeError:
            get_long = user32.GetWindowLongW
            set_long = user32.SetWindowLongW

        style = get_long(hwnd, GWL_EXSTYLE)
        style |= (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        set_long(hwnd, GWL_EXSTYLE, style)
        return hwnd

    def _run_ui_thread(self) -> None:
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=TRANSPARENT_KEY)
        root.attributes("-transparentcolor", TRANSPARENT_KEY)
        root.geometry(f"{WIN_W}x{WIN_H}+922+502")

        canvas = tk.Canvas(
            root,
            width=WIN_W,
            height=WIN_H,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill="both", expand=True)

        self._hwnd = self._init_win32_window(root)
        self._ready.set()

        def render_frame() -> None:
            with self._lock:
                st = _OverlayState(
                    visible=self._state.visible,
                    working=self._state.working,
                    x=self._state.x,
                    y=self._state.y,
                    hint=self._state.hint,
                    working_label=self._state.working_label,
                    click_pulse_until=self._state.click_pulse_until,
                )

            canvas.delete("all")
            now = time.monotonic()

            if st.visible or st.working:
                cx, cy = HOTSPOT_X, HOTSPOT_Y

                # 1. Click confirmation ripple
                if st.click_pulse_until > now:
                    progress = 1.0 - ((st.click_pulse_until - now) / 0.36)
                    r = 10 + int(progress * 24)
                    canvas.create_oval(
                        cx - r, cy - r, cx + r, cy + r, outline="#34D399", width=2
                    )

                # 2. Ambient blue aura + sharp precision reticle
                canvas.create_oval(
                    cx - 17, cy - 17, cx + 17, cy + 17, outline="#0369A1", width=2
                )
                canvas.create_oval(
                    cx - 11, cy - 11, cx + 11, cy + 11, outline="#38BDF8", width=2
                )

                # Precision crosshair ticks pointing to exact click pixel
                canvas.create_line(cx - 16, cy, cx - 7, cy, fill="#7DD3FC", width=2)
                canvas.create_line(cx + 7, cy, cx + 16, cy, fill="#7DD3FC", width=2)
                canvas.create_line(cx, cy - 16, cx, cy - 7, fill="#7DD3FC", width=2)
                canvas.create_line(cx, cy + 7, cx, cy + 16, fill="#7DD3FC", width=2)

                # Exact pinpoint center dot
                canvas.create_oval(
                    cx - 3, cy - 3, cx + 3, cy + 3, fill="#E0F2FE", outline="#0284C7", width=1
                )

                # 3. Smooth counter-rotating loader arcs when Bluey is working
                if st.working:
                    a1 = (now * 320.0) % 360.0
                    a2 = (-now * 220.0) % 360.0
                    canvas.create_arc(
                        cx - 22, cy - 22, cx + 22, cy + 22,
                        start=a1, extent=110, style="arc", outline="#A78BFA", width=3
                    )
                    canvas.create_arc(
                        cx - 26, cy - 26, cx + 26, cy + 26,
                        start=a2, extent=80, style="arc", outline="#38BDF8", width=2
                    )

                # 4. Compact floating status pill beside the cursor
                label = st.working_label if st.working else st.hint
                if label:
                    pill_x1 = 68
                    pill_y1 = 23
                    pill_w = min(WIN_W - pill_x1 - 4, max(108, len(label) * 7 + 30))
                    pill_x2 = pill_x1 + pill_w
                    pill_y2 = 53

                    border = "#8B5CF6" if st.working else "#0EA5E9"
                    canvas.create_rectangle(
                        pill_x1, pill_y1, pill_x2, pill_y2,
                        fill="#090F1E", outline=border, width=2
                    )
                    pulse = 0.5 + 0.5 * math.sin(now * 9.0)
                    dot = "#38BDF8" if (not st.working or pulse > 0.45) else "#8B5CF6"
                    canvas.create_oval(
                        pill_x1 + 9, 34, pill_x1 + 17, 42, fill=dot, outline=""
                    )
                    canvas.create_text(
                        pill_x1 + 24, 38,
                        text=label[:28], fill="#F8FAFC", font=("Segoe UI", 9, "bold"), anchor="w"
                    )

            root.after(16, render_frame)

        root.after(16, render_frame)
        root.mainloop()
