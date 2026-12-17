"""Six Clocks per-action JSONL logger with mandatory secret redaction (plan §4.1)."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lingpaw.logging_redaction import redact_text
from lingpaw.safety.models import VerifyStatus

_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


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

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a plain JSON-compatible dictionary."""
        data = asdict(self)
        status = self.verify_status
        data["verify_status"] = status.value if isinstance(status, VerifyStatus) else str(status)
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

    def append(self, entry: SixClocksEntry) -> Path:
        """Serialize, redact, append, and flush one `SixClocksEntry` as a single JSONL line."""
        raw_line = json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":"))
        redacted_line = redact_text(raw_line, self._secrets)
        target = self.log_path(entry.match_id)

        with self._lock:
            self._runs_dir.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(redacted_line)
                fh.write("\n")
                fh.flush()
        return target


__all__ = [
    "SixClocksEntry",
    "SixClocksLogger",
    "monotonic_ms",
    "sanitize_match_id_slug",
    "utc_now_iso",
]
