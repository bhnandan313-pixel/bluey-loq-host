import ctypes
from ctypes import wintypes
import sys

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QPoint,
    QPropertyAnimation,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPolygon
from PySide6.QtWidgets import QApplication, QWidget

from screen_and_input import HostSafetyState

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000

if sys.platform == "win32":
    _user32 = ctypes.windll.user32
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    _user32.SetWindowLongW.restype = ctypes.c_long


class GhostPointerOverlay(QWidget):
    """Non-focus-stealing, click-through screen overlay for visual pointing."""

    move_requested = Signal(float, float, str)
    hide_requested = Signal()

    def __init__(self, safety_state: HostSafetyState | None = None):
        super().__init__()
        self.safety_state = safety_state or HostSafetyState()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        screen = QApplication.primaryScreen().geometry()
        self.setGeometry(screen)

        self.cursor_pos = QPoint(screen.width() // 2, screen.height() // 2)
        self.hint_text = ""
        self.visible_pointer = False

        self.anim = QPropertyAnimation(self, b"pointerPos")
        self.anim.setDuration(380)
        self.anim.setEasingCurve(QEasingCurve.Type.OutBack)

        self.move_requested.connect(self._on_move_requested)
        self.hide_requested.connect(self._on_hide_requested)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if sys.platform == "win32":
            hwnd = wintypes.HWND(int(self.winId()))
            style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            _user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE,
            )

    def _on_move_requested(self, norm_x: float, norm_y: float, hint: str) -> None:
        if self.safety_state.frozen:
            return
        clamped_x = max(0.0, min(1.0, norm_x))
        clamped_y = max(0.0, min(1.0, norm_y))
        target_x = int(clamped_x * max(1, self.width() - 1))
        target_y = int(clamped_y * max(1, self.height() - 1))

        self.hint_text = hint
        self.visible_pointer = True
        self.anim.stop()
        self.anim.setStartValue(self.cursor_pos)
        self.anim.setEndValue(QPoint(target_x, target_y))
        self.anim.start()

    def _on_hide_requested(self) -> None:
        self.anim.stop()
        self.visible_pointer = False
        self.update()

    def request_move(self, x: float, y: float, hint: str) -> bool:
        if self.safety_state.frozen:
            return False
        self.move_requested.emit(x, y, hint)
        return True

    def hide_pointer(self) -> None:
        self.hide_requested.emit()

    def set_frozen(self, frozen: bool) -> None:
        self.safety_state.set_frozen(frozen)
        if frozen:
            self.hide_pointer()

    @property
    def frozen(self) -> bool:
        return self.safety_state.frozen

    def get_pointer_pos(self) -> QPoint:
        return self.cursor_pos

    def set_pointer_pos(self, pos: QPoint) -> None:
        self.cursor_pos = pos
        self.update()

    pointerPos = Property(QPoint, get_pointer_pos, set_pointer_pos)

    def paintEvent(self, _) -> None:
        if not self.visible_pointer:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        x, y = self.cursor_pos.x(), self.cursor_pos.y()
        arrow = QPolygon(
            [
                QPoint(x, y),
                QPoint(x, y + 26),
                QPoint(x + 7, y + 20),
                QPoint(x + 18, y + 20),
            ]
        )
        painter.setBrush(QColor("#2979FF"))
        painter.setPen(QColor("#FFFFFF"))
        painter.drawPolygon(arrow)

        if self.hint_text:
            painter.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
            metrics = painter.fontMetrics()
            box_w = min(metrics.horizontalAdvance(self.hint_text) + 20, max(60, self.width() - 24))
            box_x = max(12, min(x + 22, self.width() - box_w - 12))
            box_y = max(12, min(y + 10, self.height() - 40))

            painter.setBrush(QColor(15, 23, 42, 235))
            painter.setPen(QColor("#38BDF8"))
            painter.drawRoundedRect(box_x, box_y, box_w, 28, 8, 8)

            painter.setPen(QColor("#F8FAFC"))
            elided = metrics.elidedText(self.hint_text, Qt.TextElideMode.ElideRight, box_w - 16)
            painter.drawText(box_x + 10, box_y + 18, elided)