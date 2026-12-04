"""The email-access API, ported from @rool-dev/sdk dist/email-access.js.

The machine email address can receive mail from confirmed external
addresses only. This client manages that allowlist on the USER level
(paths under /v2/me/..., not machine-scoped).

Documented deviations from the TypeScript SDK:
- no watch(): live change notifications need the events API, which
  pyrool does not port; use list() fresh each time.
"""

from __future__ import annotations

import urllib.parse


class EmailAccess:
    """Allowlist of external addresses that may send mail to this
    account's machines' email addresses."""

    def __init__(self, client):
        self.client = client
        self.path = "/v2/me/email-access"

    def list(self):
        """All known allowlist entries (confirmed, pending, expired):
        [{"id", "email", "createdAt", "confirmedAt", "expiresAt"}]."""
        return self.client.request_json(self.path)["addresses"]

    def request_confirmation(self, email):
        """Request a confirmation mail for `email`; returns the new (or
        refreshed, still-unconfirmed) entry."""
        return self.client.request_json(self.path, method="POST",
                                        body={"email": email})

    def remove(self, address_id):
        """Remove an allowlist entry by id."""
        self.client.request(
            f"{self.path}/{urllib.parse.quote(address_id, safe='')}",
            method="DELETE")
