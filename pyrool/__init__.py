"""pyrool - a small Python port of the Rool TypeScript SDK surface.

Provenance: ported from the published TypeScript SDK source
(@rool-dev/sdk 5.6.8, dist/*.js) so Python tools can talk to the Rool API
without Node. Covers only what the porting projects need so far:

- auth: hosted browser sign-in + token refresh, sharing the same
  on-disk credential file (~/.config/rool/credentials-*.json) as Node tools
- client: authenticated JSON requests against https://api.rool.dev
- machine: machine summaries
- agents: list / get / create / delete agents on a machine

Not ported (yet): conversations, files, structured data, exec, events,
watchers, WebDAV, sharing. Extend along the same lines as needed.
"""

from .auth import (
    NodeAuth,
    NodeAuthLoginRequiredError,
    normalize_url,
    resolve_auth_url,
    resolve_credentials_path,
)
from .problem import RoolProblem
from .client import RoolClient
from .machine import MachineAgents, RoolMachine

__version__ = "0.1.0"

__all__ = [
    "NodeAuth",
    "NodeAuthLoginRequiredError",
    "RoolClient",
    "RoolMachine",
    "MachineAgents",
    "RoolProblem",
    "normalize_url",
    "resolve_auth_url",
    "resolve_credentials_path",
    "__version__",
]
