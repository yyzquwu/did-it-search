"""Verify JSON and real MCP stdio calls without a model or API key."""

import asyncio
import json
import os
import subprocess
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from diditsearch.agent import diagnose_search

CMD = [sys.executable, "-m", "diditsearch.agent_cli"]
TOOL = "diagnose_search"
ARGS = {"pattern": "legacy_export", "timeout": 20}
BAD = {"pattern": "legacy_export", "root": "private"}


class AgentCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="search workspace ")))
        (self.root / "caller.py").write_text("legacy_export()")
        (self.root / ".gitignore").write_text("caller.py\n")
        self.scope = ["--root", str(self.root)]

    def test_missing_mcp_extra(self):
        from unittest.mock import patch
        from diditsearch.agent_cli import _serve

        with patch.dict(sys.modules, {"mcp.server": None}), self.assertRaises(SystemExit) as error:
            asyncio.run(_serve(self.root))
        for launcher in ("python -m pip install", "pipx install --force", "uvx use --from"):
            self.assertIn(f'{launcher} "did-it-search[mcp]"', str(error.exception))

    def test_json_and_discovery(self):
        def cli(*args, data=b""):
            return subprocess.run([*CMD, *args], input=data, capture_output=True, timeout=60)

        schema = cli("--describe")
        self.assertEqual((schema.returncode, schema.stderr), (0, b""))
        tools = json.loads(schema.stdout)["tools"]
        self.assertEqual([t["name"] for t in tools], [TOOL])
        self.assertFalse(tools[-1]["inputSchema"]["additionalProperties"])
        option = tools[0]["inputSchema"]["properties"]["ignore_case"]
        self.assertEqual(option["type"], "boolean")
        self.assertIs(option["default"], False)
        output = tools[0]["outputSchema"]
        self.assertNotIn("skipped_paths_withheld", output["required"])
        self.assertNotIn("summary", output["required"])
        self.assertEqual(output["properties"]["summary"], {"type": "string"})
        self.assertIs(output["properties"]["skipped_paths_withheld"]["const"], True)
        for description in (tools[0]["description"], output["properties"]["next_step"]["description"]):
            self.assertIn("review_ignore_rules", description)
            self.assertIn("folder the glob does not select", description)
            self.assertIn("Ask before reviewing the rule", description)
            self.assertIn("search a narrower path", description)
        description = tools[0]["description"]
        self.assertLessEqual(len(description), 920)
        first = description.split(".", 1)[0]
        self.assertTrue(first.startswith("Call diagnose_search"))
        self.assertIn("rg exit 1 with no output is a normal miss", first)
        self.assertIn("before claiming", first)
        self.assertIn("literal in pattern", description)
        self.assertIn("path in path and glob in glob", description)
        self.assertIn("If no glob was used, omit glob", description)
        self.assertIn("skipped file may contain the text", description)
        self.assertIn("sampled skipped paths", tools[0]["description"])
        self.assertIn("A miss only applies to searched text.", tools[0]["description"])
        self.assertIn("coverage_complete=true and files_searched>0", tools[0]["description"])
        self.assertIn("output filter", tools[0]["description"])
        self.assertIn("coverage_complete=true means exclusions were accounted for in scope, "
                      "not that every file was searched.",
                      tools[0]["description"])
        self.assertIn("matching_files", output["required"])
        self.assertEqual(output["properties"]["matching_files"]["type"], "integer")
        call = [*self.scope, "--call", TOOL]
        run = cli(*call, data=json.dumps(ARGS).encode())
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        result = json.loads(run.stdout)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["matching_paths"], [])
        self.assertEqual(result["matching_files"], 0)
        self.assertEqual(result["next_step"], {"action": "review_exclusions", "requires_approval": True})
        for raw in (b"{", b"[]", b" " * 65537, json.dumps(BAD).encode()):
            err = cli(*call, data=raw)
            self.assertEqual((err.returncode, err.stdout), (2, b""))
            self.assertIn("error", json.loads(err.stderr))
            self.assertNotIn(b"private", err.stderr)

    def test_argument_hints(self):
        for args, hints in [
            ({"glob": ["*.ts", "*.tsx"]}, ("one glob string", "combine extensions", "*.{ts,tsx}")),
            ({"unknown_key": "private"}, ("pattern, path, glob, ignore_case, timeout",)),
        ]:
            with self.subTest(args=args):
                run = subprocess.run([*CMD, *self.scope, "--call", TOOL], capture_output=True,
                                     input=json.dumps({**ARGS, **args}).encode(), timeout=60)
                self.assertEqual((run.returncode, run.stdout), (2, b""))
                error = json.loads(run.stderr)["error"]
                for hint in hints:
                    self.assertIn(hint, error)
                for value in ("legacy_export", "unknown_key", "private", "*.ts", "*.tsx"):
                    self.assertNotIn(value, error)

    def test_non_list_glob_type_errors(self):
        for value in (42, False, {"private": "*.ts"}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r"^Expected one glob string[.]$"):
                diagnose_search(self.root, **ARGS, glob=value)

    @unittest.skipUnless(find_spec("mcp"), "Install the mcp extra to test stdio")
    def test_mcp(self):
        asyncio.run(asyncio.wait_for(self.session(), timeout=60))

    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=CMD[0], args=[*CMD[1:], *self.scope, "--mcp"])
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as client:
                info = await client.initialize()
                self.assertEqual(info.serverInfo.name, "did-it-search")
                tools = (await client.list_tools()).tools
                self.assertEqual([t.name for t in tools], [TOOL])
                self.assertTrue(all(t.outputSchema and t.annotations.openWorldHint is False for t in tools))
                error = await client.call_tool(TOOL, BAD)
                self.assertTrue(error.isError)
                self.assertNotIn("private", str(error))
                reply = await client.call_tool(TOOL, ARGS)
                self.assertFalse(reply.isError, reply.content)
                data = reply.structuredContent
                self.assertEqual(data, json.loads(reply.content[0].text))
                self.assertEqual(data["status"], "partial")
                self.assertNotIn("legacy_export", str(data))
                self.assertTrue(data["next_step"]["requires_approval"])
                for i in range(5):
                    (self.root / f"visible{i}.py").write_text("legacy_export()")
                hint = await client.call_tool(TOOL, {"pattern": "LEGACY_EXPORT"})
                self.assertFalse(hint.isError, hint.content)
                self.assertEqual(hint.structuredContent["next_step"],
                                 {"action": "retry_ignore_case", "ignore_case": True})
                folded = await client.call_tool(TOOL, {"pattern": "LEGACY_EXPORT", "ignore_case": True})
                self.assertFalse(folded.isError, folded.content)
                matches = await client.call_tool(TOOL, ARGS)
                self.assertEqual(folded.structuredContent, matches.structuredContent)
                self.assertEqual(matches.structuredContent["matching_files"], 5)
                self.assertEqual(len(matches.structuredContent["matching_paths"]), 3)
                self.assertEqual(matches.structuredContent, json.loads(matches.content[0].text))
                hit = await client.call_tool(TOOL, {"pattern": "absent", "path": "missing"})
                self.assertEqual(hit.structuredContent["status"], "missing_path")

    @unittest.skipUnless(find_spec("mcp"), "Install the mcp extra to test stdio")
    def test_mcp_worker_creation_failure(self):
        asyncio.run(asyncio.wait_for(self.retry_search(), timeout=60))

    async def retry_search(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        script = """
import asyncio, sys
from unittest.mock import Mock
from diditsearch import agent_cli

def fail_once(coro):
    agent_cli.asyncio = asyncio
    coro.close()
    raise MemoryError("worker creation failed")

agent_cli.asyncio = Mock(wraps=asyncio, create_task=fail_once)
sys.exit(agent_cli.main())
"""
        params = StdioServerParameters(command=sys.executable, args=["-c", script, *self.scope, "--mcp"])
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                error = await client.call_tool(TOOL, ARGS)
                self.assertTrue(error.isError)
                self.assertIn("worker creation failed", error.content[0].text)
                reply = await client.call_tool(TOOL, ARGS)
                self.assertFalse(reply.isError, reply.content)
                self.assertEqual(reply.structuredContent["status"], "partial")

    @unittest.skipUnless(find_spec("mcp"), "Install the mcp extra to test stdio")
    def test_mcp_cancellation(self):
        asyncio.run(asyncio.wait_for(self.cancel_search(), timeout=90))

    async def cancel_search(self):
        # A real child signals readiness before blocking. Record worker lifetimes
        # independently of the SDK's cancellation replies.
        script = """
import sys, time
from diditsearch import agent_cli
from diditsearch.explain import _Limit, _Ripgrep

original = agent_cli._call
def observe(name, args, root):
    pattern = args['pattern']
    with (root / 'events').open('a') as log:
        print('start', pattern, file=log, flush=True)
        try:
            if pattern.startswith('slow'):
                rg = _Ripgrep(time.monotonic() + 30, sys.executable)
                code = f"import pathlib,time; pathlib.Path('{pattern}').touch(); time.sleep(60)"
                rg.command = (sys.executable, '-c', code)
                try:
                    rg.run(root)
                except _Limit:
                    if not rg.stop.is_set():
                        raise
                finally:
                    # Keep cleanup pending through a duplicate cancel and a ping.
                    (root / 'stopping').touch()
                    while not (root / 'release').exists():
                        time.sleep(0.05)
            return original(name, args, root)
        finally:
            print('end', pattern, file=log)

agent_cli._call = observe
sys.exit(agent_cli.main())
"""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, *self.scope, "--mcp",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def send(method, params, **fields):
            msg = dict(jsonrpc="2.0", method=method, params=params, **fields)
            proc.stdin.write(json.dumps(msg).encode() + b"\n")

        def call(i, pattern):
            send("tools/call", dict(name=TOOL, arguments=dict(pattern=pattern)), id=i)

        async def started(pattern):
            while not (self.root / pattern).exists():
                await asyncio.sleep(0.05)

        try:
            send("initialize", dict(protocolVersion="2025-11-25", capabilities={},
                                    clientInfo=dict(name="test", version="1")), id=0)
            self.assertIn("result", json.loads(await proc.stdout.readline()))
            send("notifications/initialized", {})
            call(1, "slow1")
            await started("slow1")
            call(2, "queued")
            for i in (2, 1):
                send("notifications/cancelled", dict(requestId=i))
                self.assertEqual(json.loads(await proc.stdout.readline())["id"], i)
            await asyncio.wait_for(started("stopping"), timeout=15)
            send("notifications/cancelled", dict(requestId=1))
            call(3, "normal")
            send("ping", {}, id=4)
            self.assertEqual(json.loads(await proc.stdout.readline())["id"], 4)
            (self.root / "release").touch()
            reply = json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=15))
            self.assertEqual(reply["id"], 3)
            self.assertFalse(reply["result"].get("isError"))
            events = (self.root / "events").read_text().splitlines()
            self.assertEqual(events, ["start slow1", "end slow1", "start normal", "end normal"])
        finally:
            (self.root / "release").touch()
            proc.stdin.close()
            await proc.wait()
        self.assertEqual((proc.returncode, await proc.stderr.read()), (0, b""))


class AgentEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.command = [*CMD, "--root", str(self.root)]

    def cases(self):
        caller = self.root / "caller.py"
        caller.write_text("legacy_export()")
        rules = self.root / ".gitignore"
        rules.write_text("build/{\n")
        for path in (".", "caller.py"):
            yield path, {**ARGS, "path": path}, "partial", "review_ignore_rules", []
        rules.unlink()
        caller.unlink()

        if os.name == "nt":
            with self.subTest(names="POSIX"):
                self.skipTest("Requires POSIX filenames and long paths")
            return

        main = self.root / "main.py"
        main.write_text("other")
        for label, name in [("colon", ".hook:legacy"), ("control", ".hook\nlegacy"),
                            ("backslash", r".hook\legacy"), ("long", ("x" * 128 + "/") * 8 + ".hook")]:
            hidden = self.root / name
            hidden.parent.mkdir(parents=True, exist_ok=True)
            hidden.write_text("legacy_export()")
            yield label, ARGS, "no_match", "report_scoped_miss", []
            hidden.unlink()

        (self.root / ".hook:legacy").write_text("legacy_export()")
        main.unlink()
        yield "empty", ARGS, "no_files", "review_exclusions", []
        main.write_text("legacy_export()")
        yield "hit", ARGS, "matched", "report_match", []
        (self.root / ".visible").write_text("legacy_export()")
        yield "mixed", {**ARGS, "pattern": "absent"}, "no_match", "report_scoped_miss", [
            {"path": ".visible", "kind": "hidden", "is_dir": False}
        ]

    async def check_cases(self, call):
        for label, args, status, action, skipped in self.cases():
            with self.subTest(case=label, status=status, action=action):
                result = await call(args)
                step = {"action": action}
                if action.startswith("review_"):
                    step["requires_approval"] = True
                expected = dict(schema_version=1, status=status, coverage_complete=status != "partial",
                                files_searched={"partial": None, "no_files": 0}.get(status, 1),
                                skipped_paths=skipped, matching_files=int(status == "matched"),
                                matching_paths=["main.py"] if status == "matched" else [], next_step=step)
                if status != "partial":
                    expected["skipped_paths_withheld"] = True
                    message = {"matched": "Match found. Searched 1 text file.",
                               "no_files": "No text files searched.",
                               "no_match": "No match in the 1 text file searched."}
                    counts = "2 hidden or ignored files" if skipped else "1 hidden or ignored file"
                    expected["summary"] = f"{message[status]} Skipped {counts}."
                self.assertEqual(result, expected)

    def test_python_evidence(self):
        async def call(args):
            return diagnose_search(self.root, **args)

        asyncio.run(self.check_cases(call))

    def test_json_evidence(self):
        async def call(args):
            run = subprocess.run([*self.command, "--call", TOOL], input=json.dumps(args).encode(),
                                 capture_output=True, timeout=60)
            self.assertEqual((run.returncode, run.stderr), (0, b""))
            return json.loads(run.stdout)

        asyncio.run(self.check_cases(call))

    @unittest.skipUnless(find_spec("mcp"), "Install the mcp extra to test stdio")
    def test_mcp_evidence(self):
        asyncio.run(asyncio.wait_for(self.session(), timeout=60))

    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=self.command[0], args=[*self.command[1:], "--mcp"])
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()

                async def call(args):
                    reply = await client.call_tool(TOOL, args)
                    self.assertFalse(reply.isError, reply.content)
                    self.assertEqual(reply.structuredContent, json.loads(reply.content[0].text))
                    return reply.structuredContent

                await self.check_cases(call)
