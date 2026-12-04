"""Tests for pyrool.files (WebDAV drive API port from mcp-cowork).

Part A: pure unit tests, no network (ported from mcp-cowork
tests/test_rool_api.py part_a, adapted to DriveError).
Part B: live-gated (PYROOL_LIVE=1) checks against the real endpoint,
per the owner rule that drive semantics are never verified against a
fake/mock DAV server.
"""

import base64
import os
import unittest

from pyrool import files
from pyrool.files import DriveConfig, DriveError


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


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live drive tests need PYROOL_LIVE=1 plus credentials "
                     "(PYROOL_DRIVE_BASE, PYROOL_DRIVE_CREDENTIAL)")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = DriveConfig(
            api_base=os.environ["PYROOL_DRIVE_BASE"],
            credential=os.environ["PYROOL_DRIVE_CREDENTIAL"],
            auth_mode=os.environ.get("PYROOL_DRIVE_AUTH_MODE", "basic"))

    async def asyncTearDown(self):
        await self.cfg.aclose()

    async def test_write_read_roundtrip(self):
        rel = "pyrool-live-test/roundtrip.txt"
        payload = b"pyrool live " + os.urandom(8)
        await files.write_file(self.cfg, rel, payload)
        self.assertEqual(await files.read_file(self.cfg, rel), payload)

    async def test_missing_file_maps_to_not_found(self):
        try:
            await files.read_file(self.cfg,
                                  "pyrool-live-test/definitely-missing.bin")
        except DriveError as exc:
            p = exc.payload
        else:
            p = None
        self.assertIsNotNone(p)
        self.assertEqual(p.get("error"), "rool_api_not_found")
