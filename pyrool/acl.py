"""ACL (capability report) API — Python port of acl.js.

Read-only capability report for the signed-in user: "what am I allowed
to do?". It never grants anything to anyone; sharing lives in the
members/invites APIs. A single endpoint, GET /v2/acl, returns a
RoolAcl (version 1) mapping actions per scope:

- ``acl["actions"]``            global actions, e.g. {"accounts.create": true}
- ``acl["accounts"][<id>]``     per-account actions (17 keys), e.g.
                                "account.billing.write", "account.members.write"
- ``acl["machines"][<id>]``     per-machine actions (34 keys), e.g.
                                "machine.exec", "machine.files.write"

The type-level contract (acl.d.ts): "Permissions to attempt an
operation, not a promise that its constraints are met" — use it to
pre-check and shape UI, not to replace server enforcement.

Deviations from acl.js: no watch() (the SDK's is a WatchedValue cache
reloaded on acl_changed events; scripts can just call get() again —
see the watched-value assessment in the project README).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from .client import RoolClient


class AclClient:
    """The client's ``acl`` surface (the get() half of RoolAclApi)."""

    def __init__(self, client: RoolClient) -> None:
        self._client = client

    async def get(self) -> dict[str, Any]:
        """Fetch the signed-in user's capability matrix (GET /v2/acl).

        Returns the parsed RoolAcl document ({"version": 1, "actions": ...,
        "accounts": ..., "machines": ...}). The answer is parsed as JSON,
        exactly as the SDK's requestJson does; an unexpected shape is the
        caller's problem, as in TS.
        """
        return await self._client.request_json("/v2/acl", "GET")
