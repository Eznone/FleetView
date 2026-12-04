"""The canvas (Phase 4 slice C): agents as nodes, delegation and messages as edges.

Drawn with `QGraphicsView`. The layout and edge geometry come from
:mod:`fleetview.desktop.model`, so the rules (who sits above whom, how
opposite edges fan apart) are tested without drawing anything.
"""

from __future__ import annotations

import math
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
)

from fleetview.desktop import model
from fleetview.desktop.cursors import make_cursor
from fleetview.desktop.model import COLOURS, NODE_H, NODE_W


class NodeItem(QGraphicsItem):
    def __init__(self, agent: dict[str, Any], on_click) -> None:
        super().__init__()
        self.agent = agent
        self.selected = False
        self._on_click = on_click
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(model.style_for(agent).hint)

    @property
    def agent_id(self) -> str:
        return self.agent["agentId"]

    def boundingRect(self) -> QRectF:
        return QRectF(-2, -2, NODE_W + 4, NODE_H + 4)

    def paint(self, painter: QPainter, _option, _widget=None) -> None:
        style = model.style_for(self.agent)
        ended = bool(self.agent.get("terminated"))
        colour = QColor(COLOURS["dim"] if ended else style.colour)
        rect = QRectF(0, 0, NODE_W, NODE_H)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = QColor(style.colour) if self.selected else QColor(COLOURS["line"])
        painter.setPen(QPen(border, 2.5 if self.selected else 1.2))
        painter.setBrush(QBrush(QColor(COLOURS["panel"])))
        painter.drawRoundedRect(rect, 10, 10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(colour))
        painter.drawRoundedRect(QRectF(0, 0, 5, NODE_H), 2, 2)

        painter.setPen(QColor(COLOURS["dim"] if ended else COLOURS["text"]))
        title = QFont()
        title.setBold(True)
        title.setPointSize(11)
        painter.setFont(title)
        painter.drawText(QRectF(16, 8, NODE_W - 24, 22), Qt.AlignmentFlag.AlignVCenter,
                         self.agent_id)
        body = QFont()
        body.setPointSize(9)
        painter.setFont(body)
        painter.setBrush(QBrush(colour))
        painter.drawEllipse(QPointF(21, 43), 4, 4)
        painter.setPen(colour)
        label = style.label + (f" · {self.agent['currentTool']}" if self.agent.get("currentTool") else "")
        painter.drawText(QRectF(32, 33, NODE_W - 40, 20), Qt.AlignmentFlag.AlignVCenter, label)
        painter.setPen(QColor(COLOURS["dim"]))
        meta = f"{self.agent.get('provider') or '?'}"
        if self.agent.get("terminalAttached"):
            meta += "  ▮ pane"
        meta += f"   {self.agent.get('eventCount', 0)} ev"
        painter.drawText(QRectF(16, 56, NODE_W - 24, 20), Qt.AlignmentFlag.AlignVCenter, meta)

    def mousePressEvent(self, event) -> None:
        self._on_click(self.agent_id)
        event.accept()


def edge_path(start: QPointF, end: QPointF, bend: float) -> tuple[QPainterPath, QPointF, float]:
    """A quadratic curve from start to end, bowed `bend` px to the left of the
    direction of travel. Returns the path, its midpoint (for the label), and
    the angle of arrival (for the arrowhead)."""
    dx, dy = end.x() - start.x(), end.y() - start.y()
    length = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / length, dx / length          # left-hand normal
    mid = QPointF((start.x() + end.x()) / 2, (start.y() + end.y()) / 2)
    control = QPointF(mid.x() + nx * bend * 2, mid.y() + ny * bend * 2)
    path = QPainterPath(start)
    path.quadTo(control, end)
    label_at = path.pointAtPercent(0.5)
    angle = math.atan2(end.y() - control.y(), end.x() - control.x())
    return path, label_at, angle


class FleetCanvas(QGraphicsView):
    agentSelected = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setBackgroundBrush(QBrush(QColor(COLOURS["bg"])))
        # Panning is done here rather than with ScrollHandDrag: that mode
        # swaps in Qt's own hand cursors, which appear shifted right under
        # WSLg. The idle cursor stays the arrow (accurate), and FleetView's
        # own "move" cursor shows while panning.
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self._pan_from = None
        self.nodes: dict[str, NodeItem] = {}
        self.edge_labels: dict[str, QGraphicsSimpleTextItem] = {}
        self.edge_paths: dict[str, QGraphicsPathItem] = {}
        self._selected: str | None = None
        self._fingerprint: Any = None

    # --- MainWindow's centre-widget interface --------------------------------

    def apply_snapshot(self, snapshot: dict[str, Any]) -> None:
        # Redrawing costs little at fleet sizes the cap allows (3, a handful
        # with overrides), so the scene is rebuilt rather than diffed.
        scene = self.scene()
        scene.clear()
        self.nodes.clear()
        self.edge_labels.clear()
        self.edge_paths.clear()
        positions = model.layout(snapshot)
        for a in snapshot.get("agents", []):
            item = NodeItem(a, self._clicked)
            item.selected = a["agentId"] == self._selected
            x, y = positions.get(a["agentId"], (0.0, 0.0))
            item.setPos(x, y)
            item.setZValue(2)
            scene.addItem(item)
            self.nodes[a["agentId"]] = item

        bends = model.edge_bends(snapshot.get("edges", []))
        for e in snapshot.get("edges", []):
            src, dst = self.nodes.get(e.get("source")), self.nodes.get(e.get("target"))
            if src is None or dst is None:
                continue
            self._draw_edge(e, src, dst, bends.get(e["id"], 0.0),
                            model.edge_is_blocking(e, snapshot))

        fingerprint = tuple(sorted(positions.items()))
        if fingerprint != self._fingerprint:
            # Refit only when the layout changed, so a state update doesn't
            # throw away the operator's own pan.
            self._fingerprint = fingerprint
            scene.setSceneRect(scene.itemsBoundingRect().adjusted(-60, -60, 60, 60))
            self._fit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        """Fill the view, but never blow a small fleet up past 1.4x: three
        nodes stretched across a wide monitor read worse, not better."""
        rect = self.scene().sceneRect()
        if rect.isEmpty():
            return
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
        scale = self.transform().m11()
        if scale > 1.4:
            self.resetTransform()
            self.scale(1.4, 1.4)
            self.centerOn(rect.center())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.itemAt(event.position().toPoint()) is None:
            self._pan_from = event.position()
            self.viewport().setCursor(make_cursor("move"))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._pan_from is not None:
            delta = event.position() - self._pan_from
            self._pan_from = event.position()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - round(delta.x()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - round(delta.y()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._pan_from is not None and event.button() == Qt.MouseButton.LeftButton:
            self._pan_from = None
            self.viewport().unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def select(self, agent_id: str | None) -> None:
        self._selected = agent_id
        for node_id, node in self.nodes.items():
            node.selected = node_id == agent_id
            node.update()

    # --- internals ------------------------------------------------------------

    def _clicked(self, agent_id: str) -> None:
        self.select(agent_id)
        self.agentSelected.emit(agent_id)

    def _draw_edge(self, edge, src: NodeItem, dst: NodeItem, bend: float, blocking: bool) -> None:
        a = src.pos() + QPointF(NODE_W / 2, NODE_H / 2)
        b = dst.pos() + QPointF(NODE_W / 2, NODE_H / 2)
        # Fanned edges also leave and arrive at different points, so a pair
        # reads as two arrows rather than one loop.
        dx, dy = b.x() - a.x(), b.y() - a.y()
        length = math.hypot(dx, dy) or 1.0
        shift = QPointF(-dy / length * bend * 0.7, dx / length * bend * 0.7)
        start = _exit_point(a, a + shift, b - a)
        end = _exit_point(b, b + shift, a - b)
        path, label_at, angle = edge_path(start, end, bend)

        colour = QColor(COLOURS["blocked"] if blocking else COLOURS["dim"])
        pen = QPen(colour, 2.0 if blocking else 1.4)
        if edge.get("state") == "closed":
            pen.setStyle(Qt.PenStyle.DashLine)
        item = QGraphicsPathItem(path)
        item.setPen(pen)
        item.setZValue(1)
        self.scene().addItem(item)
        self.edge_paths[edge["id"]] = item

        head = QPolygonF([
            end,
            QPointF(end.x() - 10 * math.cos(angle - 0.4), end.y() - 10 * math.sin(angle - 0.4)),
            QPointF(end.x() - 10 * math.cos(angle + 0.4), end.y() - 10 * math.sin(angle + 0.4)),
        ])
        arrow = self.scene().addPolygon(head, QPen(colour), QBrush(colour))
        arrow.setZValue(1)

        label = QGraphicsSimpleTextItem(edge.get("orchestration", "send_message"))
        label.setBrush(QBrush(colour if blocking else QColor(COLOURS["text"])))
        f = QFont()
        f.setPointSize(8)
        label.setFont(f)
        r = label.boundingRect()
        label.setPos(label_at.x() - r.width() / 2, label_at.y() - r.height() / 2)
        label.setZValue(3)
        back = self.scene().addRect(label.sceneBoundingRect().adjusted(-4, -2, 4, 2),
                                    QPen(Qt.PenStyle.NoPen), QBrush(QColor(COLOURS["panel2"])))
        back.setZValue(2.5)
        self.scene().addItem(label)
        self.edge_labels[edge["id"]] = label


def _exit_point(centre: QPointF, origin: QPointF, direction: QPointF) -> QPointF:
    """Where a ray from `origin` (inside the node centred at `centre`) along
    `direction` leaves that node's box. Clipping against the *node's* box,
    not one centred on the offset origin, is what keeps a fanned edge
    touching its node, with its arrowhead outside it."""
    hx, hy = NODE_W / 2, NODE_H / 2
    ox, oy = origin.x() - centre.x(), origin.y() - centre.y()
    ox, oy = max(-hx + 1, min(hx - 1, ox)), max(-hy + 1, min(hy - 1, oy))
    dx, dy = direction.x(), direction.y()
    ts = []
    if dx:
        ts.append(((hx if dx > 0 else -hx) - ox) / dx)
    if dy:
        ts.append(((hy if dy > 0 else -hy) - oy) / dy)
    t = min(t for t in ts if t >= 0) if ts else 0.0
    return QPointF(centre.x() + ox + dx * t, centre.y() + oy + dy * t)


def _clip(centre: QPointF, toward: QPointF) -> QPointF:
    """Where the line from a node's centre toward another point leaves the node's box."""
    dx, dy = toward.x() - centre.x(), toward.y() - centre.y()
    if dx == 0 and dy == 0:
        return centre
    sx = (NODE_W / 2) / abs(dx) if dx else math.inf
    sy = (NODE_H / 2) / abs(dy) if dy else math.inf
    s = min(sx, sy)
    return QPointF(centre.x() + dx * s, centre.y() + dy * s)
