import ctypes
from PySide6.QtCore import Qt, QPropertyAnimation, QPoint, QEasingCurve, Signal
from PySide6.QtGui import QPainter, QColor, QPolygon, QFont
from PySide6.QtWidgets import QApplication, QWidget

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000


class GhostPointerOverlay(QWidget):
    # Thread-safe signal emitted by the asyncio WebSocket thread
    move_requested = Signal(float, float, str)
    hide_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        screen = QApplication.primaryScreen().geometry()
        self.setGeometry(screen)

        self.cursor_pos = QPoint(screen.width() // 2, screen.height() // 2)
        self.hint_text = ""
        self.visible_pointer = False

        self.anim = QPropertyAnimation(self, b"pointerPos")
        self.anim.setDuration(420)
        self.anim.setEasingCurve(QEasingCurve.Type.OutBack)

        self.move_requested.connect(self._on_move_requested)
        self.hide_requested.connect(self._on_hide_requested)

    def showEvent(self, event):
        super().showEvent(event)
        hwnd = int(self.winId())
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE,
        )

    def _on_move_requested(self, norm_x: float, norm_y: float, hint: str):
        clamped_x = max(0.0, min(1.0, norm_x))
        clamped_y = max(0.0, min(1.0, norm_y))
        target_x = int(clamped_x * self.width())
        target_y = int(clamped_y * self.height())

        self.hint_text = hint
        self.visible_pointer = True
        self.anim.stop()
        self.anim.setStartValue(self.cursor_pos)
        self.anim.setEndValue(QPoint(target_x, target_y))
        self.anim.start()

    def _on_hide_requested(self):
        self.visible_pointer = False
        self.update()

    def get_pointer_pos(self) -> QPoint:
        return self.cursor_pos

    def set_pointer_pos(self, pos: QPoint):
        self.cursor_pos = pos
        self.update()

    pointerPos = property(get_pointer_pos, set_pointer_pos)

    def paintEvent(self, event):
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
            box_w = metrics.horizontalAdvance(self.hint_text) + 20
            box_x = min(x + 22, self.width() - box_w - 12)
            box_y = min(y + 10, self.height() - 40)

            painter.setBrush(QColor(15, 23, 42, 235))
            painter.setPen(QColor("#38BDF8"))
            painter.drawRoundedRect(box_x, box_y, box_w, 28, 8, 8)

            painter.setPen(QColor("#F8FAFC"))
            painter.drawText(box_x + 10, box_y + 18, self.hint_text)