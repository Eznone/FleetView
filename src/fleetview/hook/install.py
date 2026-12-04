"""Generating the per-agent hooks configuration a spawned CLI is started with.

Claude Code takes ``--settings <file>``; Codex has no equivalent and will need
a per-agent ``CODEX_HOME`` instead (§6.2), which is Phase 4's problem.

This module imports from FleetView freely — unlike :mod:`fleetview.hook.shim`,
it runs once at spawn time, not on every hook.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

from fleetview.config import Settings

#: Every hook Claude Code exposes (§3.4). All of them are wired: the cost of an
#: extra hook is one short-lived process, and a missing one is a blind spot
#: that only shows up as a gap in the timeline much later.
HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Notification",
    "Stop",
    "SubagentStop",
    "PostCompact",
)

#: Hooks that fire per tool call and therefore take a matcher.
TOOL_HOOKS = frozenset({"PreToolUse", "PostToolUse"})

#: The CLI's own ceiling on how long it waits for the shim. Comfortably above
#: the shim's own 2s socket timeout, so the shim's fail-open path runs and
#: returns cleanly rather than being killed partway.
HOOK_TIMEOUT_SECONDS = 5


def shim_command(python: str | None = None, env: dict[str, str] | None = None) -> str:
    """The command the CLI runs for each hook.

    An **absolute** interpreter path, deliberately. The agent's PATH is the
    operator's login-shell PATH (see ``spawn/resolve.py``) and will not contain
    this virtualenv, so a bare ``python`` or ``fleetview-hook`` resolves to
    something else or to nothing — the ENOENT class §2.1 is entirely about.
    """
    command = f"{python or sys.executable} -m fleetview.hook"
    if env:
        # `KEY=VAL cmd`: the CLI runs hook commands through a shell. Used for
        # the attached brain, whose session FleetView did not start and so
        # could not give an environment to.
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
        command = f"{prefix} {command}"
    return command


def build_settings(python: str | None = None, env: dict[str, str] | None = None) -> dict:
    command = shim_command(python, env)
    entry = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}

    hooks: dict[str, list[dict]] = {}
    for event in HOOK_EVENTS:
        block: dict = {"hooks": [entry]}
        if event in TOOL_HOOKS:
            block["matcher"] = "*"
        hooks[event] = [block]

    return {"hooks": hooks}


def write_agent_settings(
    agent_id: str,
    *,
    settings: Settings | None = None,
    python: str | None = None,
) -> Path:
    """Write the hooks config for one agent and return its path."""
    settings = settings or Settings.from_env()
    directory = settings.home / "hooks"
    directory.mkdir(parents=True, exist_ok=True)

    path = directory / f"{agent_id}.settings.json"
    path.write_text(json.dumps(build_settings(python), indent=2))
    return path


# --- fleetview-mcp configs ---------------------------------------------------

#: The server name inside Claude, so its tools are `mcp__fleetview__<tool>`.
MCP_SERVER_NAME = "fleetview"

#: The two tools a *worker* may call without a permission prompt: reporting a
#: result back, and seeing the fleet. Pre-approving FleetView's own messaging
#: is narrow and named. It is not `bypassPermissions`, and every other tool
#: still prompts (§3.5.1). Without it, every assigned task would end with the
#: worker parked at a prompt to send its own result. `assign` is not on the
#: list, so a worker that tries to delegate still asks.
WORKER_ALLOWED_TOOLS = (
    f"mcp__{MCP_SERVER_NAME}__send_message",
    f"mcp__{MCP_SERVER_NAME}__list_agents",
)


def build_mcp_config(agent_id: str, *, settings: Settings, python: str | None = None) -> dict:
    """`--mcp-config` JSON: one stdio server, identity passed explicitly."""
    return {"mcpServers": {MCP_SERVER_NAME: {
        "type": "stdio",
        "command": python or sys.executable,
        "args": ["-m", "fleetview.mcp"],
        "env": {"FLEETVIEW_AGENT_ID": agent_id, "FLEETVIEW_HOME": str(settings.home)},
    }}}


def write_agent_mcp_config(
    agent_id: str, *, settings: Settings | None = None, python: str | None = None
) -> Path:
    settings = settings or Settings.from_env()
    directory = settings.home / "mcp"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{agent_id}.mcp.json"
    path.write_text(json.dumps(build_mcp_config(agent_id, settings=settings, python=python),
                               indent=2))
    return path


def write_brain_files(
    agent_id: str = "brain", *, settings: Settings | None = None, python: str | None = None
) -> tuple[Path, Path]:
    """The attached brain's two launch files, under FleetView's own data dir.

    Passed to the operator's own `claude` as `--settings` and `--mcp-config`,
    so attaching writes nothing into `~/.claude`, any project's `.claude/`, or
    the operator's MCP registry. The hooks carry `FLEETVIEW_ATTACHED=1`, which
    is what turns on return path (a): waiting mail joins the next prompt.
    """
    settings = settings or Settings.from_env()
    directory = settings.home / "brain"
    directory.mkdir(parents=True, exist_ok=True)
    hooks = build_settings(python, env={
        "FLEETVIEW_AGENT_ID": agent_id,
        "FLEETVIEW_HOME": str(settings.home),
        "FLEETVIEW_ATTACHED": "1",
    })
    settings_path = directory / f"{agent_id}.settings.json"
    settings_path.write_text(json.dumps(hooks, indent=2))
    mcp_path = directory / f"{agent_id}.mcp.json"
    mcp_path.write_text(json.dumps(build_mcp_config(agent_id, settings=settings, python=python),
                                   indent=2))
    return settings_path, mcp_path
