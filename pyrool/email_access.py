"""The email-access API, ported from @rool-dev/sdk dist/email-access.js.

The machine email address can receive mail from confirmed external
addresses only. This client manages that allowlist on the USER level
(paths under /v2/me/..., not machine-scoped).

watch(listener) delivers live updates via the events poller
(client.events), like the SDK. It is a coroutine: it performs the
initial load before subscribing and returns the unsubscribe callable.
Without an events subscription nothing polls; watch() itself
subscribes (and so must be called inside a running event loop).
"""

from __future__ import annotations

import asyncio
import urllib.parse


class EmailAccess:
    """Allowlist of external addresses that may send mail to this
    account's machines' email addresses."""

    def __init__(self, client):
        self.client = client
        self.path = "/v2/me/email-access"

    async def list(self):
        """All known allowlist entries (confirmed, pending, expired):
        [{"id", "email", "createdAt", "confirmedAt", "expiresAt"}]."""
        result = await self.client.request_json(self.path)
        return result["addresses"]

    async def request_confirmation(self, email):
        """Request a confirmation mail for `email`; returns the new (or
        refreshed, still-unconfirmed) entry."""
        return await self.client.request_json(self.path, method="POST",
                                              body={"email": email})

    async def remove(self, address_id):
        """Remove an allowlist entry by id."""
        await self.client.request(
            f"{self.path}/{urllib.parse.quote(address_id, safe='')}",
            method="DELETE")

    async def watch(self, listener):
        """Subscribe to the allowlist with live updates, like the SDK's
        watch(): listener receives {"addresses": [...], "loading": bool,
        "error": exception | None} - first with loading=True, then after
        each (re)load, which happens on start and whenever an
        email_access_changed event arrives. Returns an unsubscribe
        function; when the last watcher unsubscribes, the poll task
        stops. Await this before using the unsubscribe it returns."""
        state = {"addresses": [], "loading": True, "error": None}

        def deliver():
            listener({**state, "addresses": list(state["addresses"])})

        async def refresh():
            try:
                addresses = await self.list()
                state.update(addresses=addresses, loading=False, error=None)
            except Exception as error:  # keep the watch alive
                state.update(loading=False, error=error)
            deliver()

        deliver()
        await refresh()

        def on_event(event):
            if event.get("type") == "email_access_changed":
                asyncio.get_running_loop().create_task(refresh())

        unsubscribe = self.client.events.subscribe(on_event)

        def unwatch():
            unsubscribe()

        return unwatch
