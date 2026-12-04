"""pyrool - a small Python port of the Rool TypeScript SDK surface.

Provenance: ported from the published TypeScript SDK source
(@rool-dev/sdk 5.6.8, dist/*.js) so Python tools can talk to the Rool API
without Node. Covers only what the porting projects need so far:

- auth: hosted browser sign-in + token refresh, sharing the same
  on-disk credential file (~/.config/rool/credentials-*.json) as Node tools
- client: authenticated JSON requests against https://api.rool.dev
- machine: machine summaries
- agents: list / get / create / delete agents on a machine
- files: WebDAV drive API (ported from mcp-cowork; see files.py docstring)
- structured: /space collections & objects over the drive API (ported
  from structured.js; see structured.py docstring)
- email_access: user-level allowlist of external senders for the
  machines' email addresses (port of email-access.js)
- events: long-polling event subscription (port of events.js),
  at client.events.subscribe(listener)
- conversations: agent conversation API - create/list/prompt/follow/cancel
  (ported from the SDK agents.js; see conversations.py docstring)

Not ported (yet): exec, events, watchers, sharing, account management,
machine images, email access, ACL. Extend along the same lines as needed.
"""

from .auth import (
    NodeAuth,
    NodeAuthLoginRequiredError,
    normalize_url,
    resolve_auth_url,
    resolve_credentials_path,
)
from .problem import RoolProblem
from . import conversations
from . import files
from . import email_access
from . import events
from . import structured
from .client import RoolClient
from .machine import MachineAgents, RoolMachine

__version__ = "0.1.0"

__all__ = [
    "NodeAuth",
    "NodeAuthLoginRequiredError",
    "RoolClient",
    "RoolMachine",
    "MachineAgents",
    "conversations",
    "files",
    "structured",
    "email_access",
    "events",
    "RoolProblem",
    "normalize_url",
    "resolve_auth_url",
    "resolve_credentials_path",
    "__version__",
]

