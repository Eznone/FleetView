"""Scrubbing known secret shapes from what the browser sees (HANDOFF item 7).

**Where this applies, and where it deliberately does not.** Claude's own
transcripts already hold the same content in plaintext under `~/.claude`, so
local-disk exposure is not new. The new exposure FleetView creates is the
*browser view*: the canvas, the inspector's raw-payload drawer, the terminal
pane, and anything the operator screenshots or shares from them. So:

- **Scrubbed:** everything the TCP UI app sends (`/v1/agents`, `/v1/events`,
  `/v1/terminals/{id}/history`, `/ws/live`, `/ws/terminal/{id}`).
- **Not scrubbed:** the on-disk segments, which stay byte-for-byte (§2.5:
  authenticity is the terminal plane's whole selling point); the event log in
  SQLite; and the CLI readers (`fleetview terminal tail`, `events tail`), which
  run in the operator's own terminal and are post-mortem tools that should show
  what really happened.

This is pattern matching on *known shapes*. It catches the common accidental
leak (an agent echoing a key, `env` in a pane, a pasted PEM). It cannot catch a
secret with no recognisable shape, and it does not claim to.

**The split-token trap.** A terminal arrives in chunks, and a token can
straddle two of them. A per-chunk regex then sees two harmless halves and
redacts neither. :class:`StreamRedactor` holds back the tail of a chunk
whenever it *could* be the start of a token, rescans it with the next chunk,
and flushes it when the stream closes or goes idle.
"""

from __future__ import annotations

import re
from typing import Any

#: One table, every shape. Order matters where shapes overlap: Anthropic keys
#: also look like OpenAI keys, so they come first and get the precise label.
#:
#: Every shape must start at a word boundary (`_B`). Without it, `sk-` matches
#: inside ordinary hyphenated words: `task-lifecycle-started-for-agent` holds
#: `sk-lifecycle-started-for-agent`, which is the OpenAI shape, and FleetView's
#: own event names are exactly that kind of text.
_B = r"(?<![A-Za-z0-9])"
_SHAPES: tuple[tuple[str, str], ...] = (
    ("private_key", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    ("anthropic_key", _B + r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("openai_key", _B + r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"),
    ("github_token", _B + r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    ("aws_access_key_id", _B + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ("bearer_token", _B + r"(?i:bearer)[ \t]+[A-Za-z0-9\-._~+/]{16,}=*"),
)

_PEM_BEGIN = r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
_PEM_END = r"-----END [A-Z0-9 ]*PRIVATE KEY-----"

#: The strings a token *starts* with. Used by the stream redactor to decide
#: what to hold back, never to decide what to redact.
_TRIGGERS: tuple[str, ...] = (
    "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "AKIA", "ASIA",
    "bearer", "-----BEGIN",
)


def _combined() -> str:
    return "|".join(f"(?P<{name}>{pattern})" for name, pattern in _SHAPES)


_TEXT_RE = re.compile(_combined(), re.DOTALL)
_BYTES_RE = re.compile(_combined().encode(), re.DOTALL)
_TEXT_BEGIN = re.compile(_PEM_BEGIN)
_BYTES_BEGIN = re.compile(_PEM_BEGIN.encode())
_BYTES_END = re.compile(_PEM_END.encode())

#: A token that has started and runs to the end of the buffer: it may continue
#: in the next chunk, so it is held. The character class is every character
#: any shape above can continue with.
#: A BEGIN marker still being written: `-----BEGIN PRIVATE KEY--`. On its own
#: it matches no shape. Emitted, it would leave the key's body to arrive later
#: with nothing marking it as a key.
_BYTES_PEM_OPENING = re.compile(rb"-----BEGIN[ A-Z0-9]*-{0,5}\Z")

_BYTES_OPEN_TAIL = re.compile(
    rb"(?<![A-Za-z0-9])(?:sk-|gh[pousr]_|github_pat_|AKIA|ASIA|(?i:bearer)[ \t]*)"
    rb"[A-Za-z0-9_\-./+=~]*\Z"
)


def _label(kind: str) -> str:
    return f"[REDACTED:{kind}]"


# --- whole values: JSON payloads, snapshots -----------------------------------


def redact_text(text: str) -> str:
    """Scrub one complete string. A PEM block with no end marker is redacted
    to the end of the string, since there is no later chunk to wait for."""
    if not text:
        return text
    out = _TEXT_RE.sub(lambda m: _label(m.lastgroup or "secret"), text)
    begin = _TEXT_BEGIN.search(out)
    if begin:
        out = out[: begin.start()] + _label("private_key")
    return out


def redact_obj(value: Any) -> Any:
    """Scrub every string inside a JSON-shaped value. Keys are left alone:
    they are field names, not content."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    return value


# --- bytes: the terminal plane ----------------------------------------------


def redact_bytes(data: bytes, *, lookbehind: bytes = b"", final: bool = True) -> bytes:
    """Scrub ``data``, using ``lookbehind`` (bytes that came just before it,
    already handled) only to recognise a token that *started* there.

    That case matters on every read that starts mid-file. The terminal history
    and backlog begin wherever `seek_back` lands, which can be halfway through a
    token. On its own, the second half of a token matches nothing and would be
    shown. Scanning with the bytes before it finds the token, and the part
    inside ``data`` is redacted.
    """
    if not data:
        return data
    buf = lookbehind + data
    start = len(lookbehind)
    spans: list[tuple[int, int, str]] = []
    for m in _BYTES_RE.finditer(buf):
        if m.end() > start:
            spans.append((max(m.start(), start), m.end(), m.lastgroup or "secret"))
    if final:
        # An unterminated PEM block: nothing later will close it.
        last_end = spans[-1][1] if spans else 0
        # Including one whose marker is wholly in the lookbehind: everything
        # after it in `data` is still key body.
        begin = _BYTES_BEGIN.search(buf, max(last_end, 0))
        if begin:
            spans.append((max(begin.start(), start), len(buf), "private_key"))
    if not spans:
        return data

    out = bytearray()
    cursor = start
    for s, e, kind in spans:
        if s < cursor:  # overlapping (e.g. the unterminated-PEM sweep)
            s = cursor
            if s >= e:
                continue
        out += buf[cursor:s]
        out += _label(kind).encode()
        cursor = e
    out += buf[cursor:]
    return bytes(out)


class StreamRedactor:
    """Redact a chunked byte stream without missing a token split across chunks.

    ``feed`` returns what is safe to show now and keeps back only what might be
    the beginning of a token: a complete match that touches the end of the
    buffer (it might keep going), an open token prefix running to the end, a
    trailing fragment that could become a trigger (`s`, `sk`, `AKI` …), or an
    unterminated PEM block. Ordinary output, which is nearly all of it, contains
    none of those and passes straight through with no delay.

    Callers must ``flush`` when the stream ends *or goes quiet*. Otherwise an
    agent whose last output happens to end in `s` would show its screen one
    character short until it printed again.
    """

    #: How much already-shown raw output is kept as context for the next scan.
    CONTEXT = 4096

    def __init__(self, *, pem_max: int = 64 * 1024, lookbehind: bytes = b"") -> None:
        #: Raw bytes shown just before the stream's start, or before the
        #: current hold. Used only to recognise a token that began there, which
        #: is how a read starting mid-token is still caught.
        self._context = lookbehind[-self.CONTEXT:]
        self._held = b""
        self._pem_max = pem_max
        self._in_pem = False  # inside an over-long PEM block: drop until END

    @property
    def pending(self) -> bool:
        return bool(self._held)

    def feed(self, chunk: bytes) -> bytes:
        buf = self._held + chunk
        self._held = b""
        out = b""

        if self._in_pem:
            end = _BYTES_END.search(buf)
            if end is None:
                # Keep enough to recognise an END marker split across chunks.
                self._held = buf[-64:]
                return b""
            buf = buf[end.end():]
            self._in_pem = False

        cut = self._safe_cut(buf, self._context)
        out += redact_bytes(buf[:cut], lookbehind=self._context, final=False)
        self._context = (self._context + buf[:cut])[-self.CONTEXT:]
        held = buf[cut:]

        if len(held) > self._pem_max and _BYTES_BEGIN.match(held):
            # A private key too long to hold: say so now, and drop the rest of
            # the block as it arrives.
            out += _label("private_key").encode()
            self._in_pem = True
            end = _BYTES_END.search(held)
            if end is not None:
                self._in_pem = False
                return out + self.feed(held[end.end():])
            held = held[-64:]
        self._held = held
        return out

    def flush(self) -> bytes:
        held, self._held = self._held, b""
        if self._in_pem:
            self._in_pem = False
            return b""
        out = redact_bytes(held, lookbehind=self._context, final=True)
        self._context = (self._context + held)[-self.CONTEXT:]
        return out

    @staticmethod
    def _safe_cut(buf: bytes, context: bytes = b"") -> int:
        cut = len(buf)
        for m in _BYTES_RE.finditer(buf):
            if m.end() >= len(buf):
                cut = min(cut, m.start())
        # An open private key: a BEGIN with no END after it, searched across the
        # context *and* the buffer. One that opened in the context (its marker
        # already shown) means everything here is key body until END: hold it all.
        joined = context + buf
        last_complete = 0
        for m in _BYTES_RE.finditer(joined):
            last_complete = m.end()
        begin = _BYTES_BEGIN.search(joined, last_complete)
        if begin:
            cut = min(cut, max(0, begin.start() - len(context)))
        opening = _BYTES_PEM_OPENING.search(joined, max(0, len(joined) - 128))
        if opening:
            cut = min(cut, max(0, opening.start() - len(context)))
        open_tail = _BYTES_OPEN_TAIL.search(buf, max(0, len(buf) - 4096))
        if open_tail:
            cut = min(cut, open_tail.start())
        # A trailing fragment that could grow into a trigger: `s`, `sk`,
        # `AKI`, `-----BEG`. Only at a word start, the same rule as the shapes,
        # so the `s` ending an ordinary word is never held.
        for trigger in _TRIGGERS:
            insensitive = trigger == "bearer"
            t = trigger.encode()
            for k in range(min(len(t) - 1, len(buf)), 0, -1):
                tail = buf[-k:]
                if (tail.lower() == t[:k].lower()) if insensitive else (tail == t[:k]):
                    before = buf[-k - 1:-k] if len(buf) > k else b""
                    if not before.isalnum():
                        cut = min(cut, len(buf) - k)
                    break
        return cut
