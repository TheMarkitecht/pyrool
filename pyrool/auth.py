"""Authentication, ported from @rool-dev/sdk dist/auth-node.js and auth-url.js.

Sign-in opens the Rool hosted login in a browser, which redirects back to a
one-shot local HTTP server with the tokens in the URL fragment. Tokens are
stored (and refreshed) in the same file the Node SDK uses, so the two can
share a session.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_API_URL = "https://api.rool.dev"
REFRESH_BUFFER_MS = 5 * 60 * 1000
DEFAULT_LOGIN_TIMEOUT_MS = 5 * 60 * 1000
MAX_CALLBACK_BODY_BYTES = 64 * 1024

# Same callback page the Node SDK serves: the rool auth site redirects to
# redirect_uri with tokens in the URL fragment, which the page forwards to
# the local server as a form POST (fragments never reach a server directly).
CALLBACK_PAGE = """<!doctype html>
<html lang="en">
  <head><meta charset="utf-8"><title>Rool authentication</title></head>
  <body>
    <p>Completing authentication…</p>
    <script>
      const body = window.location.hash.slice(1);
      fetch('/callback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body,
      }).then(async (response) => {
        document.body.textContent = response.ok
          ? 'Authentication complete. You can close this window.'
          : await response.text();
      });
    </script>
  </body>
</html>"""


class NodeAuthLoginRequiredError(Exception):
    """No usable credentials; call NodeAuth.login()."""


def normalize_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("authUrl must use HTTP or HTTPS")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("authUrl must not contain credentials, a query, or a fragment")
    return value.rstrip("/")


def resolve_auth_url(config: dict | None = None) -> str:
    """https://api.rool.dev -> https://rool.dev/auth (same rule as auth-url.js)."""
    config = config or {}
    if config.get("auth_url"):
        return normalize_url(config["auth_url"])
    api = urllib.parse.urlsplit(config.get("api_url") or DEFAULT_API_URL)
    if api.hostname in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("auth_url is required when api_url targets loopback")
    host = api.hostname or ""
    if host.startswith("api."):
        host = host[len("api."):]
    netloc = host + (f":{api.port}" if api.port else "")
    return normalize_url(urllib.parse.urlunsplit((api.scheme, netloc, "/auth", "", "")))


def resolve_credentials_path(
    auth_url: str,
    profile: str | None = None,
    configured_path: str | None = None,
) -> Path:
    """Same file name scheme as the Node SDK, so sessions can be shared."""
    if configured_path:
        if configured_path == "~":
            return Path.home()
        if configured_path.startswith("~/"):
            return Path.home() / configured_path[2:]
        return Path(configured_path)
    if profile and not re.fullmatch(r"[A-Za-z0-9._-]+", profile):
        raise ValueError("Node authentication profile contains invalid characters")
    endpoint_hash = hashlib.sha256(auth_url.encode()).hexdigest()[:8]
    suffix = f"-{profile}" if profile else ""
    return Path.home() / ".config" / "rool" / f"credentials-{endpoint_hash}{suffix}.json"


def is_stored_credentials(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if not isinstance(value.get("access_token"), str):
        return False
    if not isinstance(value.get("refresh_token"), str):
        return False
    rool_token = value.get("rool_token")
    if rool_token is not None and not isinstance(rool_token, str):
        return False
    if not isinstance(value.get("expires_at"), (int, float)):
        return False
    auth_url = value.get("auth_url")
    return auth_url is None or isinstance(auth_url, str)


class NodeAuth:
    """Browser sign-in with a local callback server, plus token refresh."""

    def __init__(self, config: dict | None = None):
        config = config or {}
        self.auth_url = resolve_auth_url(config)
        self.credentials_path = resolve_credentials_path(
            self.auth_url, config.get("profile"), config.get("credentials_path")
        )
        self.login_timeout_ms = config.get("login_timeout_ms") or DEFAULT_LOGIN_TIMEOUT_MS
        self._open_url = config.get("open_url") or (lambda url: webbrowser.open(url))

    # -- public API ---------------------------------------------------------

    def is_authenticated(self) -> bool:
        return self._read_credentials() is not None

    def get_tokens(self) -> dict | None:
        """{'accessToken': str, 'roolToken': str}, or None when signed out."""
        creds = self._read_credentials()
        if creds is None:
            return None
        if creds["expires_at"] <= time.time() * 1000 + REFRESH_BUFFER_MS:
            creds = self._refresh(creds)
        return {
            "accessToken": creds["access_token"],
            "roolToken": creds.get("rool_token") or "",
        }

    def login(self, app_name: str, params: dict | None = None) -> None:
        """Open hosted sign-in in a browser and wait for the local callback."""
        state = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        server = _LoginCallbackServer(state, self.login_timeout_ms / 1000.0)
        try:
            port = server.port
            query = dict(params or {})
            query.update(
                {
                    "redirect_uri": f"http://127.0.0.1:{port}",
                    "app_name": app_name,
                    "state": state,
                }
            )
            login_url = (
                urllib.parse.urlunsplit(
                    (urllib.parse.urlsplit(self.auth_url).scheme,
                     urllib.parse.urlsplit(self.auth_url).netloc,
                     "/login", "", "")
                )
                + "?"
                + urllib.parse.urlencode(query)
            )
            self._open_url(login_url)
            credentials = server.wait()
            self._write_credentials(credentials)
        finally:
            server.close()

    def logout(self) -> None:
        try:
            self.credentials_path.unlink()
        except FileNotFoundError:
            pass

    # -- internals ----------------------------------------------------------

    def _refresh(self, creds: dict) -> dict:
        body = json.dumps(
            {
                "refresh_token": creds["refresh_token"],
                "rool_token": creds.get("rool_token"),
            }
        ).encode()
        request = urllib.request.Request(
            f"{self.auth_url}/refresh",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, payload = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, payload = error.code, error.read()
        if status in (400, 401):
            self.logout()
            raise NodeAuthLoginRequiredError(
                "Node authentication expired; call login() again"
            )
        if status != 200:
            raise RuntimeError(f"Could not refresh Node authentication: HTTP {status}")
        data = json.loads(payload.decode())
        access_token = data.get("id_token")
        refresh_token = data.get("refresh_token")
        rool_token = data.get("rool_token")
        expires_in = data.get("expires_in")
        rool_token_invalid = rool_token is not None and not isinstance(rool_token, str)
        if (
            not isinstance(access_token, str)
            or not isinstance(refresh_token, str)
            or rool_token_invalid
            or not isinstance(expires_in, (int, float))
            or isinstance(expires_in, bool)
            or expires_in <= 0
        ):
            raise RuntimeError("The authentication refresh response is invalid")
        refreshed = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "rool_token": rool_token if isinstance(rool_token, str) else creds.get("rool_token"),
            "expires_at": time.time() * 1000 + expires_in * 1000,
            "auth_url": self.auth_url,
        }
        self._write_credentials(refreshed)
        return refreshed

    def _read_credentials(self) -> dict | None:
        try:
            serialized = self.credentials_path.read_text()
        except FileNotFoundError:
            return None
        try:
            value = json.loads(serialized)
        except json.JSONDecodeError:
            raise RuntimeError(f"Invalid Node credentials at {self.credentials_path}")
        if not is_stored_credentials(value):
            raise RuntimeError(f"Invalid Node credentials at {self.credentials_path}")
        auth_url = value.get("auth_url")
        if auth_url and normalize_url(auth_url) != self.auth_url:
            raise RuntimeError(
                f"Node credentials at {self.credentials_path} belong to another auth endpoint"
            )
        return value

    def _write_credentials(self, credentials: dict) -> None:
        self.credentials_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        temp = self.credentials_path.with_suffix(
            f".{os.getpid()}.{secrets.token_hex(6)}.tmp"
        )
        try:
            temp.write_text(json.dumps(credentials, indent=2) + "\n")
            temp.chmod(0o600)
            temp.replace(self.credentials_path)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass


class _LoginCallbackServer:
    """One-shot local HTTP server that receives the hosted sign-in callback."""

    def __init__(self, expected_state: str, timeout_seconds: float):
        self._expected_state = expected_state
        self._timeout = timeout_seconds
        self._event = threading.Event()
        self._result: dict | None = None
        self._error: BaseException | None = None

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence request logging
                pass

            def _send(self, status: int, body: str, content_type: str = "text/plain; charset=utf-8"):
                payload = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                if urllib.parse.urlsplit(self.path).path == "/":
                    self._send(200, CALLBACK_PAGE, "text/html; charset=utf-8")
                    return
                self._send(404, "not found")

            def do_POST(self):
                if urllib.parse.urlsplit(self.path).path != "/callback":
                    self._send(404, "not found")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_CALLBACK_BODY_BYTES:
                    outer._fail(RuntimeError("The authentication response is too large"))
                    self._send(413, "too large")
                    return
                body = self.rfile.read(length).decode()
                params = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
                if params.get("state") != outer._expected_state:
                    outer._fail(RuntimeError("Node authentication state mismatch"))
                    self._send(400, "Invalid authentication state")
                    return
                access_token = params.get("id_token")
                refresh_token = params.get("refresh_token")
                rool_token = params.get("rool_token")
                try:
                    expires_in = float(params.get("expires_in", ""))
                except ValueError:
                    expires_in = 0.0
                if not access_token or not refresh_token or expires_in <= 0:
                    outer._fail(RuntimeError("The Node authentication response is invalid"))
                    self._send(400, "Invalid authentication response")
                    return
                self._send(200, "Authentication complete. You can close this window.")
                outer._succeed(
                    {
                        "access_token": access_token,
                        "refresh_token": refresh_token,
                        "rool_token": rool_token,
                        "expires_at": time.time() * 1000 + expires_in * 1000,
                    }
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _succeed(self, credentials: dict) -> None:
        if not self._event.is_set():
            self._result = credentials
            self._event.set()

    def _fail(self, error: BaseException) -> None:
        if not self._event.is_set():
            self._error = error
            self._event.set()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def wait(self) -> dict:
        if not self._event.wait(timeout=max(self._timeout, 1.0)):
            raise RuntimeError("Node authentication timed out")
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

