"""The FleetView window (Phase 4 slice B): header, fleet list, inspector, timeline.

Same layout as the browser UI, minus the browser: fleet list left, canvas
centre (:mod:`fleetview.desktop.canvas`), inspector right, event timeline along
the bottom. Everything
displayed comes from the daemon's redacted read surface, delivered by
:class:`fleetview.desktop.link.DaemonLink`.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

from PySide6.QtCore import QEvent, Qt, Slot
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from fleetview.desktop import model
from fleetview.desktop.canvas import FleetCanvas
from fleetview.desktop.cursors import make_cursor
from fleetview.desktop.frame import TITLE_BAR, EdgeResizer, WindowControls, frame_mode, start_move
from fleetview.desktop.model import COLOURS

#: How many events the timeline keeps on screen. The durable copy is SQLite.
TIMELINE_DEPTH = 400
#: Width of the draggable divider between panes, in logical pixels.
SPLITTER_HANDLE = 5

STYLESHEET = f"""
QWidget {{ background: {COLOURS['bg']}; color: {COLOURS['text']}; font-size: 13px; }}
QSplitter::handle {{ background: {COLOURS['line']}; }}
QSplitter::handle:hover {{ background: {COLOURS['dim']}; }}
QListWidget, QTableWidget, QPlainTextEdit, QTabWidget::pane, QGraphicsView {{
    background: {COLOURS['panel']}; border: none; }}
QHeaderView::section {{ background: {COLOURS['panel2']}; color: {COLOURS['dim']};
    border: none; padding: 4px; }}
QTabBar::tab {{ background: {COLOURS['panel']}; color: {COLOURS['dim']}; padding: 6px 14px; }}
QTabBar::tab:selected {{ color: {COLOURS['text']}; border-bottom: 2px solid {COLOURS['busy']}; }}
QProgressBar {{ background: {COLOURS['panel2']}; border: none; height: 8px; }}
QProgressBar::chunk {{ background: {COLOURS['busy']}; }}
QProgressBar[over="true"]::chunk {{ background: {COLOURS['fault']}; }}
QLabel#dim {{ color: {COLOURS['dim']}; }}
QListWidget::item {{ padding: 7px 8px; border-bottom: 1px solid {COLOURS['line']}; }}
QListWidget::item:selected {{ background: {COLOURS['panel2']}; }}
"""


class Header(QWidget):
    """§8.5 requirement 5: the scale the operator is running at, always visible.

    With the custom frame it is also the title bar: drag it to move the window,
    double-click to maximise, and the window controls sit at its right end.
    """

    def __init__(self, controls: QWidget | None = None) -> None:
        super().__init__()
        self.controls = controls
        layout = QHBoxLayout(self)
        if controls is not None:
            self.setFixedHeight(TITLE_BAR.height)
            layout.setContentsMargins(12, 0, 0, 0)
        else:
            layout.setContentsMargins(14, 8, 14, 8)
        brand = QLabel("FleetView")
        brand.setStyleSheet("font-weight: 700; font-size: 15px;")
        self.count = QLabel("0")
        self.count.setStyleSheet("font-weight: 700; font-size: 15px;")
        self.banner = QLabel("agents running against your own subscription")
        self.meter = QProgressBar()
        self.meter.setRange(0, 1000)
        self.meter.setTextVisible(False)
        self.meter.setFixedWidth(180)
        self.cap = QLabel("cap 3")
        self.cap.setObjectName("dim")
        self.ribbon = QLabel("demo data")
        self.limited = QLabel()
        self.needs = QLabel()
        self.conn = QLabel("connecting")
        for w in (brand, self.count, self.banner, self.meter, self.cap):
            layout.addWidget(w)
        layout.addStretch(1)
        for w in (self.ribbon, self.limited, self.needs, self.conn):
            layout.addWidget(w)
        if controls is not None:
            layout.addSpacing(10)
            layout.addWidget(controls)
        self.ribbon.hide()
        self.limited.hide()
        self.needs.hide()

    def mousePressEvent(self, event) -> None:
        if self.controls is not None and event.button() == Qt.MouseButton.LeftButton:
            if start_move(self):
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if self.controls is not None and event.button() == Qt.MouseButton.LeftButton:
            self.controls.toggle_maximised()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def show_summary(self, s: model.HeaderSummary) -> None:
        self.count.setText(str(s.live))
        self.banner.setText(s.banner.split(" ", 1)[1])
        self.meter.setValue(max(int(s.load * 1000), 40))
        self.meter.setProperty("over", "true" if s.over else "false")
        self.meter.style().unpolish(self.meter)
        self.meter.style().polish(self.meter)
        self.cap.setText(s.cap_label)
        self.cap.setStyleSheet(f"color: {COLOURS['fault']};" if s.over else "")
        self.ribbon.setVisible(s.synthetic)
        self.limited.setVisible(s.limited > 0)
        self.limited.setText(f"● {s.limited} rate limited")
        self.limited.setToolTip("Parked until the window resets. Never retried through.")
        self.limited.setStyleSheet(f"color: {COLOURS['fault']};")
        self.needs.setVisible(s.needs_human > 0)
        self.needs.setText(f"● {s.needs_human} need you")
        self.needs.setStyleSheet(f"color: {COLOURS['urgent']}; font-weight: 600;")

    def show_connection(self, state: str) -> None:
        colour = {"live": COLOURS["busy"], "offline": COLOURS["dead"]}.get(state, COLOURS["dim"])
        self.conn.setText(state)
        self.conn.setStyleSheet(f"color: {colour};")


class Inspector(QTabWidget):
    def __init__(self) -> None:
        super().__init__()
        self.title = QLabel("Select an agent")
        self.title.setStyleSheet("font-weight: 700; font-size: 14px; padding: 6px 0;")
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setObjectName("dim")
        detail = QWidget()
        outer = QVBoxLayout(detail)
        outer.addWidget(self.title)
        outer.addWidget(self.hint)
        self.form = QFormLayout()
        outer.addLayout(self.form)
        outer.addStretch(1)
        self.raw = QPlainTextEdit()
        self.raw.setReadOnly(True)
        self.raw.setFont(QFont("monospace"))
        self.addTab(detail, "detail")
        self.addTab(self.raw, "raw")

    def show_agent(self, agent: dict[str, Any] | None) -> None:
        while self.form.rowCount():
            self.form.removeRow(0)
        if agent is None:
            self.title.setText("Select an agent")
            self.hint.clear()
            return
        style = model.style_for(agent)
        self.title.setText(agent.get("agentId", ""))
        self.hint.setText(style.hint)
        self.hint.setVisible(bool(style.hint))
        for key, value in model.detail_rows(agent):
            label = QLabel(value)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            if key == "state":
                label.setStyleSheet(f"color: {style.colour}; font-weight: 600;")
            name = QLabel(key)
            name.setObjectName("dim")
            self.form.addRow(name, label)

    def show_raw(self, value: Any) -> None:
        """The raw-payload drawer (§5.1): the full JSON, already redacted."""
        self.raw.setPlainText(json.dumps(value, indent=2, ensure_ascii=False))


class MainWindow(QMainWindow):
    def __init__(self, *, centre: QWidget | None = None) -> None:
        super().__init__()
        self.setWindowTitle("FleetView")
        self.resize(1400, 860)
        self.setStyleSheet(STYLESHEET)
        self.custom_frame = frame_mode() == "custom"
        self.controls = None
        if self.custom_frame:
            # No system decoration at all: the header below is the title bar.
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
            self.controls = WindowControls(self)
            # Installed on the application in showEvent and removed in
            # hideEvent: an app-wide filter that outlived its window was
            # still being called while that window was torn down, which
            # segfaulted (found by the desktop tests, which open and close
            # many windows in one process).
            self._resizer = EdgeResizer(self)
        self._snapshot: dict[str, Any] = {"agents": [], "edges": [], "maxConcurrentAgents": 0}
        self._events: deque[dict[str, Any]] = deque(maxlen=TIMELINE_DEPTH)
        self._selected: str | None = None

        self.header = Header(self.controls)
        self.fleet = QListWidget()
        self.fleet.currentItemChanged.connect(self._on_select)
        self.inspector = Inspector()
        self.centre = centre if centre is not None else FleetCanvas()
        if hasattr(self.centre, "agentSelected"):
            self.centre.agentSelected.connect(self.select)

        self.timeline = QTableWidget(0, 4)
        self.timeline.setHorizontalHeaderLabels(["time", "agent", "event", "detail"])
        self.timeline.verticalHeader().hide()
        self.timeline.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.timeline.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.timeline.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for col, width in enumerate((80, 120, 260)):
            self.timeline.setColumnWidth(col, width)
        self.timeline.cellClicked.connect(self._on_event_clicked)

        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(self.fleet)
        top.addWidget(self.centre)
        top.addWidget(self.inspector)
        top.setSizes([240, 760, 380])
        body = QSplitter(Qt.Orientation.Vertical)
        body.addWidget(top)
        body.addWidget(self.timeline)
        body.setSizes([620, 220])
        # After both splitters are filled: a divider only exists once there
        # are panes on both sides of it (a first version set these too early
        # and missed the one above the timeline).
        for splitter in (top, body):
            # Each divider is exactly the strip you can grab: panes draw no
            # border of their own beside it, and it lightens under the mouse.
            splitter.setHandleWidth(SPLITTER_HANDLE)
            # FleetView's own divider cursors: Qt's appear shifted right
            # under WSLg (see desktop/cursors.py).
            kind = "h" if splitter.orientation() == Qt.Orientation.Horizontal else "v"
            for i in range(1, splitter.count()):
                splitter.handle(i).setCursor(make_cursor(kind))

        root = QWidget()
        root.setObjectName("root")
        if self.custom_frame:
            # A hairline edge, since a frameless window has no border of its own.
            root.setStyleSheet(f"#root {{ border: 1px solid {TITLE_BAR.border}; }}")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.header)
        layout.addWidget(body, 1)
        self.setCentralWidget(root)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        resizer = getattr(self, "_resizer", None)
        app = QApplication.instance()
        if resizer is not None and app is not None:
            app.installEventFilter(resizer)

    def hideEvent(self, event) -> None:
        resizer = getattr(self, "_resizer", None)
        app = QApplication.instance()
        if resizer is not None and app is not None:
            app.removeEventFilter(resizer)
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        # getattr: Qt calls this during construction (setStyleSheet fires a
        # StyleChange) before `controls` exists.
        controls = getattr(self, "controls", None)
        if controls is not None and event.type() == QEvent.Type.WindowStateChange:
            controls.sync()

    # --- slots, fed by DaemonLink ------------------------------------------

    @Slot(dict)
    def apply_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._snapshot = snapshot
        self.header.show_summary(model.header_summary(snapshot))
        self._render_fleet()
        self.inspector.show_agent(self.agent(self._selected))
        if hasattr(self.centre, "apply_snapshot"):
            self.centre.apply_snapshot(snapshot)

    @Slot(dict)
    def apply_event(self, event: dict[str, Any]) -> None:
        self._events.append(event)
        self._prepend_row(event)

    @Slot(list)
    def apply_history(self, events: list[dict[str, Any]]) -> None:
        self._events.clear()
        self.timeline.setRowCount(0)
        for event in sorted(events, key=lambda e: e.get("timestamp", "")):
            self.apply_event(event)

    @Slot(str)
    def apply_connection(self, state: str) -> None:
        self.header.show_connection(state)

    # --- helpers ------------------------------------------------------------

    def agent(self, agent_id: str | None) -> dict[str, Any] | None:
        return next((a for a in self._snapshot.get("agents", [])
                     if a.get("agentId") == agent_id), None)

    def select(self, agent_id: str) -> None:
        for i in range(self.fleet.count()):
            if self.fleet.item(i).data(Qt.ItemDataRole.UserRole) == agent_id:
                self.fleet.setCurrentRow(i)
                return

    def _render_fleet(self) -> None:
        self.fleet.blockSignals(True)
        self.fleet.clear()
        for a in model.sorted_agents(self._snapshot):
            style = model.style_for(a)
            sub = a.get("provider") or "?"
            if a.get("terminalAttached"):
                sub += " · pane"
            item = QListWidgetItem(f"{a['agentId']}    ● {style.label}\n{sub}")
            item.setData(Qt.ItemDataRole.UserRole, a["agentId"])
            item.setForeground(QColor(style.colour if not a.get("terminated") else COLOURS["dim"]))
            item.setToolTip(style.hint)
            self.fleet.addItem(item)
            if a["agentId"] == self._selected:
                self.fleet.setCurrentItem(item)
        self.fleet.blockSignals(False)

    def _prepend_row(self, event: dict[str, Any]) -> None:
        self.timeline.insertRow(0)
        for col, text in enumerate(model.event_row(event)):
            cell = QTableWidgetItem(text)
            cell.setData(Qt.ItemDataRole.UserRole, event.get("id"))
            self.timeline.setItem(0, col, cell)
        while self.timeline.rowCount() > TIMELINE_DEPTH:
            self.timeline.removeRow(self.timeline.rowCount() - 1)

    @Slot()
    def _on_select(self, current: QListWidgetItem | None, _previous=None) -> None:
        self._selected = current.data(Qt.ItemDataRole.UserRole) if current else None
        agent = self.agent(self._selected)
        self.inspector.show_agent(agent)
        if agent is not None:
            self.inspector.show_raw(agent)
        if hasattr(self.centre, "select"):
            self.centre.select(self._selected)

    @Slot(int, int)
    def _on_event_clicked(self, row: int, _col: int) -> None:
        event_id = self.timeline.item(row, 0).data(Qt.ItemDataRole.UserRole)
        event = next((e for e in self._events if e.get("id") == event_id), None)
        if event is not None:
            self.inspector.show_raw(event)
            self.inspector.setCurrentIndex(1)
