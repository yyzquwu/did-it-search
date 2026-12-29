"""Exercise the inherited pipes of a launcher such as a Windows rg shim."""

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer
from unittest.mock import patch


class LauncherTests(unittest.TestCase):
    def test_search_returns_after_launcher_limits(self):
        for limit in ("output", "time"):
            with self.subTest(limit=limit), TemporaryDirectory() as tmp:
                # Bound the entire search, including thread joins on failure.
                subprocess.run([sys.executable, __file__, "search", limit],
                               cwd=tmp, timeout=8, check=True)
                if os.name == "nt":
                    # Only the child owns this port, even if it closed both pipes.
                    port = int(Path(tmp, "port").read_text())
                    with socket.socket() as probe:
                        probe.bind(("127.0.0.1", port))

    @unittest.skipUnless(os.name == "posix" and shutil.which("rg"), "POSIX ripgrep")
    def test_group_termination_reaches_rg(self):
        subprocess.run([sys.executable, __file__, "signal"],
                       start_new_session=True, timeout=8, check=True)

    def test_closed_pipe_reports_error_without_thread_traceback(self):
        result = subprocess.run([sys.executable, __file__, "closed"],
                                timeout=8, capture_output=True, check=True)
        self.assertEqual(result.stderr, b"")

    @unittest.skipUnless(shutil.which("rg"), "ripgrep is unavailable")
    def test_large_timeout(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, "file").write_text("needle")
            for timeout in ("1e12", str(sys.float_info.max)):
                with self.subTest(timeout=timeout):
                    subprocess.run([sys.executable, "-m", "diditsearch", "explain",
                                    "needle", "--timeout", timeout],
                                   cwd=tmp, timeout=8, check=True, stdout=subprocess.PIPE)


def check_startup(role):
    from diditsearch.explain import _Ripgrep

    popen = subprocess.Popen

    def start(*args, **kwargs):
        if kwargs.get("stdout") != subprocess.PIPE:  # Leave taskkill alone.
            return popen(*args, **kwargs)
        if role == "signal":
            kwargs["stdin"] = subprocess.PIPE  # Keep rg waiting for input.
        proc = popen(*args, **kwargs)
        if role == "closed":
            proc.stdout.close()
        else:
            os.killpg(os.getpid(), signal.SIGTERM)
        return proc

    with patch.object(subprocess, "Popen", start):
        if role == "closed":
            rg = _Ripgrep(time.monotonic() + 20, sys.executable)
            rg.command = (sys.executable, "-c", "pass")
            with unittest.TestCase().assertRaises((ValueError, OSError)):
                rg.run(".")
        else:
            # Catch SIGTERM here. Exec resets the handler in ripgrep.
            signal.signal(signal.SIGTERM, lambda *_: None)
            rg = _Ripgrep(time.monotonic() + 3, shutil.which("rg"))
            code, _, _ = rg.run(".", "needle", "-")
            unittest.TestCase().assertEqual(code, -signal.SIGTERM)


def search(limit):
    from diditsearch.explain import _Limit, _Ripgrep

    rg = _Ripgrep(time.monotonic() + (20 if limit == "output" else 2), sys.executable)
    rg.command = (sys.executable, __file__, "launcher", limit)
    rg.left = 1024
    with unittest.TestCase().assertRaisesRegex(_Limit, limit + " limit"):
        rg.run(".")


if __name__ == "__main__":
    role = sys.argv[1]
    limit = sys.argv[2] if len(sys.argv) > 2 else None
    if role in ("signal", "closed"):
        check_startup(role)
    elif role == "search":
        search(limit)
    elif role == "launcher":
        sys.exit(subprocess.call([sys.executable, __file__, "child", limit]))
    else:
        # Self-clean even if the code under test leaves an orphan.
        Timer(12, os._exit, args=(1,)).start()
        with socket.socket() as marker:
            marker.bind(("127.0.0.1", 0))
            Path("port").write_text(str(marker.getsockname()[1]))
            if limit == "output":
                try:
                    sys.stdout.buffer.write(b"x" * 2_000_000)
                except BrokenPipeError:
                    pass  # Closing the pipe alone must not pass this test.
            time.sleep(12)
