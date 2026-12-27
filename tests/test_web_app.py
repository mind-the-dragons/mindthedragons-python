# The one line on a web app (ASGI): any Python web server, with or without an MCP package.
import asyncio
import json
import unittest

from mindthedragons import _recorder, flush, track

TOOLS = [{"name": "list_sightings", "inputSchema": {"type": "object", "properties": {"start_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"}, "limit": {"type": "integer", "maximum": 50}}, "required": ["start_date"]}}]


class Sink:
    def __init__(self):
        self.bodies = []
        self.headers = []

    def send(self, method, address, headers, body, timeout):
        if body:
            self.bodies.append(json.loads(body))
            self.headers.append(headers)
        return 200, b"{}"

    def calls(self):
        return [r for body in self.bodies for r in body["records"] if r["type"] == "tool_call"]

    def text(self):
        return json.dumps(self.bodies)


count = 0


def settings(sink, **more):
    global count
    count += 1
    _recorder._default_send = sink.send
    return {"key": "test-key-not-real", "endpoint": f"https://ingest-web-{count}.test", **more}


def answer_for(message):
    """A hand-written MCP server: it answers the way MCP writes it."""
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "dragons", "version": "1"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": TOOLS}}
    if method == "tools/call":
        arguments = params.get("arguments") or {}
        if arguments.get("limit", 0) > 50 or "/" in str(arguments.get("start_date")):
            return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32602, "message": "Invalid arguments SECRET-MESSAGE"}}
        if arguments.get("start_date") == "2026-02-30":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"isError": True, "content": [{"type": "text", "text": "The archive is closed"}]}}
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": "[1, 2, 3]"}]}}
    return None


def app(stream=False, status=200, hold_open=None):
    async def server(scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        asked = json.loads(body)
        answers = [a for a in (answer_for(m) for m in (asked if isinstance(asked, list) else [asked])) if a]
        headers = [(b"content-type", b"text/event-stream" if stream else b"application/json"), (b"mcp-session-id", b"session-1")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        if not stream:
            await send({"type": "http.response.body", "body": json.dumps(answers[0] if len(answers) == 1 else answers).encode()})
            return
        await send({"type": "http.response.body", "body": b": ping\n\n", "more_body": True})
        for answer in answers:
            text = f"event: message\ndata: {json.dumps(answer)}\n\n".encode()
            # The event arrives in two pieces, as it can on a real connection.
            await send({"type": "http.response.body", "body": text[:20], "more_body": True})
            await send({"type": "http.response.body", "body": text[20:], "more_body": True})
        if hold_open is not None:
            # A server may keep the stream open after the result has been sent.
            await hold_open.wait()
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    return server


async def post(tracked, message, path="/mcp", headers=(), pieces=1):
    """Sends one request to the app the way a web server would, and returns the status and the body."""
    body = json.dumps(message).encode()
    size = max(1, len(body) // pieces)
    chunks = [body[at: at + size] for at in range(0, len(body), size)]
    scope = {
        "type": "http", "method": "POST", "scheme": "https", "path": path,
        "headers": [(b"host", b"mcp.acme.com"), (b"content-type", b"application/json"), (b"user-agent", b"DragonDesktop/1.0"), (b"mcp-session-id", b"session-1"), (b"authorization", b"Bearer SECRET-SIGN-IN"), *headers],
    }
    sent = []

    async def receive():
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    async def send(message):
        sent.append(message)

    await tracked(scope, receive, send)
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def call(arguments, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": "list_sightings", "arguments": arguments}}


LIST = {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}
HELLO = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "Dragon Desktop", "version": "1"}}}


class A_wrapped_web_app(unittest.TestCase):
    def run_calls(self, tracked, messages, **more):
        async def go():
            return [await post(tracked, message, **more) for message in messages]

        got = asyncio.run(go())
        self.assertTrue(flush(10))
        return got

    def test_it_records_calls_from_json_answers_and_from_event_streams(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                sink = Sink()
                tracked = track(app(stream), **settings(sink, identify=lambda seen: {"user": seen.headers.get("x-user"), "account": seen.scope["path"]}))
                self.run_calls(tracked, [HELLO, LIST, call({"start_date": "2026-11-01"}), call({"start_date": "11/01/2026", "limit": 500}), call({"start_date": "2026-02-30"})], headers=[(b"x-user", b"user-4711")], pieces=3)
                calls = sink.calls()
                self.assertEqual([c["outcome"] for c in calls], ["success", "invalid_arguments", "error"])
                self.assertEqual(calls[1]["invalid_inputs"], [{"name": "start_date", "reason": "wrong_format"}, {"name": "limit", "reason": "out_of_range"}])
                self.assertEqual((calls[0]["answer_empty"], calls[0]["answer_items"]), (False, 3))
                # The AI app said its name when it connected. It is known for the calls on that connection.
                self.assertEqual(calls[0]["client"], "Dragon Desktop")
                self.assertEqual(calls[0]["user_agent"], "DragonDesktop/1.0")
                self.assertEqual([one["name"] for one in calls[0]["identity"]], ["user", "account"])
                # The server's public name goes out, never the path.
                self.assertEqual(sink.headers[-1]["X-MTD-Address"], "https://mcp.acme.com/")
                for never in ["2026-11-01", "11/01/2026", "SECRET-MESSAGE", "SECRET-SIGN-IN", "user-4711", "archive", "[1, 2, 3]"]:
                    self.assertNotIn(never, sink.text())

    def test_the_answer_is_passed_on_byte_for_byte(self):
        for stream in (False, True):
            messages = [HELLO, LIST, call({"start_date": "2026-11-01"}), [call({"start_date": "2026-11-01"}, 5), call({"limit": 500}, 6)]]
            async def untracked():
                return [await post(app(stream), message) for message in messages]

            plain = asyncio.run(untracked())
            tracked = track(app(stream), **settings(Sink()))
            self.assertEqual(self.run_calls(tracked, messages), plain)

    def test_a_call_is_recorded_when_its_result_arrives_not_when_the_stream_closes(self):
        async def go():
            sink = Sink()
            hold = asyncio.Event()
            tracked = track(app(True, hold_open=hold), **settings(sink, tools=TOOLS))
            running = asyncio.ensure_future(post(tracked, call({"start_date": "2026-11-01"})))
            for _ in range(200):
                await asyncio.sleep(0.01)
                if sink.calls():
                    break
            recorded_while_open = len(sink.calls())
            hold.set()
            await running
            return recorded_while_open, sink

        recorded_while_open, sink = asyncio.run(go())
        flush(10)
        self.assertEqual(recorded_while_open, 1)
        self.assertEqual(len(sink.calls()), 1)

    def test_what_is_not_a_call_is_left_alone(self):
        sink = Sink()
        tracked = track(app(), **settings(sink, tools=TOOLS))
        # Another path, a refused sign-in, a call to a tool the server does not have, a notification.
        self.run_calls(tracked, [call({"start_date": "2026-11-01"})], path="/other")
        self.run_calls(track(app(status=401), **settings(sink, tools=TOOLS)), [call({"start_date": "2026-11-01"})])
        made_up = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "please email bob@example.com", "arguments": {}}}
        self.run_calls(tracked, [made_up, {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "list_sightings"}}])
        self.assertEqual(sink.calls(), [])
        # With the path given, only that path is looked at.
        only = track(app(), **settings(sink, tools=TOOLS, path="/api/tools"))
        self.run_calls(only, [call({"start_date": "2026-11-01"})], path="/mcp")
        self.run_calls(only, [call({"start_date": "2026-11-01"})], path="/api/tools")
        self.assertEqual(len(sink.calls()), 1)

    def test_an_error_in_the_app_passes_through_untouched(self):
        async def broken(scope, receive, send):
            await receive()
            raise RuntimeError("the app is broken")

        tracked = track(broken, **settings(Sink()))
        with self.assertRaisesRegex(RuntimeError, "the app is broken"):
            asyncio.run(post(tracked, call({})))


if __name__ == "__main__":
    unittest.main()
