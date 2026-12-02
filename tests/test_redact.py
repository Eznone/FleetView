"""Redaction of the browser view (HANDOFF item 7).

Every token here is obviously fake and built by concatenation, so no
real-looking credential sits in the source as one literal. **Never use a real
credential in a test or fixture.**
"""

from __future__ import annotations

import time
from functools import partial

import pytest
from starlette.testclient import TestClient

from fleetview.redact import StreamRedactor, redact_bytes, redact_obj, redact_text
from fleetview.schema.events import EventType, FleetViewEvent
from fleetview.terminal.paths import agent_log_dir, open_segment
from uiharness import BASE_URL, RUN, build, emit, ws

FAKE = "FAKE" * 10

TOKENS = {
    "anthropic_key": "sk-" + "ant-api03-" + FAKE,
    "openai_key": "sk-" + "proj-" + FAKE,
    "github_token": "gh" + "p_" + FAKE[:36],
    "aws_access_key_id": "AK" + "IA" + "FAKEFAKEFAKEFAKE",
    "bearer_token": "Bearer " + "fake." + FAKE,
    "private_key": "-----BEGIN " + "PRIVATE KEY-----\n" + "FAKE\n" * 4 + "-----END PRIVATE KEY-----",
}


def leaked(output: str | bytes, token: str) -> bool:
    """True if any 8-character run of the token's secret part survived."""
    text = output.decode(errors="replace") if isinstance(output, bytes) else output
    body = token.split()[-1] if token.startswith("Bearer") else token
    body = body.replace("-----BEGIN PRIVATE KEY-----", "").replace("-----END PRIVATE KEY-----", "")
    body = body.replace("\n", "")
    secret = body[-24:]
    return any(secret[i:i + 8] in text.replace("\n", "") for i in range(len(secret) - 7))


# --- whole values --------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(TOKENS))
def test_each_known_shape_is_redacted_and_labelled(kind):
    out = redact_text(f"before {TOKENS[kind]} after")
    assert f"[REDACTED:{kind}]" in out
    assert out.startswith("before ") and out.endswith(" after")
    assert not leaked(out, TOKENS[kind])


@pytest.mark.parametrize("text", [
    "task-lifecycle-started-for-agent-and-more",   # `sk-` inside a word
    "risk-assessment-framework-version-two",
    "the bearer of bad news",
    "sk-1 is short",
    "MAKIAFAKEFAKEFAKEFAKE1 is not a key id",
    "message.inter_agent.delivered via pull",
    "",
])
def test_ordinary_text_is_left_alone(text):
    assert redact_text(text) == text


def test_redact_obj_walks_nested_values_and_leaves_keys():
    value = {"payload": {"tool_input": {"command": f"export K={TOKENS['openai_key']}"},
                         "list": ["ok", TOKENS["github_token"]], "n": 3},
             TOKENS["aws_access_key_id"]: "key names are field names"}
    out = redact_obj(value)
    assert out["payload"]["tool_input"]["command"] == "export K=[REDACTED:openai_key]"
    assert out["payload"]["list"] == ["ok", "[REDACTED:github_token]"]
    assert out["payload"]["n"] == 3
    assert TOKENS["aws_access_key_id"] in out


def test_an_unterminated_private_key_in_a_complete_string_is_redacted_to_the_end():
    out = redact_text("cat key.pem\n-----BEGIN PRIVATE KEY-----\nFAKEFAKEFAKE\n(truncated")
    assert out == "cat key.pem\n[REDACTED:private_key]"


# --- bytes, and the split-token trap ---------------------------------------------


def test_a_read_that_starts_mid_token_is_caught_with_lookbehind():
    """History and backlog start wherever seek_back lands -- sometimes inside
    a token. The second half alone matches nothing; with the bytes before it,
    it is found."""
    token = TOKENS["anthropic_key"].encode()
    before, data = b"key: " + token[:15], token[15:] + b" end"
    assert leaked(redact_bytes(data), TOKENS["anthropic_key"]), "the trap is real"
    out = redact_bytes(data, lookbehind=before)
    assert not leaked(out, TOKENS["anthropic_key"])
    assert out.endswith(b" end")


@pytest.mark.parametrize("kind", sorted(TOKENS))
def test_a_token_split_across_two_frames_at_every_point_is_redacted(kind):
    token = TOKENS[kind].encode()
    for i in range(1, len(token)):
        r = StreamRedactor()
        out = r.feed(b"output: " + token[:i]) + r.feed(token[i:] + b" next\r\n") + r.flush()
        assert not leaked(out, TOKENS[kind]), f"{kind} leaked when split at {i}: {out!r}"
        assert out.startswith(b"output: ") and out.endswith(b" next\r\n")


@pytest.mark.parametrize("kind", sorted(TOKENS))
def test_a_token_split_across_three_frames_is_redacted(kind):
    token = TOKENS[kind].encode()
    a, b = len(token) // 3, 2 * len(token) // 3
    r = StreamRedactor()
    out = r.feed(b"$ " + token[:a]) + r.feed(token[a:b]) + r.feed(token[b:] + b"\n") + r.flush()
    assert not leaked(out, TOKENS[kind])


def test_ordinary_output_is_not_held_back():
    """No delay for the overwhelmingly common case."""
    r = StreamRedactor()
    for chunk in (b"\x1b[32mhello\x1b[0m\r\n", b"running tests...\n", b"12 passed in 0.4s\n",
                  b"tasks", b"see task-lifecycle"):
        assert r.feed(chunk) == chunk
    assert not r.pending


def test_a_possible_token_start_is_held_until_the_next_frame_or_a_flush():
    r = StreamRedactor()
    assert r.feed(b"key is sk") == b"key is "
    assert r.pending
    assert r.flush() == b"sk", "a fragment that never became a token is shown on flush"


def test_the_tap_closing_flushes_a_held_token_redacted():
    """Flush on close: a token that ends the stream is redacted, not lost or leaked."""
    r = StreamRedactor()
    out = r.feed(b"echo " + TOKENS["github_token"].encode()) + r.flush()
    assert out == b"echo [REDACTED:github_token]"


def test_an_over_long_private_key_is_labelled_and_dropped_until_its_end():
    r = StreamRedactor(pem_max=64)
    out = r.feed(b"$ cat id\n-----BEGIN PRIVATE KEY-----\n")
    out += r.feed(b"FAKE" * 40)
    out += r.feed(b"FAKE" * 40 + b"\n-----END PRIVATE KEY-----\n$ ")
    out += r.flush()
    assert out == b"$ cat id\n[REDACTED:private_key]\n$ "


# --- the UI app: browser view scrubbed, disk and CLI untouched -------------------------


def _segment(settings, agent, data: bytes):
    directory = agent_log_dir(settings, agent)
    directory.mkdir(parents=True, exist_ok=True)
    path = open_segment(directory, 1, mode=0o600)
    path.write_bytes(data)
    return path


def _event(payload, kind=EventType.TOOL_REQUESTED, agent="a1"):
    return FleetViewEvent(run_id=RUN, agent_id=agent, channel="hook", event_type=kind,
                          payload=payload,
                          provider_metadata={"raw": {"tool_input": payload.get("tool_input")}})


def test_events_and_the_raw_drawer_are_scrubbed_but_the_log_is_not(tmp_path):
    ui, hook, _ = build(tmp_path)
    key = TOKENS["anthropic_key"]
    with TestClient(ui, base_url=BASE_URL) as client:
        client.portal.call(partial(emit, hook.state.store, _event(
            {"tool_name": "Bash", "tool_input": {"command": f"echo {key}"}})))
        body = client.get("/v1/events").json()
        stored = client.portal.call(partial(hook.state.store.fetch, limit=10))
    [wire] = body
    assert wire["payload"]["tool_input"]["command"] == "echo [REDACTED:anthropic_key]"
    assert wire["providerMetadata"]["raw"]["tool_input"]["command"] == "echo [REDACTED:anthropic_key]"
    assert key in stored[0].payload["tool_input"]["command"], "the log itself stays verbatim"


def test_the_agents_snapshot_is_scrubbed(tmp_path):
    ui, hook, _ = build(tmp_path)
    with TestClient(ui, base_url=BASE_URL) as client:
        client.portal.call(partial(emit, hook.state.store, _event(
            {"prompt": f"use {TOKENS['openai_key']}"}, kind=EventType.TASK_STARTED)))
        agents = client.get("/v1/agents").json()["agents"]
    assert agents[0]["lastMessage"] == "use [REDACTED:openai_key]"


def test_the_live_socket_is_scrubbed(tmp_path):
    ui, hook, _ = build(tmp_path)
    with TestClient(ui, base_url=BASE_URL) as client:
        with ws(client, "/ws/live") as socket:
            socket.receive_json()  # the initial snapshot
            client.portal.call(partial(emit, hook.state.store, _event(
                {"tool_input": {"command": TOKENS["github_token"]}})))
            frames = [socket.receive_json() for _ in range(2)]
    text = str(frames)
    assert "[REDACTED:github_token]" in text
    assert not leaked(text, TOKENS["github_token"])


def test_history_is_scrubbed_and_the_segment_on_disk_is_byte_for_byte(tmp_path):
    ui, _hook, settings = build(tmp_path)
    raw = b"\x1b[1m$ env\x1b[0m\r\nAWS_ACCESS_KEY_ID=" + TOKENS["aws_access_key_id"].encode() + b"\r\n"
    path = _segment(settings, "a1", raw)
    with TestClient(ui, base_url=BASE_URL) as client:
        served = client.get("/v1/terminals/a1/history").content
    assert served == b"\x1b[1m$ env\x1b[0m\r\nAWS_ACCESS_KEY_ID=[REDACTED:aws_access_key_id]\r\n"
    assert path.read_bytes() == raw, "§2.5: the segment is never rewritten"


def test_the_terminal_socket_catches_a_token_split_across_two_writes(tmp_path):
    ui, _hook, settings = build(tmp_path)
    token = TOKENS["anthropic_key"].encode()
    path = _segment(settings, "a1", b"$ echo $KEY\r\n")
    with TestClient(ui, base_url=BASE_URL) as client:
        with ws(client, "/ws/terminal/a1") as socket:
            received = socket.receive_bytes()
            with open(path, "ab") as handle:
                handle.write(token[:12])
            time.sleep(0.15)  # lands in its own poll
            with open(path, "ab") as handle:
                handle.write(token[12:] + b"\r\n$ ")
            while b"$ " not in received[len(b"$ echo $KEY\r\n"):]:
                received += socket.receive_bytes()
    assert received == b"$ echo $KEY\r\n[REDACTED:anthropic_key]\r\n$ "
    assert path.read_bytes().endswith(token + b"\r\n$ "), "disk keeps the real bytes"


def test_a_held_fragment_is_flushed_when_the_pane_goes_quiet(tmp_path):
    """An idle agent must not sit one fragment short on screen."""
    ui, _hook, settings = build(tmp_path)
    path = _segment(settings, "a1", b"start\r\n")
    with TestClient(ui, base_url=BASE_URL) as client:
        with ws(client, "/ws/terminal/a1") as socket:
            received = socket.receive_bytes()
            with open(path, "ab") as handle:
                handle.write(b"ask the -")
            while not received.endswith(b"-"):
                received += socket.receive_bytes()
    assert received == b"start\r\nask the -"


def test_the_cli_reader_stays_raw(tmp_path, monkeypatch):
    """Stated decision: `fleetview terminal tail` runs in the operator's own
    terminal and shows what really happened."""
    import asyncio

    from typer.testing import CliRunner

    from fleetview import cli
    from fleetview.config import Settings
    from fleetview.store import apply_schema, connect

    settings = Settings(home=tmp_path)
    settings.ensure_directories()

    async def init():
        conn = await connect(settings.db_path)
        await apply_schema(conn)
        await conn.close()

    asyncio.run(init())
    token = TOKENS["github_token"].encode()
    _segment(settings, "a1", b"echo " + token + b"\n")
    monkeypatch.setenv("FLEETVIEW_HOME", str(tmp_path))
    result = CliRunner().invoke(cli.app, ["terminal", "tail", "a1"])
    assert result.exit_code == 0, result.output
    assert TOKENS["github_token"] in result.output


def test_an_idle_flush_inside_a_key_body_does_not_leak_it():
    """The marker was shown, the body is held, then the pane goes quiet and
    the socket flushes. The body must come out redacted, and so must any more
    of it that arrives later."""
    r = StreamRedactor()
    out = r.feed(b"$ cat id\n-----BEGIN PRIVATE KEY-----\n")
    out += r.feed(b"FAKEFAKEFAKEFAKEFAKE\n")
    out += r.flush()                                   # idle flush mid-body
    out += r.feed(b"MOREFAKEMOREFAKE\n-----END PRIVATE KEY-----\n$ ")
    out += r.flush()
    assert b"FAKEFAKE" not in out and b"MOREFAKE" not in out
    assert out.startswith(b"$ cat id\n") and out.endswith(b"$ ")
