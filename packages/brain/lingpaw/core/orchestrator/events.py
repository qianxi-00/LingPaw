"""Bounded fan-out for environment events on the orchestrator's asyncio loop."""

from __future__ import annotations

import asyncio
import time
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class EnvResponsePolicy(StrEnum):
    SILENT_CONTEXT = "silent_context"
    QUEUED_BUBBLE = "queued_bubble"
    URGENT_OVERLAY = "urgent_overlay"
    HARD_PAUSE = "hard_pause"


class UnifiedEnvEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    source: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    policy: EnvResponsePolicy = EnvResponsePolicy.SILENT_CONTEXT
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    occurred_at_mono: float = Field(default_factory=time.monotonic)


class _SubscriberQueue(asyncio.Queue[UnifiedEnvEvent]):
    """Wake all publishers to recheck membership and priority before occupying a slot."""

    def __init__(self, maxsize: int) -> None:
        super().__init__(maxsize)
        self.space = asyncio.Event()

    def get_nowait(self) -> UnifiedEnvEvent:
        event = super().get_nowait()
        self.space.set()
        return event


class UnifiedEnvEventBus:
    """Ordinary publications apply backpressure. A hard pause supersedes queued context."""

    def __init__(self, maxsize: int = 64) -> None:
        if maxsize <= 0:
            raise ValueError("A positive queue bound is required")
        self._maxsize = maxsize
        self._subscribers: set[_SubscriberQueue] = set()
        self._pause_epoch = 0

    def subscribe(self) -> asyncio.Queue[UnifiedEnvEvent]:
        queue = _SubscriberQueue(self._maxsize)
        self._subscribers.add(queue)
        return queue

    @staticmethod
    def _drain(queue: asyncio.Queue[UnifiedEnvEvent]) -> None:
        while not queue.empty():
            queue.get_nowait()
            queue.task_done()

    def unsubscribe(self, queue: asyncio.Queue[UnifiedEnvEvent]) -> None:
        if isinstance(queue, _SubscriberQueue) and queue in self._subscribers:
            self._subscribers.remove(queue)
            self._drain(queue)

    async def publish(self, event: UnifiedEnvEvent) -> None:
        if event.policy == EnvResponsePolicy.HARD_PAUSE:
            self._pause_epoch += 1
            for queue in self._subscribers:
                self._drain(queue)
                queue.put_nowait(event.model_copy(deep=True))
            return

        epoch = self._pause_epoch
        for queue in tuple(self._subscribers):
            while queue in self._subscribers:
                if epoch != self._pause_epoch:
                    return
                if not queue.full():
                    queue.put_nowait(event.model_copy(deep=True))
                    break
                queue.space.clear()
                await queue.space.wait()
