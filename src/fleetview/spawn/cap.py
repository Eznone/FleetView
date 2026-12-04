"""Enforcing the concurrency cap (PROJECT_PLAN.md §8.5 requirement 1).

Until this module the cap was *displayed* and nothing enforced it: the banner
said "cap 3" while ``fleetview spike`` would happily start a fourth agent, and
raising the number took nothing more than an environment variable. §8.4 makes
the cap the binding terms-of-service constraint on the whole project, so it is
enforced here, at the one place agents are created, against the one registry
that knows how many exist -- tmux (:func:`fleetview.spawn.tmux.find_agent_sessions`).

Three rules, each deliberate:

1. **The environment can lower the cap, never raise it.** ``Settings.from_env``
   clamps ``FLEETVIEW_MAX_CONCURRENT_AGENTS`` to the default. A value left in a
   shell profile is not an acknowledgement of anything.

2. **Going past the cap is per spawn, not a sticky setting.** It takes an
   explicit ``--max-agents N`` *and* ``--acknowledge`` carrying the exact clause
   the cap exists to honour. Each agent beyond the configured cap is therefore
   its own deliberate act, and there is no persisted "raised" state to outlive
   the operator's intent -- the next spawn without the flags is held to the cap
   again.

3. **An override that cannot be recorded is refused.** It is logged as
   ``policy.rule.updated`` (§5.2: the cap is a policy rule, and the operator
   just changed it for one spawn) via the daemon's Unix socket. Ordinary spawns
   stay fail-open toward a missing daemon, as they always have; an *override*
   with no daemon to record it would put an unlogged agent over the cap, so it
   fails closed instead.

What is counted: every live tmux session carrying ``FLEETVIEW_AGENT_ID``, i.e.
every agent FleetView spawned. The attached brain (§3.3.1) is the operator's own
interactive session -- FleetView does not create it and cannot see it in the
registry, so it is not counted.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from fleetview.config import DEFAULT_MAX_CONCURRENT_AGENTS, FILE_MODE

#: Anthropic's published limits "assume ordinary, individual usage of Claude
#: Code and the Agent SDK" (§8.1). The acknowledgement is that clause, typed
#: out, because a boolean flag is the kind of thing that ends up in an alias.
ACKNOWLEDGEMENT = "ordinary, individual usage"

#: The policy rule name carried by the override event's payload.
CAP_RULE = "max_concurrent_active_agents"

#: Unix-socket route the CLI records an override through. Lives on the hook
#: app, never the TCP UI app -- it mutates the log (CONTEXT finding 11).
OVERRIDE_ENDPOINT = "/v1/policy/cap-override"


class CapError(RuntimeError):
    """A spawn the cap does not permit. The message names the remedy."""


class CapExceededError(CapError):
    """The fleet is already at the cap."""


class CapAcknowledgementError(CapError):
    """A raise was requested without the acknowledgement."""


@dataclass(frozen=True)
class CapDecision:
    """The outcome of checking one spawn against the cap."""

    #: The limit this spawn was checked against.
    limit: int
    #: The configured cap (``Settings.max_concurrent_active_agents``).
    configured: int
    #: Live agents *before* this spawn.
    live: int
    #: True when this spawn takes the fleet past the configured cap under an
    #: acknowledged override. Only then is an event recorded: an acknowledged
    #: ``--max-agents`` that the spawn did not actually need changes nothing.
    overridden: bool


def check_spawn(
    *,
    configured: int,
    live: int,
    requested: int | None = None,
    acknowledgement: str | None = None,
) -> CapDecision:
    """Decide whether one more agent may start. Raises :class:`CapError` if not.

    Pure, so the rule can be tested without tmux and reused by the daemon when
    spawn-on-assign arrives (it will go through this same function).
    """
    limit = configured
    if requested is not None:
        if requested < 0:
            raise CapError(f"--max-agents must be 0 or more (got {requested})")
        if requested > configured:
            if (acknowledgement or "").strip() != ACKNOWLEDGEMENT:
                raise CapAcknowledgementError(
                    f"raising the concurrency cap from {configured} to {requested} needs an "
                    f"explicit acknowledgement. Anthropic's limits assume "
                    f'"{ACKNOWLEDGEMENT}" (PROJECT_PLAN.md §8.4). To proceed, add:\n'
                    f'    --acknowledge "{ACKNOWLEDGEMENT}"'
                )
        limit = requested

    if live >= limit:
        if limit > configured:
            remedy = f"stop an agent first, or pass a higher --max-agents (now {limit})"
        else:
            remedy = (
                f"stop an agent first (tmux kill-session -t <name>), or raise the cap for "
                f'this one spawn with --max-agents {live + 1} --acknowledge "{ACKNOWLEDGEMENT}"'
            )
        raise CapExceededError(
            f"{live} agent{'s' if live != 1 else ''} already running; the concurrency cap is "
            f"{limit} (§8.5 requirement 1). Remedy: {remedy}"
        )

    return CapDecision(
        limit=limit,
        configured=configured,
        live=live,
        overridden=live >= configured,
    )


def count_live_agents(server=None) -> int:
    """How many FleetView agents tmux says are alive right now.

    Synchronous on purpose: libtmux shells out, and the CLI has no event loop
    to protect. A daemon caller must wrap this in ``asyncio.to_thread``
    (CONTEXT finding 8).
    """
    from fleetview.spawn.tmux import find_agent_sessions

    return len(find_agent_sessions(server))


def cap_health(settings) -> dict:
    """The cap as both health routes report it.

    `maxConcurrentAgents` is the effective configured cap. When the environment
    asked for more and was clamped, `capRequestedByEnv` says so -- otherwise an
    operator who exported a bigger number would reasonably believe it worked.
    """
    return {
        "maxConcurrentAgents": settings.max_concurrent_active_agents,
        "capDefault": DEFAULT_MAX_CONCURRENT_AGENTS,
        "capRequestedByEnv": settings.max_concurrent_agents_requested,
    }


def override_payload(decision: CapDecision, *, agent_id: str, acknowledgement: str) -> dict:
    """Body of the override record, camelCase on the wire."""
    return {
        "agentId": agent_id,
        "configured": decision.configured,
        "limit": decision.limit,
        # Counting the agent about to start, so the record says the fleet size
        # the operator acknowledged, not the size just before it.
        "liveAgents": decision.live + 1,
        "acknowledgement": acknowledgement,
    }


@contextlib.contextmanager
def spawn_lock(home: Path) -> Iterator[None]:
    """Serialise count-then-spawn across concurrent ``fleetview spike`` runs.

    Without it, two spawns racing from two terminals both count 2 and both
    start, leaving 4 live agents under a cap of 3. ``flock`` is released by the
    kernel when the process exits, so a crash cannot leave the lock held.
    """
    home.mkdir(parents=True, exist_ok=True)
    path = home / "spawn.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
