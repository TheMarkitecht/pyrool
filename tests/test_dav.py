"""Tests for pyrool.files (WebDAV drive API port from mcp-cowork).

Part A: pure unit tests, no network (ported from mcp-cowork
tests/test_rool_api.py part_a, adapted to DriveError).
Part B: live-gated (PYROOL_LIVE=1) checks against the real endpoint,
per the owner rule that drive semantics are never verified against a
fake/mock DAV server.
"""

import asyncio
import base64
import os
import unittest

from pyrool import dav as files
from pyrool.dav import DriveConfig, DriveError

LIVE = os.environ.get("PYROOL_LIVE") == "1"


def raises_drive_error(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except DriveError as exc:
        return exc.payload
    return None


CFG = DriveConfig(api_base="https://machineid.files.rool.cloud/",
                  credential="user:pw")
CFG_PREFIXED = DriveConfig(
    api_base="https://api.rool.app/v2/machines/m1/dav/rool-drive",
    credential="user:pw")


class TestConfig(unittest.TestCase):
    def test_api_prefix_strips_rool_drive(self):
        self.assertEqual(CFG_PREFIXED.api_prefix, "/v2/machines/m1/dav")

    def test_external_prefix_empty(self):
        self.assertEqual(CFG.api_prefix, "")

    def test_host_port(self):
        self.assertEqual((CFG.api_host, CFG.api_port),
                         ("machineid.files.rool.cloud", 443))

    def test_bad_api_base_rejected(self):
        for bad in ("http://x.rool.cloud/", "not a url", ""):
            with self.assertRaises(ValueError):
                DriveConfig(api_base=bad)

    def test_bad_auth_mode_rejected(self):
        for bad_mode in ("bearer", "", "Basic"):
            with self.assertRaises(ValueError):
                DriveConfig(api_base="https://x.rool.cloud/",
                            auth_mode=bad_mode)


class TestNormalizeRel(unittest.TestCase):
    def test_valid(self):
        cases = {"a/b": "a/b", "/a/b": "a/b", "/rool-drive/a b": "a b"}
        for rel, want in cases.items():
            self.assertEqual(files.normalize_rel(rel), want, rel)

    def test_rejected(self):
        for rel in ("a/b/", "", "/rool-drive", "/rool-drive/", "a//b",
                    "a/./b", "a/../b", "../x", ".", "..", "a\0b"):
            p = raises_drive_error(files.normalize_rel, rel)
            self.assertIsNotNone(p, "accepted %r" % rel)

    def test_reject_reason(self):
        p = raises_drive_error(files.normalize_rel, "../../etc/passwd")
        self.assertEqual(p.get("error"), "malformed_request")


class TestUrlPath(unittest.TestCase):
    def test_segments_encoded(self):
        self.assertEqual(files.url_path(CFG, "/rool-drive/a b/c ü/d"),
                         "/a%20b/c%20%C3%BC/d")

    def test_keeps_sdk_prefix(self):
        self.assertEqual(files.url_path(CFG_PREFIXED, "/x/y"),
                         "/v2/machines/m1/dav/x/y")

    def test_leading_slash_survives_empty_prefix(self):
        self.assertTrue(files.url_path(CFG, "x").startswith("/"))


class TestAuthHeaders(unittest.TestCase):
    def test_basic(self):
        h = files.auth_headers(CFG)
        self.assertEqual(h, {"Authorization": "Basic " +
                             base64.b64encode(b"user:pw").decode("ascii")})

    def test_basic_needs_colon(self):
        p = raises_drive_error(files.auth_headers,
                               DriveConfig("https://x.rool.cloud/",
                                           credential="nocolon"))
        self.assertIsNotNone(p)
        self.assertEqual(p.get("error"), "rool_api_auth")

    def test_token_mode(self):
        ct = DriveConfig("https://x.rool.cloud/", credential="tok",
                         auth_mode="token")
        self.assertEqual(files.auth_headers(ct),
                         {"Authorization": "Bearer tok",
                          "X-Rool-Token": "tok"})


class TestStatusMapping(unittest.TestCase):
    def test_mapping(self):
        mapping = {401: "rool_api_auth", 404: "rool_api_not_found",
                   409: "rool_api_conflict", 412: "rool_api_conflict",
                   500: "rool_api_server", 599: "rool_api_server",
                   302: "rool_api_error"}
        for st, err in mapping.items():
            self.assertEqual(
                files.map_status(st, "x" * 400, "/r").payload["error"], err)

    def test_detail_truncated(self):
        self.assertEqual(len(files.map_status(500, "x" * 400, "/r")
                                         .payload["detail"]), 300)


class TestEtag(unittest.TestCase):
    def test_samples(self):
        samples = {
            '<D:response><D:getetag>"abc-1"</D:getetag></D:response>':
                '"abc-1"',
            '<response><getetag>abc-2</getetag></response>': "abc-2",
            '<D:getetag>&quot;abc-3&quot;</D:getetag>': "&quot;abc-3&quot;",
            "<no-etag/>": None,
        }
        for xml, want in samples.items():
            self.assertEqual(files.extract_etag(xml), want, xml[:30])


@unittest.skipUnless(LIVE, "set PYROOL_LIVE=1 to run live API tests")
class TestLive(unittest.IsolatedAsyncioTestCase):
    """Self-service drive tests against the real endpoints.

    Mints a WebDAV credential through the API (like
    TestLiveWebdavCredentials in test_live.py) and uses it for the
    EXTERNAL-host roundtrips - the audience API-created credentials
    work on. The watcher test drives dav.SyncedFiles against the real
    machine-scoped endpoint over the OAuth client transport
    (request_fn injection, as in the offline tests): the external host
    does not serve sync-collection REPORTs (verified live: 404) and
    credential auth is rejected on the machine-scoped endpoint. Needs
    no PYROOL_DRIVE_* environment - only PYROOL_LIVE=1 and a session.
    """

    async def asyncSetUp(self):
        from pyrool import NodeAuth, RoolClient
        auth = NodeAuth()
        if not auth.is_authenticated():
            print("\nNo Rool session; a browser window will open for "
                  "sign-in...", flush=True)
            await auth.login("pyrool live tests")
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool-tests")
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            machines = await self.client.list_machines()
            rows = (machines.get("machines", machines)
                    if isinstance(machines, dict) else machines)
            machine_id = rows[0]["id"]
        self.machine = self.client.machine(machine_id)
        self.machine_id = machine_id
        self.cred = None

    async def asyncTearDown(self):
        if self.cred:
            try:
                await self.machine.webdav_credentials_revoke(self.cred["id"])
            except Exception:
                pass
        await self.client.close()

    async def _credential_cfg(self):
        import time
        self.cred = await self.machine.webdav_credentials_create(
            f"pyrool-dav-live-{int(time.time())}")
        return DriveConfig(
            api_base=self.cred["url"],
            credential=f"{self.cred['username']}:{self.cred['password']}",
            auth_mode="basic")

    async def test_write_read_roundtrip(self):
        import time
        cfg = await self._credential_cfg()
        try:
            # the external host has no pre-existing folders and dav.py's
            # write_file does not send Rool-Create-Parents - write at root
            rel = f"pyrool-dav-live-{int(time.time())}.txt"
            payload = b"pyrool live " + os.urandom(8)
            await files.write_file(cfg, rel, payload)
            self.assertEqual(await files.read_file(cfg, rel), payload)
            resp = await files.request(cfg, "DELETE", rel)
            self.assertEqual(resp.status, 204)
            await resp.release()
        finally:
            await cfg.aclose()

    async def test_watch_initial_sync_against_real_endpoint(self):
        import asyncio
        from pyrool.files import sync_collection_body

        async def request_fn(token, wait_seconds):
            headers = {"Content-Type": "application/xml; charset=utf-8",
                       "Depth": "infinity"}
            if wait_seconds:
                headers["Prefer"] = f"wait={wait_seconds}"
            status, _, body = await self.client.request(
                self.machine.files.href(), "REPORT",
                body=sync_collection_body(token),
                extra_headers=headers)
            return status, body.decode("utf-8", "replace")

        sync = files.SyncedFiles(None, self.machine_id,
                                 request_fn=request_fn)
        await sync.watch()
        try:
            self.assertTrue(sync.is_watching)
            self.assertIsNone(sync.watch_error)
            # the initial sync populated the tree with the drive roots
            paths = [e["path"] for e in sync.tree.list()]
            self.assertIn("/rool-drive", paths)
            self.assertIn("/space", paths)
        finally:
            sync.unwatch()
            await asyncio.sleep(0.1)  # let the cancelled loop settle

    async def test_missing_file_maps_to_not_found(self):
        import time
        cfg = await self._credential_cfg()
        try:
            with self.assertRaises(DriveError) as caught:
                await files.read_file(
                    cfg, "pyrool-dav-live-missing-"
                         f"{int(time.time())}.bin")
            self.assertEqual(caught.exception.payload.get("error"),
                             "rool_api_not_found")
        finally:
            await cfg.aclose()


# --- Part C: sync-collection watcher (port of files.js SyncedMachineFiles) --
#
# The HTTP transport is stubbed (a request callable, like the TS SDK's
# constructor takes), which keeps the owner rule intact: no fake DAV
# server, the wire-level REPORT behavior stays live-gated. What the stub
# tests is the client-side state machine: token resume, change events,
# invalid-token resync, error backoff, watch lifecycle.

def _entry_xml(href, name, etag, *, collection=False, size=3,
               content_type="text/plain", deleted=False):
    if deleted:
        return (f"<d:response><d:href>{href}</d:href>"
                f"<d:status>HTTP/1.1 404 Not Found</d:status></d:response>")
    if collection:
        type_xml = "<d:resourcetype><d:collection/></d:resourcetype>"
        size_bits = ""
    else:
        type_xml = "<d:resourcetype/>"
        size_bits = (f"<d:getcontentlength>{size}</d:getcontentlength>"
                     f"<d:getcontenttype>{content_type}</d:getcontenttype>")
    return (
        "<d:response>"
        f"<d:href>{href}</d:href>"
        "<d:propstat><d:prop>"
        "<d:creationdate>2026-12-04T12:00:00Z</d:creationdate>"
        f"<d:displayname>{name}</d:displayname>"
        f"{size_bits}"
        f'<d:getetag>{etag}</d:getetag>'
        "<d:getlastmodified>Thu, 04 Dec 2026 12:00:00 GMT</d:getlastmodified>"
        f"{type_xml}"
        "<r:owner-id>u1</r:owner-id>"
        "<r:access>"
        "<r:current-user><r:read/><r:write/></r:current-user>"
        "<r:readable-by><r:resource-owner/><r:machine-editors/></r:readable-by>"
        "<r:writable-by><r:resource-owner/></r:writable-by>"
        "</r:access>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>")


def _multistatus(token, responses):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:r="urn:rool:dav">'
            f"<d:sync-token>{token}</d:sync-token>"
            + "".join(responses) + "</d:multistatus>")


MACHINE = "m1"
BASE_HREF = f"/v2/machines/{MACHINE}/dav/rool-drive"


class TestParseSyncCollection(unittest.TestCase):
    def test_full_initial_report(self):
        xml = _multistatus("v1", [
            _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"'),
            _entry_xml(BASE_HREF, "rool-drive", '"d1"', collection=True),
        ])
        parsed = files.parse_sync_collection(xml, MACHINE)
        self.assertEqual(parsed["token"], "v1")
        self.assertEqual(len(parsed["updates"]), 2)
        first = parsed["updates"][0]
        self.assertEqual(first["path"], "/rool-drive/a.txt")
        self.assertEqual(first["info"]["kind"], "file")
        self.assertEqual(first["info"]["size"], 3)
        self.assertEqual(first["info"]["etag"], '"e1"')
        self.assertEqual(first["info"]["access"]["currentUser"],
                         {"read": True, "write": True})
        self.assertEqual(first["info"]["access"]["readableBy"],
                         ["resource-owner", "machine-editors"])
        directory = parsed["updates"][1]
        self.assertEqual(directory["info"]["kind"], "directory")

    def test_deleted_update(self):
        xml = _multistatus("v2", [
            _entry_xml(f"{BASE_HREF}/gone.txt", "gone.txt", '"e2"',
                       deleted=True),
        ])
        parsed = files.parse_sync_collection(xml, MACHINE)
        self.assertEqual(parsed["updates"],
                         [{"path": "/rool-drive/gone.txt", "info": None}])

    def test_foreign_machine_href_raises_and_empty_path_skipped(self):
        # a href outside this machine raises, like files.js
        xml = _multistatus("v3", [
            _entry_xml("/v2/machines/other/dav/rool-drive/x", "x", '"e"'),
        ])
        with self.assertRaises(ValueError):
            files.parse_sync_collection(xml, MACHINE)
        # an href resolving to no path is skipped (TS: if (!path) continue)
        xml = _multistatus("v3", [
            _entry_xml("/v2/machines/m1/dav", "dav", '"e"'),
        ])
        parsed = files.parse_sync_collection(xml, MACHINE)
        self.assertEqual(parsed["updates"], [])
        bad = ('<d:multistatus xmlns:d="DAV:"><d:sync-token>v</d:sync-token>'
               "<d:response><d:href>/v2/machines/m1/dav/rool-drive/x</d:href>"
               "<d:propstat><d:prop><d:displayname>x</d:displayname></d:prop>"
               "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
               "</d:response></d:multistatus>")
        with self.assertRaises(ValueError):
            files.parse_sync_collection(bad, MACHINE)


class TestSyncBody(unittest.TestCase):
    def test_body_with_and_without_token(self):
        with_token = files.sync_collection_body("v1")
        self.assertIn("<d:sync-token>v1</d:sync-token>", with_token)
        self.assertIn("<d:sync-level>infinite</d:sync-level>", with_token)
        without = files.sync_collection_body(None)
        self.assertNotIn("sync-token", without.replace("sync-collection", "")
                         .replace("sync-level", ""))

    def test_token_is_xml_escaped(self):
        body = files.sync_collection_body('v<1&2>')
        self.assertIn("<d:sync-token>v&lt;1&amp;2&gt;</d:sync-token>", body)


class TestSameFileInfo(unittest.TestCase):
    def _info(self, etag='"e1"', kind="file", size=3):
        return {"path": "/rool-drive/a", "name": "a", "etag": etag,
                "createdAt": "c", "lastModified": "m", "ownerId": None,
                "access": {"currentUser": {"read": True, "write": False},
                           "readableBy": ["resource-owner"],
                           "writableBy": []},
                "kind": kind, "size": size, "contentType": "text/plain"}

    def test_equal_and_differing(self):
        self.assertTrue(files.same_file_info(self._info(), self._info()))
        self.assertFalse(files.same_file_info(None, self._info()))
        self.assertFalse(files.same_file_info(self._info(),
                                              self._info(etag='"e2"')))
        changed_access = self._info()
        changed_access["access"]["currentUser"]["write"] = True
        self.assertFalse(files.same_file_info(self._info(), changed_access))
        directory = self._info(kind="directory", size=0)
        directory["size"] = 99  # directories ignore size/contentType
        self.assertTrue(files.same_file_info(self._info(kind="directory",
                                                        size=0), directory))

    def test_access_none_vs_present_differs(self):
        no_access = self._info()
        no_access["access"] = None
        self.assertFalse(files.same_file_info(self._info(), no_access))
        self.assertTrue(files.same_file_info(no_access, no_access))


class TestTree(unittest.TestCase):
    def _entry(self, path, etag='"e"', kind="file"):
        return {"path": path, "name": path.rsplit("/", 1)[-1], "etag": etag,
                "createdAt": "c", "lastModified": "m", "ownerId": None,
                "access": None, "kind": kind, "size": 1,
                "contentType": "text/plain"}

    def test_reconcile_emits_reset_with_changed_and_deleted(self):
        tree = files.SyncedFileTree()
        tree._entries = {"/rool-drive/old": self._entry("/rool-drive/old")}
        events = []
        tree.subscribe(events.append)
        change = tree.reconcile([self._entry("/rool-drive/new", '"n"')])
        self.assertTrue(change["reset"])
        self.assertEqual(change["changed"], ["/rool-drive/new"])
        self.assertEqual(change["deleted"], ["/rool-drive/old"])
        self.assertEqual(len(events), 1)
        # an entry kept unchanged across a reconcile is neither changed nor
        # deleted
        tree2 = files.SyncedFileTree()
        tree2.reconcile([self._entry("/rool-drive/old")])
        change2 = tree2.reconcile([self._entry("/rool-drive/old"),
                                   self._entry("/rool-drive/new", '"n"')])
        self.assertEqual(change2["changed"], ["/rool-drive/new"])
        self.assertEqual(change2["deleted"], [])

    def test_apply_changes_and_deletes_recursively(self):
        tree = files.SyncedFileTree()
        tree.reconcile([self._entry("/rool-drive/dir"),
                        self._entry("/rool-drive/dir/a", '"a"'),
                        self._entry("/rool-drive/keep", '"k"')])
        events = []
        tree.subscribe(events.append)
        change = tree.apply([
            {"path": "/rool-drive/dir/a", "info":
                self._entry("/rool-drive/dir/a", '"a2"')},
            {"path": "/rool-drive/keep", "info": None},
            {"path": "/rool-drive/dir/b", "info":
                self._entry("/rool-drive/dir/b", '"b"')},
        ])
        self.assertFalse(change["reset"])
        self.assertEqual(change["changed"],
                         ["/rool-drive/dir/a", "/rool-drive/dir/b"])
        self.assertEqual(change["deleted"], ["/rool-drive/keep"])
        self.assertIsNone(tree.get("/rool-drive/keep"))
        self.assertEqual(tree.etag("/rool-drive/dir/a"), '"a2"')

    def test_apply_no_change_emits_nothing(self):
        tree = files.SyncedFileTree()
        tree.reconcile([self._entry("/rool-drive/a")])
        events = []
        tree.subscribe(events.append)
        self.assertIsNone(tree.apply(
            [{"path": "/rool-drive/a", "info": self._entry("/rool-drive/a")}]))
        self.assertEqual(events, [])

    def test_list_is_sorted_and_scoped(self):
        tree = files.SyncedFileTree()
        tree.reconcile([self._entry("/rool-drive/b"), self._entry("/rool-drive/a"),
                        self._entry("/rool-drive/a/child"),
                        self._entry("/space/x")])
        self.assertEqual([e["path"] for e in tree.list("/rool-drive")],
                         ["/rool-drive/a", "/rool-drive/b"])
        self.assertEqual([e["path"] for e in tree.list("/rool-drive/a")],
                         ["/rool-drive/a/child"])
        self.assertEqual(
            [e["path"] for e in tree.list("/rool-drive", recursive=True)],
            ["/rool-drive/a", "/rool-drive/a/child", "/rool-drive/b"])
        # bare list() returns only top-level entries (parentPath is None),
        # matching files.js - the fixture has none, so it is empty
        self.assertEqual([e["path"] for e in tree.list()], [])
        tree.reconcile([self._entry("/rool-drive", kind="directory"),
                        self._entry("/space", kind="directory")])
        self.assertEqual([e["path"] for e in tree.list()],
                         ["/rool-drive", "/space"])
        self.assertNotIn("/rool-drive/a/child",
                         [e["path"] for e in tree.list()])

    def test_get_returns_a_copy(self):
        tree = files.SyncedFileTree()
        tree.reconcile([self._entry("/rool-drive/a")])
        first = tree.get("/rool-drive/a")
        first["etag"] = '"mutated"'
        self.assertEqual(tree.get("/rool-drive/a")["etag"], '"e"')


class ScriptedRequest:
    """Transport stub: a queue of (status, body) or Exception replies, one
    per sync-collection REPORT. When the script is exhausted it keeps
    answering with an empty delta under the last successful token (a
    quiescent server), so lifecycle assertions stay deterministic."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple] = []
        self.last_token = None

    async def __call__(self, token, wait_seconds):
        self.calls.append((token, wait_seconds))
        if self.script:
            item = self.script.pop(0)
        else:
            # quiescent server: empty delta under the last token, with a
            # little latency so the sync loop cannot spin hot
            await asyncio.sleep(0.01)
            item = (207, _multistatus(self.last_token or "v0", []))
        if isinstance(item, Exception):
            raise item
        status, body = item
        if status == 207:
            self.last_token = files.parse_sync_collection(body, MACHINE)["token"]
        return status, body


class TestSyncedFiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig_auth_retry = files.SYNC_AUTH_RETRY_MS
        files.SYNC_AUTH_RETRY_MS = 0.01  # keep auth-backoff tests fast

    def tearDown(self):
        files.SYNC_AUTH_RETRY_MS = self._orig_auth_retry

    def _file(self, path, etag):
        return {"path": path, "name": path.rsplit("/", 1)[-1], "etag": etag,
                "createdAt": "c", "lastModified": "m", "ownerId": None,
                "access": None, "kind": "file", "size": 1,
                "contentType": "text/plain"}

    async def _watch_initially(self, stub, cfg=None):
        sync = files.SyncedFiles(cfg or CFG, MACHINE, request_fn=stub)
        await sync.watch()
        return sync

    async def test_initial_sync_populates_tree_and_emits_reset(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')]))])
        sync = await self._watch_initially(stub)
        try:
            self.assertTrue(sync.is_watching)
            self.assertIsNone(sync.watch_error)
            self.assertEqual(sync.tree.get("/rool-drive/a.txt")["etag"], '"e1"')
            self.assertEqual(stub.calls[0], (None, None))
        finally:
            sync.unwatch()

    async def test_incremental_delta_applied(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"'),
                _entry_xml(f"{BASE_HREF}/gone.txt", "gone.txt", '"g"')])),
            (207, _multistatus("v2", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e2"'),
                _entry_xml(f"{BASE_HREF}/b.txt", "b.txt", '"b1"'),
                _entry_xml(f"{BASE_HREF}/gone.txt", "gone.txt", '"g"',
                           deleted=True)])),
        ])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        events = []
        unsubscribe = sync.tree.subscribe(events.append)
        await sync.watch()
        try:
            for _ in range(200):
                if len(events) >= 2:
                    break
                await asyncio.sleep(0.005)
            self.assertEqual(len(events), 2)
            self.assertTrue(events[0]["reset"])
            self.assertFalse(events[1]["reset"])
            self.assertEqual(events[1]["changed"],
                             ["/rool-drive/a.txt", "/rool-drive/b.txt"])
            self.assertEqual(events[1]["deleted"], ["/rool-drive/gone.txt"])
            self.assertEqual(sync.tree.etag("/rool-drive/a.txt"), '"e2"')
            self.assertIsNone(sync.tree.get("/rool-drive/gone.txt"))
            # second poll resumed from token v1
            self.assertEqual(stub.calls[1], ("v1", files.SYNC_WAIT_SECONDS))
        finally:
            unsubscribe()
            sync.unwatch()

    async def test_invalid_token_triggers_full_resync(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
            (403, '<d:error xmlns:d="DAV:"><d:valid-sync-token/></d:error>'),
            (207, _multistatus("v5", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e9"')])),
        ])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        events = []
        sync.tree.subscribe(events.append)
        await sync.watch()
        try:
            for _ in range(200):
                if len(events) >= 2:
                    break
                await asyncio.sleep(0.005)
            self.assertEqual(len(events), 2)
            # the resync is a second reset, not an error
            self.assertTrue(events[1]["reset"])
            self.assertEqual(sync.tree.etag("/rool-drive/a.txt"), '"e9"')
            self.assertIsNone(sync.watch_error)
            self.assertEqual(stub.calls[2], (None, None))
        finally:
            sync.unwatch()

    async def test_transient_error_backs_off_then_recovers(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
            DriveError({"error": "rool_api_server", "status": 500}),
            (207, _multistatus("v2", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
        ])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        await sync.watch()
        try:
            for _ in range(200):
                if len(stub.calls) >= 3:
                    break
                await asyncio.sleep(0.005)
            self.assertGreaterEqual(len(stub.calls), 3)
            self.assertIsNone(sync.watch_error)
            self.assertEqual(sync.tree.etag("/rool-drive/a.txt"), '"e1"')
            self.assertTrue(sync.is_watching)
        finally:
            sync.unwatch()

    async def test_auth_error_uses_long_backoff_constant(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
            DriveError({"error": "rool_api_auth", "status": 401}),
        ])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        await sync.watch()
        try:
            for _ in range(200):
                if len(stub.calls) >= 2:
                    break
                await asyncio.sleep(0.005)
            self.assertEqual(len(stub.calls), 2)
            self.assertIsNotNone(sync.watch_error)
            # with the constant patched to 0.01 the next poll already ran
            for _ in range(200):
                if len(stub.calls) >= 3:
                    break
                await asyncio.sleep(0.005)
            self.assertGreaterEqual(len(stub.calls), 3)
            for _ in range(200):
                if sync.watch_error is None:
                    break
                await asyncio.sleep(0.005)
            self.assertIsNone(sync.watch_error)
        finally:
            sync.unwatch()

    async def test_unwatch_stops_the_loop(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
            (207, _multistatus("v2", [])),
            (207, _multistatus("v3", [])),
        ])
        sync = await self._watch_initially(stub)
        sync.unwatch()
        self.assertFalse(sync.is_watching)
        await asyncio.sleep(0.02)
        calls_after_unwatch = len(stub.calls)
        await asyncio.sleep(0.02)
        self.assertEqual(len(stub.calls), calls_after_unwatch)

    async def test_watch_is_idempotent_and_machine_id_required(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
        ])
        sync = await self._watch_initially(stub)
        try:
            await sync.watch()  # no second initial sync
            initial_calls = [c for c in stub.calls if c[0] is None]
            self.assertEqual(len(initial_calls), 1)
            with self.assertRaises(ValueError):
                files.SyncedFiles(CFG, "")
        finally:
            sync.unwatch()

    async def test_initial_failure_propagates_and_resets(self):
        stub = ScriptedRequest([DriveError({"error": "rool_api_server",
                                            "status": 500})])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        with self.assertRaises(DriveError):
            await sync.watch()
        self.assertFalse(sync.is_watching)

    async def test_non_207_non_invalid_maps_to_drive_error(self):
        stub = ScriptedRequest([
            (207, _multistatus("v1", [
                _entry_xml(f"{BASE_HREF}/a.txt", "a.txt", '"e1"')])),
            (500, "boom"),
        ])
        sync = files.SyncedFiles(CFG, MACHINE, request_fn=stub)
        await sync.watch()
        try:
            for _ in range(200):
                if sync.watch_error is not None:
                    break
                await asyncio.sleep(0.005)
            self.assertIsNotNone(sync.watch_error)
            self.assertIsInstance(sync.watch_error, DriveError)
        finally:
            sync.unwatch()
