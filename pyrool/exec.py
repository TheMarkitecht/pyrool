"""The exec API, ported from @rool-dev/sdk dist/exec.js and the exec
methods of dist/machine.js.

Run a command on a machine and receive its output as it is produced. The
route's reply is the machine's own output frames, passed on unread:
[kind u8][length u32 BE][payload]. Kinds: 1 stdout, 2 stderr, 3 error
(text), 4 exit (JSON).

asyncio port: read_exec_stream is an async generator over an open aiohttp
response; parse_exec_chunks is the core parser over any async iterable of
byte chunks (usable directly in tests). collect_exec is async.

Documented deviations from the TypeScript SDK:
- no AbortSignal support (pass timeoutMs instead; the sock-read timeout
  acts as a stall timeout).
"""

from __future__ import annotations

import json

STDOUT = 1
STDERR = 2
ERROR = 3
EXIT = 4

EXEC_ACCEPT = "application/vnd.rool.exec-stream"


class ExecError(Exception):
    """A command that could not be run, or whose output was cut short."""


def frame(kind: int, payload: bytes) -> bytes:
    """Encode one output frame ([kind u8][length u32 BE][payload])."""
    return bytes([kind]) + len(payload).to_bytes(4, "big") + payload


def response_chunks(response):
    """Yield the response body as byte chunks as they arrive."""
    async def _gen():
        while True:
            chunk = await response.content.readany()
            if not chunk:
                return
            yield chunk
    return _gen()


async def parse_exec_chunks(chunks):
    """Core frame parser over an async iterable of byte chunks. Yields
    the command's output events as they are produced; the last event is
    its exit. Events:

    - {"type": "stdout", "data": bytes} / {"type": "stderr", "data": bytes}
    - {"type": "exit", "exitCode": int, "durationMs": int}

    A command the machine cut off, at its deadline for one, says why on
    stderr (an error frame) and exits -1. One that could not be run at
    all raises ExecError with the reason. Raises ExecError too when part
    of the output was lost or the stream ended before its exit.
    """
    pending = b""
    received = {STDOUT: 0, STDERR: 0}
    failure = None

    async for chunk in chunks:
        pending += chunk
        while len(pending) >= 5:
            size = int.from_bytes(pending[1:5], "big")
            if len(pending) < 5 + size:
                break
            kind = pending[0]
            payload = pending[5:5 + size]
            pending = pending[5 + size:]
            if kind in (STDOUT, STDERR):
                received[kind] += size
                yield {"type": "stdout" if kind == STDOUT else "stderr",
                       "data": payload}
            elif kind == ERROR:
                failure = payload.decode("utf-8", "replace")
                yield {"type": "stderr",
                       "data": (failure + "\n").encode("utf-8")}
            elif kind == EXIT:
                exit_ = json.loads(payload.decode("utf-8"))
                lost = (exit_.get("stdoutBytes") != received[STDOUT]
                        or exit_.get("stderrBytes") != received[STDERR])
                if lost:
                    raise ExecError("Part of the command's output was lost")
                yield {"type": "exit",
                       "exitCode": exit_.get("exitCode"),
                       "durationMs": exit_.get("durationMs")}
                return
            else:
                raise ExecError(f"Unknown exec frame kind {kind}")

    raise ExecError(failure
                    if failure is not None
                    else "The command's output ended before its exit")


async def collect_exec(events):
    """Consume output events and return
    {"exitCode", "stdout", "stderr", "durationMs"} as text, like the
    SDK's Machine.exec(). Decodes incrementally, so multi-byte UTF-8
    sequences split across frames decode correctly. Raises ExecError if
    the events end without an exit."""
    buffers = {"stdout": b"", "stderr": b""}
    result = None
    async for event in events:
        if event["type"] == "exit":
            result = {"exitCode": event["exitCode"],
                      "stdout": buffers["stdout"].decode("utf-8"),
                      "stderr": buffers["stderr"].decode("utf-8"),
                      "durationMs": event["durationMs"]}
        else:
            buffers[event["type"]] += event["data"]
    if result is None:
        raise ExecError("The command's output ended before its exit")
    return result
