"""The one live test. Starts a real Claude worker on the operator's subscription.

Deselected by default (`addopts` excludes `live`), and refused at runtime
unless FLEETVIEW_LIVE=1. Run it deliberately, with the operator present:

    FLEETVIEW_LIVE=1 FLEETVIEW_LIVE_MODEL=<alias> .venv/bin/python -m pytest -m live -s

`-s` matters: if the worker lands on the workspace trust dialog, the run
prints instructions and waits for the operator to answer it by hand.

By default everything stays inside the repo, in the gitignored `fv-live/`:
the worker runs in `fv-live/workspace/` and each run's private daemon home and
evidence land in `fv-live/runs/`. Trust `fv-live/workspace/` once (run
`claude` there yourself and answer "Yes") and the run needs nobody at the
terminal. FLEETVIEW_LIVE_CWD overrides the working directory.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fleetview.smoke import LiveRunRefused, run_smoke

LIVE_ROOT = Path(__file__).resolve().parents[1] / "fv-live"


@pytest.mark.live
async def test_live_smoke_one_worker_one_prompt():
    model = os.environ.get("FLEETVIEW_LIVE_MODEL", "")
    try:
        workspace = Path(os.environ.get("FLEETVIEW_LIVE_CWD") or LIVE_ROOT / "workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        summary = await run_smoke(model, cwd=workspace, runs_dir=LIVE_ROOT / "runs")
    except LiveRunRefused as exc:
        pytest.fail(f"live run refused: {exc}")

    print("\n" + summary.to_json())
    assert summary.error is None, summary.error
    assert summary.passed
    assert summary.model_turns >= 1
