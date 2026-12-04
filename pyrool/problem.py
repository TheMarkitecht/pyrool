"""RoolProblem, ported from @rool-dev/sdk dist/problem.js."""

from __future__ import annotations

# Codes the server renamed once every client was on 2.2.0.
RENAMED_CODES = {
    "account_suspended": "user_suspended",
    "account_access_required": "plan_required",
}


class RoolProblem(Exception):
    """A structured error response from the Rool API."""

    def __init__(self, problem: dict):
        self.type = problem.get("type")
        self.title = problem.get("title")
        self.status = problem.get("status")
        code = problem.get("code")
        self.code = RENAMED_CODES.get(code, code)
        self.detail = problem.get("detail")
        message = self.detail or self.title or f"HTTP {self.status}"
        super().__init__(message)


def throw_problem(payload: bytes, status: int) -> None:
    """Raise RoolProblem from an error response body."""
    try:
        problem = json.loads(payload.decode())
    except Exception:
        problem = {
            "type": "about:blank",
            "title": "Request failed",
            "status": status,
            "code": "unknown",
            "detail": (payload[:200].decode(errors="replace") if payload else ""),
        }
    if not isinstance(problem, dict):
        problem = {"type": "about:blank", "title": "Request failed", "status": status,
                   "code": "unknown", "detail": str(problem)[:200]}
    raise RoolProblem(problem)


import json  # noqa: E402
