"""Pluggable four-layer companion memory backend protocol and external proxy adapter slot."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

MemoryScope = Literal["all", "logs", "wiki", "skills"]
WriteMode = Literal["append", "replace"]


@dataclass(frozen=True, slots=True)
class BootMemorySnapshot:
    """Frozen session-boot memory snapshot (L3 + L2) for KV-cache-friendly prompt prefixing."""

    soul: str
    user: str
    memory: str
    wiki_titles: tuple[str, ...]
    skill_names: tuple[str, ...]
    rendered_prompt: str
    loaded_at_iso: str


@dataclass(frozen=True, slots=True)
class MemoryOpResult:
    """Structured result for memory read/write/skill operations."""

    ok: bool
    code: str = "ok"
    path: str = ""
    message: str = ""
    content: str = ""
    truncated: bool = False
    total_chars: int = 0
    next_offset: int | None = None


@dataclass(frozen=True, slots=True)
class MemorySearchHit:
    """Single full-text search hit from the derived memory index."""

    doc_path: str
    layer: str
    title: str
    snippet: str
    score: float


@dataclass(frozen=True, slots=True)
class SkillAnalyzerMetadata:
    """Persisted metadata for ``skills/<slug>/analyzer.json``."""

    slug: str
    window_hints: tuple[str, ...] = ()
    enabled: bool = True
    code_sha256: str = ""
    last_test_ok: bool = False
    updated_at: str = ""
    notes: str = ""


@dataclass(frozen=True, slots=True)
class SkillAnalyzerRecord:
    """Loaded skill analyzer source code alongside its metadata."""

    slug: str
    code: str
    metadata: SkillAnalyzerMetadata
    code_path: str = ""
    meta_path: str = ""


@runtime_checkable
class MemoryBackend(Protocol):
    """Pluggable contract for four-layer companion memory stores."""

    def load_boot_snapshot(self, *, context_hint: str = "") -> BootMemorySnapshot: ...

    def read_doc(
        self,
        path: str,
        *,
        offset: int = 0,
        max_chars: int = 4000,
    ) -> MemoryOpResult: ...

    def write_doc(
        self,
        target: str,
        content: str,
        *,
        mode: WriteMode = "replace",
    ) -> MemoryOpResult: ...

    def append_log(
        self,
        entry: str,
        *,
        log_date: dt.date | str | None = None,
        category: str = "note",
    ) -> MemoryOpResult: ...

    def search(
        self,
        query: str,
        *,
        scope: MemoryScope = "all",
        limit: int = 6,
    ) -> list[MemorySearchHit]: ...

    def save_skill(
        self,
        slug: str,
        content: str,
        *,
        title: str = "",
    ) -> MemoryOpResult: ...

    def load_skill(
        self,
        slug: str,
        *,
        max_chars: int = 12000,
    ) -> MemoryOpResult: ...

    def list_skills(self, *, limit: int = 20) -> list[str]: ...

    def save_skill_analyzer(
        self,
        slug: str,
        code: str,
        *,
        window_hints: Sequence[str] = (),
        enabled: bool = True,
        last_test_ok: bool = False,
        notes: str = "",
    ) -> MemoryOpResult: ...

    def load_skill_analyzer(self, slug: str) -> SkillAnalyzerRecord | None: ...

    def list_skill_analyzers(self, *, limit: int = 50) -> list[SkillAnalyzerMetadata]: ...

    def rebuild_index(self) -> int: ...

    def close(self) -> None: ...


class ExternalMemoryProxyAdapter:
    """Protocol slot reserved for an optional external memory proxy backend (e.g. HTTP/DB proxy)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self.base_url = base_url.strip()
        self._api_key = api_key
        self.timeout_s = timeout_s

    def _unsupported(self, op: str) -> NotImplementedError:
        return NotImplementedError(
            f"ExternalMemoryProxyAdapter.{op} is a reserved adapter slot; "
            "use LocalLayeredMemoryBackend for local zero-Docker memory."
        )

    def load_boot_snapshot(self, *, context_hint: str = "") -> BootMemorySnapshot:
        raise self._unsupported("load_boot_snapshot")

    def read_doc(
        self,
        path: str,
        *,
        offset: int = 0,
        max_chars: int = 4000,
    ) -> MemoryOpResult:
        raise self._unsupported("read_doc")

    def write_doc(
        self,
        target: str,
        content: str,
        *,
        mode: WriteMode = "replace",
    ) -> MemoryOpResult:
        raise self._unsupported("write_doc")

    def append_log(
        self,
        entry: str,
        *,
        log_date: dt.date | str | None = None,
        category: str = "note",
    ) -> MemoryOpResult:
        raise self._unsupported("append_log")

    def search(
        self,
        query: str,
        *,
        scope: MemoryScope = "all",
        limit: int = 6,
    ) -> list[MemorySearchHit]:
        raise self._unsupported("search")

    def save_skill(
        self,
        slug: str,
        content: str,
        *,
        title: str = "",
    ) -> MemoryOpResult:
        raise self._unsupported("save_skill")

    def load_skill(
        self,
        slug: str,
        *,
        max_chars: int = 12000,
    ) -> MemoryOpResult:
        raise self._unsupported("load_skill")

    def list_skills(self, *, limit: int = 20) -> list[str]:
        raise self._unsupported("list_skills")

    def save_skill_analyzer(
        self,
        slug: str,
        code: str,
        *,
        window_hints: Sequence[str] = (),
        enabled: bool = True,
        last_test_ok: bool = False,
        notes: str = "",
    ) -> MemoryOpResult:
        raise self._unsupported("save_skill_analyzer")

    def load_skill_analyzer(self, slug: str) -> SkillAnalyzerRecord | None:
        raise self._unsupported("load_skill_analyzer")

    def list_skill_analyzers(self, *, limit: int = 50) -> list[SkillAnalyzerMetadata]:
        raise self._unsupported("list_skill_analyzers")

    def rebuild_index(self) -> int:
        raise self._unsupported("rebuild_index")

    def close(self) -> None:
        return None


__all__ = [
    "BootMemorySnapshot",
    "ExternalMemoryProxyAdapter",
    "MemoryBackend",
    "MemoryOpResult",
    "MemoryScope",
    "MemorySearchHit",
    "SkillAnalyzerMetadata",
    "SkillAnalyzerRecord",
    "WriteMode",
]
