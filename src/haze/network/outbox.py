"""One recipient's outgoing frames: ordered, bounded, sent by one task.

Exactly one coroutine writes to a given connection — concurrent writes would
interleave their bytes and corrupt the framing — and chat/control frames always
jump ahead of file chunks still waiting.

The queue is bounded, because what fills it is chosen by other people: a guest
who stops reading while another one uploads used to pile everything up in the
host's memory. File frames past the budget are dropped for that recipient only
(its copy of the transfer fails); a recipient that does not even take control
frames is gone, and is disconnected.
"""
from __future__ import annotations

import asyncio
import itertools
from typing import Awaitable, Callable

from ..logging_setup import get_logger
from . import protocol as proto

log = get_logger("outbox")

PRIO_CONTROL = 0
PRIO_FILE = 1
FILE_TYPES = frozenset({"file_start", "file_chunk", "file_end"})

#: One file of the maximum size (base64) fits, plus some; two at once may not.
MAX_FILE_BACKLOG = proto.MAX_FILE_BYTES * 4 // 3 + 16 * 1024 * 1024
MAX_CONTROL_BACKLOG = 8 * 1024 * 1024
#: Typing notices are worthless once late: never let them pile up.
MAX_TYPING_BACKLOG = 64 * 1024

_SHUTDOWN = object()


def _size(payload: dict) -> int:
    """Roughly what a frame costs to hold; exact counting is not needed."""
    return 200 + sum(len(v) for v in payload.values() if isinstance(v, (str, list)))


class Outbox:
    def __init__(self, send: Callable[[dict], Awaitable[None]],
                 on_dead: Callable[[], Awaitable[None]]) -> None:
        self._send = send
        self._on_dead = on_dead
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._skipped: set[str] = set()        # file_ids given up on here
        self.file_backlog = 0
        self.control_backlog = 0
        self._dead = False
        self.task = asyncio.create_task(self._run())

    def put(self, payload: dict) -> None:
        if self._dead:
            return
        size = _size(payload)
        kind = payload.get("type")
        if kind in FILE_TYPES:
            fid = str(payload.get("file_id", ""))
            if fid in self._skipped:
                if kind != "file_end":
                    return
                self._skipped.discard(fid)     # the end lets the receiver give up
            elif kind == "file_chunk" and self.file_backlog + size > MAX_FILE_BACKLOG:
                log.warning("a recipient is too slow; dropping a transfer for it")
                self._skipped.add(fid)
                return
            self.file_backlog += size
            self._queue.put_nowait((PRIO_FILE, next(self._seq), size, payload))
            return
        if kind == "typing" and self.control_backlog > MAX_TYPING_BACKLOG:
            return
        self.control_backlog += size
        self._queue.put_nowait((PRIO_CONTROL, next(self._seq), size, payload))
        if self.control_backlog > MAX_CONTROL_BACKLOG:
            log.warning("a recipient stopped reading; disconnecting it")
            self._dead = True
            self.task.cancel()
            asyncio.ensure_future(self._on_dead())

    async def flush(self, timeout: float) -> None:
        """Wait until every control frame queued so far has been sent."""
        if self.task.done():
            return
        done = asyncio.get_running_loop().create_future()
        self._queue.put_nowait((PRIO_CONTROL, next(self._seq), 0, done))
        await asyncio.wait({done, self.task}, timeout=timeout,
                           return_when=asyncio.FIRST_COMPLETED)

    async def finish(self, timeout: float) -> None:
        """Send the control frames queued so far, then stop."""
        self._queue.put_nowait((PRIO_CONTROL, next(self._seq), 0, _SHUTDOWN))
        await asyncio.wait({self.task}, timeout=timeout)
        self.close()

    def close(self) -> None:
        # The writer may be the one closing itself (its send failed).
        if self.task is not asyncio.current_task() and not self.task.done():
            self.task.cancel()

    async def _run(self) -> None:
        while True:
            prio, _, size, payload = await self._queue.get()
            if payload is _SHUTDOWN:
                return
            if isinstance(payload, asyncio.Future):
                if not payload.done():
                    payload.set_result(None)
                continue
            try:
                await self._send(payload)
            except proto.FrameTooLarge:
                # The frame's fault, not the recipient's: skip the frame.
                log.warning("dropped an oversized %s frame", payload.get("type"))
            except Exception:
                break
            finally:
                if prio == PRIO_FILE:
                    self.file_backlog -= size
                else:
                    self.control_backlog -= size
        await self._on_dead()
