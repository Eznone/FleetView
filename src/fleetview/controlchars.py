"""Control and format characters: what must never be typed into a pane.

Found by the 2026-12-04 security audit. Inter-agent message text is typed
into a receiving agent's terminal with `tmux send-keys -l`, which passes
every byte to the pane as a keystroke. A message containing DEL, Backspace,
Ctrl-U, Ctrl-W, Ctrl-C or an ESC sequence could therefore *edit the
receiving agent's input line* instead of being text in it: erase the
`[fleetview:…]` prefix, start the line with `!` (Claude Code's bash mode,
which runs a shell command with no tool-permission prompt), and let
FleetView's own Enter submit it. A message must never authorise a privileged
action (§6 clause 8), so these characters are refused at the mailbox,
stripped at formatting, and refused again at the one function that types.

"Control" here is Unicode categories Cc (C0/C1 controls, DEL) and Cf
(invisible formatting such as zero-width and bidi overrides, which can make
text read differently from what it does).
"""

from __future__ import annotations

import unicodedata


def is_control(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cc", "Cf")


def control_chars(text: str, *, allow: str = "") -> list[str]:
    """The distinct control/format characters in `text`, except those in `allow`."""
    return sorted({ch for ch in text if ch not in allow and is_control(ch)})


def strip_control(text: str) -> str:
    return "".join(ch for ch in text if not is_control(ch))


def describe(chars: list[str]) -> str:
    return ", ".join(f"U+{ord(c):04X}" for c in chars)
