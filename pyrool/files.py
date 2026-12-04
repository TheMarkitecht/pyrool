"""Rool drive (WebDAV) file API — Python port.

Ported from /rool-drive/mcp-cowork/mcp-server.py (the `_dav_*` layer and the
drive-related parts of `Config`), which is the project's Python
implementation of the files/WebDAV portion of @rool-dev/sdk.

Semantics preserved verbatim from mcp-cowork:
- drive-relative path validation (no traversal, no empty segments),
- per-segment percent-encoding joined onto the api_base path prefix,
- basic ("user:password") and token authentication headers,
- HTTP status -> structured error-code mapping,
- the owner rule that drive semantics are verified only against the real
  endpoint (no fake/mock DAV server); tests here are pure unit tests plus
  live-gated checks (PYROOL_LIVE=1).
"""

import base64
import http.client
import re
import urllib.parse

__all__ = [
    "DriveConfig", "DriveError", "normalize_rel", "url_path",
    "auth_headers", "map_status", "request", "extract_etag",
    "read_file", "write_file",
]


class DriveError(Exception):
    """Structured error, payload mirrors mcp-cowork's ToolError payload."""

    def __init__(self, payload):
        super().__init__(payload.get("error", "drive_error"))
        self.payload = payload


class DriveConfig:
    """Connection settings for the Rool drive API.

    api_base is either the external files endpoint
    (https://<host>.files.rool.cloud/, whose root is /rool-drive) or the
    machine-scoped API path (https://api.rool.app/v2/machines/<id>/dav/
    NOTE: only the machine-scoped path reaches /space; the external
    endpoint serves /rool-drive only (see structured.py).
    rool-drive); the /rool-drive suffix is stripped into api_prefix.
    """

    def __init__(self, api_base, credential="", auth_mode="basic",
                 timeout=90.0):
        self.api_base = str(api_base)
        self.auth_mode = str(auth_mode)
        self.rool_credential = credential
        self.timeout = float(timeout)
        u = urllib.parse.urlsplit(self.api_base)
        if u.scheme != "https" or not u.hostname:
            raise ValueError("api_base must be an https URL")
        self.api_host = u.hostname
        self.api_port = u.port or 443
        self.api_prefix = (u.path or "").rstrip("/")
        if self.api_prefix.endswith("/rool-drive"):
            self.api_prefix = self.api_prefix[: -len("/rool-drive")]
        if self.auth_mode not in ("basic", "token"):
            raise ValueError("auth_mode must be basic or token")


def normalize_rel(rel):
    """Drive-relative path validation. Accepts a leading "/rool-drive/" and
    strips it; rejects empty segments, ".", ".." and NUL so no argument can
    address anything outside the drive."""
    if not rel or not isinstance(rel, str):
        raise DriveError({"error": "malformed_request",
                          "reason": "drive_path is required"})
    p = rel.strip()
    if p == "/rool-drive":
        p = ""
    elif p.startswith("/rool-drive/"):
        p = p[len("/rool-drive/"):]
    while p.startswith("/"):
        p = p[1:]
    if not p:
        raise DriveError({"error": "malformed_request",
                          "reason": "drive_path is required"})
    for seg in p.split("/"):
        if not seg or seg in (".", "..") or "\0" in seg:
            raise DriveError({"error": "malformed_request",
                              "reason": "drive_path escapes the Rool drive",
                              "drive_path": rel})
    return p


def url_path(cfg, rel):
    """Percent-encode each segment and join onto the api_base path prefix
    (empty for the external files endpoint, whose root is /rool-drive).
    Always emits an origin-form path: leading "/" survives an empty prefix."""
    return cfg.api_prefix + "/" + "/".join(
        urllib.parse.quote(s, safe="")
        for s in normalize_rel(rel).split("/"))


def auth_headers(cfg):
    cred = getattr(cfg, "rool_credential", "")
    if cfg.auth_mode == "token":
        return {"Authorization": "Bearer " + cred, "X-Rool-Token": cred}
    if ":" not in cred:
        raise DriveError({"error": "rool_api_auth",
                          "reason": "basic credential must be user:password"})
    user, pw = cred.split(":", 1)
    tok = base64.b64encode((user + ":" + pw).encode("utf-8")).decode("ascii")
    return {"Authorization": "Basic " + tok}


def map_status(status, snippet, rel):
    """HTTP status -> structured DriveError (codes identical to mcp-cowork)."""
    if status == 401:
        e = "rool_api_auth"
    elif status == 404:
        e = "rool_api_not_found"
    elif status in (409, 412):
        e = "rool_api_conflict"
    elif 500 <= status < 600:
        e = "rool_api_server"
    else:
        e = "rool_api_error"
    return DriveError({"error": e, "status": status, "drive_path": rel,
                       "detail": snippet[:300]})


def request(cfg, method, rel, headers=None, body=None,
            expect_ok=(200, 201, 204, 206, 207)):
    """One-shot HTTPS request against the Rool drive API. Returns the live
    (connection, response); the caller must exhaust the response (streaming)
    and conn.close(). Errors map to structured DriveErrors."""
    urlpath = url_path(cfg, rel)
    hdrs = auth_headers(cfg)
    if headers:
        hdrs.update(headers)
    conn = http.client.HTTPSConnection(cfg.api_host, cfg.api_port,
                                       timeout=cfg.timeout)
    try:
        conn.request(method, urlpath, body=body, headers=hdrs)
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise DriveError({"error": "rool_api_unreachable",
                          "api_base": cfg.api_base,
                          "reason": "%s: %s" % (type(exc).__name__, exc)})
    if resp.status not in expect_ok:
        snippet = ""
        try:
            snippet = resp.read(2000).decode("utf-8", "replace")
        except Exception:
            pass
        conn.close()
        raise map_status(resp.status, snippet, rel)
    return conn, resp


def extract_etag(propfind_xml):
    m = re.search(r"<(?:[A-Za-z0-9_.-]+:)?getetag[^>]*>([^<]+)<",
                  propfind_xml)
    return m.group(1) if m else None


def read_file(cfg, rel):
    """GET a whole drive file as bytes (convenience wrapper over request)."""
    conn, resp = request(cfg, "GET", rel)
    try:
        return resp.read()
    finally:
        conn.close()


def write_file(cfg, rel, data, content_type="application/octet-stream"):
    """PUT bytes to a drive path (convenience wrapper over request)."""
    conn, resp = request(cfg, "PUT", rel,
                         headers={"Content-Type": content_type}, body=data)
    try:
        resp.read()
    finally:
        conn.close()
