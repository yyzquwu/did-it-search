"""Exercise the inherited pipes of a launcher such as a Windows rg shim."""

import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer


class LauncherTests(unittest.TestCase):
    def test_search_stops_launcher_and_child(self):
        for limit in ("output", "time"):
            with self.subTest(limit=limit), TemporaryDirectory() as tmp:
                # Bound the entire search, including thread joins on failure.
                subprocess.run([sys.executable, __file__, "search", limit],
                               cwd=tmp, timeout=8, check=True)
                # Only the child owns this port, even if it closed both pipes.
                port = int(Path(tmp, "port").read_text())
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))


def search(limit):
    from diditsearch.explain import _Limit, _Ripgrep

    rg = _Ripgrep(time.monotonic() + (20 if limit == "output" else 2), sys.executable)
    rg.command = (sys.executable, __file__, "launcher", limit)
    rg.left = 1024
    with unittest.TestCase().assertRaisesRegex(_Limit, limit + " limit"):
        rg.run(".")


if __name__ == "__main__":
    role, limit = sys.argv[1:]
    if role == "search":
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
