"""The desktop app (Phase 4 slice B), headless.

Qt runs with the `offscreen` platform, so no display is needed and nothing
appears on the operator's screen. The model is tested without Qt. The window
is fed wire JSON exactly as the link delivers it. The link itself is tested
against a real daemon over its Unix socket, with the TCP UI off.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from fleetview.desktop import model  # noqa: E402
from fleetview.desktop.link import DaemonLink  # noqa: E402
from fleetview.desktop.window import MainWindow  # noqa: E402
from fleetview.hook.shim import post_json  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def widgets(qapp):
    """Make widgets through this, never bare.

    Every widget a test creates is closed and destroyed *through Qt*
    (`deleteLater` plus flushing deferred deletes) when the test ends. Left to
    Python, the signal connections between a window and its canvas form
    reference cycles, so the garbage collector destroyed them at some random
    later moment, possibly in the middle of Qt handling another test's events.
    That is the likeliest cause of a rare segfault seen twice in ~95 runs.
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    made = []

    def make(factory, *args, **kwargs):
        widget = factory(*args, **kwargs)
        made.append(widget)
        return widget

    yield make
    for widget in reversed(made):
        with __import__("contextlib").suppress(RuntimeError):
            widget.close()
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def pump(qapp, predicate, timeout=5.0):
    """Process Qt events until `predicate()` holds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


def agent(agent_id, state="idle", **fields):
    return {"agentId": agent_id, "state": state, "provider": "claude", "eventCount": 3,
            "subagentCount": 0, "terminated": False, **fields}


SNAPSHOT = {
    "runId": "r", "maxConcurrentAgents": 3, "capOverride": None, "edges": [],
    "agents": [agent("w1", "running", currentTool="Bash", terminalAttached=True),
               agent("brain"), agent("w2", "waiting_on_human",
                                     lastMessage="Claude needs your permission")],
}


# --- the model, no Qt ---------------------------------------------------------


def test_the_palette_matches_the_browser_ui():
    assert model.STATUS["waiting_on_human"].colour == "#f0663f"
    assert model.STATUS["waiting_on_inbox"].severity == "fault"
    assert model.STATUS["waiting_on_workspace_trust"].severity == "setup"
    assert model.STATUS["rate_limited"].label == "rate limited"


def test_what_needs_the_operator_sorts_first_and_ended_agents_last():
    snap = {"agents": [agent("a"), agent("b", "waiting_on_human"),
                       agent("c", "running"), agent("d", "waiting_on_human", terminated=True)]}
    assert [a["agentId"] for a in model.sorted_agents(snap)] == ["b", "c", "a", "d"]


@pytest.mark.parametrize("live,override,label", [
    (2, None, "cap 3"),
    (4, {"limit": 4}, "cap 3 · over by 1, acknowledged"),
    (4, None, "cap 3 · over, no recorded override"),
])
def test_the_header_states_the_scale_and_the_cap(live, override, label):
    snap = {"maxConcurrentAgents": 3, "capOverride": override,
            "agents": [agent(f"a{i}") for i in range(live)]}
    s = model.header_summary(snap)
    assert s.cap_label == label and s.live == live
    assert s.banner.endswith("running against your own subscription")


def test_event_rows_summarise_messages_and_tools():
    row = model.event_row({"timestamp": "2026-12-02T10:00:00+00:00", "agentId": "w1",
                           "eventType": "message.inter_agent.delivered",
                           "payload": {"from": "w1", "to": "brain",
                                       "orchestration": "send_message", "via": "pull"}})
    assert row[1:] == ("w1", "message.inter_agent.delivered",
                       "w1 → brain (send_message) via pull")
    assert model.event_row({"eventType": "tool.execution.requested",
                            "payload": {"tool_name": "Bash"}})[3] == "Bash"


# --- the window, fed wire JSON -------------------------------------------------


def test_the_window_shows_the_header_fleet_and_inspector(widgets, qapp):
    window = widgets(MainWindow)
    window.apply_snapshot(SNAPSHOT)
    assert window.header.count.text() == "3"
    assert window.header.cap.text() == "cap 3"
    assert window.header.needs.isVisibleTo(window) and "1 need you" in window.header.needs.text()

    order = [window.fleet.item(i).data(Qt.ItemDataRole.UserRole) for i in range(window.fleet.count())]
    assert order == ["w2", "w1", "brain"], "needs-you first"
    assert "· pane" in window.fleet.item(1).text()

    window.select("w1")
    rows = {window.inspector.form.itemAt(i * 2).widget().text():
            window.inspector.form.itemAt(i * 2 + 1).widget().text()
            for i in range(window.inspector.form.rowCount())}
    assert rows["state"] == "running" and rows["tool"] == "Bash" and rows["pane"] == "captured"
    assert '"agentId": "w1"' in window.inspector.raw.toPlainText()
    window.close()


def test_the_selection_survives_a_new_snapshot(widgets, qapp):
    window = widgets(MainWindow)
    window.apply_snapshot(SNAPSHOT)
    window.select("brain")
    window.apply_snapshot(SNAPSHOT)
    assert window.fleet.currentItem().data(Qt.ItemDataRole.UserRole) == "brain"
    window.close()


def test_the_timeline_is_newest_first_and_a_click_opens_the_raw_payload(widgets, qapp):
    window = widgets(MainWindow)
    window.apply_history([
        {"id": "e1", "timestamp": "2026-12-02T10:00:00+00:00", "agentId": "w1",
         "eventType": "agent.lifecycle.ready", "payload": {}},
        {"id": "e2", "timestamp": "2026-12-02T10:00:01+00:00", "agentId": "w1",
         "eventType": "tool.execution.requested", "payload": {"tool_name": "Bash"},
         "providerMetadata": {"raw": {"tool_input": {"command": "[REDACTED:openai_key]"}}}},
    ])
    assert window.timeline.item(0, 2).text() == "tool.execution.requested"
    window._on_event_clicked(0, 0)
    assert window.inspector.currentIndex() == 1
    assert "[REDACTED:openai_key]" in window.inspector.raw.toPlainText()
    window.close()


# --- the link, against a real daemon over the Unix socket ---------------------------


@pytest.fixture
def daemon(tmp_path):
    env = {**os.environ, "FLEETVIEW_HOME": str(tmp_path), "FLEETVIEW_UI": "0",
           "FLEETVIEW_TRUST_WATCH": "0"}
    process = subprocess.Popen([sys.executable, "-m", "fleetview.cli", "daemon"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sock = tmp_path / "daemon.sock"
    deadline = time.monotonic() + 20
    while not sock.exists():
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    yield sock
    process.terminate()
    process.wait(timeout=10)


def test_the_link_streams_the_live_fleet_into_the_window(widgets, qapp, daemon):
    window = widgets(MainWindow)
    link = DaemonLink(daemon)
    states = []
    link.snapshot.connect(window.apply_snapshot)
    link.event.connect(window.apply_event)
    link.history.connect(window.apply_history)
    link.connection.connect(states.append)
    link.start()
    try:
        pump(qapp, lambda: "live" in states)
        post_json({"agentId": "w1", "provider": "claude",
                   "hook": {"hook_event_name": "SessionStart"}}, str(daemon))
        pump(qapp, lambda: window.fleet.count() == 1)
        pump(qapp, lambda: window.timeline.rowCount() >= 1)
        assert window.fleet.item(0).data(Qt.ItemDataRole.UserRole) == "w1"
        assert window.header.count.text() == "1"
    finally:
        link.stop()
    assert link.isFinished(), "stop() must end the thread"
    window.close()


def test_with_no_daemon_the_link_says_offline_and_keeps_the_app_alive(qapp, tmp_path):
    link = DaemonLink(tmp_path / "nothing.sock")
    states = []
    link.connection.connect(states.append)
    link.start()
    try:
        pump(qapp, lambda: "offline" in states, timeout=3)
    finally:
        link.stop()
    assert link.isFinished()


# --- the canvas (slice C) ---------------------------------------------------------

DELEGATION = {
    "maxConcurrentAgents": 3, "capOverride": None,
    "agents": [agent("brain"), agent("w1")],
    "edges": [
        {"id": "brain->w1:assign", "source": "brain", "target": "w1",
         "orchestration": "assign", "state": "closed"},
        {"id": "w1->brain:send_message", "source": "w1", "target": "brain",
         "orchestration": "send_message", "state": "closed"},
    ],
}


def test_whoever_assigns_sits_above_whoever_was_assigned():
    positions = model.layout(DELEGATION)
    assert positions["brain"][1] < positions["w1"][1], "the reply edge must not pull w1 up"


def test_layering_survives_a_delegation_cycle():
    snap = {"agents": [agent("a"), agent("b")],
            "edges": [{"id": "1", "source": "a", "target": "b", "orchestration": "assign"},
                      {"id": "2", "source": "b", "target": "a", "orchestration": "assign"}]}
    assert set(model.layer_of(snap)) == {"a", "b"}  # terminates, no recursion error


def test_a_lone_edge_is_straight():
    assert model.edge_bends([{"id": "e", "source": "a", "target": "b"}]) == {"e": 0.0}


def test_opposite_edges_have_separate_visible_labels(widgets, qapp):
    """F24, from the gate 3a screenshot: brain→w1 (assign) and w1→brain
    (send_message) were drawn on one line and one label hid the other."""
    from fleetview.desktop.canvas import FleetCanvas

    canvas = widgets(FleetCanvas)
    canvas.apply_snapshot(DELEGATION)
    assign = canvas.edge_labels["brain->w1:assign"].sceneBoundingRect()
    reply = canvas.edge_labels["w1->brain:send_message"].sceneBoundingRect()
    assert not assign.intersects(reply), "the labels overlap: one hides the other"
    assert canvas.edge_labels["brain->w1:assign"].text() == "assign"
    # Closed edges are dashed, as in the browser UI.
    assert canvas.edge_paths["brain->w1:assign"].pen().style() == Qt.PenStyle.DashLine


def test_a_blocking_edge_is_drawn_amber(widgets, qapp):
    from fleetview.desktop.canvas import FleetCanvas

    snap = {"agents": [agent("brain", "waiting_on_subagent", blockingDependencyIds=["w1"]),
                       agent("w1", "running")],
            "edges": [{"id": "h", "source": "brain", "target": "w1",
                       "orchestration": "handoff", "state": "open"}]}
    canvas = widgets(FleetCanvas)
    canvas.apply_snapshot(snap)
    assert canvas.edge_paths["h"].pen().color().name() == model.COLOURS["blocked"]


def test_clicking_a_node_selects_the_agent_in_the_window(widgets, qapp):
    window = widgets(MainWindow)
    window.apply_snapshot(DELEGATION)
    window.centre._clicked("w1")
    assert window.fleet.currentItem().data(Qt.ItemDataRole.UserRole) == "w1"
    assert window.inspector.title.text() == "w1"
    assert window.centre.nodes["w1"].selected and not window.centre.nodes["brain"].selected
    window.close()


def test_fanned_edges_touch_their_nodes(widgets, qapp):
    """The first fan fix clipped against a box centred on the offset point,
    so the curves stopped short of the nodes and lost their arrowheads."""
    from fleetview.desktop.canvas import FleetCanvas

    canvas = widgets(FleetCanvas)
    canvas.apply_snapshot(DELEGATION)
    for edge_id, (src, dst) in {"brain->w1:assign": ("brain", "w1"),
                                "w1->brain:send_message": ("w1", "brain")}.items():
        path = canvas.edge_paths[edge_id].path()
        start, end = path.pointAtPercent(0.0), path.pointAtPercent(1.0)
        for point, node in ((start, src), (end, dst)):
            box = canvas.nodes[node].sceneBoundingRect()
            assert box.adjusted(-1.5, -1.5, 1.5, 1.5).contains(point), (edge_id, node, point)
            assert not box.adjusted(4, 4, -4, -4).contains(point), "ends inside the node"


# --- the custom frame (operator request: no system title bar) -------------------


def test_edges_are_detected_only_near_the_border():
    from fleetview.desktop.frame import edges_at

    E = Qt.Edge
    assert edges_at(3, 300, 1000, 800, 6) == E.LeftEdge
    assert edges_at(997, 300, 1000, 800, 6) == E.RightEdge
    assert edges_at(500, 2, 1000, 800, 6) == E.TopEdge
    assert edges_at(500, 797, 1000, 800, 6) == E.BottomEdge
    assert edges_at(2, 2, 1000, 800, 6) == E.LeftEdge | E.TopEdge
    assert edges_at(998, 798, 1000, 800, 6) == E.RightEdge | E.BottomEdge
    assert edges_at(500, 400, 1000, 800, 6) == E(0)


def test_the_frame_mode_defaults_to_custom():
    from fleetview.desktop.frame import frame_mode

    assert frame_mode({}) == "custom"
    assert frame_mode({"FLEETVIEW_APP_FRAME": "native"}) == "native"
    assert frame_mode({"FLEETVIEW_APP_FRAME": "anything"}) == "custom"


def test_the_custom_frame_is_frameless_with_its_own_thin_title_bar(widgets, qapp, monkeypatch):
    from fleetview.desktop.frame import TITLE_BAR

    monkeypatch.delenv("FLEETVIEW_APP_FRAME", raising=False)
    window = widgets(MainWindow)
    assert window.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert window.header.controls is window.controls
    assert window.header.height() == TITLE_BAR.height
    window.show()
    window.controls.maximise.click()
    pump(qapp, lambda: window.isMaximized())
    assert window.controls.maximise.text() == "❐"
    window.controls.maximise.click()
    pump(qapp, lambda: not window.isMaximized())
    window.controls.close.click()
    pump(qapp, lambda: not window.isVisible())


def test_the_native_frame_is_still_available(widgets, qapp, monkeypatch):
    monkeypatch.setenv("FLEETVIEW_APP_FRAME", "native")
    window = widgets(MainWindow)
    assert not window.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert window.controls is None and window.header.controls is None
    window.close()


def test_opening_and_closing_many_custom_windows_does_not_crash(widgets, qapp, monkeypatch):
    """Regression: an app-wide edge filter that outlived its window was
    called during that window's teardown and segfaulted the process."""
    import gc

    monkeypatch.delenv("FLEETVIEW_APP_FRAME", raising=False)
    from PySide6.QtCore import QCoreApplication, QEvent

    for _ in range(15):
        w = MainWindow()
        w.show()
        qapp.processEvents()
        w.close()
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        del w
        gc.collect()
        qapp.processEvents()
    survivor = widgets(MainWindow)
    survivor.show()
    survivor.apply_snapshot(SNAPSHOT)
    qapp.processEvents()
    survivor.close()


# --- `fleetview app` starts and stops its own daemon -----------------------------


def test_start_and_stop_a_daemon_for_an_empty_home(tmp_path):
    from fleetview.config import Settings
    from fleetview.desktop.app import daemon_is_up, start_daemon, stop_daemon

    settings = Settings(home=tmp_path)
    assert not daemon_is_up(settings)
    process = start_daemon(settings)
    try:
        assert daemon_is_up(settings)
        assert (tmp_path / "daemon.log").exists()
    finally:
        stop_daemon(process)
    assert process.returncode is not None
    assert not settings.socket_path.exists(), "a clean SIGTERM removes the socket"


def test_the_app_starts_a_daemon_and_stops_it_on_close(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer

    from fleetview.config import Settings
    from fleetview.desktop.app import daemon_is_up, main

    monkeypatch.setenv("FLEETVIEW_APP_FRAME", "native")
    seen = {}

    def check_then_quit():
        seen["up"] = daemon_is_up(Settings(home=tmp_path))
        qapp.quit()

    QTimer.singleShot(1500, check_then_quit)
    assert main([], home=tmp_path) == 0
    assert seen["up"], "the daemon was not running while the window was open"
    assert not daemon_is_up(Settings(home=tmp_path)), "the app left its daemon running"


def test_the_app_leaves_an_existing_daemon_running(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer

    from fleetview.config import Settings
    from fleetview.desktop.app import daemon_is_up, main, start_daemon, stop_daemon

    monkeypatch.setenv("FLEETVIEW_APP_FRAME", "native")
    settings = Settings(home=tmp_path)
    mine = start_daemon(settings)
    try:
        QTimer.singleShot(800, qapp.quit)
        assert main([], home=tmp_path) == 0
        assert daemon_is_up(settings), "the app stopped a daemon it did not start"
    finally:
        stop_daemon(mine)


# --- cursor size and dividers (operator feedback: cursor far too big, and off the line) ---


def test_under_wslg_a_smaller_cursor_is_chosen_before_qt_starts():
    from fleetview.desktop.frame import DEFAULT_WSLG_CURSOR_SIZE, apply_cursor_size

    env = {"WSL_DISTRO_NAME": "Ubuntu"}
    assert apply_cursor_size(env) == str(DEFAULT_WSLG_CURSOR_SIZE)
    assert env["XCURSOR_SIZE"] == str(DEFAULT_WSLG_CURSOR_SIZE)


def test_an_explicit_cursor_size_is_respected():
    from fleetview.desktop.frame import apply_cursor_size

    env = {"WSL_DISTRO_NAME": "Ubuntu", "XCURSOR_SIZE": "40"}
    assert apply_cursor_size(env) is None and env["XCURSOR_SIZE"] == "40"
    env = {"WSL_DISTRO_NAME": "Ubuntu", "XCURSOR_SIZE": "40", "FLEETVIEW_CURSOR_SIZE": "20"}
    assert apply_cursor_size(env) == "20" and env["XCURSOR_SIZE"] == "20"


def test_dividers_are_the_grab_strip_with_no_pane_border_beside_them(widgets):
    from PySide6.QtWidgets import QSplitter

    from fleetview.desktop.window import SPLITTER_HANDLE

    window = widgets(MainWindow)
    splitters = window.findChildren(QSplitter)
    assert splitters and all(s.handleWidth() == SPLITTER_HANDLE for s in splitters)
    assert "border: none" in window.styleSheet()


# --- own drag/resize cursors (operator: drag and resize cursors shifted right under WSLg) ---


def test_the_hotspot_is_corrected_only_under_wslg_wayland_at_high_dpi():
    from fleetview.desktop.cursors import hotspot_factor

    wslg = {"WSL_DISTRO_NAME": "Ubuntu"}
    assert hotspot_factor(2.0, "wayland", wslg) == 2.0
    assert hotspot_factor(1.0, "wayland", wslg) == 1.0
    assert hotspot_factor(2.0, "xcb", wslg) == 1.0
    assert hotspot_factor(2.0, "wayland", {"FLEETVIEW_CURSOR_HOTSPOT_SCALE": "1.5"}) == 1.5


def test_a_cursor_carries_the_corrected_hotspot_and_room_for_it(qapp):
    from fleetview.desktop.cursors import make_cursor

    plain = make_cursor("h", dpr=2.0, factor=1.0, size=16)
    fixed = make_cursor("h", dpr=2.0, factor=2.0, size=16)
    assert (plain.hotSpot().x(), plain.hotSpot().y()) == (8, 8), "the arrows' centre"
    assert (fixed.hotSpot().x(), fixed.hotSpot().y()) == (16, 16), "× the device pixel ratio"
    size = fixed.pixmap().deviceIndependentSize()
    assert size.width() > 16 and size.height() > 16, "the corrected hotspot is inside the image"


def test_dividers_and_canvas_panning_use_fleetviews_cursors(widgets, qapp):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QSplitter

    window = widgets(MainWindow)
    for splitter in window.findChildren(QSplitter):
        for i in range(1, splitter.count()):
            assert splitter.handle(i).cursor().shape() == Qt.CursorShape.BitmapCursor

    canvas = window.centre
    canvas.resize(600, 400)
    def mouse(kind, pos):
        return QMouseEvent(kind, QPointF(*pos), QPointF(*pos), Qt.MouseButton.LeftButton,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    canvas.mousePressEvent(mouse(QEvent.Type.MouseButtonPress, (5, 5)))
    assert canvas.viewport().cursor().shape() == Qt.CursorShape.BitmapCursor
    canvas.mouseReleaseEvent(mouse(QEvent.Type.MouseButtonRelease, (5, 5)))
    assert canvas.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor
