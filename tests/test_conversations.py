"""Tests for pyrool.conversations (agent conversation API port).

Offline: a fake asyncio API server asserting paths, methods and bodies —
the API surface, unlike the drive, is safe to fake.
Live (PYROOL_LIVE=1): needs real credentials; exercises the real server.
"""

import asyncio
import json
import os
import unittest

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

from pyrool.conversations import parse_run_event

BASE = "/v2/machines/m1/agents/my-agent/conversations"


class ConversationsTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.behavior = {}
        self.fake = await FakeAPI(self.handler).start()
        self.client = client_for(self.fake)
        self.conv = self.client.machine("m1").agents.conversations("my-agent")

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def handler(self, req):
        self.behavior.setdefault("calls", []).append({
            "method": req["method"], "path": req["path"],
            "body": req["body"], "headers": req["headers"]})
        if self.behavior.get("status_404"):
            return 404, {}, json.dumps({"title": "Not Found"}).encode()
        plan = self.behavior.get("get") or {}
        for prefix in sorted(plan, key=len, reverse=True):
            reply = plan[prefix]
            if req["method"] == "GET" and req["path"].startswith(prefix):
                if isinstance(reply, list):  # streaming NDJSON lines
                    async def stream():
                        for line in reply:
                            yield line.encode() + b"\n"
                            await asyncio.sleep(0.01)
                    return 200, {"Content-Type": "application/x-ndjson"}, stream()
                return 200, {}, json.dumps(reply).encode()
        if req["method"] == "PUT":
            return 200, {}, json.dumps(self.behavior.get("put", {"ok": True})).encode()
        if req["method"] == "POST":
            return 200, {}, json.dumps(self.behavior.get("post", {})).encode()
        return 200, {}, json.dumps({}).encode()

    def calls(self):
        return self.behavior.get("calls", [])


class TestPathsAndBodies(ConversationsTestBase):
    async def test_list_maps_collection(self):
        self.behavior["get"] = {
            BASE: {"conversations": {"c1": {"name": "A", "visibility": "private"},
                                     "c2": {"visibility": "shared"}}}}
        rows = await self.conv.list()
        self.assertEqual(rows[0], {"id": "c1", "name": "A",
                                   "visibility": "private"})
        self.assertEqual(rows[1]["id"], "c2")
        self.assertEqual(self.calls()[0]["path"], BASE)

    async def test_get_combines_metadata_and_turns(self):
        self.behavior["get"] = {
            f"{BASE}/c1": {"name": "A", "visibility": "private"},
            f"{BASE}/c1/turns": {"isRunning": True, "turns": [{"id": "t1"}]}}
        state = await self.conv.get("c1")
        self.assertEqual(state["name"], "A")
        self.assertTrue(state["isRunning"])
        self.assertEqual(state["turns"], [{"id": "t1"}])
        self.assertTrue(self.calls()[1]["path"].endswith("/turns"))

    async def test_get_404_returns_none(self):
        self.behavior["status_404"] = True
        self.assertIsNone(await self.conv.get("c1"))

    async def test_list_turns_after_query(self):
        self.behavior["get"] = {
            f"{BASE}/c1/turns": {"turns": []}}
        await self.conv.list_turns("c1", after="t9")
        self.assertEqual(self.calls()[0]["path"],
                         f"{BASE}/c1/turns?after=t9")

    async def test_create_puts_private_metadata(self):
        await self.conv.create("new-conv", name="Hello")
        call = self.calls()[0]
        self.assertEqual(call["method"], "PUT")
        self.assertEqual(call["path"], f"{BASE}/new-conv")
        self.assertEqual(json.loads(call["body"]),
                         {"visibility": "private", "name": "Hello"})

    async def test_rename_puts_name(self):
        self.behavior["get"] = {f"{BASE}/c1": {"visibility": "private"}}
        await self.conv.rename("c1", "Renamed")
        put = self.calls()[1]
        self.assertEqual(put["method"], "PUT")
        self.assertEqual(json.loads(put["body"]),
                         {"visibility": "private", "name": "Renamed"})

    async def test_replace_validates_visibility(self):
        with self.assertRaises(ValueError):
            await self.conv.replace("c1", {"visibility": "public"})

    async def test_instructions_get_and_put(self):
        self.behavior["get"] = {
            f"{BASE}/c1/instructions": {"instructions": "be brief"}}
        self.assertEqual(await self.conv.get_instructions("c1"), "be brief")
        await self.conv.replace_instructions("c1", "be terse")
        put = self.calls()[1]
        self.assertEqual(put["method"], "PUT")
        self.assertEqual(json.loads(put["body"])["instructions"], "be terse")
        with self.assertRaises(ValueError):
            await self.conv.replace_instructions("c1", 123)

    async def test_delete(self):
        await self.conv.delete("c1")
        self.assertEqual(self.calls()[0]["method"], "DELETE")
        self.assertTrue(self.calls()[0]["path"].endswith("/conversations/c1"))


class TestPrompt(ConversationsTestBase):
    async def test_prompt_posts_run_with_content(self):
        await self.conv.prompt("c1", "hello", model="m-1", effort="high",
                               attachments=["/rool-drive/notes.txt"],
                               app_instructions="extra")
        call = self.calls()[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], f"{BASE}/c1/run")
        body = json.loads(call["body"])
        self.assertEqual(body["content"],
                         [{"type": "text", "text": "hello"},
                          {"type": "attachment", "path": "/rool-drive/notes.txt"}])
        self.assertEqual(body["model"], "m-1")
        self.assertEqual(body["effort"], "high")
        self.assertEqual(body["appInstructions"], "extra")

    async def test_prompt_requires_text(self):
        with self.assertRaises(ValueError):
            await self.conv.prompt("c1", "")

    async def test_prompt_effort_requires_model(self):
        with self.assertRaises(ValueError):
            await self.conv.prompt("c1", "hi", effort="high")

    async def test_prompt_attachments_must_be_on_drive(self):
        with self.assertRaises(ValueError):
            await self.conv.prompt("c1", "hi", attachments=["/etc/passwd"])


class TestFollow(ConversationsTestBase):
    async def test_follow_404_returns_false(self):
        self.behavior["status_404"] = True
        events = []
        self.assertEqual(await self.conv.follow("c1", events.append), False)
        self.assertEqual(events, [])

    async def test_follow_streams_events(self):
        self.behavior["get"] = {
            f"{BASE}/c1/run": [
                json.dumps({"type": "keepalive"}),
                json.dumps({"type": "output.delta",
                            "content": {"type": "text", "text": "Hi"}}),
                json.dumps({"type": "completed", "finish": "stop"})]}
        events = []
        self.assertEqual(await self.conv.follow("c1", events.append), True)
        self.assertEqual([e["type"] for e in events],
                         ["keepalive", "output.delta", "completed"])

    async def test_follow_accepts_async_listener(self):
        self.behavior["get"] = {
            f"{BASE}/c1/run": [json.dumps({"type": "keepalive"})]}
        events = []
        done = asyncio.Event()

        async def listener(event):
            events.append(event)
            done.set()

        self.assertEqual(await self.conv.follow("c1", listener), True)
        self.assertEqual(events[0]["type"], "keepalive")

    async def test_cancel(self):
        await self.conv.cancel("c1")
        self.assertEqual(self.calls()[0]["method"], "DELETE")
        self.assertTrue(self.calls()[0]["path"].endswith("/run"))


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


class TestModels(unittest.IsolatedAsyncioTestCase):
    async def test_get_models_path(self):
        behavior = {}

        async def handler(req):
            behavior["path"] = req["path"]
            return 200, {}, json.dumps({"models": []}).encode()

        async with FakeAPI(handler) as fake:
            client = client_for(fake)
            try:
                data = await client.machine("m1").get_models()
            finally:
                await client.close()
        self.assertEqual(data, {"models": []})
        self.assertEqual(behavior["path"], "/v2/machines/m1/models")


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 and a signed-in session")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pyrool import NodeAuth
        self.auth = NodeAuth()
        if not self.auth.is_authenticated():
            await self.auth.login("pyrool live tests")
        self.client = None

    async def asyncTearDown(self):
        if self.client is not None:
            await self.client.close()

    async def test_roundtrip_conversation(self):
        from pyrool.client import RoolClient
        self.client = RoolClient(get_tokens=self.auth.get_tokens,
                                 app_name="pyrool-live")
        machine_id = (os.environ.get("PYROOL_LIVE_MACHINE")
                      or os.environ.get("PYROOL_TEST_MACHINE"))
        if not machine_id:
            rows = await self.client.list_machines()
            rows = rows.get("machines", rows) if isinstance(rows, dict) else rows
            machine_id = rows[0]["id"]
        machine = self.client.machine(machine_id)
        agent_id = os.environ.get("PYROOL_LIVE_AGENT", "rool")
        conv = machine.agents.conversations(agent_id)
        state = await conv.create(name="pyrool live test")
        cid = state.get("id")
        try:
            await conv.prompt(cid, "Reply with the single word: pong")
            events = []
            ran = await conv.follow(cid, events.append)
            self.assertTrue(ran)
            self.assertIn("completed", [e["type"] for e in events])
            turns = await conv.list_turns(cid)
            self.assertTrue(any(
                t.get("role") == "assistant" for t in turns))
        finally:
            await conv.delete(cid)
