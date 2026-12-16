import ctypes
import math
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter, ImageFont


user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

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


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t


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
    for i in range(24, 0, -1):
        t = i / 24
        radius = int(half * 0.90 * t)
        alpha = int(max_alpha * ((1.0 - t) ** 2.1))
        if alpha > 0 and radius > 0:
            draw.ellipse(
                [half - radius, half - radius, half + radius, half + radius],
                fill=(rgb[0], rgb[1], rgb[2], alpha),
            )
    return img.filter(ImageFilter.GaussianBlur(radius=6))


def _push_rgba_to_layered_window(hwnd: int, img: Image.Image, dst_x: int, dst_y: int) -> None:
    """Uploads a 32-bit premultiplied ARGB Pillow image directly to a Win32 layered window."""
    w, h = img.size
    rgb = img.convert("RGBA")
    r, g, b, a = rgb.split()
    bgra_bytes = Image.merge("RGBA", (b, g, r, a)).tobytes()

    hdc_screen = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)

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
    if not hbitmap:
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)
        return

    ctypes.memmove(bits, bgra_bytes, len(bgra_bytes))
    old_bmp = gdi32.SelectObject(hdc_mem, hbitmap)

    pt_dst = POINT(int(dst_x), int(dst_y))
    sz = SIZE(w, h)
    pt_src = POINT(0, 0)
    blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

    user32.UpdateLayeredWindow(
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
    working_label: str = ""
    working_since: float = 0.0
    click_pulse_until: float = 0.0
    click_button: str = "left"
    click_count: int = 1
    scroll_pulse_until: float = 0.0
    scroll_dir: int = 0


class BlueyWindowsOverlay:
    """
    Per-pixel alpha-blended, click-through Windows HUD:
    1. A Dynamic-Island-style pill at the top-right or top-center.
    2. An anti-aliased glowing cyan cursor halo with click shockwave.
    """

    def __init__(self, corner: str = "top_right") -> None:
        self.corner = corner
        self._state = _OverlayState()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._font_title = _load_font(11, bold=True)
        self._font_sub = _load_font(11, bold=False)
        self._font_timer = _load_font(11, bold=True)
        self._spot_cyan = _build_subtle_spotlight(SPOT_SIZE, (56, 189, 248), 42)
        self._spot_slate = _build_subtle_spotlight(SPOT_SIZE, (148, 163, 184), 38)
        self._spot_amber = _build_subtle_spotlight(SPOT_SIZE, (245, 158, 11), 48)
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
                self._state.working_label = self._humanize_label(label)
            else:
                self._state.working_label = ""
                self._state.cursor_visible = False
                self._state.hover_locked = False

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
            return "Moving cursor to target..."
        for prefix in ("Supervisor -> Vision:", "Supervisor:", "Bluey:"):
            if clean.startswith(prefix):
                clean = clean[len(prefix):].strip()
        return clean[:40]

    @staticmethod
    def _render_loader3_spinner(now: float, out_size: int = 28) -> Image.Image:
        scale = 2
        size = out_size * scale
        cx = size / 2.0
        cy = size * 0.40
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        blade_count = 8
        phase = (now * 1.35) % 1.0
        active_head = phase * blade_count
        angle_offset = phase * (2.0 * math.pi)
        orbit_radius = size * 0.23
        cube_half = size * 0.075

        for index in range(blade_count):
            angle = (2.0 * math.pi * index / blade_count) - (math.pi / 2.0) + angle_offset * 0.15
            distance = ((active_head - index) % blade_count) / blade_count
            intensity = max(0.18, (1.0 - distance) ** 1.65)
            alpha = int(255 * (0.45 + intensity * 0.55))
            base_color = (
                int(56 + (248 - 56) * intensity),
                int(189 + (250 - 189) * intensity),
                int(248 + (252 - 248) * intensity),
            )
            x = cx + math.cos(angle) * orbit_radius
            y = cy + math.sin(angle) * orbit_radius * 0.62
            top = (x, y - cube_half)
            left = (x - cube_half, y - cube_half * 0.5)
            center = (x, y)
            right = (x + cube_half, y - cube_half * 0.5)
            bottom = (x, y + cube_half)
            left_bottom = (x - cube_half, y + cube_half * 0.5)
            right_bottom = (x + cube_half, y + cube_half * 0.5)

            def shade(factor: float) -> tuple[int, int, int, int]:
                return (
                    min(255, int(base_color[0] * factor)),
                    min(255, int(base_color[1] * factor)),
                    min(255, int(base_color[2] * factor)),
                    alpha,
                )

            draw.polygon([top, right, center, left], fill=shade(1.0))
            draw.polygon([left, center, bottom, left_bottom], fill=shade(0.55))
            draw.polygon([center, right, right_bottom, bottom], fill=shade(0.76))
            edge = (*base_color, alpha)
            draw.line([top, right, center, left, top], fill=edge, width=1)
            draw.line([left, left_bottom, bottom, right_bottom, right], fill=edge, width=1)

        ground_top = size * 0.66
        ground_bottom = size * 0.90
        ground_left = size * 0.24
        ground_right = size * 0.76
        ground_color = (56, 189, 248, 175)
        draw.polygon(
            [
                (cx, ground_top),
                (ground_right, ground_bottom),
                (ground_left, ground_bottom),
            ],
            fill=(8, 47, 73, 80),
            outline=ground_color,
        )
        draw.line(
            [(ground_left + 2, ground_bottom - 1), (ground_right - 2, ground_bottom - 1)],
            fill=(125, 211, 252, 220),
            width=1,
        )
        ground_glow_y = ground_bottom - size * 0.035
        draw.ellipse(
            [cx - size * 0.11, ground_glow_y - 1, cx + size * 0.11, ground_glow_y + 1],
            fill=(56, 189, 248, 220),
        )

        return img.resize((out_size, out_size), resample=_LANCZOS)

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

    def _render_top_hud(self, st: _OverlayState, now: float, alpha_mult: float) -> Image.Image:
        pad = 10
        box_w = HUD_W - pad * 2
        box_h = HUD_H - pad * 2
        x1, y1 = pad, pad
        x2, y2 = pad + box_w, pad + box_h
        shadow = Image.new("RGBA", (HUD_W, HUD_H), (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow)
        shadow_draw.rounded_rectangle(
            [x1, y1 + 2, x2, y2 + 4],
            radius=16,
            fill=(2, 6, 23, 150),
        )
        canvas = shadow.filter(ImageFilter.GaussianBlur(radius=5))
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            [x1, y1, x2, y2],
            radius=16,
            fill=(11, 16, 28, 244),
            outline=(51, 65, 85, 230),
            width=1,
        )

        spinner = self._render_loader3_spinner(now, out_size=32)
        canvas.alpha_composite(spinner, (x1 + 14, y1 + (box_h - 28) // 2))

        elapsed = max(0.0, now - st.working_since) if st.working_since else 0.0
        status_text = st.working_label or self._humanize_label(st.hint)

        draw.text(
            (x1 + 52, y1 + 9),
            "BLUEY WORKING",
            fill=(56, 189, 248, 255),
            font=self._font_title,
        )
        draw.text(
            (x1 + 52, y1 + 26),
            status_text,
            fill=(226, 232, 240, 245),
            font=self._font_sub,
        )

        timer = f"{elapsed:.1f}s"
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
        draw.text(
            (bx1 + 8, by1 + 4),
            timer,
            fill=(148, 163, 184, 255),
            font=self._font_timer,
        )

        if alpha_mult < 0.999:
            r, g, b, a = canvas.split()
            a = a.point(lambda p: int(p * alpha_mult))
            canvas = Image.merge("RGBA", (r, g, b, a))

        return canvas

    def _render_spotlight_cursor(
        self, st: _OverlayState, now: float, alpha_mult: float
    ) -> Image.Image:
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
                    dot_alpha = int(130 * ((1.0 - dist / max_r) ** 1.7))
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
            start_ang, end_ang = ((215, 325) if st.scroll_dir >= 0 else (35, 145))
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
        @WNDPROC
        def wndproc(hwnd, msg, wparam, lparam):
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        hud_hwnd = self._create_layered_hwnd("BlueyLoader3Hud", wndproc, HUD_W, HUD_H)
        spot_hwnd = self._create_layered_hwnd(
            "BlueySpotlightCursor", wndproc, SPOT_SIZE, SPOT_SIZE
        )
        self._ready.set()

        msg = wintypes.MSG()
        hud_shown = False
        spot_shown = False

        while True:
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

            target_alpha = 1.0 if st.working else 0.0
            self._hud_alpha += (target_alpha - self._hud_alpha) * 0.28

            if self._hud_alpha > 0.03:
                hud_img = self._render_top_hud(st, now, self._hud_alpha)
                if self.corner == "top_center":
                    dst_x = (screen_w - HUD_W) // 2
                else:
                    dst_x = screen_w - HUD_W - 14
                slide_offset = int((1.0 - self._hud_alpha) * -18)
                dst_y = 10 + slide_offset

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

            time.sleep(0.016)
