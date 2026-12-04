"""`fleetview app`: open the desktop window, starting a daemon if none is running.

One command for the operator to test with. If the daemon isn't reachable on
its Unix socket, the app starts one as a child process, with the TCP UI off,
because the app only needs the socket. It stops that daemon when the window
closes. A daemon that was already running is used as it is and left running.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from fleetview.config import Settings
from fleetview.desktop.frame import apply_cursor_size
from fleetview.hook.shim import post_json

DAEMON_START_TIMEOUT = 20.0
DAEMON_STOP_TIMEOUT = 10.0


def daemon_is_up(settings: Settings) -> bool:
    reply = post_json({}, str(settings.socket_path), endpoint="/v1/health", method="GET")
    return bool(reply and reply.get("status") == "ok")


def _die_with_parent() -> None:  # pragma: no cover - runs in the child
    """Linux: deliver SIGTERM to the daemon if the app dies without closing
    cleanly (killed, crashed), so a daemon the app started never outlives it."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def start_daemon(settings: Settings) -> subprocess.Popen:
    """Start `fleetview daemon` for this home, socket only. Raises if it never comes up."""
    settings.ensure_directories()
    log = open(settings.home / "daemon.log", "ab")  # noqa: SIM115 - handed to the child
    env = {**os.environ, "FLEETVIEW_HOME": str(settings.home), "FLEETVIEW_UI": "0"}
    process = subprocess.Popen(
        [sys.executable, "-m", "fleetview.cli", "daemon"],
        env=env, stdout=log, stderr=subprocess.STDOUT, preexec_fn=_die_with_parent,
    )
    log.close()
    deadline = time.monotonic() + DAEMON_START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"the daemon exited during startup (code {process.returncode}); "
                f"see {settings.home / 'daemon.log'}"
            )
        if daemon_is_up(settings):
            return process
        time.sleep(0.1)
    process.terminate()
    raise RuntimeError(f"the daemon did not come up within {DAEMON_START_TIMEOUT:.0f} s")


def stop_daemon(process: subprocess.Popen | None) -> None:
    """SIGTERM, so it drains the event queue and checkpoints the WAL."""
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=DAEMON_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main(argv: list[str] | None = None, *, home: Path | None = None,
         start: bool = True) -> int:
    from PySide6.QtWidgets import QApplication, QMessageBox

    from fleetview.desktop.link import DaemonLink
    from fleetview.desktop.window import MainWindow

    if home is not None:
        os.environ["FLEETVIEW_HOME"] = str(Path(home).expanduser().resolve())
    settings = Settings.from_env()
    apply_cursor_size()  # must precede QApplication: Qt reads it once
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("FleetView")

    owned = None
    if start and not daemon_is_up(settings):
        try:
            owned = start_daemon(settings)
        except Exception as exc:
            QMessageBox.critical(None, "FleetView", f"Could not start the daemon:\n\n{exc}")
            return 1

    window = MainWindow()
    link = DaemonLink(settings.socket_path)
    link.snapshot.connect(window.apply_snapshot)
    link.event.connect(window.apply_event)
    link.history.connect(window.apply_history)
    link.connection.connect(window.apply_connection)
    app.aboutToQuit.connect(link.stop)

    window.show()
    link.start()
    try:
        return app.exec()
    finally:
        link.stop()
        stop_daemon(owned)


if __name__ == "__main__":
    raise SystemExit(main())
