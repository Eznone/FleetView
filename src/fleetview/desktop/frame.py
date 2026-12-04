"""FleetView's own window frame (operator request, 2026-12-02).

Under WSLg a Qt window on Wayland draws its own decoration: `bradient` by
default (a chunky frame) or `adwaita` (a tall white title bar). Neither suits
a dark app, so the window is frameless, and FleetView's header *is* the title
bar: drag it to move, double-click to maximise, slim controls at the right,
resize from any edge.

Moving and resizing go through `QWindow.startSystemMove` / `startSystemResize`,
which hand the gesture to the compositor. Window positions aren't visible to a
Wayland client, so the window can't move itself; asking the compositor is the
only approach that works there, and it behaves natively everywhere else too.

Everything you might want to tune lives in `TITLE_BAR`. Set
`FLEETVIEW_APP_FRAME=native` to get the system frame back.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import shiboken6

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QHBoxLayout, QToolButton, QWidget

from fleetview.desktop.model import COLOURS


@dataclass(frozen=True)
class TitleBarTheme:
    """The knobs for the custom frame. One place, on purpose."""

    height: int = 34
    button_width: int = 42
    resize_margin: int = 6
    button_colour: str = COLOURS["dim"]
    button_hover: str = COLOURS["panel2"]
    close_hover: str = COLOURS["dead"]
    border: str = COLOURS["line"]


TITLE_BAR = TitleBarTheme()


#: Logical pixels. Seen on the operator's screen (WSLg, 200% scaling, no
#: XCURSOR_SIZE): Qt's default cursor came out far too big, and its resize
#: arrows sat visibly off the line they grab, because a resize cursor is
#: centred on its hotspot and the scaled-up image drifts away from it.
DEFAULT_WSLG_CURSOR_SIZE = 16


def running_under_wslg(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get("WSL_DISTRO_NAME")) or os.path.isdir("/mnt/wslg")


def apply_cursor_size(environ: dict[str, str] | None = None) -> str | None:
    """Choose the cursor size before Qt starts (Qt reads XCURSOR_SIZE once).

    `FLEETVIEW_CURSOR_SIZE` wins. Otherwise an explicit `XCURSOR_SIZE` is
    left alone, and under WSLg with none set, a smaller default is used.
    Returns the size that was set, or None if nothing changed.
    """
    env = os.environ if environ is None else environ
    override = env.get("FLEETVIEW_CURSOR_SIZE", "").strip()
    if override.isdigit():
        env["XCURSOR_SIZE"] = override
        return override
    if env.get("XCURSOR_SIZE") or not running_under_wslg(env):
        return None
    env["XCURSOR_SIZE"] = str(DEFAULT_WSLG_CURSOR_SIZE)
    return env["XCURSOR_SIZE"]


def frame_mode(environ: dict[str, str] | None = None) -> str:
    """`custom` (default) or `native`."""
    env = os.environ if environ is None else environ
    return "native" if env.get("FLEETVIEW_APP_FRAME", "").strip().lower() == "native" else "custom"


def edges_at(x: float, y: float, width: float, height: float, margin: float) -> Qt.Edge:
    """Which window edges a point inside the window is close enough to grab."""
    edges = Qt.Edge(0)
    if x <= margin:
        edges |= Qt.Edge.LeftEdge
    elif x >= width - margin:
        edges |= Qt.Edge.RightEdge
    if y <= margin:
        edges |= Qt.Edge.TopEdge
    elif y >= height - margin:
        edges |= Qt.Edge.BottomEdge
    return edges


#: Edge(s) -> cursor kind in :mod:`fleetview.desktop.cursors`. FleetView draws
#: these itself: Qt's own resize cursors appear shifted right under WSLg.
_CURSORS = {
    Qt.Edge.LeftEdge: "h",
    Qt.Edge.RightEdge: "h",
    Qt.Edge.TopEdge: "v",
    Qt.Edge.BottomEdge: "v",
    Qt.Edge.LeftEdge | Qt.Edge.TopEdge: "fdiag",
    Qt.Edge.RightEdge | Qt.Edge.BottomEdge: "fdiag",
    Qt.Edge.RightEdge | Qt.Edge.TopEdge: "bdiag",
    Qt.Edge.LeftEdge | Qt.Edge.BottomEdge: "bdiag",
}


class WindowControls(QWidget):
    """Minimise, maximise/restore, close. Flat, in the app's palette."""

    def __init__(self, window: QWidget, theme: TitleBarTheme = TITLE_BAR) -> None:
        super().__init__()
        self._window = window
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.minimise = self._button("–", "Minimise", window.showMinimized, theme, theme.button_hover)
        self.maximise = self._button("□", "Maximise", self.toggle_maximised, theme, theme.button_hover)
        self.close = self._button("✕", "Close", window.close, theme, theme.close_hover)
        for b in (self.minimise, self.maximise, self.close):
            layout.addWidget(b)

    def _button(self, glyph, tip, action, theme, hover) -> QToolButton:
        b = QToolButton()
        b.setText(glyph)
        b.setToolTip(tip)
        b.setAutoRaise(True)
        b.setFixedSize(theme.button_width, theme.height)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setStyleSheet(
            f"QToolButton {{ border: none; color: {theme.button_colour}; font-size: 14px;"
            f" background: transparent; }}"
            f"QToolButton:hover {{ background: {hover}; color: {COLOURS['text']}; }}"
        )
        b.clicked.connect(action)
        return b

    def toggle_maximised(self) -> None:
        if self._window.isMaximized():
            self._window.showNormal()
        else:
            self._window.showMaximized()

    def sync(self) -> None:
        """Show restore (❐) when maximised, maximise (□) otherwise."""
        maximised = self._window.isMaximized()
        self.maximise.setText("❐" if maximised else "□")
        self.maximise.setToolTip("Restore" if maximised else "Maximise")


class EdgeResizer(QObject):
    """Resize a frameless window from its edges.

    Installed on the application, because the edges are covered by child
    widgets (the fleet list, the timeline) that would otherwise swallow the
    mouse before the window ever saw it. Positions are mapped into the
    window's own coordinates: on Wayland, global coordinates are not a thing
    a client can rely on.
    """

    def __init__(self, window: QWidget, theme: TitleBarTheme = TITLE_BAR) -> None:
        super().__init__(window)
        self._window = window
        self._margin = theme.resize_margin
        self._cursor_set = False

    def eventFilter(self, obj, event) -> bool:
        if not shiboken6.isValid(self._window):
            return False
        kind = event.type()
        if kind not in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress,
                        QEvent.Type.HoverMove):
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self._window:
            return False
        if self._window.isMaximized() or self._window.isFullScreen():
            self._clear_cursor()
            return False
        local = obj.mapTo(self._window, event.position().toPoint()) \
            if obj is not self._window else event.position().toPoint()
        edges = edges_at(local.x(), local.y(), self._window.width(), self._window.height(),
                         self._margin)
        if kind == QEvent.Type.MouseButtonPress:
            if edges and event.button() == Qt.MouseButton.LeftButton:
                handle = self._window.windowHandle()
                if handle is not None and handle.startSystemResize(edges):
                    return True
            return False
        if edges:
            kind = _CURSORS.get(edges)
            if kind is not None:
                from fleetview.desktop.cursors import make_cursor  # imports this module

                cursor = make_cursor(kind)
                if self._cursor_set:
                    QGuiApplication.changeOverrideCursor(cursor)
                else:
                    QGuiApplication.setOverrideCursor(cursor)
                    self._cursor_set = True
        else:
            self._clear_cursor()
        return False

    def _clear_cursor(self) -> None:
        if self._cursor_set:
            QGuiApplication.restoreOverrideCursor()
            self._cursor_set = False


def start_move(widget: QWidget) -> bool:
    handle = widget.window().windowHandle()
    return bool(handle is not None and handle.startSystemMove())


__all__ = ["TITLE_BAR", "EdgeResizer", "TitleBarTheme", "WindowControls",
           "edges_at", "frame_mode", "start_move"]
