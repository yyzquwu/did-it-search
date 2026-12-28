import json
import os
import subprocess
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

RELEASE = "/pypi/did-it-search/0.6.0/json"
INDEX = "/simple/did-it-search/"
WHEEL = "did_it_search-0.6.0-py3-none-any.whl"
SDIST = "did_it_search-0.6.0.tar.gz"


def metadata(path, *files):
    key, hashes = ("urls", "digests") if path == RELEASE else ("files", "hashes")
    return json.dumps({key: [{"filename": name, hashes: {"sha256": digest}}
                             for name, digest in files]}).encode()


@unittest.skipUnless(os.name == "posix", "Publish runs on Ubuntu")
class PublishTests(unittest.TestCase):
    def test_visibility(self):
        files = [(WHEEL, "a" * 64), (SDIST, "b" * 64)]
        release = metadata(RELEASE, *files)
        old = ("did_it_search-0.5.0.tar.gz", "c" * 64)
        index = metadata(INDEX, old, *files)
        cases = [
            ([release], [index], None),
            ([None] * 10 + [release], [None, metadata(INDEX, old), metadata(INDEX, files[0]), index], None),
            ([None], [], "Timed out"),
            ([release], [metadata(INDEX, old)], "Timed out"),
            ([metadata(RELEASE, (WHEEL, "c" * 64))], [], "SHA256"),
            ([metadata(RELEASE, *files, ("extra.zip", "c" * 64))], [], "Unexpected"),
            ([b"{"], [], "Invalid JSON"),
            ([release], [metadata(INDEX, (SDIST, "c" * 64))], "SHA256"),
            ([release], [metadata(INDEX, *files, ("did_it_search-0.6.0.zip", "c" * 64))], "Unexpected"),
        ]
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml"
        step = workflow.read_text().split("Verify both distributions on PyPI")[1]
        script = textwrap.dedent(step.split("run: |")[1].split("      - name:")[0])
        script = script.replace("monotonic() + 300", "monotonic() + 1")
        script = script.replace("min(5, remaining)", "min(0.02, remaining)")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                queue = responses[self.path]
                body = queue.pop(0) if len(queue) > 1 else queue[0]
                self.send_response(404 if body is None else 200)
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as cwd:
            script = script.replace("https://pypi.org", f"http://127.0.0.1:{server.server_port}")
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for i, (urls, simple, error) in enumerate(cases):
                    with self.subTest(case=i):
                        requests = []
                        expected = [RELEASE] * len(urls) + [INDEX] * len(simple)
                        responses = {RELEASE: urls, INDEX: simple}
                        run = subprocess.run(
                            ["bash", "-eo", "pipefail", "-c", script], cwd=cwd, timeout=8,
                            env=dict(os.environ, WHEEL_SHA256="A" * 64, SDIST_SHA256="B" * 64),
                            capture_output=True, text=True,
                        )
                        output = run.stdout + run.stderr
                        self.assertEqual(run.returncode == 0, error is None, output)
                        if error:
                            self.assertIn(error, output)
                        if error == "Timed out":
                            self.assertGreater(requests.count(expected[-1]), 1)
                            self.assertIn(expected[-1], output)
                        else:
                            self.assertEqual(requests, expected)
            finally:
                server.shutdown()
