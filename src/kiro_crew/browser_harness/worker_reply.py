"""Read one helper-worker reply for the browser-harness supervisor.

Split out of :mod:`kiro_crew.browser_harness.supervisor` to keep that owner under
the file line cap; the supervisor re-exports :func:`_read_worker_reply` under its
original attribute.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


async def _read_worker_reply(
    proc: asyncio.subprocess.Process,
    body: dict[str, Any],
    deadline: float,
    timeout: float,
    *,
    write_error: BaseException | None,
) -> dict[str, Any]:
    """Read lines until the reply for *body* arrives, the deadline passes, or stdout
    ends. *write_error* is set when writing the request failed: it becomes the
    "helper worker is gone" message only if stdout had no reply to surface.
    """
    assert proc.stdout is not None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), remaining)
            except ValueError as exc:
                # ``readline`` past the stream limit: the rest of the line is still in
                # the pipe, so nothing read after it would frame correctly. Fatal.
                return {"ok": False, "error": f"helper reply too long: {exc}", "fatal": True}
            if not line:
                # Nothing left in stdout. If the request never reached the worker,
                # the write failure is the real cause; otherwise the worker exited.
                if write_error is not None:
                    return {
                        "ok": False,
                        "error": f"helper worker is gone: {write_error}",
                        "fatal": True,
                    }
                return {"ok": False, "error": "helper worker exited", "fatal": True}
            try:
                reply = json.loads(line.decode("utf-8"))
            except ValueError:
                return {"ok": False, "error": "helper worker answered garbage", "fatal": True}
            if not isinstance(reply, dict):
                return {"ok": False, "error": "bad reply", "fatal": True}
            # ``id: null`` is the worker's own protocol failure (import failed,
            # invalid JSON): about this request, since nothing else is in flight.
            if reply.get("id") == body.get("id") or reply.get("id") is None:
                return reply
            logger.debug("browser harness: dropping stale worker reply id=%r", reply.get("id"))
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"helper timed out after {timeout:.0f}s", "fatal": True}
    except (OSError, ConnectionError, BrokenPipeError) as exc:
        return {"ok": False, "error": f"helper worker is gone: {exc}", "fatal": True}
