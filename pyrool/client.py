"""HTTP client for the Rool API, ported from @rool-dev/sdk dist/client.js.

Stdlib-only (urllib). Handles auth headers, SDK identification headers, the
machine route-change retry (421 + Rool-Machine-Route-Changed), and raises
RoolProblem for error responses.
"""

from __future__ import annotations

import io
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .events import RoolEventPoller, POLL_TIMEOUT_SECONDS as EVENTS_POLL_TIMEOUT
from .problem import throw_problem

DEFAULT_API_URL = "https://api.rool.dev"
MACHINE_ROUTE_CHANGED_HEADER = "Rool-Machine-Route-Changed"
ROUTE_CHANGE_MAX_RETRIES = 6
ROUTE_CHANGE_RETRY_BASE_MS = 150
ROUTE_CHANGE_RETRY_MAX_MS = 5_000

__version__ = "0.1.0"


def _local_timezone_name() -> str | None:
    try:
        text = Path("/etc/timezone").read_text().strip()
        if text:
            return text
    except OSError:
        pass
    return None


class _AllowedErrorResponse:
    """Response-like wrapper for allowed error statuses (e.g. 404 on a
    run-stream GET): exposes .status, .headers, line iteration, close()."""

    def __init__(self, status, headers, payload: bytes):
        self.status = status
        self.headers = headers
        self._payload = payload

    def __iter__(self):
        return iter(io.BytesIO(self._payload).readlines())

    def close(self):
        pass


class RoolClient:
    def __init__(
        self,
        get_tokens,
        on_auth_invalidated=None,
        api_url: str = DEFAULT_API_URL,
        app_name: str | None = None,
        app_version: str | None = None,
        timeout: float = 60.0,
    ):
        self.api_url = api_url.rstrip("/")
        self.get_tokens = get_tokens
        self.on_auth_invalidated = on_auth_invalidated
        self.app_name = app_name
        self.app_version = app_version
        self.timeout = timeout
        self._machines: dict[str, "RoolMachine"] = {}
        self.events = RoolEventPoller(
            poll=self._events_poll, get_session=self.get_session)

    # -- endpoints ----------------------------------------------------------

    def get_session(self) -> dict:
        return self.request_json("/v2/session")

    def _events_poll(self, sync_token: str):
        """Long-poll the events endpoint. Returns (status, parsed report
        on 200 else raw bytes). 55s request timeout like the SDK's
        poll timeout, with Prefer: wait=45."""
        status, _headers, payload = self.request(
            f"/v2/events?syncToken={urllib.parse.quote(sync_token, safe='')}",
            extra_headers={"Prefer": "wait=45"},
            timeout=EVENTS_POLL_TIMEOUT)
        if status == 200 and payload:
            try:
                payload = json.loads(payload)
            except ValueError:
                pass
        return status, payload

    def get_user(self) -> dict:
        data = self.request_json("/v2/me")
        return {
            key: data.get(key)
            for key in ("id", "email", "photoUrl", "totalCreditsUsed", "createdAt", "lastActivity")
        }

    def list_machines(self) -> dict:
        """Raw response; machines are under the 'machines' key."""
        return self.request_json("/v2/machines")

    def machine(self, machine_id: str) -> "RoolMachine":
        from .machine import RoolMachine  # late import avoids a cycle

        machine = self._machines.get(machine_id)
        if machine is None:
            machine = RoolMachine(self, machine_id)
            self._machines[machine_id] = machine
        return machine

    # -- transport ----------------------------------------------------------

    def _headers(self, accept: str, body: dict | None = None) -> dict:
        headers = {
            "Accept": accept,
            "X-Rool-SDK-Name": "pyrool",
            "X-Rool-SDK-Version": __version__,
        }
        if self.app_name:
            headers["X-Rool-App-Name"] = self.app_name
        if self.app_version:
            headers["X-Rool-App-Version"] = self.app_version
        timezone = _local_timezone_name()
        if timezone:
            headers["X-Timezone"] = timezone
        tokens = self.get_tokens() if self.get_tokens else None
        if tokens and tokens.get("accessToken"):
            headers["Authorization"] = f"Bearer {tokens['accessToken']}"
            if tokens.get("roolToken"):
                headers["X-Rool-Token"] = tokens["roolToken"]
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    def stream_request(self, path: str, accept: str,
                       timeout: float = 60.0, allow: tuple = (),
                       method: str = "GET", body: bytes | None = None,
                       content_type: str = "application/json"):
        """Live streaming request (for NDJSON run-event streams and exec).
        Returns the open urllib response; the caller must close it. Statuses
        listed in `allow` are returned to the caller instead of raising. The
        socket timeout applies to each read, which acts as a stall timeout.
        Raises RoolProblem for other non-2xx responses."""
        tokens = self.get_tokens() if self.get_tokens else None
        headers = self._headers(accept)
        if body is not None:
            headers["Content-Type"] = content_type
        url = f"{self.api_url}{path}"
        for retry in range(ROUTE_CHANGE_MAX_RETRIES + 1):
            request = urllib.request.Request(
                url, headers=headers, method=method, data=body)
            try:
                response = urllib.request.urlopen(request, timeout=timeout)
                status, response_headers = response.status, response.headers
            except urllib.error.HTTPError as error:
                status, response_headers = error.code, error.headers
                payload = error.read()
                error.close()
            else:
                payload = None

            route_changed = (
                status == 421
                and response_headers.get(MACHINE_ROUTE_CHANGED_HEADER) == "1"
            )
            if not route_changed or retry >= ROUTE_CHANGE_MAX_RETRIES:
                if (status < 200 or status >= 300) and status not in allow:
                    if payload is None:
                        payload = response.read()
                        response.close()
                    throw_problem(payload, status)
                if payload is not None:
                    # allowed error status: wrap so the caller still gets
                    # .status, line iteration and close()
                    return _AllowedErrorResponse(status, response_headers,
                                                 payload)
                return response
            if payload is not None:
                pass
            else:
                response.close()
            delay = self._route_change_retry_delay(retry)
            if delay:
                time.sleep(delay)
        raise RuntimeError("unreachable")

    def _route_change_retry_delay(self, retry: int) -> float:
        return random.uniform(
            ROUTE_CHANGE_RETRY_BASE_MS / 1000.0,
            min(ROUTE_CHANGE_RETRY_BASE_MS * (2 ** retry),
                ROUTE_CHANGE_RETRY_MAX_MS) / 1000.0,
        )

    def request_json(self, path: str, method: str = "GET", body: dict | None = None):
        status, headers, payload = self.request(path, method, body)
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        if not payload:
            return None
        return json.loads(payload.decode())

    def request(self, path: str, method: str = "GET", body: dict | None = None,
                accept: str = "application/json", extra_headers: dict | None = None,
                timeout: float | None = None):
        """Returns (status, headers, raw bytes); raises RoolProblem on errors
        only via request_json - raw callers see the status themselves."""
        url = f"{self.api_url}{path}"
        headers = {
            "Accept": accept,
            "X-Rool-SDK-Name": "pyrool",
            "X-Rool-SDK-Version": __version__,
        }
        if self.app_name:
            headers["X-Rool-App-Name"] = self.app_name
        if self.app_version:
            headers["X-Rool-App-Version"] = self.app_version
        timezone = _local_timezone_name()
        if timezone:
            headers["X-Timezone"] = timezone
        tokens = self.get_tokens() if self.get_tokens else None
        if tokens and tokens.get("accessToken"):
            headers["Authorization"] = f"Bearer {tokens['accessToken']}"
            if tokens.get("roolToken"):
                headers["X-Rool-Token"] = tokens["roolToken"]
        if extra_headers:
            headers.update(extra_headers)
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"

        for retry in range(ROUTE_CHANGE_MAX_RETRIES + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout if timeout is None else timeout) as response:
                    status, response_headers, payload = (
                        response.status, response.headers, response.read())
            except urllib.error.HTTPError as error:
                status, response_headers, payload = error.code, error.headers, error.read()

            route_changed = (
                status == 421
                and response_headers.get(MACHINE_ROUTE_CHANGED_HEADER) == "1"
            )
            if not route_changed or retry >= ROUTE_CHANGE_MAX_RETRIES:
                if status == 401 and tokens and tokens.get("accessToken"):
                    try:
                        current = self.get_tokens() if self.get_tokens else None
                    except Exception:
                        current = None
                    if (current and current.get("accessToken") == tokens.get("accessToken")
                            and self.on_auth_invalidated):
                        self.on_auth_invalidated()
                return status, response_headers, payload
            time.sleep(_route_change_backoff_seconds(retry) / 1000.0)


def _route_change_backoff_seconds(retry: int) -> float:
    ceiling = min(ROUTE_CHANGE_RETRY_BASE_MS * 2 ** retry, ROUTE_CHANGE_RETRY_MAX_MS)
    return ceiling / 2 + random.random() * (ceiling / 2)
