"""Verify JSON and real MCP stdio calls without a model or API key."""

import asyncio
import json
import subprocess
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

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

    def test_json_and_discovery(self):
        def cli(*args, data=b""):
            return subprocess.run([*CMD, *args], input=data, capture_output=True, timeout=60)

        schema = cli("--describe")
        self.assertEqual((schema.returncode, schema.stderr), (0, b""))
        tools = json.loads(schema.stdout)["tools"]
        self.assertEqual([t["name"] for t in tools], [TOOL])
        self.assertFalse(tools[-1]["inputSchema"]["additionalProperties"])
        output = tools[0]["outputSchema"]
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
        self.assertEqual(result["next_step"], {"action": "review_file", "path": "caller.py", "requires_approval": True})
        for raw in (b"{", b"[]", b" " * 65537, json.dumps(BAD).encode()):
            err = cli(*call, data=raw)
            self.assertEqual((err.returncode, err.stdout), (2, b""))
            self.assertIn("error", json.loads(err.stderr))
            self.assertNotIn(b"private", err.stderr)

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
                matches = await client.call_tool(TOOL, ARGS)
                self.assertEqual(matches.structuredContent["matching_files"], 5)
                self.assertEqual(len(matches.structuredContent["matching_paths"]), 3)
                self.assertEqual(matches.structuredContent, json.loads(matches.content[0].text))
                hit = await client.call_tool(TOOL, {"pattern": "absent", "path": "missing"})
                self.assertEqual(hit.structuredContent["status"], "missing_path")
