# Quota-wall captures (HANDOFF item 6)

This folder is **empty on purpose**. FleetView's quota *detection* (turning a pane that shows a
quota wall into `quota.exhausted`) waits on a real capture. The signature has to come from the
CLI itself, not from a guess. A wall can't be forced on demand, so the capture happens whenever one
turns up.

## When a real quota wall happens

1. **Don't retry, and don't type into the agent.** FleetView never retries through a rate limit
   (§8.5 requirement 2). Neither should the operator, until the capture is taken.
2. **Capture the screen, first thing, before anything changes it:**
   ```
   fleetview terminal snapshot <agent-id> --label quota
   ```
   This reads the pane only (`capture-pane`, never input) and writes `screen.txt`, `screen.ansi`,
   `scrollback.txt`, the last 64 KB of the captured terminal bytes (`terminal-tail.bin`), and
   `meta.json` (CLI version, time) to `~/.fleetview/captures/quota-<agent>-<time>/`, or under
   `$FLEETVIEW_HOME`.
3. If the agent has no FleetView session, capture by hand:
   `tmux capture-pane -p -t <session> > screen.txt` and `tmux capture-pane -p -e -t <session> > screen.ansi`.
4. **Review every file for secrets** (tokens, keys, account emails, private paths). Redact or drop
   anything sensitive. A fixture is committed to git.
5. Copy the reviewed `screen.txt` and `screen.ansi` here as
   `<provider>-<cli-version>-<YYYY-MM-DD>.{txt,ansi}`, for example `claude-2.1.332-2026-12-03.txt`.
   Record in `docs/PHASE_3.md` (or the current phase doc) what the wall said, when it reset, and
   whether it was a 5-hour or weekly limit.
6. Only then write the detector, pinned to the capture, as `spawn/trust.py` does for the trust
   dialog. `tests/test_quota.py::test_there_is_no_invented_quota_signature` fails if a detector
   lands with nothing in this folder.

Codex walls need their own capture. The two CLIs word this differently.
