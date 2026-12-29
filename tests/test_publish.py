import io
import json
import os
import textwrap
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

RELEASE = "/pypi/did-it-search/0.10.0/json"
INDEX = "/simple/did-it-search/"
WHEEL = "did_it_search-0.10.0-py3-none-any.whl"
SDIST = "did_it_search-0.10.0.tar.gz"
FILES = [(WHEEL, "a" * 64), (SDIST, "b" * 64)]


def metadata(path, *files):
    key, hashes = ("urls", "digests") if path == RELEASE else ("files", "hashes")
    return json.dumps({key: [{"filename": name, hashes: {"sha256": digest}}
                             for name, digest in files]}).encode()


class PublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml"
        cls.step = workflow.read_text().split("Verify both distributions on PyPI")[1].split("      - name:")[0]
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

    def check_step(self, release, index, error=None, *, reset=None, late=None):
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
        with (patch.dict(os.environ, WHEEL_SHA256="A" * 64, SDIST_SHA256="B" * 64),
              patch.object(HTTPResponse, "read", read), redirect_stdout(output)):
            try:
                exec(self.script, {"monotonic": lambda: now, "sleep": advance})
            except SystemExit as exc:
                self.assertIsNotNone(error, str(exc))
                self.assertIn(error, str(exc))
                self.assertIn(expected[-1], str(exc))
            else:
                self.assertIsNone(error)
        if error == "Timed out" and not late:
            self.assertGreater(requests.count(expected[-1]), 1)
            self.assertIn(expected[-1], output.getvalue())
        else:
            self.assertEqual(requests, expected)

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
            for name in ("did_it_search-0.10.0.zip", "did.it.search-0.10.0.tar.gz", WHEEL):
                with self.subTest(path=path, extra=name):
                    check([metadata(path, *FILES, (name, "c" * 64))], "Unexpected")
            for suffix in (".post1", ".dev1"):
                with self.subTest(path=path, suffix=suffix):
                    other = (f"did_it_search-0.10.0{suffix}.tar.gz", "c" * 64)
                    check([metadata(path, *FILES, other)], "Unexpected" if path == RELEASE else None)
