"""The MCP server's only route to the daemon: its Unix socket.

One request per tool call, and **never a retry loop.** The MCP server runs
inside the operator's own Claude session. A tool that blocked waiting for a
daemon would freeze that session, so a daemon that is down is reported at once
as an error result and the model moves on. Connecting to a missing socket
fails immediately (ENOENT/ECONNREFUSED), and anything slower is bounded by the
shim's 2 s timeout.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from fleetview.hook.shim import default_socket_path, post_json


class DaemonUnavailable(RuntimeError):
    pass


class DaemonRefused(RuntimeError):
    """The daemon answered, and said no. The message is the daemon's own."""


@dataclass
class DaemonClient:
    socket_path: str

    @classmethod
    def from_env(cls) -> DaemonClient:
        return cls(default_socket_path())

    def request(self, endpoint: str, payload: dict | None = None, *, method: str = "POST") -> dict:
        reply = post_json(payload or {}, self.socket_path, endpoint=endpoint, method=method)
        if reply is None:
            raise DaemonUnavailable(
                f"the FleetView daemon is not reachable at {self.socket_path}. Start it with "
                f"`fleetview daemon`. Not retried."
            )
        if isinstance(reply, dict) and "detail" in reply and len(reply) == 1:
            detail = reply["detail"]
            if isinstance(detail, list):  # a FastAPI validation error
                detail = "; ".join(str(d.get("msg", d)) for d in detail)
            raise DaemonRefused(str(detail))
        return reply


def caller_id(environ: dict[str, str] | None = None) -> str:
    """Who is calling. A worker's MCP config sets `FLEETVIEW_AGENT_ID`; the
    attached brain's defaults to `brain` (`fleetview brain init` sets it too)."""
    env = os.environ if environ is None else environ
    return env.get("FLEETVIEW_AGENT_ID") or "brain"
