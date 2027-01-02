# The address to send to: what is made safe, what is refused, and what the log says.
import asyncio
import http.server
import logging
import threading
import time
import unittest
from unittest import mock

import mindthedragons._recorder as _memory_for_tests

# The switches are remembered in a folder of the tests' own, never in this computer's cache folder.
import tempfile

_memory_for_tests.memory_folder = lambda _folder=tempfile.mkdtemp(prefix="mindthedragons-test"): _folder

from mindthedragons import Recorder, _recorder, create_recorder, flush, track
from mindthedragons._recorder import DEFAULT_ENDPOINT, clean_endpoint
from test_introduction import shared
from test_web_app import Sink, app, call, post

KEY_IN_THE_WRONG_PLACE = "mtd_a_key_in_the_wrong_place"


class Log(logging.Handler):
    """Keeps what goes to the log while it is open."""

    def __init__(self, broken=False):
        super().__init__()
        self.lines = []
        self.broken = broken

    def emit(self, record):
        self.lines.append(record.getMessage())
        if self.broken:
            raise OSError("the log is closed")

    def __enter__(self):
        _recorder._told_about_endpoint = False
        logging.getLogger("mindthedragons").addHandler(self)
        return self

    def __exit__(self, *_):
        logging.getLogger("mindthedragons").removeHandler(self)


class Stand_in(Sink):
    """Stands in for sending. Nothing in this file reaches the network: it keeps the addresses that would have been used."""

    def __init__(self):
        super().__init__()
        self.addresses = []

    def send(self, method, address, headers, body, timeout):
        self.addresses.append(address)
        return super().send(method, address, headers, body, timeout)


class The_address(unittest.TestCase):
    def test_every_address_in_the_shared_list_of_cases(self):
        with Log():
            cases = shared("endpoint-cases.json")
            self.assertGreater(len(cases), 20)
            for case in cases:
                self.assertEqual(clean_endpoint(case["given"]), case["sendsTo"], case)
            # What only Python can be given, letters that only look like the right ones, and a long text.
            for given in [5, b"https://example.test", ["https://example.test"], True, "http\u017f://example.test", "https://\u212aey.example.test", "https://example.test\n\n.x", "a." * 400 + "b", "a-" * 100_000]:
                self.assertIsNone(clean_endpoint(given), repr(given)[:60])
            started = time.perf_counter()
            clean_endpoint("a." * 249 + "!")
            self.assertLess(time.perf_counter() - started, 1)

    def test_with_only_a_key_records_go_to_the_usual_address(self):
        sink = Stand_in()
        with mock.patch.object(_recorder, "_default_send", sink.send):
            tracked = track(app(), key="only-a-key", allow_app_switches=True)
            asyncio.run(post(tracked, call({"start_date": "2026-11-01"})))
            self.assertTrue(flush(10))
            own = create_recorder(key="only-a-key-either")
            own.record(tool="list_sightings", outcome="success")
            self.assertTrue(flush(10))
        self.assertEqual(Recorder("k", send=sink.send).endpoint, DEFAULT_ENDPOINT)
        self.assertEqual(len(sink.calls()), 2)
        self.assertEqual(set(sink.addresses), {DEFAULT_ENDPOINT + "/v1/records", DEFAULT_ENDPOINT + "/v1/settings"})

    def test_the_same_address_written_in_two_ways_is_one_recorder(self):
        sink = Stand_in()
        with mock.patch.object(_recorder, "_default_send", sink.send):
            one, other = (track(app(), key="two-ways", endpoint=endpoint)._mindthedragons_settings.recorder for endpoint in ("HTTP://two-ways.test:80/", "two-ways.test"))
        self.assertIs(one, other)
        self.assertEqual(one.endpoint, "https://two-ways.test")

    def test_a_wrong_address_sends_nothing_never_breaks_the_server_and_is_said_once_without_repeating_it(self):
        for broken in (False, True):
            sink = Stand_in()
            with Log(broken) as log, mock.patch.object(_recorder, "_default_send", sink.send):
                want = asyncio.run(post(app(), call({"start_date": "2026-11-01"})))
                for _ in range(3):
                    server = app()
                    tracked = track(server, key="k", endpoint=KEY_IN_THE_WRONG_PLACE, allow_app_switches=True)
                    self.assertIs(tracked, server)
                    self.assertEqual(asyncio.run(post(tracked, call({"start_date": "2026-11-01"}))), want)
                recorder = create_recorder(key="k", endpoint="ftp://ingest.test")
                recorder.record(tool="list_sightings", outcome="success")
                recorder.refresh()
                recorder.flush()
                self.assertTrue(flush(10))
            self.assertEqual(sink.addresses, [])
            self.assertEqual(log.lines, ['Mind the Dragons: the "endpoint" setting is not a web address, so nothing is sent. Leave it out, or use https://ingest.mindthedragons.com'])

    def test_the_line_goes_to_standard_error_and_never_to_standard_output(self):
        import os
        import subprocess
        import sys
        from pathlib import Path

        import mindthedragons

        # A program of its own, with Python's logging as it is when nobody set it up. The address is wrong, so nothing is sent.
        code = (
            "import sys, warnings; warnings.simplefilter('error')\n"
            "from mindthedragons import track\n"
            "server = lambda: None\n"
            "if len(sys.argv) > 1: sys.stderr = None\n"
            f"for _ in range(3): assert track(server, key='k', endpoint='{KEY_IN_THE_WRONG_PLACE}') is server\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(mindthedragons.__file__).resolve().parents[1])}
        for more, lines in ([], 1), (["no standard error"], 0):
            ran = subprocess.run([sys.executable, "-c", code, *more], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((ran.returncode, ran.stdout), (0, ""))
            self.assertEqual(ran.stderr.count("Mind the Dragons"), lines)
            self.assertNotIn(KEY_IN_THE_WRONG_PLACE, ran.stderr)


class A_redirect(unittest.TestCase):
    def test_the_key_never_goes_along_to_another_address(self):
        seen = []

        class Service(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(200 if self.path == "/elsewhere" else 302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _answer

            def log_message(self, *given):
                pass

        service = http.server.HTTPServer(("127.0.0.1", 0), Service)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        try:
            address = f"http://127.0.0.1:{service.server_port}/v1/"
            headers = {"Authorization": "Bearer k", "Content-Type": "application/json"}
            _recorder._send_once("GET", address + "settings", dict(headers), None, 5)
            _recorder._send_once("POST", address + "records", dict(headers), b"{}", 5)
        finally:
            service.shutdown()
            service.server_close()
        self.assertEqual([key for path, key in seen if path != "/elsewhere"], ["Bearer k", "Bearer k"])
        self.assertEqual({key for path, key in seen if path == "/elsewhere"} - {None}, set())


if __name__ == "__main__":
    unittest.main()
