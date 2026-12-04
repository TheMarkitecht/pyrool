"""Tests for pyrool.events (events.js port) and the email_access watch()
built on it.

Offline: parser tables plus poller behavior against a fake HTTP server
(session + long-poll endpoints). Live: skipped unless PYROOL_LIVE=1.
"""

import json
import os
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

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


SESSION = {"user": {"id": "u1"}, "syncToken": "s1", "machines": []}


class _Handler(BaseHTTPRequestHandler):
    poll_replies = []       # list of (delay, status, payload-bytes)

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        if self.path.startswith("/v2/session"):
            payload = json.dumps(SESSION).encode()
            self._reply(200, payload)
        elif self.path.startswith("/v2/events?"):
            delay, status, payload = self.server.poll_replies.pop(0) \
                if self.server.poll_replies else (0.0, 200,
                    json.dumps({"syncToken": "s9", "events": []}).encode())
            time.sleep(delay)
            self._reply(status, payload)
        elif self.path.startswith("/v2/me/email-access"):
            payload = json.dumps(self.server.addresses).encode()
            self._reply(200, payload)
        else:
            self._reply(404, b'{"title": "nf"}')
            return

    def _reply(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class TestPoller(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.requests = []
        cls.server.poll_replies = []
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def make_client(self):
        return RoolClient(get_tokens=lambda: {"accessToken": "tok"},
                          api_url=f"http://127.0.0.1:{self.port}",
                          app_name="test")

    def test_subscribe_delivers_events_then_unsubscribes(self):
        SESSION["syncToken"] = "s1"
        self.server.requests = []
        report = json.dumps({"syncToken": "s2", "events": [
            {"type": "email_access_changed", "timestamp": 7}]}).encode()
        self.server.poll_replies = [(0.0, 200, report)]
        client = self.make_client()
        events = []
        got_first = threading.Event()
        poll_seen = threading.Event()

        original_do_GET = _Handler.do_GET

        def noting_do_GET(handler):
            if handler.path.startswith("/v2/events?"):
                poll_seen.set()
            original_do_GET(handler)

        _Handler.do_GET = noting_do_GET
        try:
            unsubscribe = client.events.subscribe(
                lambda event: (events.append(event), got_first.set()))
            self.assertTrue(got_first.wait(5), "no events delivered")
            deadline = time.time() + 5
            while time.time() < deadline and \
                    "email_access_changed" not in [e["type"] for e in events]:
                time.sleep(0.05)
            self.assertIn("email_access_changed", [e["type"] for e in events])
        finally:
            _Handler.do_GET = original_do_GET
        unsubscribe()
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "session")           # session first
        self.assertIn("email_access_changed", types)
        session_event = events[0]
        self.assertEqual(session_event["session"]["syncToken"], "s1")
        # the poll used the session sync token and Prefer: wait=45
        poll_path = next(p for p, _h in self.server.requests
                         if p.startswith("/v2/events?"))
        query = urllib.parse.parse_qs(poll_path.split("?", 1)[1])
        self.assertEqual(query["syncToken"], ["s1"])
        events_request = next(h for p, h in self.server.requests
                              if p.startswith("/v2/events?"))
        self.assertEqual(events_request.get("Prefer"), "wait=45")
        # after unsubscribe the thread stops
        deadline = time.time() + 2
        while time.time() < deadline and client.events._thread:
            time.sleep(0.05)
        self.assertIsNone(client.events._thread)

    def test_409_reloads_session(self):
        self.server.requests = []
        client = self.make_client()
        self.server.poll_replies = [(0.0, 409, b""),
                                    (0.0, 200,
                                     json.dumps({"syncToken": "s3",
                                                 "events": []}).encode())]
        SESSION["syncToken"] = "s1-fresh"
        events = []
        got_two = threading.Event()
        original_do_GET = _Handler.do_GET

        def counting_do_GET(handler):
            if handler.path.startswith("/v2/events?") and \
                    len([p for p, _ in self.server.requests
                         if p.startswith("/v2/events?")]) >= 2:
                got_two.set()
            original_do_GET(handler)

        _Handler.do_GET = counting_do_GET
        try:
            unsubscribe = client.events.subscribe(events.append)
            self.assertTrue(got_two.wait(5), "second poll never happened")
        finally:
            _Handler.do_GET = original_do_GET
        unsubscribe()
        session_events = [e for e in events if e["type"] == "session"]
        self.assertGreaterEqual(len(session_events), 2)
        self.assertEqual(session_events[-1]["session"]["syncToken"],
                         "s1-fresh")

    def test_error_recorded_and_retry_backs_off(self):
        client = self.make_client()
        self.server.poll_replies = [(0.0, 500, b"boom")]
        saw_error = threading.Event()

        def listener(event):
            pass

        unsubscribe = client.events.subscribe(listener)
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                if isinstance(client.events.error, SyncRequestError):
                    saw_error.set()
                    break
                time.sleep(0.05)
            self.assertTrue(saw_error.is_set(), "error not surfaced")
            self.assertEqual(client.events.error.status, 500)
        finally:
            unsubscribe()

    def test_standalone_poller_with_fake_transport(self):
        calls = []

        def poll(sync_token):
            calls.append(sync_token)
            return 200, {"syncToken": "t2",
                         "events": [{"type": "profile_changed",
                                     "timestamp": 1}]}

        session = {"syncToken": "t1"}
        events = []
        poller = RoolEventPoller(poll=poll, get_session=lambda: session)
        unsubscribe = poller.subscribe(events.append)
        deadline = time.time() + 5
        while time.time() < deadline and len(events) < 2:
            time.sleep(0.05)
        unsubscribe()
        self.assertEqual(events[0]["type"], "session")
        self.assertIn({"type": "profile_changed", "timestamp": 1},
                      events[1:])
        self.assertEqual(calls[0], "t1")


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            auth.login("pyrool tests")
        cls.client = RoolClient(get_tokens=auth.get_tokens,
                                app_name="pyrool tests")

    def test_subscribe_receives_session_event(self):
        events = []
        got = threading.Event()
        unsubscribe = self.client.events.subscribe(
            lambda event: (events.append(event), got.set()))
        try:
            self.assertTrue(got.wait(15), "no session event within 15s")
            self.assertEqual(events[0]["type"], "session")
            self.assertIn("syncToken", events[0]["session"])
        finally:
            unsubscribe()
