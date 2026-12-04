"""Tests for pyrool.exec (the exec API port).

Offline: frame parser cases fed byte streams directly, plus an
end-to-end Machine.exec() against a fake HTTP server (the exec route is
a plain JSON API, not DAV). Live: skipped unless PYROOL_LIVE=1 with
PYROOL_TEST_MACHINE set.
"""

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from pyrool import exec as exec_mod
from pyrool.exec import ExecError, collect_exec, frame, read_exec_stream
from pyrool.client import RoolClient
from pyrool.machine import RoolMachine

EXIT_BODY = b'{"exitCode": 0, "stdoutBytes": 5, "stderrBytes": 0, "durationMs": 12}'


class TestFrameParser(unittest.TestCase):
    def events(self, *chunks):
        return list(read_exec_stream(chunks))

    def test_stdout_then_exit(self):
        events = self.events(frame(exec_mod.STDOUT, b"hello"),
                             frame(exec_mod.EXIT, EXIT_BODY))
        self.assertEqual(events, [
            {"type": "stdout", "data": b"hello"},
            {"type": "exit", "exitCode": 0, "durationMs": 12}])

    def test_frames_split_across_chunks(self):
        exit_body = b'{"exitCode": 0, "stdoutBytes": 3, "stderrBytes": 0, "durationMs": 12}'
        whole = frame(exec_mod.STDOUT, b"abc") + frame(exec_mod.EXIT, exit_body)
        events = self.events(whole[:1], whole[1:4], whole[4:])
        self.assertEqual(events[-1]["type"], "exit")
        self.assertEqual(events[0], {"type": "stdout", "data": b"abc"})

    def test_stderr_and_zero_exit(self):
        events = self.events(
            frame(exec_mod.STDERR, b"warn"),
            frame(exec_mod.EXIT,
                  b'{"exitCode": 3, "stdoutBytes": 0, "stderrBytes": 4, "durationMs": 1}'))
        self.assertEqual(events[0], {"type": "stderr", "data": b"warn"})
        self.assertEqual(events[1]["exitCode"], 3)

    def test_error_frame_echoed_as_stderr_then_raises_at_end(self):
        with self.assertRaises(ExecError) as caught:
            self.events(frame(exec_mod.ERROR, b"no such command"))
        self.assertEqual(str(caught.exception), "no such command")

    def test_error_frame_then_exit_ok(self):
        # machine cut the command off: reason on stderr, exit -1
        events = self.events(
            frame(exec_mod.ERROR, b"timed out"),
            frame(exec_mod.EXIT,
                  b'{"exitCode": -1, "stdoutBytes": 0, "stderrBytes": 0, "durationMs": 5000}'))
        self.assertEqual(events[0], {"type": "stderr",
                                     "data": b"timed out\n"})
        self.assertEqual(events[1]["exitCode"], -1)

    def test_lost_output_detected(self):
        body = b'{"exitCode": 0, "stdoutBytes": 6, "stderrBytes": 0, "durationMs": 12}'
        with self.assertRaises(ExecError) as caught:
            self.events(frame(exec_mod.STDOUT, b"hello"),
                        frame(exec_mod.EXIT, body))
        self.assertEqual(str(caught.exception),
                         "Part of the command's output was lost")

    def test_unknown_kind(self):
        with self.assertRaises(ExecError) as caught:
            self.events(frame(9, b"x"))
        self.assertIn("Unknown exec frame kind 9", str(caught.exception))

    def test_ends_without_exit(self):
        with self.assertRaises(ExecError) as caught:
            self.events(frame(exec_mod.STDOUT, b"partial"))
        self.assertEqual(str(caught.exception),
                         "The command's output ended before its exit")

    def test_partial_length_prefix_waits_for_more(self):
        # a length prefix split mid-bytes must not emit a bogus frame
        first = frame(exec_mod.STDOUT, b"hi")
        exit_body = b'{"exitCode": 0, "stdoutBytes": 2, "stderrBytes": 0, "durationMs": 1}'
        events = self.events(first[:3], first[3:], frame(exec_mod.EXIT, exit_body))
        self.assertEqual(events[0]["data"], b"hi")


class TestCollectExec(unittest.TestCase):
    def test_collect(self):
        result = collect_exec(iter([
            {"type": "stdout", "data": b"h\xc3"},            # first half of é
            {"type": "stdout", "data": b"\xa9llo"},   # split UTF-8 é
            {"type": "stderr", "data": b"warn"},
            {"type": "exit", "exitCode": 2, "durationMs": 7}]))
        self.assertEqual(result, {"exitCode": 2, "stdout": "héllo",
                                  "stderr": "warn", "durationMs": 7})

    def test_no_exit_raises(self):
        with self.assertRaises(ExecError):
            collect_exec(iter([{"type": "stdout", "data": b"x"}]))


class _Handler(BaseHTTPRequestHandler):
    routes = {}

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.last_request = (self.path, dict(self.headers), body)
        for prefix, (status, ctype, payload) in self.routes.items():
            if self.path.startswith(prefix):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 plus PYROOL_TEST_MACHINE")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import json as _json
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            auth.login("pyrool tests")
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            machine_id = RoolClient(get_tokens=auth.get_tokens,
                                    app_name="pyrool tests") \
                .list_machines()["machines"][0]["id"]
        cls.machine = RoolMachine(machine_id,
                                  RoolClient(get_tokens=auth.get_tokens,
                                             app_name="pyrool tests"))
        cls._json = _json

    def test_exec_true(self):
        result = self.machine.exec("echo rool-exec-probe")
        self.assertEqual(result["exitCode"], 0)
        self.assertEqual(result["stdout"].strip(), "rool-exec-probe")
        self.assertIsInstance(result["durationMs"], int)

    def test_exec_false(self):
        result = self.machine.exec("false")
        self.assertEqual(result["exitCode"], 1)
        self.assertEqual(result["stdout"], "")


class TestExecAgainstFakeServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import json as _json
        cls._json = _json
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        _Handler.routes = {}
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def make_machine(self):
        client = RoolClient(get_tokens=lambda: {"accessToken": "tok"},
                            api_url=f"http://127.0.0.1:{self.port}",
                            app_name="test")
        return RoolMachine(client, "m1")

    def test_exec_end_to_end(self):
        payload = (frame(exec_mod.STDOUT, b"out\n")
                   + frame(exec_mod.STDERR, b"err\n")
                   + frame(exec_mod.EXIT, self._json.dumps({
                       "exitCode": 0, "stdoutBytes": 4,
                       "stderrBytes": 4, "durationMs": 5}).encode()))
        _Handler.routes = {"/v2/machines/m1/exec": (200, "text/plain", payload)}
        result = self.make_machine().exec("ls", stdin="in", timeout_ms=1000)
        self.assertEqual(result, {"exitCode": 0, "stdout": "out\n",
                                  "stderr": "err\n", "durationMs": 5})
        path, headers, body = self.server.last_request
        self.assertEqual(path, "/v2/machines/m1/exec")
        self.assertEqual(headers["Accept"], "application/vnd.rool.exec-stream")
        self.assertEqual(self._json.loads(body),
                         {"command": "ls", "stdin": "in", "timeoutMs": 1000})

    def test_exec_unrunnable_command_raises(self):
        payload = frame(exec_mod.ERROR, b"no such file")
        _Handler.routes = {"/v2/machines/m1/exec": (200, "text/plain", payload)}
        with self.assertRaises(ExecError) as caught:
            self.make_machine().exec("nope")
        self.assertEqual(str(caught.exception), "no such file")

    def test_exec_problem_status_raises(self):
        _Handler.routes = {"/v2/machines/m1/exec": (403, "application/problem+json",
                                                    b'{"title":"forbidden"}')}
        with self.assertRaises(Exception):
            self.make_machine().exec("nope")
