"""Transparent click-through dynamic guidance bounding-box overlay for Arisu 2.0."""

from __future__ import annotations

import contextlib
import ctypes
import time
from ctypes import wintypes

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QApplication, QWidget

from arisu_cua.display.monitors import enumerate_monitors, find_monitor_for_point

_user32 = ctypes.WinDLL("user32", use_last_error=True)

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

WM_NCHITTEST = 0x0084
HTTRANSPARENT = -1


class ArisuAnnotationOverlay(QWidget):
    """Click-through Moonlit Sapphire target bounding box + pill badge with auto-fade."""

    PAD_X = 10
    PAD_TOP = 30
    PAD_BOTTOM = 10

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._styles_applied: bool = False
        self._label: str = ""
        self._accent: QColor = QColor("#63B3FF")
        self._box_rect: QRectF = QRectF(self.PAD_X, self.PAD_TOP, 80.0, 32.0)
        self._expires_at: float = 0.0
        self._opacity_factor: float = 1.0

        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(33)
        self._fade_timer.timeout.connect(self._tick)

    def apply_win32_styles(self) -> None:
        if self._styles_applied:
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        _user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

        ex_style = _user32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE)
        ex_style |= (
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        )
        _user32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, ex_style)
        _user32.SetWindowPos(
            wintypes.HWND(hwnd),
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        with contextlib.suppress(Exception):
            _user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE)
        self._styles_applied = True

    def nativeEvent(self, eventType: bytes, message: int) -> tuple[bool, int]:
        if bytes(eventType) == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_NCHITTEST:
                return True, HTTRANSPARENT
        return super().nativeEvent(eventType, message)

    def _physical_rect_to_logical(
        self, bbox_px: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int]:
        x1, y1, x2, y2 = (int(v) for v in bbox_px)
        w_px = max(x2 - x1, 24)
        h_px = max(y2 - y1, 20)
        cx = x1 + w_px // 2
        cy = y1 + h_px // 2
        with contextlib.suppress(Exception):
            monitors = enumerate_monitors()
            mon = find_monitor_for_point(monitors, cx, cy)
            if mon is not None:
                app = QApplication.instance()
                if app is not None:
                    for screen in app.screens():
                        if screen.name() == mon.device:
                            dpr = max(float(screen.devicePixelRatio()), 0.5)
                            geo = screen.geometry()
                            lx = geo.x() + round((x1 - mon.left) / dpr)
                            ly = geo.y() + round((y1 - mon.top) / dpr)
                            return lx, ly, max(24, round(w_px / dpr)), max(20, round(h_px / dpr))
                scale = max(float(mon.scale_pct) / 100.0, 0.5)
                return (
                    round(x1 / scale),
                    round(y1 / scale),
                    max(24, round(w_px / scale)),
                    max(20, round(h_px / scale)),
                )
        return x1, y1, w_px, h_px

    def show_annotation(
        self,
        bbox_px: tuple[int, int, int, int],
        *,
        label: str = "",
        accent: str = "#63B3FF",
        ttl_ms: int = 1100,
        show_window: bool = True,
    ) -> None:
        lx, ly, lw, lh = self._physical_rect_to_logical(bbox_px)
        self._label = (label or "").strip()[:36]
        color = QColor(accent or "#63B3FF")
        self._accent = color if color.isValid() else QColor("#63B3FF")

        win_w = max(lw + self.PAD_X * 2, 132 if self._label else lw + self.PAD_X * 2)
        win_h = lh + self.PAD_TOP + self.PAD_BOTTOM
        self._box_rect = QRectF(self.PAD_X, self.PAD_TOP, float(lw), float(lh))
        self.setFixedSize(win_w, win_h)
        self.move(lx - self.PAD_X, ly - self.PAD_TOP)

        self._expires_at = time.monotonic() + (max(int(ttl_ms), 200) / 1000.0)
        self._opacity_factor = 1.0
        if show_window:
            self.createWinId()
            self.apply_win32_styles()
            self.show()
        self._fade_timer.start()
        self.update()

    def clear_annotation(self) -> None:
        self._fade_timer.stop()
        self._expires_at = 0.0
        self.hide()

    def _tick(self) -> None:
        remaining = self._expires_at - time.monotonic()
        if remaining <= 0:
            self.clear_annotation()
            return
        self._opacity_factor = min(1.0, remaining / 0.25) if remaining < 0.25 else 1.0
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        alpha_scale = max(0.0, min(1.0, self._opacity_factor))

        fill = QColor(self._accent)
        fill.setAlpha(round(28 * alpha_scale))
        border = QColor(self._accent)
        border.setAlpha(round(235 * alpha_scale))

        painter.setBrush(fill)
        painter.setPen(QPen(border, 2.0))
        painter.drawRoundedRect(self._box_rect, 8.0, 8.0)

        if self._label:
            pill_bg = QColor("#0F172A")
            pill_bg.setAlpha(round(230 * alpha_scale))
            pill_text = QColor("#F8FAFC")
            pill_text.setAlpha(round(245 * alpha_scale))

            font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
            painter.setFont(font)
            fm = painter.fontMetrics()
            text_w = fm.horizontalAdvance(self._label)
            pill_w = min(self.width() - 4, text_w + 16)
            pill_rect = QRectF(self._box_rect.left(), 4.0, float(pill_w), 21.0)
            painter.setBrush(pill_bg)
            painter.setPen(QPen(border, 1.2))
            painter.drawRoundedRect(pill_rect, 6.0, 6.0)
            painter.setPen(pill_text)
            painter.drawText(
                pill_rect.adjusted(6.0, 0.0, -6.0, 0.0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                self._label,
            )
        painter.end()
