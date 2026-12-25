"""Brain-only intent routing, cancellable execution, and independent receipt playout."""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4

from lingpaw.core.ptc.models import StopAbortedError
from lingpaw.core.voice.base import NARROW_TOOLS, VoiceEvent, VoiceFrontendAdapter
from lingpaw.core.voice.cancel_guard import VoiceCancelGuard
from lingpaw.logging_redaction import redact_text
from lingpaw.safety.stop_signal import StopSignal

Runner = Callable[[str], Awaitable[str]]
Authorize = Callable[[str, str], bool]


class Route(StrEnum):
    NARROW_TOOL = "narrow_tool"
    PTC = "ptc"
    ACP = "acp"


class ThreeWayMixedRouter:
    """Resolve only known intent names. Scope checks belong to the Brain, never the model."""

    def __init__(
        self,
        *,
        narrow_tools: Mapping[str, Runner],
        ptc_runner: Runner,
        spawn_task: Runner,
        authorize: Authorize,
    ) -> None:
        if set(narrow_tools).difference(NARROW_TOOLS):
            raise ValueError("not a narrow tool")
        self._runners = {**narrow_tools, "ptc": ptc_runner, "acp": spawn_task}
        self._authorize = authorize

    def route(self, name: str, request: str) -> Route:
        if name not in self._runners or self._authorize(name, request) is not True:
            raise PermissionError("unknown or unauthorized intent")
        return Route.NARROW_TOOL if name in NARROW_TOOLS else Route(name)

    async def execute(self, name: str, request: str) -> str:
        self.route(name, request)
        return await self._runners[name](request)


class DeliveryState(StrEnum):
    COMPLETED_PENDING_DELIVERY = "COMPLETED_PENDING_DELIVERY"
    DELIVERING = "DELIVERING"
    INTERRUPTED_PENDING_REDELIVERY = "INTERRUPTED_PENDING_REDELIVERY"
    DELIVERED = "DELIVERED"


@dataclass(slots=True)
class TaskExecutionReceipt:
    task_id: str
    route: Route
    summary: str = field(repr=False)
    state: DeliveryState = DeliveryState.COMPLETED_PENDING_DELIVERY


def _digest(receipt: TaskExecutionReceipt) -> str:
    """Bound even unmergeable byte-BPE input to 80 tokens including the JSON array."""
    summary = redact_text(receipt.summary)[:80]
    while True:
        item = json.dumps({receipt.route: summary}, ensure_ascii=False, separators=(",", ":"))
        if len(item.encode()) <= 78:
            return item
        summary = summary[:-1]


class DeliveryCollector:
    """Only owns receipts and speech futures. There is no execution callback to replay."""

    def __init__(
        self,
        speak: Callable[[str], Awaitable[None]],
        *,
        coalesce_ms: float = 400.0,
        silence_ms: float = 600.0,
    ) -> None:
        if coalesce_ms < 0 or silence_ms < 0:
            raise ValueError("negative delivery window")
        self._loop = asyncio.get_running_loop()
        self._speak = speak
        self._coalesce = coalesce_ms / 1000
        self._silence = silence_ms / 1000
        self._quiet_since = self._loop.time()
        self.user_speaking = False
        self._pending: deque[tuple[float, TaskExecutionReceipt]] = deque()
        self._active: list[TaskExecutionReceipt] = []
        self._timer: asyncio.TimerHandle | None = None
        self._speech: asyncio.Future[None] | None = None
        self._closed = False

    def submit(self, receipt: TaskExecutionReceipt) -> None:
        if self._closed:
            raise RuntimeError("delivery collector closed")
        self._pending.append((self._loop.time() + self._coalesce, receipt))
        self._schedule()

    def speech_started(self) -> None:
        self.user_speaking = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._speech is not None and not self._speech.done():
            self._requeue()
            self._speech.cancel()

    def speech_stopped(self) -> None:
        self._quiet_since = self._loop.time()
        self.user_speaking = False
        self._schedule()

    def _schedule(self) -> None:
        if self._closed or self.user_speaking or not self._pending:
            return
        if self._timer is None and self._speech is None:
            deadline = max(self._pending[0][0], self._quiet_since + self._silence)
            self._timer = self._loop.call_at(deadline, self._deliver)

    def _deliver(self) -> None:
        self._timer = None
        if self._closed or self.user_speaking or not self._pending:
            return
        now = self._loop.time()
        if now < max(self._pending[0][0], self._quiet_since + self._silence):
            self._schedule()
            return
        items: list[str] = []
        window_end = self._pending[0][0] + self._coalesce
        while self._pending and self._pending[0][0] <= window_end:
            receipt = self._pending[0][1]
            item = _digest(receipt)
            if len(",".join([*items, item]).encode()) > 78:
                break
            self._pending.popleft()
            receipt.state = DeliveryState.DELIVERING
            self._active.append(receipt)
            items.append(item)
        self._speech = asyncio.ensure_future(self._speak("[" + ",".join(items) + "]"))
        self._speech.add_done_callback(self._delivered)

    def _requeue(self) -> None:
        for receipt in reversed(self._active):
            receipt.state = DeliveryState.INTERRUPTED_PENDING_REDELIVERY
            self._pending.appendleft((self._loop.time(), receipt))
        self._active.clear()

    def _delivered(self, speech: asyncio.Future[None]) -> None:
        self._speech = None
        if speech.cancelled() or speech.exception() is not None:
            failed = bool(self._active)
            self._requeue()
            if failed and not self.user_speaking and not self._closed:
                self._timer = self._loop.call_later(0.5, self._deliver)
        else:
            for receipt in self._active:
                receipt.state = DeliveryState.DELIVERED
            self._active.clear()
        self._schedule()

    async def close(self) -> None:
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
        if self._speech is not None:
            self._speech.cancel()
            await asyncio.gather(self._speech, return_exceptions=True)


class DualDecoupledOrchestrator:
    """Run on the Brain asyncio loop; hardware StopSignal callbacks can be cross-thread."""

    def __init__(
        self,
        voice: VoiceFrontendAdapter,
        router: ThreeWayMixedRouter,
        stop_signal: StopSignal,
        *,
        coalesce_ms: float = 400.0,
        silence_ms: float = 600.0,
    ) -> None:
        self.voice = voice
        self.router = router
        self.stop_signal = stop_signal
        self.collector = DeliveryCollector(
            voice.enqueue_spoken_reply, coalesce_ms=coalesce_ms, silence_ms=silence_ms
        )
        self.high_risk_confirmation_pending = False
        self._duration_ms: float | None = None
        self._final_text: str | None = None
        self._loop = asyncio.get_running_loop()
        self._running: dict[asyncio.Task[TaskExecutionReceipt], int] = {}
        self._notices: set[asyncio.Task[None]] = set()
        self._closed = False
        self.voice.set_event_callback(self.on_voice_event)
        self.stop_signal.register_callback(self._on_stop)

    def _on_stop(self, reason: str, session: int) -> None:
        if not self._closed:
            self._loop.call_soon_threadsafe(self.cancel_active_task, session)

    @property
    def has_active_tasks(self) -> bool:
        return any(not task.done() for task in self._running)

    def cancel_active_task(self, before_session: int | None = None) -> None:
        for task, session in self._running.items():
            if before_session is None or session < before_session:
                task.cancel()

    def dispatch(self, name: str, request: str) -> asyncio.Task[TaskExecutionReceipt]:
        session = self.stop_signal.session_counter
        if self._closed or self.stop_signal.is_stopped or self.high_risk_confirmation_pending:
            raise PermissionError("dispatch blocked")
        route = self.router.route(name, request)
        task = self._loop.create_task(self._execute(name, request, route, session))
        self._running[task] = session
        task.add_done_callback(self._task_done)
        if route == Route.ACP:
            self._notice("收到，我会在后台处理代码任务。")
        return task

    def _task_done(self, task: asyncio.Task[TaskExecutionReceipt]) -> None:
        self._running.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def _execute(
        self, name: str, request: str, route: Route, session: int
    ) -> TaskExecutionReceipt:
        if (
            self.stop_signal.is_stopped
            or self.stop_signal.session_counter != session
            or self.high_risk_confirmation_pending
        ):
            raise asyncio.CancelledError
        try:
            summary = await self.router.execute(name, request)
        except StopAbortedError:
            raise asyncio.CancelledError from None
        except Exception:
            summary = "执行未完成，请检查任务状态。"
        if self.stop_signal.is_stopped or self.stop_signal.session_counter != session:
            raise asyncio.CancelledError
        receipt = TaskExecutionReceipt(uuid4().hex, route, summary)
        self.collector.submit(receipt)
        return receipt

    def _notice(self, text: str) -> None:
        if self._closed or self.collector.user_speaking:
            return
        task = self._loop.create_task(self.voice.enqueue_spoken_reply(text))
        self._notices.add(task)
        task.add_done_callback(self._notice_done)

    def _notice_done(self, task: asyncio.Task[None]) -> None:
        self._notices.discard(task)
        if not task.cancelled():
            task.exception()

    def on_user_speech_start(self) -> None:
        self.voice.interrupt_playback()
        self.collector.speech_started()
        for notice in self._notices:
            notice.cancel()
        self._duration_ms = None
        self._final_text = None

    def on_user_speech_stop(self, duration_ms: float) -> None:
        self.collector.speech_stopped()
        self._duration_ms = duration_ms
        if self._final_text is not None:
            self.on_final_transcript(self._final_text)

    def on_final_transcript(self, text: str) -> None:
        if self.collector.user_speaking:
            self._final_text = f"{self._final_text}{text}" if self._final_text else text
            return
        duration_ms = self._duration_ms or 0.0
        self._duration_ms = None
        self._final_text = None
        if VoiceCancelGuard.should_cancel(text, duration_ms):
            self.cancel_active_task()
        elif self.high_risk_confirmation_pending and re.search(r"允许|同意|确认", text):
            self._notice("语音不能授权，请点击本地确认卡片或按下物理确认键。")

    def on_voice_event(self, event: VoiceEvent) -> None:
        match event.kind:
            case "speech_started":
                self.on_user_speech_start()
            case "speech_stopped":
                self.on_user_speech_stop(event.duration_ms)
            case "final_transcript":
                self.on_final_transcript(event.text)
            case "tool_intent":
                try:
                    self.dispatch(event.tool_name, event.text)
                except PermissionError:
                    self._notice("该操作未获授权，请查看本地界面。")

    async def close(self) -> None:
        self._closed = True
        self.stop_signal.unregister_callback(self._on_stop)
        self.voice.set_event_callback(None)
        self.cancel_active_task()
        for notice in self._notices:
            notice.cancel()
        await asyncio.gather(*self._running, *self._notices, return_exceptions=True)
        await self.collector.close()
        await self.voice.close()
