# The one line on real servers: the official MCP package for Python, version 1 and version 2, and
# FastMCP. Each test runs against whichever of them is installed, with that package's own client.
import asyncio
import importlib.util
import json
import unittest

import mindthedragons._recorder as _memory_for_tests

# The switches are remembered in a folder of the tests' own, never in this computer's cache folder.
import tempfile

_memory_for_tests.memory_folder = lambda _folder=tempfile.mkdtemp(prefix="mindthedragons-test"): _folder

import mindthedragons
from mindthedragons import _recorder, flush, identify, track

HAS_FASTMCP = importlib.util.find_spec("fastmcp") is not None
HAS_MCP = importlib.util.find_spec("mcp") is not None
MCP_2 = HAS_MCP and importlib.util.find_spec("mcp.server.mcpserver") is not None


class Sink:
    """Stands in for the ingest service."""

    def __init__(self):
        self.bodies = []
        self.answer = {}

    def send(self, method, address, headers, body, timeout):
        if body:
            self.bodies.append(json.loads(body))
        return 200, json.dumps(self.answer).encode()

    def calls(self):
        return [r for body in self.bodies for r in body["records"] if r["type"] == "tool_call"]

    def text(self):
        return json.dumps(self.bodies)


count = 0


def settings(sink, **more):
    """Each test gets its own address, so each gets its own recorder."""
    global count
    count += 1
    _recorder._default_send = sink.send
    return {"key": "test-key-not-real", "endpoint": f"https://ingest-{count}.test", **more}


def add_tools(server):
    @server.tool()
    def list_sightings(start_date: str, limit: int = 10) -> str:
        """List dragon sightings from a start date on."""
        if start_date == "2026-02-30":
            raise ValueError("The archive is closed: PRIVATE-ERROR-DETAIL")
        identify(project="project-77")
        return "3 sightings SECRET-ANSWER"

    return server


def servers():
    """One server of each kind that is installed: (what it is, the server, its low-level server or None)."""
    out = []
    if HAS_FASTMCP:
        from fastmcp import FastMCP

        out.append(("FastMCP", add_tools(FastMCP("dragons"))))
    if MCP_2:
        from mcp.server.mcpserver import MCPServer

        out.append(("official package, version 2", add_tools(MCPServer("dragons"))))
    elif HAS_MCP:
        from mcp.server.fastmcp import FastMCP as OfficialFastMCP

        out.append(("official package, version 1", add_tools(OfficialFastMCP("dragons"))))
    return out


async def use(server, calls):
    """Connects that package's own client in this process, lists the tools and makes the calls. Returns what the client got."""
    got = []
    if type(server).__module__.startswith("fastmcp"):
        from fastmcp import Client

        async with Client(server) as client:
            await client.list_tools()
            for arguments in calls:
                try:
                    got.append(str(await client.call_tool("list_sightings", arguments)))
                except Exception as error:
                    got.append(f"{type(error).__name__}: {error}")
    elif MCP_2:
        from mcp import Client

        async with Client(server) as client:
            await client.list_tools()
            for arguments in calls:
                got.append(str(await client.call_tool("list_sightings", arguments)))
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server._mcp_server) as client:
            await client.list_tools()
            for arguments in calls:
                got.append(str(await client.call_tool("list_sightings", arguments)))
    return got


GOOD = {"start_date": "2026-11-01"}
BAD = {"start_date": 5, "limit": "many"}
FAILS = {"start_date": "2026-02-30"}


@unittest.skipUnless(HAS_MCP or HAS_FASTMCP, "no MCP package is installed")
class The_one_line(unittest.TestCase):
    def test_it_records_a_success_a_rejected_call_with_its_inputs_and_a_failure(self):
        for what, server in servers():
            with self.subTest(what):
                sink = Sink()
                track(server, **settings(sink, identify=lambda seen: {"user": "user-4711"}))
                asyncio.run(use(server, [GOOD, BAD, FAILS]))
                self.assertTrue(flush(10))
                calls = sink.calls()
                self.assertEqual([(c["tool"], c["outcome"]) for c in calls], [("list_sightings", "success"), ("list_sightings", "invalid_arguments"), ("list_sightings", "error")])
                self.assertEqual(sorted(calls[1]["invalid_inputs"], key=lambda one: one["name"]), [{"name": "limit", "reason": "wrong_type"}, {"name": "start_date", "reason": "wrong_type"}])
                self.assertEqual(calls[1]["failure_kind"], "validation")
                self.assertIsInstance(calls[0]["duration_ms"], int)
                self.assertTrue(calls[0]["client"])
                self.assertIs(calls[0]["answer_empty"], False)
                self.assertGreater(calls[0]["input_bytes"], 0)
                # Who the call is for: what the setting says and what the tool's own code noted, both scrambled.
                self.assertEqual([one["name"] for one in calls[0]["identity"]], ["user", "project"])
                # Nothing an agent sent and nothing a tool sent back left the server.
                for never in ["SECRET-ANSWER", "PRIVATE-ERROR-DETAIL", "2026-11-01", "many", "user-4711", "project-77"]:
                    self.assertNotIn(never, sink.text())

    def test_the_ai_app_gets_exactly_the_answers_it_gets_without_tracking(self):
        for (what, plain), (_, tracked) in zip(servers(), servers()):
            with self.subTest(what):
                track(tracked, **settings(Sink()))
                calls = [GOOD, BAD, FAILS, {}]
                self.assertEqual(asyncio.run(use(tracked, calls)), asyncio.run(use(plain, calls)))
                flush(10)

    def test_with_no_key_it_does_nothing_and_a_broken_setting_never_reaches_the_server(self):
        for what, server in servers():
            with self.subTest(what):
                sink = Sink()
                self.assertIs(track(server, key="", endpoint="https://ingest.test"), server)
                self.assertIs(track(server, key=None, endpoint=None), server)

                def broken(seen):
                    raise RuntimeError("identify is broken")

                track(server, **settings(sink, identify=broken, still_working=broken))
                got = asyncio.run(use(server, [GOOD]))
                self.assertIn("3 sightings", got[0])
                flush(10)
                self.assertEqual([c["outcome"] for c in sink.calls()], ["success"])
                # The broken setting said nothing. What the tool noted itself is still there.
                self.assertEqual([one["name"] for one in sink.calls()[0]["identity"]], ["project"])

    def test_giving_the_same_server_twice_records_each_call_once(self):
        for what, server in servers():
            with self.subTest(what):
                sink = Sink()
                given = settings(sink)
                track(server, **given)
                track(server, **given)
                asyncio.run(use(server, [GOOD]))
                flush(10)
                self.assertEqual(len(sink.calls()), 1)


if __name__ == "__main__":
    unittest.main()
