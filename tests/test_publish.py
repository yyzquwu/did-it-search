import io
import json
import os
import subprocess
import textwrap
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

RELEASE = "/pypi/did-it-search/0.10.1/json"
INDEX = "/simple/did-it-search/"
WHEEL = "did_it_search-0.10.1-py3-none-any.whl"
SDIST = "did_it_search-0.10.1.tar.gz"
FILES = [(WHEEL, "a" * 64), (SDIST, "b" * 64)]
BASE = "did-it-search==0.10.1"
EXTRA = "did-it-search[mcp]==0.10.1"
READY = subprocess.CompletedProcess([], 0, "did-it-search 0.10.1\n", "")


def stale(spec):
    return subprocess.CompletedProcess([], 1, "", f"Because there is no version of\n  {spec} and you require {spec}")


def missing(spec):
    return subprocess.CompletedProcess([], 1, "", "Because did-it-search was not found in the package registry and"
                                                  f" you\n  require {spec}, we can conclude")


def metadata(path, *files):
    key, hashes = ("urls", "digests") if path == RELEASE else ("files", "hashes")
    return json.dumps({key: [{"filename": name, hashes: {"sha256": digest}}
                             for name, digest in files]}).encode()


class PublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml"
        cls.step, cls.smoke = workflow.read_text().split("Verify both distributions on PyPI")[1].split("      - name:")
        script = textwrap.dedent(cls.step.split("<<'PY'\n")[1]).removesuffix("PY\n")
        cls.script = script.replace("from time import monotonic, sleep", "")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.requests.append(self.path)
                queue = self.server.responses[self.path]
                body = queue.pop(0) if len(queue) > 1 else queue[0]
                if body == "disconnect":
                    return
                self.send_response(404 if body is None else 200)
                if body == "truncated":
                    self.send_header("Content-Length", "100")
                    body = b"{"
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *args):
                pass

        server = cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        cls.script = cls.script.replace("https://pypi.org", f"http://127.0.0.1:{server.server_port}")

    def check_step(self, release, index, error=None, *, reset=None, late=None, probes=None):
        requests = self.server.requests = []
        self.server.responses = {RELEASE: release, INDEX: index}
        expected = [RELEASE] * len(release) + [INDEX] * len(index)
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds
            self.assertLessEqual(now, 301)

        # Simulate a reset or a slow stream during a read without OS-specific socket options.
        original_read = HTTPResponse.read

        def read(response, *args):
            if requests[-1] == reset and requests.count(reset) == 1:
                raise ConnectionResetError("reset while reading")
            if requests[-1] == late:
                advance(301)
            return original_read(response, *args)

        output = io.StringIO()
        calls = []

        def probe(args, *, timeout, **kwargs):
            self.assertEqual(requests, expected)
            self.assertEqual(args[1:], ["--refresh", "--from", args[3], "did-it-search", "--version"])
            self.assertEqual(timeout, 295 - now)
            calls.append(args[3])
            return next(probes) if probes else READY

        with (patch.dict(os.environ, WHEEL_SHA256="A" * 64, SDIST_SHA256="B" * 64, RUNNER_TEMP="runner"),
              patch.object(subprocess, "run", probe),
              patch.object(HTTPResponse, "read", read), redirect_stdout(output)):
            try:
                exec(self.script, {"monotonic": lambda: now, "sleep": advance})
            except SystemExit as exc:
                self.assertIsNotNone(error, str(exc))
                self.assertIn(error, str(exc))
                self.assertIn(calls[-1] if calls else expected[-1], str(exc))
            else:
                self.assertIsNone(error)
        if error == "Timed out" and not late:
            self.assertGreater(requests.count(expected[-1]), 1)
            self.assertIn(expected[-1], output.getvalue())
        else:
            self.assertEqual(requests, expected)
        if probes is None:
            self.assertEqual(calls, [] if error else [BASE, EXTRA])
        return calls, now

    def test_uvx_visibility(self):
        release = metadata(RELEASE, *FILES)
        index = metadata(INDEX, *FILES)
        replies = iter([missing(BASE), stale(BASE), READY, stale(EXTRA), READY])
        self.assertEqual(self.check_step([None, release], [index], probes=replies),
                         ([BASE, BASE, BASE, EXTRA, EXTRA], 20))
        replies = iter([READY] + [stale(EXTRA)] * 58)
        self.assertEqual(self.check_step([None, release], [index], "Timed out waiting for uvx", probes=replies),
                         ([BASE] + [EXTRA] * 58, 295))
        self.assertLess(self.smoke.index("export UV_OFFLINE=1"), self.smoke.index('"$uvx" --from'))
        self.assertIn('args=["--offline", "--from", "' + EXTRA + '"', self.smoke)

    def test_uvx_defects_fail_immediately(self):
        for failure, message in [
            (stale("dependency==1"), "dependency==1"),
            (subprocess.CompletedProcess([], 1, "", "mcp was not found in the package registry"), "mcp was not found"),
            (subprocess.CompletedProcess([], 1, "", "ImportError"), "ImportError"),
            (subprocess.CompletedProcess([], 0, "did-it-search 0.9.0", ""), "Unexpected version"),
        ]:
            with self.subTest(message=message):
                result = self.check_step([metadata(RELEASE, *FILES)], [metadata(INDEX, *FILES)],
                                         message, probes=iter([READY, failure]))
                self.assertEqual(result, ([BASE, EXTRA], 0))

    def test_visibility(self):
        release = metadata(RELEASE, *FILES)
        old = ("did_it_search-0.5.0.tar.gz", "c" * 64)
        index = metadata(INDEX, old, *FILES)
        self.check_step([release], [index])
        self.check_step([None] * 10 + [release], [None, metadata(INDEX, old), metadata(INDEX, FILES[0]), index])
        self.check_step([None], [], "Timed out")
        self.check_step([release], [metadata(INDEX, old)], "Timed out")
        self.check_step([metadata(RELEASE, *FILES, ("extra.zip", "c" * 64))], [], "Unexpected")

    def test_wall_clock_limit(self):
        self.assertIn("timeout-minutes: 5", self.step)

    def test_both_endpoints(self):
        for path in (RELEASE, INDEX):
            good = metadata(path, *FILES)

            def check(queue, error=None, **kwargs):
                if path == RELEASE:
                    self.check_step(queue, [] if error else [metadata(INDEX, *FILES)], error, **kwargs)
                else:
                    self.check_step([metadata(RELEASE, *FILES)], queue, error, **kwargs)

            for failure in ("disconnect", "truncated"):
                with self.subTest(path=path, failure=failure):
                    check([failure, good])
            with self.subTest(path=path, failure="reset"):
                check([good, good], reset=path)
            with self.subTest(path=path, failure="late"):
                check([good], "Timed out", late=path)
            with self.subTest(path=path, failure="malformed"):
                check([b"{"], "Invalid JSON")
            for name in (WHEEL, SDIST):
                with self.subTest(path=path, wrong_digest=name):
                    check([metadata(path, (name, "c" * 64))], "SHA256")
            for name in ("did_it_search-0.10.1.zip", "did.it.search-0.10.1.tar.gz", WHEEL):
                with self.subTest(path=path, extra=name):
                    check([metadata(path, *FILES, (name, "c" * 64))], "Unexpected")
            for suffix in (".post1", ".dev1"):
                with self.subTest(path=path, suffix=suffix):
                    other = (f"did_it_search-0.10.1{suffix}.tar.gz", "c" * 64)
                    check([metadata(path, *FILES, other)], "Unexpected" if path == RELEASE else None)
