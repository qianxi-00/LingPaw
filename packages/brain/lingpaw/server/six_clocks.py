"""Six Clocks per-action JSONL logger with mandatory secret redaction (plan §4.1)."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lingpaw.logging_redaction import redact_text
from lingpaw.safety.models import VerifyStatus

_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_V3_OPTIONAL_FIELDS: tuple[str, ...] = (
    "ptc_script_hash",
    "ast_steps",
    "uia_hit",
    "pointer_fallback",
    "confirm_wait_ms",
    "voice_barge_in_ms",
)


def _scrub_value(value: Any, secrets: Sequence[str]) -> Any:
    """Recursively redact secrets inside strings before JSON serialization."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, Mapping):
        return {str(k): _scrub_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item, secrets) for item in value]
    return value


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 with trailing `Z`."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def monotonic_ms() -> float:
    """Return monotonic clock reading in milliseconds."""
    return round(time.monotonic() * 1000.0, 3)


def sanitize_match_id_slug(match_id: str) -> str:
    """Convert an arbitrary `match_id` into a safe single-segment filename slug."""
    cleaned = _SLUG_UNSAFE_RE.sub("_", match_id.strip()).strip("._-")
    if not cleaned or cleaned in {".", ".."}:
        return "unknown_match"
    return cleaned[:96]


@dataclass(frozen=True)
class SixClocksEntry:
    """Immutable per-action Six Clocks audit record (monotonic ms + UTC ISO)."""

    match_id: str
    round_id: str
    frame_id: int
    state_revision: int
    decision_id: str
    action_id: str
    action_name: str
    session_counter: int
    verify_status: VerifyStatus | str
    cancel_reason: str | None = None
    t_observed_ms: float | None = None
    t_llm_first_token_ms: float | None = None
    t_llm_done_ms: float | None = None
    t_enqueued_ms: float | None = None
    t_reverified_ms: float | None = None
    t_dispatch_start_ms: float | None = None
    t_dispatch_end_ms: float | None = None
    t_verified_ms: float | None = None
    recorded_at_utc: str = field(default_factory=utc_now_iso)
    ptc_script_hash: str | None = None
    ast_steps: int | None = None
    uia_hit: bool | None = None
    pointer_fallback: bool | None = None
    confirm_wait_ms: float | None = None
    voice_barge_in_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a plain JSON-compatible dictionary."""
        data = asdict(self)
        status = self.verify_status
        data["verify_status"] = status.value if isinstance(status, VerifyStatus) else str(status)
        for key in _V3_OPTIONAL_FIELDS:
            if data[key] is None:
                del data[key]
        return data


class SixClocksLogger:
    """Thread-safe JSONL writer appending one redacted line per action to `runs/<match>.jsonl`."""

    def __init__(self, runs_dir: Path, secrets: Sequence[str] = ()) -> None:
        self._runs_dir = Path(runs_dir)
        self._secrets: tuple[str, ...] = tuple(
            sorted({s for s in secrets if s and s.strip()}, key=len, reverse=True)
        )
        self._lock = threading.Lock()

    @property
    def runs_dir(self) -> Path:
        return self._runs_dir

    def log_path(self, match_id: str) -> Path:
        """Resolve the sanitized JSONL file path under `runs_dir`."""
        slug = sanitize_match_id_slug(match_id)
        return self._runs_dir / f"{slug}.jsonl"

    def _write_record(self, log_id: str, payload: Mapping[str, Any]) -> Path:
        scrubbed = _scrub_value(payload, self._secrets)
        raw_line = json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
        redacted_line = redact_text(raw_line, self._secrets)
        target = self.log_path(log_id)

        with self._lock:
            self._runs_dir.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(redacted_line)
                fh.write("\n")
                fh.flush()
        return target

    def append(self, entry: SixClocksEntry) -> Path:
        """Serialize, redact, append, and flush one `SixClocksEntry` as a single JSONL line."""
        return self._write_record(entry.match_id, entry.to_dict())

    def log_v3_event(
        self,
        session_id: str,
        *,
        event_type: str = "v3_telemetry",
        task_id: str | None = None,
        cartridge_id: str | None = None,
        ptc_script_hash: str | None = None,
        ast_steps: int | None = None,
        uia_hit: bool | None = None,
        pointer_fallback: bool | None = None,
        confirm_wait_ms: float | None = None,
        voice_barge_in_ms: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        recorded_at_utc: str | None = None,
    ) -> Path:
        """Append one redacted v3 telemetry event line to `runs/<session_id>.jsonl`."""
        record: dict[str, Any] = {
            "schema_version": "3.0",
            "event_type": event_type,
            "session_id": session_id,
            "task_id": task_id,
            "cartridge_id": cartridge_id,
            "ptc_script_hash": ptc_script_hash,
            "ast_steps": ast_steps,
            "uia_hit": uia_hit,
            "pointer_fallback": pointer_fallback,
            "confirm_wait_ms": confirm_wait_ms,
            "voice_barge_in_ms": voice_barge_in_ms,
            "recorded_at_utc": recorded_at_utc or utc_now_iso(),
        }
        if metadata is not None:
            record["metadata"] = dict(metadata)
        return self._write_record(session_id, record)


__all__ = [
    "SixClocksEntry",
    "SixClocksLogger",
    "monotonic_ms",
    "sanitize_match_id_slug",
    "utc_now_iso",
]
