"""The fleet read surface over the Unix socket, against a real daemon (Phase 4 slice A).

The native desktop app reads the fleet through the daemon's Unix socket, never
TCP. These tests start a real `fleetview daemon` with the TCP UI **off**
(`FLEETVIEW_UI=0`, the posture Phase 4 ends in) and use only the socket: HTTP
reads via the shim's client, and both WebSockets via `websockets.unix_connect`,
the same client the app uses.

They have to be real-process tests. CONTEXT finding 15: Starlette's TestClient
speaks WebSocket in-process whatever uvicorn would do, so an in-process suite
can stay green while the real server refuses every upgrade.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest
from websockets.asyncio.client import unix_connect

from fleetview.hook.shim import post_json
from fleetview.terminal.paths import agent_log_dir, open_segment

FAKE_KEY = "sk-" + "ant-api03-" + "FAKE" * 8


@pytest.fixture
def daemon(tmp_path):
    env = {**os.environ, "FLEETVIEW_HOME": str(tmp_path), "FLEETVIEW_UI": "0",
           "FLEETVIEW_TRUST_WATCH": "0"}
    process = subprocess.Popen([sys.executable, "-m", "fleetview.cli", "daemon"], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    sock = tmp_path / "daemon.sock"
    deadline = time.monotonic() + 20
    while not sock.exists():
        assert process.poll() is None, process.stdout.read()
        assert time.monotonic() < deadline, "daemon never opened its socket"
        time.sleep(0.05)
    yield str(sock), tmp_path
    process.terminate()
    process.wait(timeout=10)


def hook(sock, agent, name, **fields):
    return post_json({"agentId": agent, "runId": None, "provider": "claude",
                      "hook": {"hook_event_name": name, **fields}}, sock)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition never became true")


def test_no_tcp_listener_and_the_snapshot_is_served_over_the_socket(daemon):
    sock, _home = daemon
    hook(sock, "w1", "SessionStart")
    snapshot = wait_for(lambda: (post_json({}, sock, endpoint="/v1/agents", method="GET") or {})
                        .get("agents") and post_json({}, sock, endpoint="/v1/agents", method="GET"))
    assert [(a["agentId"], a["state"]) for a in snapshot["agents"]] == [("w1", "idle")]
    assert snapshot["maxConcurrentAgents"] == 3

    health = post_json({}, sock, endpoint="/v1/health", method="GET")
    assert health["agents"] == 1 and health["overCap"] is False


def test_events_over_the_socket_are_redacted(daemon):
    sock, _home = daemon
    hook(sock, "w1", "PreToolUse", tool_name="Bash", tool_input={"command": f"echo {FAKE_KEY}"})
    events = wait_for(lambda: post_json({}, sock, endpoint="/v1/events", method="GET") or None)
    text = json.dumps(events)
    assert "[REDACTED:anthropic_key]" in text and FAKE_KEY not in text


def test_the_live_socket_works_over_the_unix_socket(daemon):
    sock, _home = daemon

    async def run():
        async with unix_connect(sock, "ws://fleetview/ws/live") as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert first["type"] == "snapshot"
            await asyncio.to_thread(hook, sock, "w2", "SessionStart")
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if frame["type"] == "event" and frame["event"]["agentId"] == "w2":
                    return frame

    frame = asyncio.run(run())
    assert frame["event"]["eventType"] == "agent.lifecycle.ready"


def test_the_terminal_socket_works_over_the_unix_socket_and_is_redacted(daemon):
    sock, home = daemon
    directory = agent_log_dir(type("S", (), {"terminal_log_dir": home / "terminal"})(), "w3")
    directory.mkdir(parents=True, exist_ok=True)
    segment = open_segment(directory, 1, mode=0o600)
    segment.write_bytes(b"\x1b[32m$\x1b[0m echo $KEY\r\n" + FAKE_KEY.encode() + b"\r\n")

    async def run():
        async with unix_connect(sock, "ws://fleetview/ws/terminal/w3") as ws:
            received = b""
            while b"REDACTED" not in received:
                received += await asyncio.wait_for(ws.recv(), 5)
            return received

    received = asyncio.run(run())
    assert received.startswith(b"\x1b[32m$\x1b[0m echo $KEY\r\n"), "ANSI passes through intact"
    assert b"[REDACTED:anthropic_key]" in received and FAKE_KEY.encode() not in received
    assert FAKE_KEY.encode() in segment.read_bytes(), "the segment on disk is untouched"


def test_closed_sockets_are_released_on_a_quiet_fleet(daemon):
    """F26: a handler used to notice a departed client only when a send
    failed. An idle pane and a quiet fleet never send, so every closed
    pane/app left a poller running forever and SIGTERM waited on it."""
    sock, home = daemon
    directory = home / "terminal" / "w4"
    directory.mkdir(parents=True, exist_ok=True)
    open_segment(directory, 1, mode=0o600).write_bytes(b"quiet\r\n")

    def clients():
        return post_json({}, sock, endpoint="/v1/health", method="GET")["uiClients"]

    async def open_and_close():
        async with unix_connect(sock, "ws://fleetview/ws/terminal/w4") as term, \
                unix_connect(sock, "ws://fleetview/ws/live") as live:
            await asyncio.wait_for(term.recv(), 5)
            await asyncio.wait_for(live.recv(), 5)
            assert await asyncio.to_thread(clients) == 2

    asyncio.run(open_and_close())
    wait_for(lambda: clients() == 0, timeout=3.0)
    # ...and the fixture's teardown asserts the daemon exits within 10 s of SIGTERM.
