"""HTTP client for the Rool API, ported from @rool-dev/sdk dist/client.js.

Stdlib-only (urllib). Handles auth headers, SDK identification headers, the
machine route-change retry (421 + Rool-Machine-Route-Changed), and raises
RoolProblem for error responses.
"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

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

    # -- endpoints ----------------------------------------------------------

    def get_session(self) -> dict:
        return self.request_json("/v2/session")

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

    def request_json(self, path: str, method: str = "GET", body: dict | None = None):
        status, headers, payload = self.request(path, method, body)
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        if not payload:
            return None
        return json.loads(payload.decode())

    def request(self, path: str, method: str = "GET", body: dict | None = None,
                accept: str = "application/json"):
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
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"

        for retry in range(ROUTE_CHANGE_MAX_RETRIES + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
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
