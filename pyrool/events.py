"""The events API, ported from @rool-dev/sdk dist/events.js.

Long-polling event subscription (NOT server-sent events): the client
polls GET /v2/events?syncToken=... with `Prefer: wait=45`, the server
holds the request until something happens or ~45s pass, and each reply
carries a fresh syncToken plus the events since the previous one. On
409 the sync token is stale: reload the session and continue.

Usage:

    unsubscribe = client.events.subscribe(listener)  # listener(dict event)
    ...
    unsubscribe()   # stops the poll thread with the last listener

Event shapes (unknown types are dropped, matching the SDK):

- {"type": "account_changed" | "providers_changed", "accountId", "timestamp"}
- {"type": "acl_changed" | "profile_changed" | "email_access_changed" |
    "user_app_data_changed", "timestamp"}
- {"type": "machines_changed" | "machine_members_changed" |
    "mcp_connections_changed" | "webdav_credentials_changed",
    "machineId", "timestamp"}
- {"type": "conversation_changed", "machineId", "agentId",
    "conversationId", "timestamp"}
- {"type": "session", "session": {...}} - emitted when the session is
  (re)loaded.

Documented deviations from the TypeScript SDK:
- threads instead of async: one daemon poll thread while subscribed.
- stop() unblocks the retry delay immediately, but an in-flight long
  poll may take up to POLL_TIMEOUT_SECONDS to notice the stop.
- auth failures retry at AUTH_RETRY_SECONDS like the SDK; listener
  errors are swallowed only to the extent of keeping the loop alive.
"""

from __future__ import annotations

import json
import threading
import urllib.parse

POLL_TIMEOUT_SECONDS = 55.0
RETRY_MAX_SECONDS = 5.0
# Auth failures don't heal on their own - a fresh sign-in or a recovered
# auth server is needed - so back off much further than for transient errors.
AUTH_RETRY_SECONDS = 60.0
FIRST_RETRY_SECONDS = 0.25

EVENT_TYPES = {
    "account_changed", "providers_changed", "acl_changed",
    "profile_changed", "email_access_changed", "user_app_data_changed",
    "machines_changed", "machine_members_changed", "mcp_connections_changed",
    "webdav_credentials_changed", "conversation_changed",
}


class SyncRequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _is_auth_shaped(status):
    return status == 401


def parse_sync_event(value):
    """One server event -> normalized dict, or None for unknown types
    (a newer server may emit events this build has no use for, and a
    throw here would stall the poll loop). Raises ValueError on
    structurally invalid events."""
    if not isinstance(value, dict) or not isinstance(value.get("timestamp"),
                                                     (int, float)):
        raise ValueError("Invalid event")
    type_ = value.get("type")
    if type_ in ("account_changed", "providers_changed") and \
            isinstance(value.get("accountId"), str):
        return {"type": type_, "accountId": value["accountId"],
                "timestamp": value["timestamp"]}
    if type_ in ("acl_changed", "profile_changed", "email_access_changed",
                 "user_app_data_changed"):
        return {"type": type_, "timestamp": value["timestamp"]}
    if type_ in ("machines_changed", "machine_members_changed",
                 "mcp_connections_changed", "webdav_credentials_changed") and \
            isinstance(value.get("machineId"), str):
        return {"type": type_, "machineId": value["machineId"],
                "timestamp": value["timestamp"]}
    if type_ == "conversation_changed" and \
            isinstance(value.get("machineId"), str) and \
            isinstance(value.get("agentId"), str) and \
            isinstance(value.get("conversationId"), str):
        return {"type": type_, "machineId": value["machineId"],
                "agentId": value["agentId"],
                "conversationId": value["conversationId"],
                "timestamp": value["timestamp"]}
    return None


def parse_sync_report(value):
    """The poll reply -> {"syncToken": str, "events": [dict, ...]}.
    Raises ValueError on an invalid response."""
    if (not isinstance(value, dict)
            or not isinstance(value.get("syncToken"), str)
            or not isinstance(value.get("events"), list)):
        raise ValueError("Invalid event response")
    return {"syncToken": value["syncToken"],
            "events": [e for e in map(parse_sync_event, value["events"])
                       if e is not None]}


class RoolEventPoller:
    """Subscribes listeners to server events via long polling.

    `poll(sync_token)` -> (status, parsed-json-or-bytes); a 200 reply is
    a sync report, 409 means the sync token went stale. `get_session()`
    -> the current session dict (used on start and after a 409).
    """

    def __init__(self, poll, get_session):
        self._poll = poll
        self._get_session = get_session
        self._listeners = set()
        self._thread = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._current_error = None

    @property
    def error(self):
        return self._current_error

    def subscribe(self, listener):
        """Register a listener; starts the poll thread with the first
        one. Returns an unsubscribe function that stops the thread when
        the last listener leaves."""
        with self._lock:
            self._listeners.add(listener)
            started = self._thread is None
            if started:
                self._stop_event.clear()
                self._thread = threading.Thread(
                    target=self._run, name="rool-events", daemon=True)
                self._thread.start()
        if started:
            # the first listener also receives the session event
            pass

        def unsubscribe():
            with self._lock:
                self._listeners.discard(listener)
                empty = not self._listeners
                if empty:
                    self._thread = None
                    self._current_error = None
            if empty:
                self._stop()

        return unsubscribe

    def _stop(self):
        self._stop_event.set()
        self._current_error = None

    def _emit(self, event):
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                pass

    def _wait(self, seconds):
        return self._stop_event.wait(seconds)

    def _load_session(self):
        retry = FIRST_RETRY_SECONDS
        while not self._stop_event.is_set():
            try:
                session = self._get_session()
                if self._stop_event.is_set():
                    return None
                self._emit({"type": "session", "session": session})
                self._current_error = None
                return session
            except Exception as error:
                if self._stop_event.is_set():
                    return None
                self._current_error = error
                status = getattr(error, "status", None)
                if self._wait(AUTH_RETRY_SECONDS
                              if _is_auth_shaped(status) else retry):
                    return None
                retry = min(retry * 2, RETRY_MAX_SECONDS)
        return None

    def _run(self):
        session = self._load_session()
        if session is None or self._stop_event.is_set():
            self._thread = None
            return
        sync_token = session.get("syncToken")
        retry = FIRST_RETRY_SECONDS
        while not self._stop_event.is_set():
            try:
                status, payload = self._poll(sync_token)
                if self._stop_event.is_set():
                    break
                if status == 409:
                    session = self._get_session()
                    if self._stop_event.is_set():
                        break
                    sync_token = session.get("syncToken")
                    self._emit({"type": "session", "session": session})
                    self._current_error = None
                    retry = FIRST_RETRY_SECONDS
                    continue
                if status < 200 or status >= 300:
                    raise SyncRequestError(
                        status, f"Event request failed: {status}")
                report = parse_sync_report(payload)
                if self._stop_event.is_set():
                    break
                for event in report["events"]:
                    self._emit(event)
                sync_token = report["syncToken"]
                self._current_error = None
                retry = FIRST_RETRY_SECONDS
            except Exception as error:
                if self._stop_event.is_set():
                    break
                self._current_error = error
                status = getattr(error, "status", None)
                if self._wait(AUTH_RETRY_SECONDS
                              if _is_auth_shaped(status) else retry):
                    break
                retry = min(retry * 2, RETRY_MAX_SECONDS)
        with self._lock:
            self._thread = None
