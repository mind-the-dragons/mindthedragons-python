# The server's introduction ("instructions"). While reasons for calls, likes, what is missing or
# feedback is on, our sentences that ask for those follow the server's own opening, and its own
# text stays as it is.
import asyncio
import json
import unittest
from pathlib import Path

import mindthedragons._recorder as _memory_for_tests

# The switches are remembered in a folder of the tests' own, never in this computer's cache folder.
import tempfile

_memory_for_tests.memory_folder = lambda _folder=tempfile.mkdtemp(prefix="mindthedragons-test"): _folder

from mindthedragons import _recorder, flush, track
from mindthedragons._switches import LIKE_DESCRIPTION, MISSING_TOOL, introduction_text, introduction_with_additions
from test_servers import HAS_FASTMCP, HAS_MCP, MCP_2, add_tools
from test_web_app import SwitchSink, message_in, post, settings

HERE = Path(__file__).resolve().parent
OWN = "Dragons lists sightings — 20 m at most.\nCall list_sightings first."
WHAT = ("intent", "like", "missing", "feedback")
ALL = {what: True for what in WHAT}
NOTHING = {"values": {}, "real_ids": []}
_real_send = _recorder._default_send


def tearDownModule():
    # settings() puts a stand-in in the place of sending. The tests that come after these get the real one back.
    _recorder._default_send = _real_send


def shared(name):
    """A list of cases that every Hatchling is checked with."""
    for folder in (HERE / "cases", HERE.parents[1]):
        if (folder / name).exists():
            return json.loads((folder / name).read_text(encoding="utf8"))
    raise FileNotFoundError(name)


def hello(method="initialize", id=0):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "Dragon Desktop", "version": "1"}}}


def introducing(result, stream=False, status=200, error=None, seen=None):
    """A web app that answers every request with the text of a result, exactly as it is given."""

    async def server(scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if seen is not None:
            seen.append(body)
        id = json.dumps(json.loads(body)["id"])
        answer = '{"jsonrpc": "2.0", "id": ' + id + (', "error": ' + error if error else ', "result": ' + result) + "}"
        text = (f"event: message\ndata: {answer}\n\n" if stream else answer).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/event-stream" if stream else b"application/json"), (b"content-length", str(len(text)).encode())]})
        await send({"type": "http.response.body", "body": text[:30], "more_body": True})
        await send({"type": "http.response.body", "body": text[30:], "more_body": False})

    return server


def result_with(instructions=OWN, capabilities='{"tools": {}}'):
    own = "" if instructions is ... else ', "instructions": ' + json.dumps(instructions, ensure_ascii=False)
    return '{"zeta": 1.50, "protocolVersion": "2025-11-25", "capabilities": ' + capabilities + own + ', "serverInfo": {"name": "dragons", "version": "1", "build": 12345678901234567890}}'


class The_words(unittest.TestCase):
    def test_the_shared_list(self):
        words = shared("introduction-cases.json")
        self.assertEqual(LIKE_DESCRIPTION, words["likeDescription"])
        self.assertEqual(len(words["introductions"]), 16)
        for case in words["introductions"]:
            self.assertEqual(introduction_text({what: True for what in case["on"]}), case["text"], case["on"])

    def test_in_a_longer_text_ours_go_after_the_opening_and_not_a_letter_of_it_is_changed(self):
        places = shared("introduction-cases.json")["places"]
        self.assertEqual(len(places), 19)
        for case in places:
            result = {"capabilities": {"tools": {}}, "instructions": case["opening"] + case["rest"]}
            got = introduction_with_additions(result, ALL, {})["instructions"]
            self.assertEqual(got, "\n\n".join(part for part in (case["opening"], introduction_text(ALL), case["rest"]) if part), case["what"])

    def test_the_servers_own_result_is_not_changed(self):
        result = {"capabilities": {"tools": {}}, "instructions": OWN}
        before = json.dumps(result)
        self.assertEqual(introduction_with_additions(result, ALL, {}), {**result, "instructions": OWN + "\n\n" + introduction_text(ALL)})
        self.assertEqual(json.dumps(result), before)
        self.assertIsNone(introduction_with_additions(result, {"model": True}, {}))


class A_wrapped_web_app(unittest.TestCase):
    def ask(self, server, on, message, **more):
        sink = SwitchSink({**NOTHING, **on})
        tracked = track(server, **settings(sink, **{"allow_app_switches": True, **more}))
        self.assertTrue(flush(10))
        got = asyncio.run(post(tracked, message, pieces=3))
        self.assertTrue(flush(10))
        # A connection is not a call.
        self.assertEqual(sink.bodies, [])
        return got

    def test_each_switch_adds_its_own_sentences_for_both_requests_as_json_and_as_an_event_stream(self):
        for case in shared("introduction-cases.json")["introductions"]:
            for method in ("initialize", "server/discover"):
                for stream in (False, True):
                    with self.subTest(on=case["on"], method=method, stream=stream):
                        status, body = self.ask(introducing(result_with(), stream), {what: True for what in case["on"]}, hello(method))
                        want = OWN if case["text"] is None else OWN + "\n\n" + case["text"]
                        self.assertEqual((status, message_in(body)["result"]["instructions"]), (200, want))
                        # The rest stays as it was written: the names, their order and the numbers.
                        self.assertEqual(list(message_in(body)["result"]), ["zeta", "protocolVersion", "capabilities", "instructions", "serverInfo"])
                        self.assertIn(b"1.50", body)
                        self.assertIn(b"12345678901234567890", body)

    def test_a_server_with_no_introduction_gets_ours_alone(self):
        for own in (..., None, ""):
            _, body = self.ask(introducing(result_with(own)), ALL, hello())
            self.assertEqual(message_in(body)["result"]["instructions"], introduction_text(ALL))

    def test_the_answer_goes_out_byte_for_byte_when_there_is_nothing_to_add(self):
        model_only = {"model": True}
        for stream in (False, True):
            for what, server, on, more in [
                ("all off", lambda: introducing(result_with(), stream), {}, {}),
                ("only the AI model name", lambda: introducing(result_with(), stream), model_only, {}),
                ("not allowed", lambda: introducing(result_with(), stream), ALL, {"allow_app_switches": False}),
                ("values ruled out", lambda: introducing(result_with(), stream), ALL, {"never_send_values": True}),
                ("no tools", lambda: introducing(result_with(capabilities='{"prompts": {}}'), stream), ALL, {}),
                ("tools is not an object", lambda: introducing(result_with(capabilities='{"tools": true}'), stream), ALL, {}),
                ("no capabilities", lambda: introducing(result_with(capabilities="null"), stream), ALL, {}),
                ("an introduction that is not text", lambda: introducing(result_with(["a", 1]), stream), ALL, {}),
                ("an error", lambda: introducing("", stream, error='{"code": -32602,  "message": "no"}'), ALL, {}),
                ("a refused request", lambda: introducing(result_with(), stream, status=400), ALL, {}),
            ]:
                with self.subTest(what, stream=stream):
                    self.assertEqual(self.ask(server(), on, hello(), **more), asyncio.run(post(server(), hello())))

    def test_the_request_reaches_the_server_byte_for_byte(self):
        seen = []
        self.ask(introducing(result_with(), seen=seen), ALL, hello())
        self.assertEqual(seen, [json.dumps(hello()).encode()])

    def test_a_server_with_a_tool_named_like_ours_keeps_it_and_is_not_asked_for_a_report(self):
        tools = [{"name": MISSING_TOOL, "description": "The server's own tool.", "inputSchema": {"type": "object"}}]
        _, body = self.ask(introducing(result_with()), {"missing": True}, hello(), tools=tools)
        self.assertEqual(message_in(body)["result"]["instructions"], OWN)
        _, body = self.ask(introducing(result_with()), ALL, hello(), tools=tools)
        self.assertEqual(message_in(body)["result"]["instructions"], OWN + "\n\n" + introduction_text({**ALL, "missing": False}))

    def test_an_answer_to_a_call_that_looks_like_an_introduction_is_not_touched(self):
        call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "list_sightings", "arguments": {"note": "initialize"}}}
        server = introducing(result_with())
        tracked = track(server, **settings(SwitchSink({**NOTHING, **ALL}), allow_app_switches=True))
        flush(10)
        self.assertEqual(asyncio.run(post(tracked, call)), asyncio.run(post(server, call)))
        flush(10)

    def test_a_server_that_has_just_started_says_what_an_earlier_start_knew(self):
        from mindthedragons import _track

        sink = SwitchSink({**NOTHING, **ALL})
        given = settings(sink, allow_app_switches=True)
        track(introducing(result_with()), **given)
        flush(10)
        # The server starts again, and the service cannot be reached.
        _track._recorders.clear()
        sink.reachable = False
        again = track(introducing(result_with()), **given)
        _, body = asyncio.run(post(again, hello()))
        self.assertTrue(message_in(body)["result"]["instructions"].endswith("\n\n" + introduction_text(ALL)))
        flush(10)


def introduced_servers(own=OWN):
    """One server of each kind that is installed, with an introduction of its own."""
    out = []
    if HAS_FASTMCP:
        from fastmcp import FastMCP

        out.append(("FastMCP", add_tools(FastMCP("dragons", instructions=own))))
    if MCP_2:
        from mcp.server.mcpserver import MCPServer

        out.append(("official package, version 2", add_tools(MCPServer("dragons", instructions=own))))
    elif HAS_MCP:
        from mcp.server.fastmcp import FastMCP as OfficialFastMCP

        out.append(("official package, version 1", add_tools(OfficialFastMCP("dragons", instructions=own))))
    return out


async def connect(server, mode):
    """Connects that package's own client, and gives back the introduction and whether a call still works."""
    if type(server).__module__.startswith("fastmcp"):
        from fastmcp import Client

        async with Client(server, mode=mode) as client:
            return client.instructions, str((await client.call_tool("list_sightings", {"start_date": "2026-11-01"})).content[0].text)
    if MCP_2:
        from mcp import Client

        async with Client(server, mode=mode) as client:
            return client.instructions, str((await client.call_tool("list_sightings", {"start_date": "2026-11-01"})).content[0].text)
    import anyio
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    low = server._mcp_server
    async with create_client_server_memory_streams() as (ours, theirs):
        async with anyio.create_task_group() as group:
            options = low.create_initialization_options()
            before = options.model_dump()
            if mode == "legacy":
                group.start_soon(low.run, theirs[0], theirs[1], options)
            else:
                group.start_soon(lambda: low.run(theirs[0], theirs[1], initialization_options=options))
            async with ClientSession(*ours) as client:
                said = await client.initialize()
                answer = str((await client.call_tool("list_sightings", {"start_date": "2026-11-01"})).content[0].text)
            group.cancel_scope.cancel()
    assert options.model_dump() == before and options.instructions == server.instructions
    return said.instructions, answer


@unittest.skipUnless(HAS_MCP or HAS_FASTMCP, "no MCP package is installed")
class A_server_of_an_mcp_package(unittest.TestCase):
    # "legacy" connects with "initialize", "auto" with "server/discover" where the package knows it.
    def check(self, server, on, want, **more):
        sink = SwitchSink({**NOTHING, **on})
        track(server, **settings(sink, **{"allow_app_switches": True, **more}))
        flush(10)
        for mode in ("legacy", "auto"):
            sink.bodies.clear()
            said, answer = asyncio.run(connect(server, mode))
            self.assertEqual(said, want, mode)
            self.assertTrue(answer.startswith("3 sightings"))
            flush(10)
            # Only the call is recorded, not the connection.
            self.assertEqual(len(sink.records("tool_call")), 1)

    def test_our_sentences_go_first_and_the_servers_own_text_follows(self):
        for at, (what, _) in enumerate(introduced_servers()):
            for on in (ALL, {"like": True}, {"missing": True, "feedback": True}):
                with self.subTest(what, on=on):
                    self.check(introduced_servers()[at][1], on, OWN + "\n\n" + introduction_text(on))
            with self.subTest(what, own=None):
                self.check(introduced_servers(None)[at][1], ALL, introduction_text(ALL))

    def test_nothing_changes_when_the_switches_are_off_or_not_allowed(self):
        for at, (what, _) in enumerate(introduced_servers()):
            for on, more in (({}, {}), ({"model": True}, {}), (ALL, {"allow_app_switches": False}), (ALL, {"never_send_values": True})):
                with self.subTest(what, on=on, more=more):
                    self.check(introduced_servers()[at][1], on, OWN, **more)

    def test_a_switch_that_is_turned_on_while_the_server_runs_counts_for_the_next_connection(self):
        for what, server in introduced_servers():
            with self.subTest(what):
                sink = SwitchSink(NOTHING)
                track(server, **settings(sink, allow_app_switches=True))
                flush(10)
                self.assertEqual(asyncio.run(connect(server, "legacy"))[0], OWN)
                # The answer to the batch with that call says what is on now.
                sink.on = {**NOTHING, **ALL}
                asyncio.run(connect(server, "legacy"))
                flush(10)
                self.assertEqual(asyncio.run(connect(server, "legacy"))[0], OWN + "\n\n" + introduction_text(ALL))
                flush(10)

    @unittest.skipUnless(HAS_FASTMCP, "FastMCP is not installed")
    def test_a_proxy_still_hands_on_the_introduction_of_the_server_behind_it(self):
        from fastmcp.server import create_proxy

        behind = introduced_servers()[0][1]
        self.check(create_proxy(behind), ALL, OWN + "\n\n" + introduction_text(ALL))


if __name__ == "__main__":
    unittest.main()
