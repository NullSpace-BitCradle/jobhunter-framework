"""Test helper: hold the tracker writer lock from a separate process."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

DISCOVERY = Path(__file__).resolve().parent.parent

_HOLDER = """
import sys, time, pathlib, tracker
with tracker.tracker_lock(pathlib.Path(sys.argv[1]), timeout=30):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def hold_lock(tracker_path: Path, seconds: float = 60.0) -> subprocess.Popen:
    """Start a process that takes the OS lock on `tracker_path` and keeps it
    for `seconds`. Returns once the lock is held."""
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(tracker_path), str(seconds)],
                            cwd=DISCOVERY, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()
    if line.strip() != "held":
        proc.kill()
        raise RuntimeError(f"lock holder did not start: {line!r} {proc.stderr.read()}")
    return proc


def release(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait()
