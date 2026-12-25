"""Strictly read-only asynchronous strategic advisor and thread-safe tactical blackboard."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import httpx

from lingpaw.core.vision_cache.idle_gate import GeometryToken
from lingpaw.llm.gateway_probe import build_chat_completions_url, extract_json_object
from lingpaw.logging_redaction import redact_text
from lingpaw.safety.stop_signal import StopSignal

_LOG = logging.getLogger(__name__)

AdvisorTriggerReason = Literal[
    "recovery_needed",
    "idle_window_entered",
    "session_start",
    "continuous_app_cadence",
]
AdvisorEffortMode = Literal["adaptive", "high", "medium", "off"]

TRIGGER_PRIORITIES: Final[dict[AdvisorTriggerReason, int]] = {
    "recovery_needed": 3,
    "idle_window_entered": 2,
    "session_start": 2,
    "continuous_app_cadence": 1,
}

_ADVISOR_POOL_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=4,
    max_keepalive_connections=2,
)

_ADVISOR_SYSTEM_PROMPT: Final[str] = (
    "You are a strictly read-only background LONG-HORIZON strategic analyst assisting an "
    "independent foreground visual agent. Your job is ONLY situational memory and multi-turn "
    "strategic planning — NEVER issue single-turn action commands!\n"
    "HARD BOUNDARIES:\n"
    "- NEVER output coordinates, click locations, PTC scripts, or single-turn imperatives "
    "like 'click X this turn', 'play item Y now', or 'pass this turn' (you run asynchronously "
    "and lag 1-2 steps behind live screen changes; single-turn orders poison the actor).\n"
    "- Read ALL built-in status bars, counters, badges, and remaining counts directly from the "
    "clean ungridded high-resolution image (especially top/side HUD panels and role badges).\n"
    "- Merge PreviousWorkingMemory + RecentVisualObservations + direct visual verification to "
    "maintain an accurate cumulative working_memory: (1) locked roles/affiliations (which side "
    "is ally vs adversary, remaining item counts), (2) built-in counter / cumulative spent "
    "high-value items ledger, (3) intact high-value sets that must not be broken casually.\n"
    "- Write primary_plan STRICTLY as conditional multi-turn strategic principles "
    "('IF <situation> -> <general policy>'), NEVER as a concrete single-step command.\n"
    "Return ONLY a single strict JSON object (no markdown fences, no extra keys) matching:\n"
    "{\n"
    '  "working_memory": "<=450 chars locked roles/ally-vs-adversary, top HUD counter/spent '
    'items, and intact protected sets",\n'
    '  "global_assessment": "<=200 chars high-level phase/tempo summary (no single-turn order)",\n'
    '  "primary_plan": "<=250 chars conditional multi-turn strategy principles ONLY (IF X -> Y; '
    'NO concrete single-turn click/play/pass commands)",\n'
    '  "contingencies": ["<=120 chars conditional fallback policy"],\n'
    '  "avoid_traps": ["<=120 chars recurring mistake, protected asset, or risky UI zone"],\n'
    '  "confidence": 0.0\n'
    "}"
)


@dataclass(frozen=True, slots=True)
class TriggerSnapshot:
    reason: AdvisorTriggerReason
    based_on_step: int
    source_captured_at_mono: float
    geometry_token: GeometryToken
    image_jpeg_b64: str
    goal: str
    window_title: str
    objective_history_text: str
    previous_working_memory: str = ""


@dataclass(frozen=True, slots=True)
class TacticalMemo:
    memo_id: int
    based_on_step: int
    source_captured_at_mono: float
    geometry_token: GeometryToken
    created_at_mono: float
    trigger_reason: AdvisorTriggerReason
    effort_used: str
    elapsed_ms: float
    ttl_s: float = 30.0
    max_step_lag: int = 4
    global_assessment: str = ""
    primary_plan: str = ""
    contingencies: tuple[str, ...] = ()
    avoid_traps: tuple[str, ...] = ()
    confidence: float = 0.0
    working_memory: str = ""

    def is_fresh(
        self,
        *,
        current_step: int,
        now_mono: float,
        current_geometry_token: GeometryToken,
    ) -> tuple[bool, str]:
        if current_geometry_token != self.geometry_token:
            return False, "geometry_changed"
        if (now_mono - self.source_captured_at_mono) > self.ttl_s:
            return False, "ttl_expired"
        if (current_step - self.based_on_step) > self.max_step_lag:
            return False, "step_lag_exceeded"
        return True, "fresh"

    def format_for_actor(self, *, current_step: int, now_mono: float) -> str:
        age_s = max(0.0, now_mono - self.source_captured_at_mono)
        step_lag = current_step - self.based_on_step
        lines = [
            f"[BackgroundStrategicBrief #{self.memo_id} | reason={self.trigger_reason} "
            f"| effort={self.effort_used} | step_lag={step_lag} | age={age_s:.1f}s "
            f"| conf={self.confidence:.2f}]"
        ]
        if self.working_memory:
            lines.append(f"WorkingMemory: {self.working_memory}")
        if self.global_assessment:
            lines.append(f"Assessment: {self.global_assessment}")
        if self.primary_plan:
            lines.append(f"LongTermStrategy: {self.primary_plan}")
        if self.contingencies:
            lines.append("Contingencies: " + " | ".join(self.contingencies))
        if self.avoid_traps:
            lines.append("AvoidTraps: " + " | ".join(self.avoid_traps))
        lines.append(
            "Background context ONLY (may lag 1-2 steps): YOU independently decide this turn's "
            "exact action by comparing Frame 1 -> Frame 2 directly."
        )
        return "\n".join(lines)

    def format_persistent_memory(self, *, current_step: int) -> str:
        step_lag = current_step - self.based_on_step
        lines = [
            f"[PersistentStrategicMemory | from Memo #{self.memo_id} | step_lag={step_lag} "
            "| single-step plan expired]"
        ]
        if self.working_memory:
            lines.append(f"WorkingMemory: {self.working_memory}")
        if self.avoid_traps:
            lines.append("AvoidTraps: " + " | ".join(self.avoid_traps))
        lines.append("Background memory only: re-verify live state on the current screenshot.")
        return "\n".join(lines)


AdvisorInferFn = Callable[
    [TriggerSnapshot, str],
    Awaitable[dict[str, Any] | TacticalMemo | None],
]


class TacticalBlackboard:
    """Thread-safe single-slot mailbox for the latest strategic memo."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._memo: TacticalMemo | None = None

    def read(self) -> TacticalMemo | None:
        with self._lock:
            return self._memo

    def read_fresh(
        self,
        *,
        current_step: int,
        now_mono: float,
        current_geometry_token: GeometryToken,
    ) -> tuple[TacticalMemo | None, str]:
        with self._lock:
            memo = self._memo
        if memo is None:
            return None, "empty"
        fresh, reason = memo.is_fresh(
            current_step=current_step,
            now_mono=now_mono,
            current_geometry_token=current_geometry_token,
        )
        if not fresh:
            return None, reason
        return memo, "fresh"

    def read_persistent_memory(
        self,
        *,
        current_step: int,
        current_geometry_token: GeometryToken,
        max_memory_step_lag: int = 12,
    ) -> tuple[TacticalMemo | None, str]:
        """Return latest memo's persistent working_memory/avoid_traps across short TTL expiry."""
        with self._lock:
            memo = self._memo
        if memo is None:
            return None, "empty"
        if current_geometry_token != memo.geometry_token:
            return None, "geometry_changed"
        if not memo.working_memory and not memo.avoid_traps:
            return None, "memory_empty"
        if (current_step - memo.based_on_step) > max_memory_step_lag:
            return None, "memory_lag_exceeded"
        return memo, "persistent_memory"

    def publish(self, memo: TacticalMemo) -> None:
        with self._lock:
            self._memo = memo

    def clear(self) -> None:
        with self._lock:
            self._memo = None


def _truncate_items(raw: Any, *, max_items: int = 3, max_chars: int = 120) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    items: list[str] = []
    for entry in raw:
        text = str(entry).strip()[:max_chars]
        if text:
            items.append(text)
        if len(items) >= max_items:
            break
    return tuple(items)


def _clamp_confidence(raw: Any) -> float:
    if isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


class AsyncStrategicAdvisor:
    """Non-blocking, priority-coalescing background advisor with zero actuation authority."""

    def __init__(
        self,
        *,
        blackboard: TacticalBlackboard,
        stop_signal: StopSignal,
        endpoint_url: str = "",
        api_key: str = "",
        model: str = "",
        secrets: Sequence[str] = (),
        effort_mode: AdvisorEffortMode = "adaptive",
        timeout_s: float = 35.0,
        min_interval_s: float = 6.0,
        recovery_min_interval_s: float = 2.5,
        default_ttl_s: float = 30.0,
        idle_high_ttl_s: float = 25.0,
        max_pending_age_s: float = 12.0,
        max_calls: int = 20,
        max_step_lag: int = 4,
        client: httpx.AsyncClient | None = None,
        infer_fn: AdvisorInferFn | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_s <= 0.0:
            raise ValueError("timeout_s must be positive")
        if max_calls < 0:
            raise ValueError("max_calls must be non-negative")
        self._blackboard = blackboard
        self._stop_signal = stop_signal
        self._endpoint_url = endpoint_url.strip()
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._secrets = tuple(s for s in (*secrets, self._api_key) if s)
        self._effort_mode = effort_mode
        self._timeout_s = timeout_s
        self._min_interval_s = max(0.0, min_interval_s)
        self._recovery_min_interval_s = max(0.0, recovery_min_interval_s)
        self._default_ttl_s = default_ttl_s
        self._idle_high_ttl_s = idle_high_ttl_s
        self._max_pending_age_s = max(0.0, max_pending_age_s)
        self._max_calls = max_calls
        self._max_step_lag = max_step_lag
        self._client = client
        self._owned_client: httpx.AsyncClient | None = None
        self._infer_fn = infer_fn
        self._clock_fn = clock_fn

        self._loop: asyncio.AbstractEventLoop | None = None
        self._in_flight: asyncio.Task[None] | None = None
        self._pending: TriggerSnapshot | None = None
        self._pending_enqueued_mono: float | None = None
        self._last_started_mono: float | None = None
        self._calls_started = 0
        self._calls_succeeded = 0
        self._calls_failed = 0
        self._memo_seq = 0
        self._last_error: str | None = None
        self._stop_registered = False
        self._closed = False

    @property
    def calls_started(self) -> int:
        return self._calls_started

    @property
    def calls_succeeded(self) -> int:
        return self._calls_succeeded

    @property
    def calls_failed(self) -> int:
        return self._calls_failed

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self) -> None:
        """Bind to the running asyncio loop and register a thread-safe StopSignal cancel hook."""
        self._loop = asyncio.get_running_loop()
        self._closed = False
        if not self._stop_registered:
            self._stop_signal.register_callback(self._on_stop)
            self._stop_registered = True

    def _on_stop(self, _reason: str, _session: int) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._cancel_in_flight)

    def _cancel_in_flight(self) -> None:
        self._pending = None
        self._pending_enqueued_mono = None
        if self._in_flight is not None and not self._in_flight.done():
            self._in_flight.cancel()

    def _min_interval_for(self, reason: AdvisorTriggerReason) -> float:
        if reason == "recovery_needed":
            return self._recovery_min_interval_s
        return self._min_interval_s

    def _resolve_effort_and_ttl(self, reason: AdvisorTriggerReason) -> tuple[str, float]:
        if self._effort_mode == "adaptive":
            effort = "high" if reason == "idle_window_entered" else "medium"
        else:
            effort = self._effort_mode
        ttl_s = (
            self._idle_high_ttl_s
            if reason == "idle_window_entered" and effort == "high"
            else self._default_ttl_s
        )
        return effort, ttl_s

    def _store_pending(self, snapshot: TriggerSnapshot) -> bool:
        if (
            self._pending is None
            or TRIGGER_PRIORITIES[snapshot.reason] >= TRIGGER_PRIORITIES[self._pending.reason]
        ):
            self._pending = snapshot
            self._pending_enqueued_mono = self._clock_fn()
            return True
        return False

    def notify_trigger(self, snapshot: TriggerSnapshot) -> bool:
        """Non-blocking trigger submission; coalesces by priority while busy or cooling down."""
        if (
            self._closed
            or self._loop is None
            or self._effort_mode == "off"
            or self._stop_signal.is_stopped
            or self._calls_started >= self._max_calls
        ):
            return False

        if self._in_flight is not None and not self._in_flight.done():
            return self._store_pending(snapshot)

        now = self._clock_fn()
        interval = self._min_interval_for(snapshot.reason)
        if self._last_started_mono is not None and (now - self._last_started_mono) < interval:
            return self._store_pending(snapshot)

        # Fresh direct dispatch supersedes any older queued pending snapshot.
        self._pending = None
        self._pending_enqueued_mono = None
        self._spawn(snapshot)
        return True

    def _spawn(self, snapshot: TriggerSnapshot) -> None:
        if (
            self._closed
            or self._loop is None
            or self._stop_signal.is_stopped
            or self._calls_started >= self._max_calls
        ):
            return
        self._calls_started += 1
        self._last_started_mono = self._clock_fn()
        self._memo_seq += 1
        memo_id = self._memo_seq
        self._in_flight = self._loop.create_task(self._execute_snapshot(snapshot, memo_id))

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                timeout=self._timeout_s,
                limits=_ADVISOR_POOL_LIMITS,
            )
        return self._owned_client

    def _resolve_previous_memory(self, snapshot: TriggerSnapshot) -> str:
        if snapshot.previous_working_memory.strip():
            return snapshot.previous_working_memory.strip()[:450]
        prev = self._blackboard.read()
        if (
            prev is not None
            and prev.geometry_token == snapshot.geometry_token
            and prev.working_memory
        ):
            return prev.working_memory[:450]
        return ""

    async def _call_http(self, snapshot: TriggerSnapshot, effort: str) -> dict[str, Any] | None:
        if not self._endpoint_url:
            return None
        url = build_chat_completions_url(self._endpoint_url)
        client = self._get_client()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        prev_mem = self._resolve_previous_memory(snapshot)
        prev_block = f"PreviousWorkingMemory:\n{prev_mem}\n" if prev_mem else ""
        user_text = (
            f"Window: {snapshot.window_title}\n"
            f"Trigger: {snapshot.reason} | BasedOnStep: {snapshot.based_on_step}\n"
            f"Goal: {snapshot.goal}\n"
            f"{prev_block}"
            f"ObjectiveHistory:\n{snapshot.objective_history_text}\n"
            "Analyze the ungridded image, update working_memory incrementally, "
            "and return the strict JSON memo."
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        if snapshot.image_jpeg_b64:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{snapshot.image_jpeg_b64}"},
                }
            )
        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": 0.2,
            "max_tokens": 3200,
            "reasoning_effort": effort,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _ADVISOR_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        response = await asyncio.wait_for(
            client.post(url, headers=headers, json=payload, timeout=self._timeout_s),
            timeout=self._timeout_s,
        )
        response.raise_for_status()
        data = response.json()
        choices = data.get("choices") or []
        raw_content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                raw_content = msg["content"]
        return extract_json_object(raw_content)

    def _build_memo(
        self,
        raw: dict[str, Any] | TacticalMemo,
        snapshot: TriggerSnapshot,
        memo_id: int,
        effort: str,
        ttl_s: float,
        elapsed_ms: float,
    ) -> TacticalMemo:
        if isinstance(raw, TacticalMemo):
            return raw
        raw_mem = str(raw.get("working_memory") or "").strip()[:450]
        working_memory = raw_mem or self._resolve_previous_memory(snapshot)
        return TacticalMemo(
            memo_id=memo_id,
            based_on_step=snapshot.based_on_step,
            source_captured_at_mono=snapshot.source_captured_at_mono,
            geometry_token=snapshot.geometry_token,
            created_at_mono=self._clock_fn(),
            trigger_reason=snapshot.reason,
            effort_used=effort,
            elapsed_ms=elapsed_ms,
            ttl_s=ttl_s,
            max_step_lag=self._max_step_lag,
            global_assessment=str(raw.get("global_assessment") or "").strip()[:200],
            primary_plan=str(raw.get("primary_plan") or "").strip()[:250],
            contingencies=_truncate_items(raw.get("contingencies"), max_items=3, max_chars=120),
            avoid_traps=_truncate_items(raw.get("avoid_traps"), max_items=3, max_chars=120),
            confidence=_clamp_confidence(raw.get("confidence", 0.0)),
            working_memory=working_memory,
        )

    async def _execute_snapshot(self, snapshot: TriggerSnapshot, memo_id: int) -> None:
        started = self._clock_fn()
        effort, ttl_s = self._resolve_effort_and_ttl(snapshot.reason)
        cancelled = False
        try:
            if self._infer_fn is not None:
                raw = await asyncio.wait_for(
                    self._infer_fn(snapshot, effort), timeout=self._timeout_s
                )
            else:
                raw = await self._call_http(snapshot, effort)
            if self._closed or self._stop_signal.is_stopped or raw is None:
                return
            elapsed_ms = max(0.0, (self._clock_fn() - started) * 1000.0)
            memo = self._build_memo(raw, snapshot, memo_id, effort, ttl_s, elapsed_ms)
            self._blackboard.publish(memo)
            self._calls_succeeded += 1
        except asyncio.CancelledError:
            cancelled = True
            raise
        except (httpx.HTTPError, TimeoutError, json.JSONDecodeError, ValueError, KeyError) as exc:
            self._calls_failed += 1
            redacted = redact_text(str(exc), self._secrets)
            self._last_error = f"{type(exc).__name__}: {redacted}"
            _LOG.warning("AsyncStrategicAdvisor error (%s)", self._last_error)
        except Exception as exc:
            self._calls_failed += 1
            redacted = redact_text(str(exc), self._secrets)
            self._last_error = f"{type(exc).__name__}: {redacted}"
            _LOG.warning("AsyncStrategicAdvisor unexpected error (%s)", self._last_error)
        finally:
            if self._in_flight is asyncio.current_task():
                self._in_flight = None
            if (
                not cancelled
                and not self._closed
                and not self._stop_signal.is_stopped
                and self._calls_started < self._max_calls
                and self._pending is not None
                and self._last_started_mono is not None
            ):
                now = self._clock_fn()
                if (
                    self._pending_enqueued_mono is not None
                    and (now - self._pending_enqueued_mono) > self._max_pending_age_s
                ):
                    self._pending = None
                    self._pending_enqueued_mono = None
                else:
                    interval = self._min_interval_for(self._pending.reason)
                    if (now - self._last_started_mono) >= interval:
                        next_snap = self._pending
                        self._pending = None
                        self._pending_enqueued_mono = None
                        self._spawn(next_snap)

    async def aclose(self) -> None:
        """Unregister stop hook, cancel/await any in-flight task, and close owned HTTP client."""
        self._closed = True
        self._pending = None
        self._pending_enqueued_mono = None
        if self._stop_registered:
            self._stop_signal.unregister_callback(self._on_stop)
            self._stop_registered = False
        task = self._in_flight
        self._in_flight = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None

    close = aclose


__all__ = [
    "AdvisorEffortMode",
    "AdvisorInferFn",
    "AdvisorTriggerReason",
    "AsyncStrategicAdvisor",
    "TRIGGER_PRIORITIES",
    "TacticalBlackboard",
    "TacticalMemo",
    "TriggerSnapshot",
]
