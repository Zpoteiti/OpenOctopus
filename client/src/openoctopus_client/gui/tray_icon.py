"""Qt rendering of the bundled brand assets: tray icon and window icon.

The tray keeps the octopus mark as its body and overlays a small status dot in
the bottom-right corner: a solid state-coloured disc ringed in white so it
separates cleanly from the teal body on light or dark tray backgrounds.  The
old geometric "O" disc is gone; the octopus is the identity everywhere.

Asset bytes come from :mod:`openoctopus_client.icons` (pure, Qt-free), so the
same loading path serves source checkouts, installed distributions, and
frozen ``_MEIPASS`` bundles.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from openoctopus_client import icons

if TYPE_CHECKING:
    from openoctopus_client.gui.app import TrayState

#: Status-dot geometry as fractions of the icon size.
_DOT_DIAMETER_RATIO = 0.36
_DOT_RING_RATIO = 0.07
_DOT_INSET_RATIO = 0.06

_DOT_RING_RGB = (255, 255, 255)


def _scaled_mark(target: int) -> QPixmap:
    """The octopus master scaled to ``target`` pixels, preserving padding."""
    mark = QPixmap()
    mark.loadFromData(icons.mark_png_bytes(), "PNG")
    if mark.isNull():
        return mark
    scaled = QPixmap(target, target)
    scaled.fill(Qt.GlobalColor.transparent)
    painter = QPainter(scaled)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawPixmap(
        QRectF(0, 0, target, target),
        mark,
        QRectF(0, 0, mark.width(), mark.height()),
    )
    painter.end()
    return scaled


def tray_state_icon(state: TrayState, *, size: int = 32) -> QIcon:
    """Octopus mark plus the connection-state status dot for the tray."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    mark = _scaled_mark(size)
    if not mark.isNull():
        painter.drawPixmap(0, 0, mark)

    red, green, blue = icons.STATUS_DOT_RGB[state.value]
    diameter = max(6.0, _DOT_DIAMETER_RATIO * size)
    ring = max(1.0, _DOT_RING_RATIO * size)
    inset = max(1.0, _DOT_INSET_RATIO * size)
    outer_radius = diameter / 2.0 + ring
    center = size - outer_radius - inset
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(*_DOT_RING_RGB))
    painter.drawEllipse(
        QRectF(center - outer_radius, center - outer_radius, 2 * outer_radius, 2 * outer_radius)
    )
    painter.setBrush(QColor(red, green, blue))
    painter.drawEllipse(
        QRectF(center - diameter / 2, center - diameter / 2, diameter, diameter)
    )
    painter.end()
    return QIcon(pixmap)


def app_window_icon() -> QIcon:
    """The octopus mark as the application/window icon."""
    pixmap = QPixmap()
    pixmap.loadFromData(icons.mark_png_bytes(), "PNG")
    return QIcon(pixmap)
