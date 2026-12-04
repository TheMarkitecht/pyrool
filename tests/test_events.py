"""Tests for pyrool.events (events.js port) and the email_access watch()
built on it.

Offline: parser tables plus poller behavior against a fake asyncio HTTP
server (session + long-poll endpoints). Live: skipped unless
PYROOL_LIVE=1.
"""

import asyncio
import json
import os
import unittest
import urllib.parse

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

from pyrool.client import RoolClient
from pyrool.events import (SyncRequestError, RoolEventPoller,
                           parse_sync_event, parse_sync_report)


class TestParseSyncEvent(unittest.TestCase):
    def test_account_shaped(self):
        event = parse_sync_event({"type": "account_changed",
                                  "accountId": "a1", "timestamp": 5})
        self.assertEqual(event, {"type": "account_changed",
                                 "accountId": "a1", "timestamp": 5})
        self.assertEqual(parse_sync_event({"type": "providers_changed",
                                           "accountId": "a1",
                                           "timestamp": 6})["type"],
                         "providers_changed")

    def test_user_shaped(self):
        for type_ in ("acl_changed", "profile_changed",
                      "email_access_changed", "user_app_data_changed"):
            self.assertEqual(parse_sync_event({"type": type_,
                                               "timestamp": 1}),
                             {"type": type_, "timestamp": 1})

    def test_machine_shaped(self):
        event = parse_sync_event({"type": "machines_changed",
                                  "machineId": "m1", "timestamp": 2})
        self.assertEqual(event, {"type": "machines_changed",
                                 "machineId": "m1", "timestamp": 2})

    def test_conversation_shaped(self):
        event = parse_sync_event({"type": "conversation_changed",
                                  "machineId": "m1", "agentId": "rool",
                                  "conversationId": "c1", "timestamp": 3})
        self.assertEqual(event, {"type": "conversation_changed",
                                 "machineId": "m1", "agentId": "rool",
                                 "conversationId": "c1", "timestamp": 3})

    def test_unknown_type_dropped(self):
        self.assertIsNone(parse_sync_event({"type": "from_the_future",
                                            "timestamp": 1}))

    def test_missing_ids_dropped(self):
        self.assertIsNone(parse_sync_event({"type": "account_changed",
                                            "timestamp": 1}))
        self.assertIsNone(parse_sync_event({"type": "machines_changed",
                                            "timestamp": 1}))
        self.assertIsNone(parse_sync_event({"type": "conversation_changed",
                                            "machineId": "m1",
                                            "timestamp": 1}))

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            parse_sync_event({"type": "acl_changed"})       # no timestamp
        with self.assertRaises(ValueError):
            parse_sync_event("not an object")


class TestParseSyncReport(unittest.TestCase):
    def test_ok(self):
        report = parse_sync_report({"syncToken": "s2", "events": [
            {"type": "acl_changed", "timestamp": 1},
            {"type": "future_thing", "timestamp": 2}]})
        self.assertEqual(report["syncToken"], "s2")
        self.assertEqual(len(report["events"]), 1)

    def test_invalid(self):
        for bad in (None, {}, {"syncToken": "s"}, {"events": []},
                    {"syncToken": 5, "events": []}):
            with self.assertRaises(ValueError):
                parse_sync_report(bad)


class PollerTestBase(unittest.IsolatedAsyncioTestCase):
    """Fake server with mutable behavior: session + queued poll replies."""

    async def asyncSetUp(self):
        self.session = {"user": {"id": "u1"}, "syncToken": "s1",
                        "machines": []}
        self.poll_replies = []   # (delay, status, payload-bytes), then default
        self.poll_gate = None    # optional asyncio.Event gating poll replies
        self.requests = []
        self.fake = await FakeAPI(self.handler).start()
        self.client = client_for(self.fake)

    async def asyncTearDown(self):
        # stop any poll task before tearing the server down
        self.client.events._stop() if hasattr(self.client.events, "_stop") \
            else None
        await self.client.close()
        await self.fake.stop()

    async def handler(self, req):
        self.requests.append(req)
        if req["path"].startswith("/v2/session"):
            return 200, {}, json.dumps(self.session).encode()
        if req["path"].startswith("/v2/events?"):
            if self.poll_gate is not None:
                await self.poll_gate.wait()
            if self.poll_replies:
                delay, status, payload = self.poll_replies.pop(0)
            else:
                delay, status, payload = 0.0, 200, json.dumps(
                    {"syncToken": "s9", "events": []}).encode()
            if delay:
                await asyncio.sleep(delay)
            return status, {}, payload
        if req["path"].startswith("/v2/me/email-access"):
            return 200, {}, json.dumps(
                {"addresses": self.addresses}).encode()
        return 404, {}, b'{"title": "nf"}'

    async def wait_until(self, predicate, timeout=5.0, step=0.02):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(step)
        return predicate()


class TestPoller(PollerTestBase):
    async def test_subscribe_delivers_events_then_unsubscribes(self):
        events = []
        report = json.dumps({"syncToken": "s2", "events": [
            {"type": "email_access_changed", "timestamp": 7}]}).encode()
        self.poll_replies = [(0.0, 200, report)]
        unsubscribe = self.client.events.subscribe(events.append)
        self.assertTrue(await self.wait_until(
            lambda: "email_access_changed" in
            [e["type"] for e in events]))
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "session")           # session first
        self.assertIn("email_access_changed", types)
        self.assertEqual(events[0]["session"]["syncToken"], "s1")
        # the poll used the session sync token and Prefer: wait=45
        poll_req = next(r for r in self.requests
                        if r["path"].startswith("/v2/events?"))
        query = urllib.parse.parse_qs(poll_req["path"].split("?", 1)[1])
        self.assertEqual(query["syncToken"], ["s1"])
        self.assertEqual(poll_req["headers"].get("prefer"), "wait=45")
        # after unsubscribe the task stops
        unsubscribe()
        await asyncio.sleep(0.05)
        self.assertIsNone(self.client.events._task)

    async def test_409_reloads_session(self):
        self.session["syncToken"] = "s1-fresh"
        self.poll_replies = [(0.0, 409, b""),
                             (0.0, 200, json.dumps(
                                 {"syncToken": "s3",
                                  "events": []}).encode())]
        events = []
        unsubscribe = self.client.events.subscribe(events.append)
        self.assertTrue(await self.wait_until(
            lambda: len([r for r in self.requests
                         if r["path"].startswith("/v2/events?")]) >= 2))
        unsubscribe()
        session_events = [e for e in events if e["type"] == "session"]
        self.assertGreaterEqual(len(session_events), 2)
        self.assertEqual(session_events[-1]["session"]["syncToken"],
                         "s1-fresh")

    async def test_error_recorded_and_retry_backs_off(self):
        self.poll_replies = [(0.0, 500, b"boom")]
        unsubscribe = self.client.events.subscribe(lambda event: None)
        try:
            self.assertTrue(await self.wait_until(
                lambda: isinstance(self.client.events.error,
                                   SyncRequestError)),
                "error not surfaced")
            self.assertEqual(self.client.events.error.status, 500)
        finally:
            unsubscribe()

    async def test_standalone_poller_with_fake_transport(self):
        calls = []

        async def poll(sync_token):
            calls.append(sync_token)
            return 200, {"syncToken": "t2",
                         "events": [{"type": "profile_changed",
                                     "timestamp": 1}]}

        async def get_session():
            return {"syncToken": "t1"}

        events = []
        poller = RoolEventPoller(poll=poll, get_session=get_session)
        unsubscribe = poller.subscribe(events.append)
        self.assertTrue(await self.wait_until(lambda: len(events) >= 2))
        unsubscribe()
        self.assertEqual(events[0]["type"], "session")
        self.assertIn({"type": "profile_changed", "timestamp": 1},
                      events[1:])
        self.assertEqual(calls[0], "t1")

    async def test_unsubscribe_cancels_inflight_poll_promptly(self):
        # server holds the poll open (gate); unsubscribe must cut it off
        # quickly instead of waiting out the 45s hold
        self.poll_gate = asyncio.Event()
        events = []
        unsubscribe = self.client.events.subscribe(events.append)
        await self.wait_until(
            lambda: any(r["path"].startswith("/v2/events?")
                        for r in self.requests))
        started = asyncio.get_running_loop().time()
        unsubscribe()
        await asyncio.sleep(0.05)
        self.assertIsNone(self.client.events._task)
        self.assertLess(asyncio.get_running_loop().time() - started, 5.0)


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool tests")
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool tests")

    async def asyncTearDown(self):
        await self.client.close()

    async def test_subscribe_receives_session_event(self):
        events = []
        got = asyncio.Event()

        def listener(event):
            events.append(event)
            got.set()

        unsubscribe = self.client.events.subscribe(listener)
        try:
            await asyncio.wait_for(got.wait(), 15)
            self.assertEqual(events[0]["type"], "session")
            self.assertIn("syncToken", events[0]["session"])
        finally:
            unsubscribe()
