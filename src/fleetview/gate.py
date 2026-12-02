"""Gate 3a's contract check, read from the event log (HANDOFF item 5).

§6 clause 1 says: dispatch, then end your turn, and never sleep or poll while
waiting. In the attach model that clause is advisory (§3.3.1). It reaches the
brain only through MCP instructions, tool descriptions and result text, so
whether it *held* is an empirical question. This answers it from the brain's
own hook events: between its first `assign` and the moment a result reached
it, how many `Bash` calls contained `sleep`? The expected answer is 0.

It needs the brain's hooks (`fleetview brain`), because without them the daemon
sees the brain's MCP calls but not its Bash calls (§3.3.1's second known cost).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from fleetview.schema.events import EventType, FleetViewEvent


@dataclass
class ContractReport:
    brain: str
    assign_message_id: str | None = None
    assign_at: str | None = None
    result_at: str | None = None
    result_via: str | None = None
    brain_tool_calls_between: int = 0
    bash_calls_between: int = 0
    sleep_bash_calls_between: int = 0
    sleep_commands: list[str] = field(default_factory=list)
    brain_hooks_seen: bool = False

    @property
    def complete(self) -> bool:
        return self.assign_at is not None and self.result_at is not None

    def to_dict(self) -> dict:
        return {**asdict(self), "complete": self.complete}


def contract_check(events: list[FleetViewEvent], brain: str = "brain") -> ContractReport:
    """`events` in log order. Pure, so it is tested offline."""
    report = ContractReport(brain=brain)
    assign_index = result_index = None

    for i, event in enumerate(events):
        if event.agent_id == brain and event.channel == "hook":
            report.brain_hooks_seen = True
        payload = event.payload
        if (
            assign_index is None
            and event.event_type is EventType.MESSAGE_SENT
            and payload.get("from") == brain
            and payload.get("orchestration") == "assign"
        ):
            assign_index = i
            report.assign_message_id = payload.get("message_id")
            report.assign_at = event.timestamp.isoformat()
        elif (
            assign_index is not None
            and result_index is None
            and event.event_type is EventType.MESSAGE_DELIVERED
            and payload.get("to") == brain
        ):
            result_index = i
            report.result_at = event.timestamp.isoformat()
            report.result_via = payload.get("via", "pane")

    if assign_index is None:
        return report
    end = result_index if result_index is not None else len(events)
    for event in events[assign_index + 1:end]:
        if event.agent_id != brain or event.event_type is not EventType.TOOL_REQUESTED:
            continue
        report.brain_tool_calls_between += 1
        if event.payload.get("tool_name") != "Bash":
            continue
        report.bash_calls_between += 1
        command = str((event.payload.get("tool_input") or {}).get("command", ""))
        if "sleep" in command:
            report.sleep_bash_calls_between += 1
            report.sleep_commands.append(command[:200])
    return report
