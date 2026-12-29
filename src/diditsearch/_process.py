"""Cleanup for commands started with start_new_session=os.name != "nt"."""

import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path


def stop_tree(process):
    # A launcher (e.g. a Windows venv or Chocolatey shim) must still be
    # alive when taskkill discovers its descendants.
    if os.name == "nt":
        with suppress(KeyError, OSError, subprocess.TimeoutExpired):
            kill = Path(os.environ["SystemRoot"], "System32", "taskkill.exe")
            subprocess.run([str(kill), "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3)
    else:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    process.kill()
    process.wait()
