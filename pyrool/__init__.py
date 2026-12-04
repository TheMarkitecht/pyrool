"""pyrool - a small Python port of the Rool TypeScript SDK surface.

Provenance: ported from the published TypeScript SDK source
(@rool-dev/sdk 5.6.8, dist/*.js) so Python tools can talk to the Rool API
without Node. Covers only what the porting projects need so far:

- auth: hosted browser sign-in + token refresh, sharing the same
  on-disk credential file (~/.config/rool/credentials-*.json) as Node tools
- client: authenticated JSON requests against https://api.rool.dev
- machine: machine summaries + search (+ exec, models)
- agents: list / get / create / delete agents on a machine
- conversations: agent conversation API - create/list/prompt/follow/cancel
  (ported from the SDK agents.js)
- exec: run commands on a machine (framed stream, port of exec.js)
- files: machine.files - the SDK's file APIs (port of files.js
  SyncedMachineFiles) over the OAuth transport against the
  machine-scoped DAV endpoint, incl. the synced tree and watch()
- structured: machine.collections / machine.objects - /space collections
  & objects built on machine.files (faithful port of structured.js)
- dav: NARROW retained module - generic DAV over a dedicated WebDAV
  credential for the external files host (ported from mcp-cowork); not
  the SDK path, kept for tools that must use credential auth
- email_access: user-level allowlist of external senders for the
  machines' email addresses (port of email-access.js), incl. watch()
- acl: AclClient.get() - the signed-in user's capability matrix
  (GET /v2/acl); read-only pre-checks, not sharing
- events: long-polling event subscription (port of events.js),
  at client.events.subscribe(listener)

This package is asyncio-native: every network method is a coroutine
(aiohttp transport); there are no threads. See README.md for usage.

Not ported (yet): sharing, account management, machine sub-APIs
(settings, checkpoints, members, webdav credentials, MCP), machine
images hub, watched-value reactive cache. Extend as needed.
"""

from .acl import AclClient
from .auth import (
    NodeAuth,
    NodeAuthLoginRequiredError,
    normalize_url,
    resolve_auth_url,
    resolve_credentials_path,
)
from .problem import RoolProblem
from . import conversations
from . import dav
from . import files
from . import email_access
from . import events
from . import structured
from .client import RoolClient
from .email_access import EmailAccess
from .dav import DriveConfig, SyncedFiles
from .machine import MachineAgents, RoolMachine

__version__ = "0.2.0"

__all__ = [
    "NodeAuth",
    "NodeAuthLoginRequiredError",
    "RoolClient",
    "RoolMachine",
    "MachineAgents",
        "DriveConfig",
    "SyncedFiles",
    "EmailAccess",
    "conversations",
    "exec",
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

