"""Tray/window icon rendering tests (offscreen Qt, like the GUI suite)."""

from __future__ import annotations

from collections import Counter

from PySide6.QtGui import QImage, QPixmap

from openoctopus_client import icons
from openoctopus_client.gui.app import TrayState
from openoctopus_client.gui.tray_icon import app_window_icon, tray_state_icon


def _opaque_rgb(image: QImage, step: int = 4) -> list[tuple[int, int, int]]:
    colors: list[tuple[int, int, int]] = []
    for y in range(0, image.height(), step):
        for x in range(0, image.width(), step):
            color = image.pixelColor(x, y)
            if color.alphaF() >= 0.5:
                colors.append((color.red(), color.green(), color.blue()))
    return colors


def _body_color() -> tuple[int, int, int]:
    """The dominant opaque colour of the octopus master (the teal body)."""
    mark = QPixmap()
    assert mark.loadFromData(icons.mark_png_bytes(), "PNG")
    counts = Counter(_opaque_rgb(mark.toImage()))
    return counts.most_common(1)[0][0]


def _near(color: tuple[int, int, int], expected: tuple[int, int, int], tolerance: int = 32) -> bool:
    return all(abs(actual - target) <= tolerance for actual, target in zip(color, expected))


def test_every_state_renders_a_full_size_tray_icon(qapp: object) -> None:
    for state in TrayState:
        icon = tray_state_icon(state, size=32)
        pixmap = icon.pixmap(32, 32)
        assert not pixmap.isNull()
        assert pixmap.width() == 32
        assert pixmap.height() == 32


def test_tray_icon_body_is_the_octopus_mark(qapp: object) -> None:
    body = _body_color()
    image = tray_state_icon(TrayState.ONLINE, size=64).pixmap(64, 64).toImage()
    colors = _opaque_rgb(image, step=2)
    assert any(_near(color, body) for color in colors), "the octopus body colour is missing"


def test_tray_dot_reports_the_state_colour_bottom_right(qapp: object) -> None:
    for state in TrayState:
        expected = icons.STATUS_DOT_RGB[state.value]
        image = tray_state_icon(state, size=64).pixmap(64, 64).toImage()
        corner = [
            image.pixelColor(x, y)
            for y in range(38, 64)
            for x in range(38, 64)
        ]
        assert any(
            pixel.alphaF() >= 0.5
            and _near((pixel.red(), pixel.green(), pixel.blue()), expected, tolerance=24)
            for pixel in corner
        ), f"{state.value}: status dot missing bottom-right"


def test_tray_dot_does_not_leak_into_the_top_left(qapp: object) -> None:
    # The dot lives in the bottom-right corner only; the opposite corner stays
    # free of the coloured ring so the mark keeps its identity.
    expected = icons.STATUS_DOT_RGB[TrayState.ONLINE.value]
    image = tray_state_icon(TrayState.ONLINE, size=64).pixmap(64, 64).toImage()
    leaked = False
    for y in range(0, 26):
        for x in range(0, 26):
            pixel = image.pixelColor(x, y)
            if pixel.alphaF() >= 0.5 and _near(
                (pixel.red(), pixel.green(), pixel.blue()), expected, tolerance=24
            ):
                leaked = True
    assert not leaked


def test_window_icon_loads_the_octopus_mark(qapp: object) -> None:
    icon = app_window_icon()
    pixmap = icon.pixmap(64, 64)
    assert not pixmap.isNull()
    colors = _opaque_rgb(pixmap.toImage(), step=2)
    assert any(_near(color, _body_color()) for color in colors)
