import ctypes
import logging
import math
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from PIL import Image, ImageDraw, ImageFilter, ImageFont


logger = logging.getLogger("bluey.overlay")

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32
ole32 = ctypes.windll.ole32

WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_POPUP = 0x80000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0

HUD_W = 368
HUD_H = 72

SPOT_SIZE = 240
SPOT_HALF = SPOT_SIZE // 2
GRID_STEP = 18

_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS

class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]

ole32.CoInitialize.argtypes = [wintypes.LPVOID]
ole32.CoInitialize.restype = ctypes.HRESULT
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t

user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM

user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC

user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
    wintypes.HDC, ctypes.POINTER(POINT), wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL

user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT
]
user32.PeekMessageW.restype = wintypes.BOOL

user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL

user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC

gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL

gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP

gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ

gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

def _load_font(size: int, bold: bool = False):
    candidates = (
        ["C:/Windows/Fonts/seguisb.ttf", "C:/Windows/Fonts/segoeuib.ttf"]
        if bold
        else ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/seguisb.ttf"]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()

def _build_subtle_spotlight(size: int, rgb: tuple, max_alpha: int) -> Image.Image:
    half = size // 2
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    steps = 24
    for i in range(steps, 0, -1):
        t = i / steps
        r = int(half * 0.90 * t)
        falloff = (1.0 - t) ** 2.1
        alpha = int(max_alpha * falloff)
        if alpha > 0 and r > 0:
            draw.ellipse(
                [half - r, half - r, half + r, half + r],
                fill=(rgb[0], rgb[1], rgb[2], alpha),
            )
    return img.filter(ImageFilter.GaussianBlur(radius=6))

def _push_rgba_to_layered_window(hwnd: int, img: Image.Image, dst_x: int, dst_y: int) -> None:
    if not hwnd:
        return
    w, h = img.size
    r, g, b, a = img.convert("RGBa").split()
    bgra_bytes = Image.merge("RGBA", (b, g, r, a)).tobytes()

    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        logger.error("GetDC failed while updating layered overlay window.")
        return
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    if not hdc_mem:
        logger.error("CreateCompatibleDC failed while updating layered overlay window.")
        user32.ReleaseDC(None, hdc_screen)
        return

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0

    bits = ctypes.c_void_p()
    hbitmap = gdi32.CreateDIBSection(
        hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0
    )
    if not hbitmap or not bits.value:
        logger.error("CreateDIBSection failed while updating layered overlay window.")
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)
        return

    ctypes.memmove(bits, bgra_bytes, len(bgra_bytes))
    old_bmp = gdi32.SelectObject(hdc_mem, hbitmap)

    pt_dst = POINT(int(dst_x), int(dst_y))
    sz = SIZE(w, h)
    pt_src = POINT(0, 0)
    blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

    updated = user32.UpdateLayeredWindow(
        hwnd,
        hdc_screen,
        ctypes.byref(pt_dst),
        ctypes.byref(sz),
        hdc_mem,
        ctypes.byref(pt_src),
        0,
        ctypes.byref(blend),
        ULW_ALPHA,
    )
    if not updated:
        logger.error("UpdateLayeredWindow failed while rendering the overlay.")

    if old_bmp:
        gdi32.SelectObject(hdc_mem, old_bmp)
    gdi32.DeleteObject(hbitmap)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(None, hdc_screen)

@dataclass
class _OverlayState:
    cursor_visible: bool = False
    working: bool = False
    hover_locked: bool = False
    x: int = 960
    y: int = 540
    hint: str = ""
    active_goal: str = ""
    working_label: str = ""
    working_since: float = 0.0
    click_pulse_until: float = 0.0
    click_button: str = "left"
    click_count: int = 1
    scroll_pulse_until: float = 0.0
    scroll_dir: int = 0

class BlueyWindowsOverlay:
    """64-bit & COM-safe Loader-3 Top-Corner HUD + All-Action Cursor Spotlight."""

    def __init__(self, corner: str = "top_right") -> None:
        self.corner = corner
        self._state = _OverlayState()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._font_title = _load_font(11, bold=True)
        self._font_sub = _load_font(11, bold=False)
        self._font_timer = _load_font(11, bold=True)

        self._spot_cyan = _build_subtle_spotlight(SPOT_SIZE, (56, 189, 248), max_alpha=42)
        self._spot_slate = _build_subtle_spotlight(SPOT_SIZE, (148, 163, 184), max_alpha=38)
        self._spot_amber = _build_subtle_spotlight(SPOT_SIZE, (245, 158, 11), max_alpha=48)

        self._hud_alpha = 0.0
        self._spot_alpha = 0.0
        self._prev_x = 960.0
        self._prev_y = 540.0
        self._vel_x = 0.0
        self._vel_y = 0.0

        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def show(self, x: int, y: int, hint: str = "") -> None:
        with self._lock:
            self._state.cursor_visible = True
            self._state.x = int(x)
            self._state.y = int(y)
            if hint:
                self._state.hint = hint

    def move_to(self, x: int, y: int, hint: str = "") -> None:
        with self._lock:
            self._state.cursor_visible = True
            self._state.x = int(x)
            self._state.y = int(y)
            if hint:
                self._state.hint = hint

    def set_hint(self, hint: str) -> None:
        with self._lock:
            self._state.hint = hint or ""

    def set_active_goal(self, goal: str) -> None:
        with self._lock:
            self._state.active_goal = (goal or "").strip()

    def set_hover_locked(self, locked: bool) -> None:
        with self._lock:
            self._state.hover_locked = bool(locked)

    def set_working_state(self, active: bool, label: str = "") -> None:
        with self._lock:
            was_working = self._state.working
            self._state.working = bool(active)
            if active:
                if not was_working:
                    self._state.working_since = time.monotonic()
                chosen = label or self._state.active_goal
                self._state.working_label = self._humanize_label(chosen)
            else:
                self._state.working_label = ""
                self._state.cursor_visible = False
                self._state.hover_locked = False

    # Compatibility alias for callers invoking set_working()
    def set_working(self, active: bool, label: str = "") -> None:
        self.set_working_state(active, label)

    def pulse_click(self, button: str = "left", clicks: int = 1) -> None:
        with self._lock:
            self._state.click_pulse_until = time.monotonic() + 0.44
            self._state.click_button = button
            self._state.click_count = max(1, int(clicks))

    def pulse_scroll(self, direction: int) -> None:
        with self._lock:
            self._state.cursor_visible = True
            self._state.scroll_pulse_until = time.monotonic() + 0.38
            self._state.scroll_dir = 1 if direction >= 0 else -1

    def hide(self) -> None:
        with self._lock:
            self._state.cursor_visible = False
            self._state.working = False
            self._state.hover_locked = False
            self._state.hint = ""
            self._state.working_label = ""

    @staticmethod
    def _humanize_label(raw: str) -> str:
        clean = (raw or "").strip()
        if not clean or clean.lower() in ("click", "target", "left_click"):
            return "Moving cursor to target…"
        for prefix in ("Supervisor -> Vision:", "Supervisor:", "Bluey:"):
            if clean.startswith(prefix):
                clean = clean[len(prefix):].strip()
        return clean[:40]

    def _create_layered_hwnd(self, class_name: str, wndproc: WNDPROC, w: int, h: int) -> int:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        return user32.CreateWindowExW(
            ex_style, class_name, class_name, WS_POPUP, 0, 0, w, h, None, None, hinst, None
        )

    @staticmethod
    def _render_loader3_spinner(now: float, out_size: int = 28) -> Image.Image:
        scale = 2
        sz = out_size * scale
        cx = cy = sz / 2.0
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        num_blades = 8
        inner_r = sz * 0.19
        outer_r = sz * 0.42
        stroke_w = max(3, int(sz * 0.085))

        phase = (now * 1.35) % 1.0
        active_head = phase * num_blades

        for i in range(num_blades):
            angle_rad = (2.0 * math.pi * i) / num_blades - (math.pi / 2.0)
            dist = ((active_head - i) % num_blades) / num_blades
            intensity = max(0.16, (1.0 - dist) ** 1.75)

            r = int(56 + (248 - 56) * intensity)
            g = int(189 + (250 - 189) * intensity)
            b = int(248 + (252 - 248) * intensity)
            a = int(255 * intensity)

            x1 = cx + math.cos(angle_rad) * inner_r
            y1 = cy + math.sin(angle_rad) * inner_r
            x2 = cx + math.cos(angle_rad) * outer_r
            y2 = cy + math.sin(angle_rad) * outer_r

            draw.line([(x1, y1), (x2, y2)], fill=(r, g, b, a), width=stroke_w)
            cap_r = stroke_w / 2.0
            draw.ellipse([x1 - cap_r, y1 - cap_r, x1 + cap_r, y1 + cap_r], fill=(r, g, b, a))
            draw.ellipse([x2 - cap_r, y2 - cap_r, x2 + cap_r, y2 + cap_r], fill=(r, g, b, a))

        return img.resize((out_size, out_size), resample=_LANCZOS)

    def _render_top_hud(self, st: _OverlayState, now: float, alpha_mult: float) -> Image.Image:
        pad = 10
        box_w = HUD_W - pad * 2
        box_h = HUD_H - pad * 2
        x1, y1 = pad, pad
        x2, y2 = pad + box_w, pad + box_h
        radius = 16

        shadow = Image.new("RGBA", (HUD_W, HUD_H), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow)
        sdraw.rounded_rectangle(
            [x1, y1 + 2, x2, y2 + 4],
            radius=radius,
            fill=(2, 6, 23, 150),
        )
        canvas = shadow.filter(ImageFilter.GaussianBlur(radius=5))
        draw = ImageDraw.Draw(canvas)

        draw.rounded_rectangle(
            [x1, y1, x2, y2],
            radius=radius,
            fill=(11, 16, 28, 244),
            outline=(51, 65, 85, 230),
            width=1,
        )

        spinner_img = self._render_loader3_spinner(now, out_size=28)
        spin_x = x1 + 14
        spin_y = y1 + (box_h - 28) // 2
        canvas.alpha_composite(spinner_img, (spin_x, spin_y))

        elapsed = max(0.0, now - st.working_since) if st.working_since else 0.0
        status_text = st.working_label or self._humanize_label(st.hint)

        draw.text((x1 + 52, y1 + 9), "BLUEY WORKING", fill=(56, 189, 248, 255), font=self._font_title)
        draw.text((x1 + 52, y1 + 26), status_text, fill=(226, 232, 240, 245), font=self._font_sub)

        timer_str = f"{elapsed:.1f}s"
        badge_w = 46
        bx1 = x2 - badge_w - 12
        by1 = y1 + 14
        bx2 = x2 - 12
        by2 = y2 - 14
        draw.rounded_rectangle(
            [bx1, by1, bx2, by2],
            radius=8,
            fill=(20, 29, 48, 255),
            outline=(51, 65, 85, 200),
            width=1,
        )
        draw.text((bx1 + 8, by1 + 4), timer_str, fill=(148, 163, 184, 255), font=self._font_timer)

        if alpha_mult < 0.999:
            r, g, b, a = canvas.split()
            a = a.point(lambda p: int(p * alpha_mult))
            canvas = Image.merge("RGBA", (r, g, b, a))
        return canvas

    def _render_spotlight_cursor(self, st: _OverlayState, now: float, alpha_mult: float) -> Image.Image:
        cx = cy = SPOT_HALF
        is_right = st.click_pulse_until > now and st.click_button == "right"

        if is_right:
            base = self._spot_amber.copy()
            dot_rgb = (251, 191, 36)
            ring_rgb = (245, 158, 11)
        elif st.working and not st.hover_locked:
            base = self._spot_slate.copy()
            dot_rgb = (148, 163, 184)
            ring_rgb = (56, 189, 248)
        else:
            base = self._spot_cyan.copy()
            dot_rgb = (125, 211, 252)
            ring_rgb = (56, 189, 248)

        draw = ImageDraw.Draw(base)

        offset_x = -(st.x % GRID_STEP)
        offset_y = -(st.y % GRID_STEP)
        max_r = SPOT_HALF * 0.86
        for gx in range(offset_x, SPOT_SIZE, GRID_STEP):
            dx = gx - cx
            if abs(dx) > max_r:
                continue
            for gy in range(offset_y, SPOT_SIZE, GRID_STEP):
                dy = gy - cy
                dist = math.hypot(dx, dy)
                if 14.0 <= dist <= max_r:
                    falloff = (1.0 - dist / max_r) ** 1.7
                    dot_alpha = int(130 * falloff)
                    if dot_alpha > 8:
                        draw.ellipse(
                            [gx - 1, gy - 1, gx + 1, gy + 1],
                            fill=(dot_rgb[0], dot_rgb[1], dot_rgb[2], dot_alpha),
                        )

        speed = math.hypot(self._vel_x, self._vel_y)
        if speed > 1.2:
            clamped = min(speed, 44.0)
            nx = self._vel_x / speed
            ny = self._vel_y / speed
            for idx in range(1, 6):
                frac = idx / 6.0
                tx = int(cx - nx * clamped * frac * 1.3)
                ty = int(cy - ny * clamped * frac * 1.3)
                tr = max(2, int(7 * (1.0 - frac)))
                ta = int(135 * (1.0 - frac))
                draw.ellipse(
                    [tx - tr, ty - tr, tx + tr, ty + tr],
                    fill=(ring_rgb[0], ring_rgb[1], ring_rgb[2], ta),
                )

        if st.scroll_pulse_until > now:
            s_prog = 1.0 - ((st.scroll_pulse_until - now) / 0.38)
            sa = max(0, int(215 * (1.0 - s_prog)))
            shift = int(s_prog * 16) * (-1 if st.scroll_dir >= 0 else 1)
            start_ang, end_ang = (215, 325) if st.scroll_dir >= 0 else (35, 145)
            for ring_idx in range(2):
                sr = 17 + ring_idx * 8
                draw.arc(
                    [cx - sr, cy - sr + shift, cx + sr, cy + sr + shift],
                    start=start_ang,
                    end=end_ang,
                    fill=(56, 189, 248, sa),
                    width=2,
                )

        if st.click_pulse_until > now:
            c_prog = 1.0 - ((st.click_pulse_until - now) / 0.44)
            burst_rgb = (245, 158, 11) if is_right else (52, 211, 153)
            rings = 2 if st.click_count >= 2 else 1
            for r_i in range(rings):
                local_p = max(0.0, min(1.0, c_prog - r_i * 0.16))
                rr = 10 + int(local_p * 32)
                ra = max(0, int(240 * (1.0 - local_p)))
                draw.ellipse(
                    [cx - rr, cy - rr, cx + rr, cy + rr],
                    outline=(burst_rgb[0], burst_rgb[1], burst_rgb[2], ra),
                    width=2,
                )

        ret_r = 9 if st.hover_locked else 12
        draw.ellipse(
            [cx - ret_r, cy - ret_r, cx + ret_r, cy + ret_r],
            outline=(ring_rgb[0], ring_rgb[1], ring_rgb[2], 235),
            width=2,
        )
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=(248, 250, 252, 255))

        if alpha_mult < 0.999:
            r, g, b, a = base.split()
            a = a.point(lambda p: int(p * alpha_mult))
            base = Image.merge("RGBA", (r, g, b, a))

        return base

    def _run_loop(self) -> None:
        com_result = ole32.CoInitialize(None)
        if com_result < 0:
            logger.error("CoInitialize failed on the overlay worker thread: HRESULT 0x%08X", com_result)
            self._ready.set()
            return
        try:
            @WNDPROC
            def wndproc(hwnd, msg, wparam, lparam):
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            hud_hwnd = self._create_layered_hwnd("BlueyLoader3Hud", wndproc, HUD_W, HUD_H)
            spot_hwnd = self._create_layered_hwnd("BlueySpotlightCursor", wndproc, SPOT_SIZE, SPOT_SIZE)
            self._ready.set()

            msg = wintypes.MSG()
            hud_shown = False
            spot_shown = False

            while True:
                try:
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))

                    with self._lock:
                        st = _OverlayState(
                            cursor_visible=self._state.cursor_visible,
                            working=self._state.working,
                            hover_locked=self._state.hover_locked,
                            x=self._state.x,
                            y=self._state.y,
                            hint=self._state.hint,
                            active_goal=self._state.active_goal,
                            working_label=self._state.working_label,
                            working_since=self._state.working_since,
                            click_pulse_until=self._state.click_pulse_until,
                            click_button=self._state.click_button,
                            click_count=self._state.click_count,
                            scroll_pulse_until=self._state.scroll_pulse_until,
                            scroll_dir=self._state.scroll_dir,
                        )

                    now = time.monotonic()
                    screen_w = max(1, int(user32.GetSystemMetrics(0)))

                    inst_vx = st.x - self._prev_x
                    inst_vy = st.y - self._prev_y
                    self._vel_x = self._vel_x * 0.55 + inst_vx * 0.45
                    self._vel_y = self._vel_y * 0.55 + inst_vy * 0.45
                    self._prev_x = float(st.x)
                    self._prev_y = float(st.y)

                    target_hud = 1.0 if st.working else 0.0
                    self._hud_alpha += (target_hud - self._hud_alpha) * 0.30

                    if self._hud_alpha > 0.03:
                        hud_img = self._render_top_hud(st, now, self._hud_alpha)
                        dst_x = (screen_w - HUD_W) // 2 if self.corner == "top_center" else (screen_w - HUD_W - 14)
                        dst_y = 10 + int((1.0 - self._hud_alpha) * -16)
                        _push_rgba_to_layered_window(hud_hwnd, hud_img, dst_x, dst_y)
                        if not hud_shown:
                            user32.ShowWindow(hud_hwnd, SW_SHOWNOACTIVATE)
                            hud_shown = True
                    elif hud_shown:
                        user32.ShowWindow(hud_hwnd, SW_HIDE)
                        hud_shown = False

                    active_cursor = (
                        st.cursor_visible
                        or st.working
                        or st.click_pulse_until > now
                        or st.scroll_pulse_until > now
                    )
                    target_spot = 1.0 if active_cursor else 0.0
                    self._spot_alpha += (target_spot - self._spot_alpha) * 0.32

                    if self._spot_alpha > 0.03:
                        spot_img = self._render_spotlight_cursor(st, now, self._spot_alpha)
                        _push_rgba_to_layered_window(
                            spot_hwnd, spot_img, st.x - SPOT_HALF, st.y - SPOT_HALF
                        )
                        if not spot_shown:
                            user32.ShowWindow(spot_hwnd, SW_SHOWNOACTIVATE)
                            spot_shown = True
                    elif spot_shown:
                        user32.ShowWindow(spot_hwnd, SW_HIDE)
                        spot_shown = False
                except Exception:
                    logger.exception("Overlay render iteration failed; continuing.")

                time.sleep(0.016)
        except Exception:
            logger.exception("Overlay worker failed.")
            self._ready.set()
        finally:
            ole32.CoUninitialize()