"""FleetView's own drag and resize cursors, with a hotspot fix for WSLg.

**The bug (seen on the operator's screen, 2026-12-02):** under WSLg at 200%
scaling, the arrow cursor and buttons were accurate, but every resize and
drag cursor appeared shifted to the right of where it actually acted. A
cursor image carries a *hotspot*, the pixel that marks the true pointer
position. The arrow's hotspot is its tip, (0, 0). A resize cursor's is its
centre. The compositor reads the hotspot at the wrong scale (dividing by the
device pixel ratio), so the image is placed too far right and down by
`hotspot × (1 − 1/dpr)`. At (0, 0) that is nothing, which is why the arrow
looked fine.

**The fix:** draw these cursors here and pass a hotspot multiplied by the
same factor, so after the compositor divides it the image lands where it
should. The canvas is made large enough to hold the multiplied hotspot.
Outside WSLg, or at 100% scaling, the factor is 1 and nothing is corrected.
`FLEETVIEW_CURSOR_HOTSPOT_SCALE` overrides the factor if a screen needs
fine-tuning.
"""

from __future__ import annotations

import math
import os

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap

from fleetview.desktop.frame import DEFAULT_WSLG_CURSOR_SIZE, running_under_wslg

#: Each kind is a set of arrow directions, in degrees (0 = right, 90 = down).
KINDS: dict[str, tuple[float, ...]] = {
    "h": (0, 180),             # left/right edge, vertical divider
    "v": (90, 270),            # top/bottom edge, horizontal divider
    "fdiag": (45, 225),        # top-left / bottom-right corner
    "bdiag": (135, 315),       # top-right / bottom-left corner
    "move": (0, 90, 180, 270),  # panning the canvas
}

_cache: dict[tuple[str, float, float, int], QCursor] = {}


def cursor_size(environ: dict[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    for key in ("FLEETVIEW_CURSOR_SIZE", "XCURSOR_SIZE"):
        value = env.get(key, "").strip()
        if value.isdigit() and int(value) > 0:
            return int(value)
    return DEFAULT_WSLG_CURSOR_SIZE


def hotspot_factor(dpr: float, platform: str, environ: dict[str, str] | None = None) -> float:
    """How much to multiply hotspots by. 1 means no correction."""
    env = os.environ if environ is None else environ
    override = env.get("FLEETVIEW_CURSOR_HOTSPOT_SCALE", "").strip()
    if override:
        try:
            return max(float(override), 0.1)
        except ValueError:
            pass
    if running_under_wslg(env) and platform.startswith("wayland") and dpr > 1.0:
        return dpr
    return 1.0


def _arrow(path: QPainterPath, centre: QPointF, angle_deg: float, length: float, head: float) -> None:
    a = math.radians(angle_deg)
    tip = QPointF(centre.x() + math.cos(a) * length, centre.y() + math.sin(a) * length)
    path.moveTo(centre)
    path.lineTo(tip)
    for side in (-1, 1):
        b = a + math.pi - side * 0.55
        path.moveTo(tip)
        path.lineTo(tip.x() + math.cos(b) * head, tip.y() + math.sin(b) * head)


def make_cursor(kind: str, *, dpr: float | None = None, factor: float | None = None,
                size: int | None = None) -> QCursor:
    app = QGuiApplication.instance()
    if dpr is None:
        screen = app.primaryScreen() if app else None
        dpr = screen.devicePixelRatio() if screen else 1.0
    if factor is None:
        factor = hotspot_factor(dpr, app.platformName() if app else "")
    size = size or cursor_size()
    key = (kind, dpr, factor, size)
    if key in _cache:
        return _cache[key]

    centre = size / 2.0
    hot = centre * factor
    side = math.ceil(hot + centre + 2)  # room for the corrected hotspot
    pixmap = QPixmap(math.ceil(side * dpr), math.ceil(side * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)

    path = QPainterPath()
    for angle in KINDS[kind]:
        _arrow(path, QPointF(centre, centre), angle, size * 0.42, size * 0.22)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    for colour, width in (("#ffffff", size * 0.22), ("#000000", size * 0.10)):
        pen = QPen(QColor(colour), width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPath(path)
    painter.end()

    cursor = QCursor(pixmap, round(hot), round(hot))
    _cache[key] = cursor
    return cursor
