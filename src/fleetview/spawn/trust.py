"""Recognising Claude Code's workspace-trust dialog from pane text (§5.3).

The first spawn into a directory the CLI has not seen stops at a dialog before
any work, before ``SessionStart``, and before any hook fires -- so the hook
plane is silent and the canvas would show a node that simply never wakes. The
pane is the only place the fact is visible.

**Pinned, not guessed.** The markers below come from a real capture
(``tests/fixtures/trust_dialog/claude-pane.txt``, Claude Code 2.1.332,
2026-11-30, live run 1 in ``docs/PHASE_3.md``). A CLI update that rewords the
dialog will stop this matching; ``test_trust.py`` pins the fixture so that
failure shows up as a fixture to re-capture, not as a silent miss.

Two things this module deliberately does not do:

- **It sends nothing.** The dialog's preselected answer is "No, exit" (Phase 0
  F1, re-confirmed in the capture), so any keystroke FleetView sent would at
  best do nothing and at worst kill the agent. The operator answers it.
- **It does not read Claude's own config** to ask "is this folder trusted?".
  That file holds account state; reading it walks toward the credential
  boundary §8.5 requirement 3 forbids. The screen says everything needed.
"""

from __future__ import annotations

import re

#: Every marker must appear. Requiring the two option labels *and* the
#: question keeps a conversation that merely mentions trust -- an agent
#: discussing "trusted folders", say -- from parking a working agent.
TRUST_DIALOG_MARKERS: tuple[str, ...] = (
    "Is this a project you created or one you trust?",
    "Yes, I trust this folder",
    "No, exit",
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[@-_]")
_SPACE_RE = re.compile(r"\s+")


def _normalise(text: str) -> str:
    """Strip escapes and collapse whitespace.

    A wide question wraps differently at different pane widths, and a styled
    capture (``capture-pane -e``) interleaves SGR sequences with the words.
    Neither should change the answer.
    """
    return _SPACE_RE.sub(" ", _ANSI_RE.sub("", text))


def is_trust_dialog(screen: str) -> bool:
    """True when ``screen`` is showing the workspace-trust dialog."""
    flat = _normalise(screen)
    return all(_normalise(marker) in flat for marker in TRUST_DIALOG_MARKERS)
