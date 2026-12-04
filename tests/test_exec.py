"""Tests for pyrool.exec (the exec API port).

Offline: frame parser cases fed byte streams directly, plus an
end-to-end Machine.exec() against a fake asyncio HTTP server. Live:
skipped unless PYROOL_LIVE=1 with PYROOL_TEST_MACHINE set.
"""

import json
import os
import unittest

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

from pyrool import exec as exec_mod
from pyrool.exec import ExecError, collect_exec, frame, parse_exec_chunks
from pyrool.machine import RoolMachine

EXIT_BODY = b'{"exitCode": 0, "stdoutBytes": 5, "stderrBytes": 0, "durationMs": 12}'


async def _agen(chunks):
    for chunk in chunks:
        yield chunk


class TestFrameParser(unittest.IsolatedAsyncioTestCase):
    async def events(self, *chunks):
        return [event async for event in parse_exec_chunks(_agen(chunks))]

    async def test_stdout_then_exit(self):
        events = await self.events(frame(exec_mod.STDOUT, b"hello"),
                                   frame(exec_mod.EXIT, EXIT_BODY))
        self.assertEqual(events, [
            {"type": "stdout", "data": b"hello"},
            {"type": "exit", "exitCode": 0, "durationMs": 12}])

    async def test_frames_split_across_chunks(self):
        exit_body = b'{"exitCode": 0, "stdoutBytes": 3, "stderrBytes": 0, "durationMs": 12}'
        whole = frame(exec_mod.STDOUT, b"abc") + frame(exec_mod.EXIT, exit_body)
        events = await self.events(whole[:1], whole[1:4], whole[4:])
        self.assertEqual(events[-1]["type"], "exit")
        self.assertEqual(events[0], {"type": "stdout", "data": b"abc"})

    async def test_stderr_and_zero_exit(self):
        events = await self.events(
            frame(exec_mod.STDERR, b"warn"),
            frame(exec_mod.EXIT,
                  b'{"exitCode": 3, "stdoutBytes": 0, "stderrBytes": 4, "durationMs": 1}'))
        self.assertEqual(events[0], {"type": "stderr", "data": b"warn"})
        self.assertEqual(events[1]["exitCode"], 3)

    async def test_error_frame_echoed_as_stderr_then_raises_at_end(self):
        with self.assertRaises(ExecError) as caught:
            await self.events(frame(exec_mod.ERROR, b"no such command"))
        self.assertEqual(str(caught.exception), "no such command")

    async def test_error_frame_then_exit_ok(self):
        # machine cut the command off: reason on stderr, exit -1
        events = await self.events(
            frame(exec_mod.ERROR, b"timed out"),
            frame(exec_mod.EXIT,
                  b'{"exitCode": -1, "stdoutBytes": 0, "stderrBytes": 0, "durationMs": 5000}'))
        self.assertEqual(events[0], {"type": "stderr",
                                     "data": b"timed out\n"})
        self.assertEqual(events[1]["exitCode"], -1)

    async def test_lost_output_detected(self):
        body = b'{"exitCode": 0, "stdoutBytes": 6, "stderrBytes": 0, "durationMs": 12}'
        with self.assertRaises(ExecError) as caught:
            await self.events(frame(exec_mod.STDOUT, b"hello"),
                              frame(exec_mod.EXIT, body))
        self.assertEqual(str(caught.exception),
                         "Part of the command's output was lost")

    async def test_unknown_kind(self):
        with self.assertRaises(ExecError) as caught:
            await self.events(frame(9, b"x"))
        self.assertIn("Unknown exec frame kind 9", str(caught.exception))

    async def test_ends_without_exit(self):
        with self.assertRaises(ExecError) as caught:
            await self.events(frame(exec_mod.STDOUT, b"partial"))
        self.assertEqual(str(caught.exception),
                         "The command's output ended before its exit")

    async def test_partial_length_prefix_waits_for_more(self):
        # a length prefix split mid-bytes must not emit a bogus frame
        first = frame(exec_mod.STDOUT, b"hi")
        exit_body = b'{"exitCode": 0, "stdoutBytes": 2, "stderrBytes": 0, "durationMs": 1}'
        events = await self.events(first[:3], first[3:],
                                   frame(exec_mod.EXIT, exit_body))
        self.assertEqual(events[0]["data"], b"hi")


class TestCollectExec(unittest.IsolatedAsyncioTestCase):
    async def test_collect(self):
        async def events():
            yield {"type": "stdout", "data": b"h\xc3"}            # first half of é
            yield {"type": "stdout", "data": b"\xa9llo"}   # split UTF-8 é
            yield {"type": "stderr", "data": b"warn"}
            yield {"type": "exit", "exitCode": 2, "durationMs": 7}

        result = await collect_exec(events())
        self.assertEqual(result, {"exitCode": 2, "stdout": "héllo",
                                  "stderr": "warn", "durationMs": 7})

    async def test_no_exit_raises(self):
        async def events():
            yield {"type": "stdout", "data": b"x"}

        with self.assertRaises(ExecError):
            await collect_exec(events())


class TestExecAgainstFakeServer(unittest.IsolatedAsyncioTestCase):
    async def test_exec_end_to_end(self):
        payload = (frame(exec_mod.STDOUT, b"out\n")
                   + frame(exec_mod.STDERR, b"err\n")
                   + frame(exec_mod.EXIT, json.dumps({
                       "exitCode": 0, "stdoutBytes": 4,
                       "stderrBytes": 4, "durationMs": 5}).encode()))
        captured = {}

        async def handler(req):
            captured.update(req)
            return 200, {"Content-Type": "text/plain"}, payload

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            machine = RoolMachine(client, "m1")
            try:
                result = await machine.exec("ls", stdin="in", timeout_ms=1000)
            finally:
                await client.close()
        self.assertEqual(result, {"exitCode": 0, "stdout": "out\n",
                                  "stderr": "err\n", "durationMs": 5})
        self.assertEqual(captured["path"], "/v2/machines/m1/exec")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["accept"],
                         "application/vnd.rool.exec-stream")
        self.assertEqual(json.loads(captured["body"]),
                         {"command": "ls", "stdin": "in", "timeoutMs": 1000})

    async def test_exec_request_shape(self):
        payload = (frame(exec_mod.STDOUT, b"out\n")
                   + frame(exec_mod.EXIT, json.dumps({
                       "exitCode": 0, "stdoutBytes": 4,
                       "stderrBytes": 0, "durationMs": 5}).encode()))
        captured = {}

        async def handler(req):
            captured.update(req)
            return 200, {"Content-Type": "text/plain"}, payload

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            machine = RoolMachine(client, "m1")
            try:
                await machine.exec("ls", stdin="in", timeout_ms=1000)
            finally:
                await client.close()
        self.assertEqual(captured["path"], "/v2/machines/m1/exec")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["accept"],
                         "application/vnd.rool.exec-stream")
        self.assertEqual(json.loads(captured["body"]),
                         {"command": "ls", "stdin": "in", "timeoutMs": 1000})

    async def test_exec_unrunnable_command_raises(self):
        payload = frame(exec_mod.ERROR, b"no such file")

        async def handler(req):
            return 200, {"Content-Type": "text/plain"}, payload

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            machine = RoolMachine(client, "m1")
            try:
                with self.assertRaises(ExecError) as caught:
                    await machine.exec("nope")
            finally:
                await client.close()
        self.assertEqual(str(caught.exception), "no such file")

    async def test_exec_problem_status_raises(self):
        async def handler(req):
            return 403, {"Content-Type": "application/problem+json"}, \
                b'{"title":"forbidden"}'

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            machine = RoolMachine(client, "m1")
            try:
                with self.assertRaises(Exception):
                    await machine.exec("nope")
            finally:
                await client.close()

    async def test_exec_stream_yields_interleaved(self):
        payload = (frame(exec_mod.STDOUT, b"a")
                   + frame(exec_mod.STDERR, b"b")
                   + frame(exec_mod.EXIT, json.dumps({
                       "exitCode": 0, "stdoutBytes": 1,
                       "stderrBytes": 1, "durationMs": 2}).encode()))

        async def handler(req):
            return 200, {}, payload

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            machine = RoolMachine(client, "m1")
            try:
                events = [event async for event in machine.exec_stream("x")]
            finally:
                await client.close()
        self.assertEqual([e["type"] for e in events],
                         ["stdout", "stderr", "exit"])


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 plus PYROOL_TEST_MACHINE")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool tests")
        from pyrool.client import RoolClient
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            client = RoolClient(get_tokens=auth.get_tokens,
                                app_name="pyrool tests")
            try:
                machine_id = (await client.list_machines())["machines"][0]["id"]
            finally:
                await client.close()
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool tests")
        self.machine = RoolMachine(self.client, machine_id)

    async def asyncTearDown(self):
        await self.client.close()

    async def test_exec_true(self):
        result = await self.machine.exec("echo rool-exec-probe")
        self.assertEqual(result["exitCode"], 0)
        self.assertEqual(result["stdout"].strip(), "rool-exec-probe")
        self.assertIsInstance(result["durationMs"], int)

    async def test_exec_false(self):
        result = await self.machine.exec("false")
        self.assertEqual(result["exitCode"], 1)
        self.assertEqual(result["stdout"], "")
