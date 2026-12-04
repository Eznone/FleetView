"""What the desktop app shows, computed without Qt (PROJECT_PLAN.md §5.3, §5.6).

Pure functions over the daemon's wire JSON, so every rule here is testable
without a display. The palette and labels mirror `ui/src/status.ts` exactly,
so the browser UI and the desktop app agree while both exist.

Three rows in the taxonomy are not just colours, and the obvious
simplification ("blocked is amber") breaks all three:

- `waiting_on_human` **jumps the queue**: only a human can clear it.
- `waiting_on_inbox` is **not a status** but the signature of a delivery
  fault, so it renders as a fault.
- `waiting_on_workspace_trust` is a **setup error**: the trust dialog's
  default is "No, exit", so the agent never reaches its task.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: CSS tokens from ui/src/styles.css, verbatim.
COLOURS = {
    "bg": "#0b0d12", "panel": "#12151d", "panel2": "#1a1f2b", "line": "#242a37",
    "text": "#d6dbe5", "dim": "#8792a6",
    "ok": "#4d7fd6", "busy": "#3fb950", "blocked": "#d9a441", "urgent": "#f0663f",
    "fault": "#c74ec7", "setup": "#e0c341", "dead": "#e5484d",
}


@dataclass(frozen=True)
class StatusStyle:
    label: str
    severity: str
    priority: int
    hint: str = ""

    @property
    def colour(self) -> str:
        return COLOURS[self.severity]


STATUS: dict[str, StatusStyle] = {
    "waiting_on_human": StatusStyle(
        "needs you", "urgent", 100,
        "Answer the prompt in the agent's own pane. FleetView writes no prompt UI."),
    "waiting_on_workspace_trust": StatusStyle(
        "trust not granted", "setup", 95,
        "Setup error: confirm the working directory once, then respawn."),
    "waiting_on_inbox": StatusStyle(
        "undrained mail", "fault", 90,
        "Not a status: idle with mail waiting is a delivery fault."),
    "failed": StatusStyle("failed", "dead", 85),
    "rate_limited": StatusStyle(
        "rate limited", "fault", 80,
        "Parked until the window resets. FleetView never retries through a quota wall."),
    "waiting_on_subagent": StatusStyle("waiting on workers", "blocked", 60),
    "waiting_on_tool": StatusStyle("waiting on tool", "blocked", 50),
    "running": StatusStyle("running", "busy", 40),
    "idle": StatusStyle("idle", "ok", 10),
}

_UNKNOWN = StatusStyle("unknown", "dead", 0)


def style_for(agent: dict[str, Any]) -> StatusStyle:
    if agent.get("terminated"):
        base = STATUS.get(agent.get("state", ""), _UNKNOWN)
        return StatusStyle(f"{base.label} (ended)", base.severity, -1, base.hint)
    return STATUS.get(agent.get("state", ""), _UNKNOWN)


def sorted_agents(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Fleet-list order: what needs the operator first, ended agents last."""
    return sorted(snapshot.get("agents", []),
                  key=lambda a: (-style_for(a).priority, a.get("agentId", "")))


@dataclass(frozen=True)
class HeaderSummary:
    live: int
    cap: int
    over: bool
    cap_label: str
    limited: int
    needs_human: int
    synthetic: bool

    @property
    def banner(self) -> str:
        noun = "agent" if self.live == 1 else "agents"
        return f"{self.live} {noun} running against your own subscription"

    @property
    def load(self) -> float:
        return min(self.live / self.cap, 1.0) if self.cap else 1.0


def header_summary(snapshot: dict[str, Any]) -> HeaderSummary:
    """§8.5 requirement 5: the operator always sees the scale they run at.
    Same rules as Header.tsx, including the over-cap wording."""
    live = [a for a in snapshot.get("agents", []) if not a.get("terminated")]
    cap = snapshot.get("maxConcurrentAgents") or 1
    over = len(live) > cap
    override = snapshot.get("capOverride") if over else None
    if not over:
        label = f"cap {cap}"
    elif override:
        label = f"cap {cap} · over by {len(live) - cap}, acknowledged"
    else:
        label = f"cap {cap} · over, no recorded override"
    return HeaderSummary(
        live=len(live), cap=cap, over=over, cap_label=label,
        limited=sum(a.get("state") == "rate_limited" for a in live),
        needs_human=sum(a.get("state") == "waiting_on_human" for a in live),
        synthetic=any(a.get("synthetic") for a in snapshot.get("agents", [])),
    )


def detail_rows(agent: dict[str, Any]) -> list[tuple[str, str]]:
    """The inspector's detail tab."""
    dash = "—"
    return [
        ("state", style_for(agent).label),
        ("provider", agent.get("provider") or dash),
        ("run", agent.get("runId") or dash),
        ("tool", agent.get("currentTool") or dash),
        ("blocked on", ", ".join(agent.get("blockingDependencyIds") or []) or dash),
        ("pane", "captured" if agent.get("terminalAttached") else dash),
        ("tmux", agent.get("tmuxSession") or dash),
        ("events", str(agent.get("eventCount", 0))),
        ("subagents", str(agent.get("subagentCount", 0))),
        ("last seen", _clock(agent.get("lastEventAt")) or dash),
        ("last message", agent.get("lastMessage") or dash),
    ]


def event_row(event: dict[str, Any]) -> tuple[str, str, str, str]:
    """One line of the event timeline: time, agent, type, a short summary."""
    p = event.get("payload") or {}
    summary = ""
    if p.get("tool_name"):
        summary = str(p["tool_name"])
    elif p.get("from") and p.get("to"):
        summary = f"{p['from']} → {p['to']} ({p.get('orchestration', 'send_message')})"
        if p.get("via"):
            summary += f" via {p['via']}"
    elif p.get("status"):
        summary = str(p["status"])
    elif p.get("reason"):
        summary = str(p["reason"])
    elif p.get("prompt"):
        summary = str(p["prompt"])[:80]
    return (_clock(event.get("timestamp")), event.get("agentId") or "—",
            event.get("eventType", ""), summary)


def _clock(stamp: str | None) -> str:
    if not stamp:
        return ""
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return stamp


# --- the canvas: layout and edge geometry, without Qt ------------------------

NODE_W, NODE_H = 220.0, 84.0
GAP_X, GAP_Y = 60.0, 110.0

#: Edges that mean "this agent gave that one work". They set the layering:
#: whoever assigns sits above whoever was assigned. `send_message` edges (the
#: report coming back) do not, or a reply would pull the worker above its brain.
_DELEGATING = {"assign", "handoff"}


def layer_of(snapshot: dict[str, Any]) -> dict[str, int]:
    """Depth in the delegation graph: 0 for an agent nobody delegated to."""
    ids = [a["agentId"] for a in snapshot.get("agents", [])]
    parents: dict[str, set[str]] = {i: set() for i in ids}
    for e in snapshot.get("edges", []):
        if e.get("orchestration") in _DELEGATING and e.get("target") in parents \
                and e.get("source") in parents and e["source"] != e["target"]:
            parents[e["target"]].add(e["source"])

    depth: dict[str, int] = {}

    def visit(node: str, seen: frozenset[str]) -> int:
        if node in depth:
            return depth[node]
        live = [p for p in parents[node] if p not in seen]  # a cycle is cut, not followed
        d = 0 if not live else 1 + max(visit(p, seen | {node}) for p in live)
        depth[node] = d
        return d

    for node in ids:
        visit(node, frozenset())
    return depth


def layout(snapshot: dict[str, Any]) -> dict[str, tuple[float, float]]:
    """Top-left corner of each node. Deterministic: same fleet, same picture."""
    depth = layer_of(snapshot)
    rows: dict[int, list[str]] = {}
    for agent_id in sorted(depth):
        rows.setdefault(depth[agent_id], []).append(agent_id)
    widest = max((len(r) for r in rows.values()), default=1)
    total = widest * NODE_W + (widest - 1) * GAP_X
    positions: dict[str, tuple[float, float]] = {}
    for level, members in rows.items():
        width = len(members) * NODE_W + (len(members) - 1) * GAP_X
        x0 = (total - width) / 2
        for i, agent_id in enumerate(members):
            positions[agent_id] = (x0 + i * (NODE_W + GAP_X), level * (NODE_H + GAP_Y))
    return positions


def edge_bends(edges: list[dict[str, Any]]) -> dict[str, float]:
    """How far each edge bows out from the straight line between its nodes.

    F24: `brain→w1 (assign)` and `w1→brain (send_message)` were drawn on the
    same straight line, so one label hid the other. That pair is the *normal*
    shape of every delegation that reports back. Edges between the same two
    agents now fan out symmetrically: a lone edge stays straight, two bow
    apart, three put one in the middle.

    The sign is taken relative to a canonical direction (the sorted pair), so
    an A→B edge and a B→A edge bend to *opposite* sides on screen.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in edges:
        pair = tuple(sorted((e.get("source", ""), e.get("target", ""))))
        groups.setdefault(pair, []).append(e)
    bends: dict[str, float] = {}
    # Adjacent edges' midpoints end up `step` px apart. It has to clear half
    # of two labels side by side: the longest, "send_message", is ~80 px at
    # the canvas font, and a first attempt at 46 px still overlapped (caught
    # by test_opposite_edges_have_separate_visible_labels).
    step = 92.0
    for pair, members in groups.items():
        members.sort(key=lambda e: e.get("id", ""))
        n = len(members)
        for i, e in enumerate(members):
            offset = (i - (n - 1) / 2) * step
            # Express the offset in the edge's own direction: reversed edges
            # flip the sign so the geometry, not the arithmetic, is symmetric.
            forward = (e.get("source"), e.get("target")) == pair
            bends[e["id"]] = offset if forward else -offset
    return bends


def edge_is_blocking(edge: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """§7's blocked edge: open, from an agent waiting on that very target."""
    if edge.get("state") != "open":
        return False
    source = next((a for a in snapshot.get("agents", []) if a.get("agentId") == edge.get("source")), None)
    return bool(source and source.get("state") == "waiting_on_subagent"
                and edge.get("target") in (source.get("blockingDependencyIds") or []))
