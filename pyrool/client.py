"""HTTP client for the Rool API, ported from @rool-dev/sdk dist/client.js.

asyncio port (aiohttp transport). Handles auth headers, SDK identification
headers, the machine route-change retry (421 + Rool-Machine-Route-Changed),
and raises RoolProblem for error responses.

`get_tokens` may be a sync or an async callable. One aiohttp session is
created lazily and reused; call `await client.close()` (or use
`async with RoolClient(...)`) when done.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import urllib.parse
from pathlib import Path

from .acl import AclClient

import aiohttp

from .events import RoolEventPoller, POLL_TIMEOUT_SECONDS as EVENTS_POLL_TIMEOUT
from .problem import throw_problem

DEFAULT_API_URL = "https://api.rool.dev"
MACHINE_ROUTE_CHANGED_HEADER = "Rool-Machine-Route-Changed"
ROUTE_CHANGE_MAX_RETRIES = 6
ROUTE_CHANGE_RETRY_BASE_MS = 150
ROUTE_CHANGE_RETRY_MAX_MS = 5_000

__version__ = "0.2.0"


def _local_timezone_name() -> str | None:
    try:
        text = Path("/etc/timezone").read_text().strip()
        if text:
            return text
    except OSError:
        pass
    return None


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
        self._session: aiohttp.ClientSession | None = None
        self.events = RoolEventPoller(
            poll=self._events_poll, get_session=self.get_session)
        self.acl = AclClient(self)

    async def __aenter__(self) -> "RoolClient":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the shared aiohttp session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # -- endpoints ----------------------------------------------------------

    async def get_session(self) -> dict:
        return await self.request_json("/v2/session")

    async def _events_poll(self, sync_token: str):
        """Long-poll the events endpoint. Returns (status, parsed report
        on 200 else raw bytes). 55s request timeout like the SDK's
        poll timeout, with Prefer: wait=45."""
        status, _headers, payload = await self.request(
            f"/v2/events?syncToken={urllib.parse.quote(sync_token, safe='')}",
            extra_headers={"Prefer": "wait=45"},
            timeout=EVENTS_POLL_TIMEOUT)
        if status == 200 and payload:
            try:
                payload = json.loads(payload)
            except ValueError:
                pass
        return status, payload

    async def get_user(self) -> dict:
        data = await self.request_json("/v2/me")
        return {
            key: data.get(key)
            for key in ("id", "email", "photoUrl", "totalCreditsUsed", "createdAt", "lastActivity")
        }

    async def list_machines(self) -> list[dict]:
        """Every machine on the account, as a plain list of summaries."""
        return await self.request_json("/v2/machines")

    def machine(self, machine_id: str) -> "RoolMachine":
        from .machine import RoolMachine  # late import avoids a cycle

        machine = self._machines.get(machine_id)
        if machine is None:
            machine = RoolMachine(self, machine_id)
            self._machines[machine_id] = machine
        return machine

    # -- auth ---------------------------------------------------------------

    async def _tokens(self) -> dict | None:
        if not self.get_tokens:
            return None
        tokens = self.get_tokens()
        if inspect.isawaitable(tokens):
            tokens = await tokens
        return tokens

    # -- transport ----------------------------------------------------------

    async def _http_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._session

    async def _headers(self, accept: str, body: dict | None = None) -> dict:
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
        tokens = await self._tokens()
        if tokens and tokens.get("accessToken"):
            headers["Authorization"] = f"Bearer {tokens['accessToken']}"
            if tokens.get("roolToken"):
                headers["X-Rool-Token"] = tokens["roolToken"]
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    async def stream_request(self, path: str, accept: str,
                             timeout: float = 60.0, allow: tuple = (),
                             method: str = "GET", body: bytes | None = None,
                             content_type: str = "application/json"):
        """Live streaming request (for NDJSON run-event streams and exec).
        Returns the open aiohttp response; the caller must release() it
        (or read it to completion). Statuses listed in `allow` are returned
        to the caller instead of raising. The sock-read timeout applies to
        each read, which acts as a stall timeout. Raises RoolProblem for
        other non-2xx responses."""
        headers = await self._headers(accept)
        if body is not None:
            headers["Content-Type"] = content_type
        url = f"{self.api_url}{path}"
        session = await self._http_session()
        req_timeout = aiohttp.ClientTimeout(
            total=None, sock_connect=self.timeout, sock_read=timeout)
        for retry in range(ROUTE_CHANGE_MAX_RETRIES + 1):
            response = await session.request(
                method, url, data=body, headers=headers, timeout=req_timeout)
            route_changed = (
                response.status == 421
                and response.headers.get(MACHINE_ROUTE_CHANGED_HEADER) == "1"
            )
            if not route_changed or retry >= ROUTE_CHANGE_MAX_RETRIES:
                if (response.status < 200 or response.status >= 300) \
                        and response.status not in allow:
                    payload = await response.read()
                    await response.release()
                    throw_problem(payload, response.status)
                return response
            await response.release()
            await asyncio.sleep(self._route_change_retry_delay(retry))
        raise RuntimeError("unreachable")

    def _route_change_retry_delay(self, retry: int) -> float:
        return random.uniform(
            ROUTE_CHANGE_RETRY_BASE_MS / 1000.0,
            min(ROUTE_CHANGE_RETRY_BASE_MS * (2 ** retry),
                ROUTE_CHANGE_RETRY_MAX_MS) / 1000.0,
        )

    async def request_json(self, path: str, method: str = "GET",
                           body: dict | None = None):
        status, headers, payload = await self.request(path, method, body)
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        if not payload:
            return None
        return json.loads(payload.decode())

    async def request(self, path: str, method: str = "GET",
                      body: dict | None = None,
                      accept: str = "application/json",
                      extra_headers: dict | None = None,
                      timeout: float | None = None):
        """Returns (status, headers, raw bytes); raises RoolProblem on errors
        only via request_json - raw callers see the status themselves.
        Headers is an aiohttp CIMultiDict (case-insensitive .get)."""
        url = f"{self.api_url}{path}"
        headers = await self._headers(accept, body)
        if extra_headers:
            headers.update(extra_headers)
        # DAV-over-OAuth (machine.files) sends raw XML/bytes bodies; dict
        # bodies stay JSON (the API convention). A str is UTF-8 bytes.
        if body is None:
            data = None
        elif isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode()
        tokens = await self._tokens()
        session = await self._http_session()
        req_timeout = aiohttp.ClientTimeout(
            total=self.timeout if timeout is None else timeout)

        for retry in range(ROUTE_CHANGE_MAX_RETRIES + 1):
            async with session.request(method, url, data=data,
                                       headers=headers,
                                       timeout=req_timeout) as response:
                status, response_headers, payload = (
                    response.status, response.headers, await response.read())

            route_changed = (
                status == 421
                and response_headers.get(MACHINE_ROUTE_CHANGED_HEADER) == "1"
            )
            if not route_changed or retry >= ROUTE_CHANGE_MAX_RETRIES:
                if status == 401 and tokens and tokens.get("accessToken"):
                    try:
                        current = await self._tokens()
                    except Exception:
                        current = None
                    if (current and current.get("accessToken") == tokens.get("accessToken")
                            and self.on_auth_invalidated):
                        result = self.on_auth_invalidated()
                        if inspect.isawaitable(result):
                            await result
                return status, response_headers, payload
            await asyncio.sleep(_route_change_backoff_seconds(retry) / 1000.0)


def _route_change_backoff_seconds(retry: int) -> float:
    ceiling = min(ROUTE_CHANGE_RETRY_BASE_MS * 2 ** retry, ROUTE_CHANGE_RETRY_MAX_MS)
    return ceiling / 2 + random.random() * (ceiling / 2)
