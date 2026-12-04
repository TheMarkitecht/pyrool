"""Tests for pyrool.conversations (agent conversation API port).

Offline: a fake API server (plain HTTP handler asserting paths, methods and
bodies — the API surface, unlike the drive, is safe to fake).
Live (PYROOL_LIVE=1): needs real credentials; exercises the real server.
"""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pyrool.client import RoolClient
from pyrool.conversations import parse_run_event
from pyrool.problem import RoolProblem


class _ApiHandler(BaseHTTPRequestHandler):
    behavior = {}

    def log_message(self, *args):
        pass

    def _reply(self, status, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _record(self):
        _ApiHandler.behavior.setdefault("calls", []).append({
            "method": self.command, "path": self.path,
            "body": self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)),
            "headers": dict(self.headers)})
        return _ApiHandler.behavior

    def do_GET(self):
        b = self._record()
        if b.get("status_404"):
            self._reply(404, {"title": "Not Found"})
            return
        plan = b.get("get") or {}
        for prefix in sorted(plan, key=len, reverse=True):
            reply = plan[prefix]
            if self.path.startswith(prefix):
                if isinstance(reply, list):  # streaming lines
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.end_headers()
                    for line in reply:
                        self.wfile.write(line.encode() + b"\n")
                    return
                self._reply(200, reply)
                return
        self._reply(200, {})

    def do_PUT(self):
        b = self._record()
        self._reply(200, b.get("put", {"ok": True}))

    def do_POST(self):
        b = self._record()
        self._reply(200, b.get("post", {}))

    def do_DELETE(self):
        self._record()
        self._reply(200, {})


def make_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ApiHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def make_client(port):
    return RoolClient(get_tokens=lambda: {"accessToken": "tok"},
                      api_url=f"http://127.0.0.1:{port}", app_name="test")


class ConversationsTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = make_server()
        cls.client = make_client(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        _ApiHandler.behavior = {}
        self.conv = self.client.machine("m1").agents.conversations("my-agent")

    def calls(self):
        return _ApiHandler.behavior.get("calls", [])


class TestPathsAndBodies(ConversationsTestBase):
    def test_list_maps_collection(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations": {
                "conversations": {"c1": {"name": "A", "visibility": "private"},
                                  "c2": {"visibility": "shared"}}}}
        rows = self.conv.list()
        self.assertEqual(rows[0], {"id": "c1", "name": "A",
                                   "visibility": "private"})
        self.assertEqual(rows[1]["id"], "c2")
        self.assertEqual(self.calls()[0]["path"],
                         "/v2/machines/m1/agents/my-agent/conversations")

    def test_get_combines_metadata_and_turns(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations/c1": {
                "name": "A", "visibility": "private"},
            "/v2/machines/m1/agents/my-agent/conversations/c1/turns": {
                "isRunning": True, "turns": [{"id": "t1"}]}}
        state = self.conv.get("c1")
        self.assertEqual(state["name"], "A")
        self.assertTrue(state["isRunning"])
        self.assertEqual(state["turns"], [{"id": "t1"}])
        self.assertEqual(self.calls()[1]["path"].endswith("/turns"), True)

    def test_get_404_returns_none(self):
        _ApiHandler.behavior["status_404"] = True
        self.assertIsNone(self.conv.get("c1"))
        

    def test_list_turns_after_query(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations/c1/turns": {
                "turns": []}}
        self.conv.list_turns("c1", after="t9")
        self.assertEqual(self.calls()[0]["path"],
                         "/v2/machines/m1/agents/my-agent/conversations/c1"
                         "/turns?after=t9")

    def test_create_puts_private_metadata(self):
        self.conv.create("new-conv", name="Hello")
        call = self.calls()[0]
        self.assertEqual(call["method"], "PUT")
        self.assertEqual(call["path"],
                         "/v2/machines/m1/agents/my-agent/conversations/new-conv")
        body = json.loads(call["body"])
        self.assertEqual(body, {"visibility": "private", "name": "Hello"})

    def test_rename_puts_name(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations/c1": {
                "visibility": "private"}}
        self.conv.rename("c1", "Renamed")
        put = self.calls()[1]
        self.assertEqual(put["method"], "PUT")
        self.assertEqual(json.loads(put["body"]),
                         {"visibility": "private", "name": "Renamed"})

    def test_replace_validates_visibility(self):
        with self.assertRaises(ValueError):
            self.conv.replace("c1", {"visibility": "public"})

    def test_instructions_get_and_put(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations/c1/instructions": {
                "instructions": "be brief"}}
        self.assertEqual(self.conv.get_instructions("c1"), "be brief")
        self.conv.replace_instructions("c1", "be terse")
        put = self.calls()[1]
        self.assertEqual(put["method"], "PUT")
        self.assertEqual(json.loads(put["body"])["instructions"], "be terse")
        with self.assertRaises(ValueError):
            self.conv.replace_instructions("c1", 123)

    def test_delete(self):
        self.conv.delete("c1")
        self.assertEqual(self.calls()[0]["method"], "DELETE")
        self.assertEqual(self.calls()[0]["path"].endswith("/conversations/c1"),
                         True)


class TestPrompt(ConversationsTestBase):
    def test_prompt_posts_run_with_content(self):
        self.conv.prompt("c1", "hello", model="m-1", effort="high",
                         attachments=["/rool-drive/notes.txt"],
                         app_instructions="extra")
        call = self.calls()[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"],
                         "/v2/machines/m1/agents/my-agent/conversations/c1/run")
        body = json.loads(call["body"])
        self.assertEqual(body["content"],
                         [{"type": "text", "text": "hello"},
                          {"type": "attachment", "path": "/rool-drive/notes.txt"}])
        self.assertEqual(body["model"], "m-1")
        self.assertEqual(body["effort"], "high")
        self.assertEqual(body["appInstructions"], "extra")

    def test_prompt_requires_text(self):
        with self.assertRaises(ValueError):
            self.conv.prompt("c1", "")

    def test_prompt_effort_requires_model(self):
        with self.assertRaises(ValueError):
            self.conv.prompt("c1", "hi", effort="high")

    def test_prompt_attachments_must_be_on_drive(self):
        with self.assertRaises(ValueError):
            self.conv.prompt("c1", "hi", attachments=["/etc/passwd"])


class TestFollow(ConversationsTestBase):
    def test_follow_404_returns_false(self):
        _ApiHandler.behavior["status_404"] = True
        events = []
        self.assertEqual(self.conv.follow("c1", events.append), False)
        self.assertEqual(events, [])

    def test_follow_streams_events(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/agents/my-agent/conversations/c1/run": [
                json.dumps({"type": "keepalive"}),
                json.dumps({"type": "output.delta",
                            "content": {"type": "text", "text": "Hi"}}),
                json.dumps({"type": "completed", "finish": "stop"})]}
        events = []
        self.assertEqual(self.conv.follow("c1", events.append), True)
        self.assertEqual([e["type"] for e in events],
                         ["keepalive", "output.delta", "completed"])

    def test_cancel(self):
        self.conv.cancel("c1")
        self.assertEqual(self.calls()[0]["method"], "DELETE")
        self.assertEqual(self.calls()[0]["path"].endswith("/run"), True)


class TestParseRunEvent(unittest.TestCase):
    def test_known_types(self):
        self.assertEqual(parse_run_event('{"type":"keepalive"}'),
                         {"type": "keepalive"})
        self.assertEqual(
            parse_run_event('{"type":"output.delta","content":{"type":"text","text":"x"}}'),
            {"type": "output.delta", "content": {"type": "text", "text": "x"}})
        self.assertEqual(parse_run_event('{"type":"cancelled"}'),
                         {"type": "cancelled"})
        ev = parse_run_event('{"type":"error","code":"x","detail":"y"}')
        self.assertEqual(ev["code"], "x")

    def test_unknown_type_returns_none(self):
        self.assertIsNone(parse_run_event('{"type":"mystery"}'))
        self.assertIsNone(parse_run_event('{"type":"output.delta"}'))

    def test_non_object_raises(self):
        with self.assertRaises(ValueError):
            parse_run_event("[1,2]")


class TestModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = make_server()
        cls.client = make_client(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        _ApiHandler.behavior = {}

    def test_get_models_path(self):
        _ApiHandler.behavior["get"] = {
            "/v2/machines/m1/models": {"models": []}}
        data = self.client.machine("m1").get_models()
        self.assertEqual(data, {"models": []})


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 and a signed-in session")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyrool import NodeAuth
        cls.auth = NodeAuth()
        if not cls.auth.is_authenticated():
            cls.auth.login("pyrool live tests")
        cls.client = RoolClient(get_tokens=cls.auth.get_tokens,
                                app_name="pyrool-live")

    def test_roundtrip_conversation(self):
        machine = self.client.machine(os.environ["PYROOL_LIVE_MACHINE"])
        agent_id = os.environ.get("PYROOL_LIVE_AGENT", "rool")
        conv = machine.agents.conversations(agent_id)
        state = conv.create(name="pyrool live test")
        cid = state.get("id")
        try:
            conv.prompt(cid, "Reply with the single word: pong")
            events = []
            ran = conv.follow(cid, events.append)
            self.assertTrue(ran)
            self.assertIn("completed", [e["type"] for e in events])
            turns = conv.list_turns(cid)
            self.assertTrue(any(
                t.get("role") == "assistant" for t in turns))
        finally:
            conv.delete(cid)
