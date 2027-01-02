# The recorder: what it keeps, what it sends, and what it never sends.
import json
import socket
import threading
import time
import unittest

import mindthedragons._recorder as _memory_for_tests

# The switches are remembered in a folder of the tests' own, never in this computer's cache folder.
import tempfile

_memory_for_tests.memory_folder = lambda _folder=tempfile.mkdtemp(prefix="mindthedragons-test"): _folder
from datetime import datetime, timezone

from mindthedragons import Recorder
from mindthedragons import _recorder as _recorder_module
from mindthedragons._observe import check_arguments
from mindthedragons._recorder import SDK, SDK_VERSION, tool_version

TOOL = {
    "name": "list_sightings",
    "description": "List dragon sightings — from a start date on.",
    "inputSchema": {
        "type": "object",
        "properties": {"start_date": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50.5, "default": 10}},
        "required": ["start_date"],
    },
}
WHEN = datetime(2026, 12, 27, 8, 23, 17, 387000, tzinfo=timezone.utc)


class Sink:
    """Stands in for the ingest service. It keeps every request and answers what a test tells it to."""

    def __init__(self, answer=None, status=200):
        self.requests = []
        self.answer = answer if answer is not None else {}
        self.status = status
        self.clock = 0.0

    def send(self, method, address, headers, body, timeout):
        self.requests.append({"method": method, "address": address, "headers": headers, "body": json.loads(body) if body else None})
        return self.status, json.dumps(self.answer).encode()

    def records(self, kind=None):
        out = [r for request in self.requests if request["body"] for r in request["body"]["records"]]
        return [r for r in out if kind is None or r["type"] == kind]

    def text(self):
        return json.dumps([request["body"] for request in self.requests])

    def recorder(self, **options):
        return Recorder("test-key-not-real", "https://ingest.test", send=self.send, now=lambda: self.clock, **options)


class What_it_sends(unittest.TestCase):
    def test_the_same_records_as_the_hatchling_for_javascript(self):
        sink = Sink()
        recorder = sink.recorder(tools=[TOOL])
        self.assertEqual(tool_version(TOOL), "fb460d2fd4c1fcd7")
        recorder.record(
            tool="list_sightings",
            outcome="invalid_arguments",
            failure_kind="validation",
            invalid_inputs=[{"name": "limit", "reason": "out_of_range"}, {"name": "made_up", "reason": "x"}],
            identity={"user": "user-4711", "account": 42, "project": "p-1", "email": "a@b.co"},
            duration_ms=12.5,
            input_bytes=48,
            client="Dragon Desktop",
            user_agent="node",
            chat="chat-123",
            chat_source="openai/session",
            time=WHEN,
        )
        recorder.flush()
        definition, call = sink.records()
        self.assertEqual(definition, {"v": 1, "type": "tool_definition", "id": "def-fb460d2fd4c1fcd7", "time": "2026-12-27T08:23:17.387Z", "tool": "list_sightings", "tool_version": "fb460d2fd4c1fcd7", "inputs": ["start_date", "limit"], "required": ["start_date"]})
        call["id"] = "ID"
        self.assertEqual(call, {
            "v": 1, "type": "tool_call", "id": "ID", "time": "2026-12-27T08:23:17.387Z", "tool": "list_sightings", "tool_version": "fb460d2fd4c1fcd7",
            "outcome": "invalid_arguments", "failure_kind": "validation", "invalid_inputs": [{"name": "limit", "reason": "out_of_range"}],
            "invalid_inputs_not_in_definition": 1, "duration_ms": 13, "input_bytes": 48, "client": "Dragon Desktop", "user_agent": "node",
            "identity": [
                {"name": "user", "value": "6a75e0ab25fb428569c601b230f8a6bb"},
                {"name": "account", "value": "c984e3e559a935e403bf3fb1a9100829"},
                {"name": "project", "value": "39f954a1d2afb2728a404ada762763b9"},
            ],
            "chat": "6da0461ceb36b10a7b89d4f869bbdb3f", "chat_source": "openai/session",
        })
        request = sink.requests[0]
        self.assertEqual(request["address"], "https://ingest.test/v1/records")
        self.assertEqual(request["headers"]["Authorization"], "Bearer test-key-not-real")
        self.assertEqual(request["headers"]["X-MTD-SDK"], f"{SDK}/{SDK_VERSION}")
        # No ID, no chat ID and nothing under a private name left the server.
        for never in ["user-4711", "p-1", "chat-123", "a@b.co", "made_up"]:
            self.assertNotIn(never, sink.text())

    def test_no_value_leaves_by_default_and_a_tool_name_that_is_not_a_plain_name_is_not_recorded(self):
        sink = Sink()
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="success", inputs={"start_date": "2026-11-01 SECRET-VALUE"}, answer={"empty": False, "items": 3, "bytes": 120}, error_text="boom SECRET-MESSAGE")
        recorder.record(tool="please email bob@example.com the Q3 numbers", outcome="error")
        recorder.record(tool="list_sightings", outcome="nonsense")
        recorder.flush()
        calls = sink.records("tool_call")
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0]["answer_empty"], calls[0]["answer_items"], calls[0]["answer_bytes"]), (False, 3, 120))
        self.assertEqual(len(sink.requests), 1)
        for never in ["SECRET-VALUE", "SECRET-MESSAGE", "bob@example.com", "2026-11-01"]:
            self.assertNotIn(never, sink.text())

    def test_a_value_goes_out_only_for_an_input_that_is_turned_on_and_only_after_the_filter(self):
        sink = Sink(answer={"settings": {"values": {"list_sightings": {"start_date": "all", "limit": "rejected"}}, "real_ids": []}})
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="success", inputs={"start_date": "write to dana@example.com", "limit": 500, "other": "x"})
        recorder.flush()
        # The call went out first. The answer said what is on, and the value followed in a second request.
        self.assertEqual([r["type"] for r in sink.records()], ["tool_definition", "tool_call", "tool_definition", "tool_values"])
        values = sink.records("tool_values")[0]
        self.assertTrue(values["id"].startswith("va2-"))
        self.assertEqual(values["values"], [{"name": "start_date", "value": "write to [email]"}])
        # From then on the value goes in the same request as its call. A rejected input's value is marked.
        recorder.record(tool="list_sightings", outcome="invalid_arguments", invalid_inputs=[{"name": "limit", "reason": "out_of_range"}], inputs={"start_date": "2026-11-01", "limit": 500})
        recorder.flush()
        later = sink.records("tool_values")[1]
        self.assertTrue(later["id"].startswith("val-"))
        self.assertEqual(later["values"], [{"name": "start_date", "value": "2026-11-01"}, {"name": "limit", "value": "500", "rejected": True}])
        # What the service said is trusted for one minute only.
        sink.clock += 61_000
        sink.answer = {}
        recorder.record(tool="list_sightings", outcome="success", inputs={"start_date": "2026-12-01"})
        recorder.flush()
        self.assertEqual(len(sink.records("tool_values")), 2)

    def test_never_send_values_rules_values_and_messages_out_whatever_the_app_says(self):
        sink = Sink(answer={"settings": {"values": {"list_sightings": {"start_date": "all"}}, "real_ids": [], "errors": "message"}})
        recorder = sink.recorder(tools=[TOOL], never_send_values=True)
        for _ in range(2):
            recorder.record(tool="list_sightings", outcome="error", inputs={"start_date": "2026-11-01"}, error_text="The archive is closed")
            recorder.flush()
        self.assertEqual(sink.records("tool_values"), [])
        self.assertNotIn("archive", sink.text())

    def test_an_error_message_goes_out_only_while_that_switch_is_on(self):
        sink = Sink(answer={"settings": {"values": {}, "real_ids": [], "errors": "message"}})
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="error", error_text="No account for dana@example.com.")
        recorder.flush()
        # This copy had not heard yet, so the first message was kept back.
        self.assertNotIn("error_text", sink.records("tool_call")[0])
        recorder.record(tool="list_sightings", outcome="error", error_text="No account for dana@example.com.")
        recorder.flush()
        self.assertEqual(sink.records("tool_call")[1]["error_text"], "No account for [email]")
        sink.answer = {"settings": {"values": {}, "real_ids": []}}
        recorder.record(tool="list_sightings", outcome="error", error_text="again")
        recorder.flush()
        recorder.record(tool="list_sightings", outcome="error", error_text="again")
        recorder.flush()
        self.assertNotIn("error_text", sink.records("tool_call")[3])

    def test_a_real_id_goes_out_only_when_turned_on_and_only_when_it_is_plain(self):
        sink = Sink(answer={"settings": {"values": {}, "real_ids": ["user"]}})
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="success", identity={"user": "user-4711", "account": "acct-9"})
        recorder.record(tool="list_sightings", outcome="success", identity={"user": "dana@example.com"})
        recorder.flush()
        names = sink.records("identity_names")
        self.assertEqual(len(names), 1)
        self.assertEqual(names[0]["names"], [{"name": "user", "value": "6a75e0ab25fb428569c601b230f8a6bb", "real": "user-4711"}])
        self.assertNotIn("acct-9", sink.text())
        self.assertNotIn("dana@example.com", sink.text())
        # The same ID is not sent again within a day.
        recorder.record(tool="list_sightings", outcome="success", identity={"user": "user-4711"})
        recorder.flush()
        self.assertEqual(len(sink.records("identity_names")), 1)
        # And never with never_send_real_ids.
        other = Sink(answer={"settings": {"values": {}, "real_ids": ["user"]}})
        strict = other.recorder(tools=[TOOL], never_send_real_ids=True)
        strict.record(tool="list_sightings", outcome="success", identity={"user": "user-4711"})
        strict.flush()
        self.assertNotIn("user-4711", other.text())

    def test_new_users_and_dates_that_are_not_ids(self):
        sink = Sink()
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="success", time=WHEN, identity={"user": "u1", "user_created": "2026-12-27T05:00:00Z", "signup": "2026-12-27T05:00:00Z"})
        recorder.record(tool="list_sightings", outcome="success", time=WHEN, identity={"account": "a1", "user_created": "2026-12-27T05:00:00Z"})
        recorder.flush()
        first, second = sink.records("tool_call")
        self.assertIs(first["new_user"], True)
        self.assertEqual([one["name"] for one in first["identity"]], ["user"])
        self.assertNotIn("new_user", second)
        self.assertNotIn("2026-12-27T05", sink.text())

    def test_a_paused_server_sends_nothing_and_asks_once_an_hour(self):
        sink = Sink(answer={"settings": {"values": {}, "real_ids": [], "pause_until": "2999-01-01T00:00:00Z"}})
        recorder = sink.recorder(tools=[TOOL])
        recorder.record(tool="list_sightings", outcome="success")
        recorder.flush()
        self.assertTrue(recorder.paused())
        recorder.record(tool="list_sightings", outcome="success")
        recorder.flush()
        self.assertEqual(len(sink.requests), 1)
        sink.clock += 61 * 60 * 1000
        sink.answer = {"values": {}, "real_ids": []}
        recorder.record(tool="list_sightings", outcome="success")
        recorder.flush()
        self.assertFalse(recorder.paused())
        self.assertEqual([request["method"] for request in sink.requests], ["POST", "GET", "POST"])

    def test_it_never_raises_and_gives_up_on_a_batch_it_cannot_send(self):
        def broken(*_):
            raise OSError("no network")

        recorder = Recorder("k", "https://ingest.test", send=broken)
        recorder.record(tool="list_sightings", outcome="success")
        recorder.record({"tool": object()})
        recorder.record(None)
        recorder.flush()
        self.assertEqual(recorder.dropped(), 1)
        refusing = Sink(status=401)
        other = refusing.recorder()
        other.record(tool="list_sightings", outcome="success")
        other.flush()
        self.assertEqual((len(refusing.requests), other.dropped()), (1, 1))
        # Without a key, or with an address that is not a web address, nothing is sent at all.
        for key, endpoint in [("", "https://ingest.test"), ("", None), ("k", "file:///etc/passwd"), ("k", "not an address")]:
            silent = Sink()
            none = Recorder(key, endpoint, send=silent.send)
            none.record(tool="list_sightings", outcome="success")
            none.flush()
            self.assertEqual(silent.requests, [])

    def test_large_batches_go_out_in_several_requests_each_with_its_definitions(self):
        sink = Sink()
        recorder = sink.recorder(tools=[TOOL])
        for _ in range(450):
            recorder.record(tool="list_sightings", outcome="success")
        recorder.flush()
        self.assertEqual(len(sink.records("tool_call")), 450)
        self.assertEqual(len(sink.requests), 3)
        for request in sink.requests:
            self.assertEqual(request["body"]["records"][0]["type"], "tool_definition")
            self.assertLessEqual(len(request["body"]["records"]), 201)


class What_must_never_go_on_for_long(unittest.TestCase):
    def test_a_service_that_answers_very_slowly_is_given_up_on_in_time(self):
        stop = threading.Event()
        listening = socket.create_server(("127.0.0.1", 0))

        def serve():
            connection, _ = listening.accept()
            with connection:
                connection.recv(65536)
                try:
                    # One character at a time: no single wait on the network is ever too long.
                    for piece in b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n" + b"x" * 1000:
                        if stop.wait(0.05):
                            return
                        connection.sendall(bytes([piece]))
                except OSError:
                    pass

        threading.Thread(target=serve, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            _recorder_module._default_send("GET", f"http://127.0.0.1:{listening.getsockname()[1]}/", {}, None, 0.4)
        self.assertLess(time.monotonic() - started, 1.5)
        stop.set()
        listening.close()

    def test_a_pattern_that_could_take_long_is_not_run_and_an_ordinary_one_is(self):
        def reason(pattern, value):
            wrong = check_arguments({"type": "object", "properties": {"a": {"type": "string", "pattern": pattern}}}, {"a": value})
            return wrong[0]["reason"] if wrong else None

        long = "a" * 250 + "!"
        started = time.monotonic()
        for slow in ["^(a+)+$", "^(a|a)*$", "a*a*a*a*b", "a?" * 40 + "b", "(a|a)" * 40 + "b", "^(?=a+)a+a+b", "(a*)\\1b", "[a-z]+[a-z]{1,200}[a-z]{1,200}b", "^" + "(a?)?" * 12 + "b", "^" + "a{0,3}" * 20 + "b"]:
            self.assertIsNone(reason(slow, long), slow)
        self.assertLess(time.monotonic() - started, 0.2)
        for plain, good, bad in [("^[A-Z]{3}-\\d+$", "ABC-12", "abc"), ("^(red|green)$", "red", "blue"), ("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", "a@b.example", "a"), ("^https?://", "http://a", "ftp://a"), ("^\\d{4}(-\\d{2})?$", "2026-12", "2026-1"), ("^\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}$", "10.0.0.1", "10.0.0")]:
            self.assertEqual((reason(plain, good), reason(plain, bad)), (None, "wrong_format"), plain)

    def test_what_a_second_server_rules_out_counts_at_once_also_for_what_waits(self):
        sink = Sink({"settings": {"values": {"list_sightings": {"start_date": "all"}}, "errors": "message"}})
        recorder = sink.recorder(tools=[TOOL])
        recorder.refresh()
        recorder.record(tool="list_sightings", outcome="error", inputs={"start_date": "2026-01-02"}, error_text="closed today", server_address="https://mcp.acme.com/mcp")
        recorder.restrict(never_send_values=True, never_send_address=True)
        recorder.restrict()
        recorder.flush()
        self.assertEqual(len(sink.records("tool_call")), 1)
        self.assertNotIn("2026-01-02", sink.text())
        self.assertNotIn("closed today", sink.text())
        self.assertNotIn("X-MTD-Address", sink.requests[-1]["headers"])


if __name__ == "__main__":
    unittest.main()
