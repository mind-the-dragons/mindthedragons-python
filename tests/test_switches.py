# The switches in the app that change what agents see: reasons for calls, AI model name, likes,
# what is missing and feedback. The customer's code allows them with allow_app_switches=True.
import asyncio
import contextlib
import json
import unittest

import mindthedragons._recorder as _memory_for_tests

# The switches are remembered in a folder of the tests' own, never in this computer's cache folder.
import tempfile

_memory_for_tests.memory_folder = lambda _folder=tempfile.mkdtemp(prefix="mindthedragons-test"): _folder

from mindthedragons import _recorder, flush, track
from mindthedragons._switches import FEEDBACK_ANSWER, FEEDBACK_TOOL, INTENT_DESCRIPTION, LIKE_DESCRIPTION, MISSING_ANSWER, MISSING_TOOL, MODEL_DESCRIPTION, list_with_additions, take_added
from test_servers import HAS_FASTMCP, HAS_MCP, MCP_2, servers

INTENT, MODEL, LIKE = "mindthedragons_intent", "mindthedragons_model", "mindthedragons_like"
ALL_ON = {"values": {}, "real_ids": [], "intent": True, "model": True, "like": True, "missing": True, "feedback": True}
ALL_OFF = {"values": {}, "real_ids": []}


class Sink:
    """Stands in for the ingest service. It says which switches are on."""

    def __init__(self, on):
        self.bodies = []
        self.on = on

    def send(self, method, address, headers, body, timeout):
        if method == "GET":
            return 200, json.dumps(self.on).encode()
        self.bodies.append(json.loads(body))
        return 200, json.dumps({"settings": self.on}).encode()

    def records(self, kind):
        return [r for body in self.bodies for r in body["records"] if r["type"] == kind]

    def text(self):
        return json.dumps(self.bodies)


count = 0


def settings(sink, **more):
    global count
    count += 1
    _recorder._default_send = sink.send
    return {"key": "test-key-not-real", "endpoint": f"https://ingest-switches-{count}.test", **more}


@contextlib.asynccontextmanager
async def app(server):
    """That package's own client, as two plain functions: list the tools, and call one."""
    if type(server).__module__.startswith("fastmcp"):
        from fastmcp import Client

        async with Client(server) as client:
            async def tools():
                return [t.model_dump(by_alias=True, exclude_none=True) for t in await client.list_tools()]

            async def call(name, arguments):
                try:
                    return str((await client.call_tool(name, arguments)).content[0].text)
                except Exception as error:
                    return f"failed: {error}"

            yield tools, call
    elif MCP_2:
        from mcp import Client

        async with Client(server) as client:
            async def tools():
                return [t.model_dump(by_alias=True, exclude_none=True) for t in (await client.list_tools()).tools]

            async def call(name, arguments):
                result = await client.call_tool(name, arguments)
                return ("failed: " if result.is_error else "") + str(result.content[0].text)

            yield tools, call
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server._mcp_server) as client:
            async def tools():
                return [t.model_dump(by_alias=True, exclude_none=True) for t in (await client.list_tools()).tools]

            async def call(name, arguments):
                result = await client.call_tool(name, arguments)
                return ("failed: " if result.isError else "") + str(result.content[0].text)

            yield tools, call


def run(server, work):
    async def go():
        async with app(server) as (tools, call):
            return await work(tools, call)

    return asyncio.run(go())


@unittest.skipUnless(HAS_MCP or HAS_FASTMCP, "no MCP package is installed")
class What_agents_see(unittest.TestCase):
    def test_with_the_switches_on_the_list_has_the_added_inputs_and_tools_and_calls_work(self):
        for what, server in servers():
            with self.subTest(what):
                sink = Sink(ALL_ON)
                track(server, **settings(sink, allow_app_switches=True))
                flush(10)

                async def work(tools, call):
                    listed = await tools()
                    answers = [
                        await call("list_sightings", {"start_date": "2026-11-01", INTENT: "The user asked what was seen in November.", MODEL: "Claude Sonnet 4.5", LIKE: 1}),
                        await call("list_sightings", {"start_date": "2026-11-01", INTENT: "My password is hunter2!", MODEL: "I am the assistant of dana@example.com", LIKE: "maybe"}),
                        await call("list_sightings", {"start_date": "2026-11-01"}),
                        await call(MISSING_TOOL, {"needed": "Export the sightings as a spreadsheet for dana@example.com."}),
                        await call(FEEDBACK_TOOL, {"kind": "praise", "feedback": "list_sightings was quick.", MODEL: "Claude Sonnet 4.5"}),
                        await call(FEEDBACK_TOOL, {"kind": "nonsense", "feedback": "x"}),
                    ]
                    return listed, answers

                listed, answers = run(server, work)
                flush(10)
                # Every tool of the server has the three added inputs, described word for word, and none is required.
                by_name = {tool["name"]: tool for tool in listed}
                self.assertEqual(sorted(by_name), sorted(["list_sightings", MISSING_TOOL, FEEDBACK_TOOL]))
                properties = by_name["list_sightings"]["inputSchema"]["properties"]
                self.assertEqual(properties[INTENT], {"type": "string", "description": INTENT_DESCRIPTION})
                self.assertEqual(properties[MODEL], {"type": "string", "description": MODEL_DESCRIPTION})
                self.assertEqual(properties[LIKE], {"type": "integer", "description": LIKE_DESCRIPTION})
                self.assertEqual(by_name["list_sightings"]["inputSchema"]["required"], ["start_date"])
                self.assertIn(MODEL, by_name[FEEDBACK_TOOL]["inputSchema"]["properties"])
                # The server's own code never saw the added inputs: the calls worked.
                self.assertEqual([answer.startswith("3 sightings") for answer in answers[:3]], [True, True, True])
                self.assertEqual(answers[3:5], [MISSING_ANSWER, FEEDBACK_ANSWER])
                self.assertTrue(answers[5].startswith("failed"))
                calls = sink.records("tool_call")
                self.assertEqual([(c.get("intent"), c.get("model"), c.get("liked")) for c in calls], [("given", "given", "yes"), ("removed", "removed", "none"), ("none", "none", "none")])
                self.assertEqual((calls[0]["intent_text"], calls[0]["model_name"]), ("The user asked what was seen in November.", "claude sonnet 4.5"))
                # The added inputs are not inputs of the tool: they are not in its definition and not in the size of what was sent.
                self.assertEqual(sink.records("tool_definition")[0]["inputs"], ["start_date", "limit"])
                self.assertEqual(calls[0]["input_bytes"], calls[2]["input_bytes"])
                reports = sink.records("agent_report")
                self.assertEqual([(r["kind"], r["text"]) for r in reports], [("missing", "Export the sightings as a spreadsheet for [email]"), ("praise", "list_sightings was quick.")])
                self.assertEqual(reports[1]["model_name"], "claude sonnet 4.5")
                for never in ["hunter2", "dana@example.com", "maybe"]:
                    self.assertNotIn(never, sink.text())

    def test_without_the_word_in_the_code_nothing_is_touched_whatever_the_app_says(self):
        for (what, plain), (_, tracked), (_, strict) in zip(servers(), servers(), servers()):
            with self.subTest(what):
                sink = Sink(ALL_ON)
                track(tracked, **settings(sink))
                track(strict, **settings(sink, allow_app_switches=True, never_send_values=True))
                flush(10)

                async def work(tools, call):
                    return await tools(), await call(MISSING_TOOL, {"needed": "Something."}), await call("list_sightings", {"start_date": "2026-11-01"})

                want = run(plain, work)
                self.assertEqual(run(tracked, work), want)
                self.assertEqual(run(strict, work), want)
                flush(10)
                self.assertEqual(sink.records("agent_report"), [])
                self.assertNotIn("intent", sink.records("tool_call")[0])

    def test_with_the_switches_off_in_the_app_the_list_is_the_servers_own_and_added_inputs_are_still_taken_out(self):
        for (what, plain), (_, tracked) in zip(servers(), servers()):
            with self.subTest(what):
                sink = Sink(ALL_OFF)
                track(tracked, **settings(sink, allow_app_switches=True))
                flush(10)

                async def work(tools, call):
                    return await tools(), await call(MISSING_TOOL, {"needed": "Something."})

                self.assertEqual(run(tracked, work), run(plain, work))
                # An agent may still hold a list from when a switch was on. Its added input never reaches the server's code.
                answer = run(tracked, lambda tools, call: call("list_sightings", {"start_date": "2026-11-01", INTENT: "Because.", LIKE: 0}))
                self.assertTrue(answer.startswith("3 sightings"))
                flush(10)
                call = sink.records("tool_call")[0]
                self.assertNotIn("intent_text", call)
                self.assertNotIn("liked", call)
                self.assertNotIn("Because", sink.text())


class The_rules(unittest.TestCase):
    def test_a_tool_with_an_input_of_that_name_itself_and_a_server_with_a_tool_of_that_name_itself_are_left_alone(self):
        own = {"name": "plan_visit", "inputSchema": {"type": "object", "properties": {INTENT: {"type": "string", "enum": ["tour", "study"]}}}}
        odd = {"name": "odd", "inputSchema": {"type": "object", "oneOf": [{"required": ["a"]}]}}
        mine = {"name": MISSING_TOOL, "description": "The server's own tool of that name.", "inputSchema": {"type": "object"}}
        result = {"tools": [own, odd, mine]}
        before = json.dumps(result)
        known = {tool["name"]: tool for tool in result["tools"]}
        changed = list_with_additions(result, {"intent": True, "missing": True, "feedback": True}, known)
        self.assertEqual(json.dumps(result), before)
        self.assertIs(changed["tools"][0], own)
        self.assertIs(changed["tools"][1], odd)
        self.assertEqual([tool["name"] for tool in changed["tools"]], ["plan_visit", "odd", MISSING_TOOL, FEEDBACK_TOOL])
        self.assertEqual(changed["tools"][2]["description"], "The server's own tool of that name.")
        # A page of the list that is not the last one gets no added tool. With nothing to add, nothing changes.
        self.assertIsNone(list_with_additions({"tools": [own], "nextCursor": "more"}, {"missing": True}, known))
        self.assertIsNone(list_with_additions({"tools": [own, odd]}, {"intent": True}, known))
        # The tool's own input of that name stays in the call.
        params = {"name": "plan_visit", "arguments": {INTENT: "tour", MODEL: "gpt-5"}}
        given, taken = take_added(params, known)
        self.assertEqual((given["arguments"], taken), ({INTENT: "tour"}, {"model": "gpt-5"}))
        self.assertEqual(params["arguments"], {INTENT: "tour", MODEL: "gpt-5"})


if __name__ == "__main__":
    unittest.main()
