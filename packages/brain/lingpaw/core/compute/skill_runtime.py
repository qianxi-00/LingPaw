"""Skill analyzer hot-reload matching, <30ms pre-run, degradation tracking, and verified saves."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from lingpaw.core.compute.ast_policy import compute_source_sha256, validate_compute_source
from lingpaw.core.compute.sandbox import (
    DEFAULT_SELFTEST_TIMEOUT_S,
    DEFAULT_SKILL_TIMEOUT_S,
    SelftestResult,
    WarmComputeSandbox,
)
from lingpaw.core.memory.backend import MemoryBackend, SkillAnalyzerMetadata
from lingpaw.core.memory.sanitizer import MemoryPathError, validate_slug

DEFAULT_MAX_PROMPT_CHARS: Final[int] = 1200
DEFAULT_DEGRADE_THRESHOLD: Final[int] = 2

_SLUG_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[-_]+")


@dataclass(frozen=True, slots=True)
class SkillAnalysisResult:
    """Result of pre-running a matched local skill analyzer before the main LLM step."""

    matched: bool
    slug: str = ""
    ok: bool = False
    degraded: bool = False
    data: Any = None
    prompt_block: str = ""
    error: str = ""
    violations: tuple[str, ...] = ()
    duration_ms: float = 0.0
    code_sha256: str = ""
    consecutive_errors: int = 0


@dataclass(frozen=True, slots=True)
class SkillSaveResult:
    """Result of AST validation + sandbox self-test + conditional persistence."""

    ok: bool
    slug: str
    saved: bool = False
    code_sha256: str = ""
    error: str = ""
    violations: tuple[str, ...] = ()
    selftest: SelftestResult | None = None


@dataclass(slots=True)
class _AnalyzerHealth:
    consecutive_errors: int = 0
    degraded: bool = False
    degraded_sha256: str = ""
    last_error: str = ""


def _truncate_block(text: str, max_chars: int) -> str:
    limit = max(64, int(max_chars))
    if len(text) <= limit:
        return text
    suffix = "..."
    return text[: limit - len(suffix)].rstrip() + suffix


def _format_success_block(
    slug: str,
    data: Any,
    *,
    duration_ms: float,
    max_chars: int,
) -> str:
    header = f"[LOCAL_SKILL_ANALYSIS slug={slug} ms={duration_ms:.1f}]"
    try:
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = str(data)
    return _truncate_block(f"{header}\n{serialized}", max_chars)


def _format_error_block(
    slug: str,
    *,
    degraded: bool,
    consecutive_errors: int,
    error: str,
    traceback_lines: Sequence[str] = (),
    max_chars: int,
) -> str:
    status = "degraded" if degraded else "error"
    header = f"[LOCAL_SKILL_ANALYSIS slug={slug} status={status} errors={consecutive_errors}]"
    parts = [header, f"error: {error}"]
    if traceback_lines:
        parts.append(f"trace: {traceback_lines[-1]}")
    if degraded:
        parts.append("action: analyzer degraded; fix code and re-verify via skill_analyzer_save")
    return _truncate_block("\n".join(parts), max_chars)


class SkillAnalyzerRuntime:
    """Matches, validates, hot-reloads, runs, and persists verified local skill analyzers."""

    def __init__(
        self,
        memory: MemoryBackend,
        sandbox: WarmComputeSandbox,
        *,
        timeout_s: float = DEFAULT_SKILL_TIMEOUT_S,
        selftest_timeout_s: float = DEFAULT_SELFTEST_TIMEOUT_S,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
        degrade_threshold: int = DEFAULT_DEGRADE_THRESHOLD,
    ) -> None:
        self._memory = memory
        self._sandbox = sandbox
        self._timeout_s = max(0.02, float(timeout_s))
        self._selftest_timeout_s = max(0.05, float(selftest_timeout_s))
        self._max_prompt_chars = max(120, int(max_prompt_chars))
        self._degrade_threshold = max(1, int(degrade_threshold))
        self._health: dict[str, _AnalyzerHealth] = {}

    def is_degraded(self, slug: str) -> bool:
        health = self._health.get(slug)
        return bool(health is not None and health.degraded)

    def clear_health(self, slug: str | None = None) -> None:
        """Reset error/degraded counters for one slug or all slugs."""
        if slug is None:
            self._health.clear()
        else:
            self._health.pop(slug, None)

    @staticmethod
    def _score_candidate(meta: SkillAnalyzerMetadata, window_title: str, goal: str) -> int:
        if not meta.enabled or not meta.last_test_ok:
            return 0
        wt = window_title.strip().lower()
        gl = goal.strip().lower()
        if not wt and not gl:
            return 0

        score = 0
        for raw_hint in meta.window_hints:
            hint = raw_hint.strip().lower()
            if not hint:
                continue
            if wt and hint in wt:
                score = max(score, 100 + len(hint))
            elif gl and hint in gl:
                score = max(score, 60 + len(hint))

        haystack = f"{wt}\n{gl}"
        slug_lower = meta.slug.lower()
        if slug_lower in haystack:
            score = max(score, 50 + len(slug_lower))
        else:
            tokens = [tok for tok in _SLUG_SPLIT_RE.split(slug_lower) if len(tok) >= 3]
            matched_tokens = sum(1 for tok in tokens if tok in haystack)
            if tokens and matched_tokens == len(tokens):
                score = max(score, 30 + matched_tokens * 5)

        return score

    def match_analyzer(self, window_title: str, goal: str) -> SkillAnalyzerMetadata | None:
        """Return the highest-scoring enabled, verified analyzer for *(window_title, goal)*."""
        candidates = self._memory.list_skill_analyzers()
        best: tuple[int, str, str, SkillAnalyzerMetadata] | None = None
        for meta in candidates:
            score = self._score_candidate(meta, window_title, goal)
            if score <= 0:
                continue
            rank = (score, meta.updated_at, meta.slug)
            if best is None or (rank[0], rank[1]) > (best[0], best[1]):
                best = (rank[0], rank[1], rank[2], meta)
        return best[3] if best is not None else None

    def _record_error(
        self,
        slug: str,
        *,
        code_sha256: str,
        error: str,
    ) -> _AnalyzerHealth:
        health = self._health.get(slug)
        if health is None:
            health = _AnalyzerHealth()
            self._health[slug] = health
        health.consecutive_errors += 1
        health.last_error = error
        if health.consecutive_errors >= self._degrade_threshold:
            health.degraded = True
            health.degraded_sha256 = code_sha256
        return health

    async def pre_run(
        self,
        scene_dict: Mapping[str, Any],
        history_tail: Sequence[Any] = (),
        window_title: str = "",
        goal: str = "",
        *,
        slug: str | None = None,
        timeout_s: float | None = None,
    ) -> SkillAnalysisResult:
        """Match, hot-reload & AST-verify from disk, and execute the active skill analyzer."""
        target_slug = slug
        if target_slug is None:
            matched_meta = self.match_analyzer(window_title, goal)
            if matched_meta is None:
                return SkillAnalysisResult(matched=False)
            target_slug = matched_meta.slug

        record = self._memory.load_skill_analyzer(target_slug)
        if record is None:
            return SkillAnalysisResult(matched=False)
        if not record.metadata.enabled or not record.metadata.last_test_ok:
            return SkillAnalysisResult(matched=False)

        live_sha = compute_source_sha256(record.code)
        health = self._health.get(target_slug)
        if health is not None and health.degraded:
            if health.degraded_sha256 == live_sha:
                block = _format_error_block(
                    target_slug,
                    degraded=True,
                    consecutive_errors=health.consecutive_errors,
                    error=health.last_error,
                    max_chars=self._max_prompt_chars,
                )
                return SkillAnalysisResult(
                    matched=True,
                    slug=target_slug,
                    ok=False,
                    degraded=True,
                    prompt_block=block,
                    error=health.last_error,
                    code_sha256=live_sha,
                    consecutive_errors=health.consecutive_errors,
                )
            # Disk file changed since degradation: automatically un-degrade and hot-reload.
            self._health.pop(target_slug, None)

        # Re-validate AST on every disk load so manual disk edits stay strictly sandboxed.
        verdict = validate_compute_source(record.code)
        if not verdict.ok:
            err_msg = "ast_policy_rejected: " + "; ".join(verdict.violations)
            updated = self._record_error(target_slug, code_sha256=live_sha, error=err_msg)
            block = _format_error_block(
                target_slug,
                degraded=updated.degraded,
                consecutive_errors=updated.consecutive_errors,
                error=err_msg,
                max_chars=self._max_prompt_chars,
            )
            return SkillAnalysisResult(
                matched=True,
                slug=target_slug,
                ok=False,
                degraded=updated.degraded,
                prompt_block=block,
                error=err_msg,
                violations=verdict.violations,
                code_sha256=live_sha,
                consecutive_errors=updated.consecutive_errors,
            )

        effective_timeout = self._timeout_s if timeout_s is None else max(0.02, float(timeout_s))
        exec_res = await self._sandbox.run_skill_analyzer(
            record.code,
            scene=scene_dict,
            history=history_tail,
            timeout_s=effective_timeout,
        )

        if exec_res.ok:
            self._health.pop(target_slug, None)
            block = _format_success_block(
                target_slug,
                exec_res.result,
                duration_ms=exec_res.duration_ms,
                max_chars=self._max_prompt_chars,
            )
            return SkillAnalysisResult(
                matched=True,
                slug=target_slug,
                ok=True,
                degraded=False,
                data=exec_res.result,
                prompt_block=block,
                duration_ms=exec_res.duration_ms,
                code_sha256=live_sha,
                consecutive_errors=0,
            )

        # User-triggered emergency stop should not mark the analyzer degraded.
        if exec_res.stopped:
            return SkillAnalysisResult(
                matched=True,
                slug=target_slug,
                ok=False,
                degraded=False,
                error="stopped",
                duration_ms=exec_res.duration_ms,
                code_sha256=live_sha,
            )

        err_summary = exec_res.error or "analyzer_execution_failed"
        updated = self._record_error(target_slug, code_sha256=live_sha, error=err_summary)
        block = _format_error_block(
            target_slug,
            degraded=updated.degraded,
            consecutive_errors=updated.consecutive_errors,
            error=err_summary,
            traceback_lines=exec_res.traceback_lines,
            max_chars=self._max_prompt_chars,
        )
        return SkillAnalysisResult(
            matched=True,
            slug=target_slug,
            ok=False,
            degraded=updated.degraded,
            prompt_block=block,
            error=err_summary,
            violations=exec_res.violations,
            duration_ms=exec_res.duration_ms,
            code_sha256=live_sha,
            consecutive_errors=updated.consecutive_errors,
        )

    async def save_and_verify(
        self,
        slug: str,
        code: str,
        self_tests: str | Sequence[str],
        window_hints: Sequence[str] = (),
        notes: str = "",
        *,
        enabled: bool = True,
        timeout_s: float | None = None,
    ) -> SkillSaveResult:
        """AST-validate *code*, execute *self_tests* in sandbox, and persist ONLY on 100% pass."""
        try:
            valid_slug = validate_slug(slug)
        except MemoryPathError as exc:
            return SkillSaveResult(ok=False, slug=slug, saved=False, error=exc.message)

        verdict = validate_compute_source(code)
        if not verdict.ok:
            return SkillSaveResult(
                ok=False,
                slug=valid_slug,
                saved=False,
                code_sha256=verdict.sha256,
                error="ast_policy_rejected: " + "; ".join(verdict.violations),
                violations=verdict.violations,
            )

        effective_timeout = (
            self._selftest_timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        )
        selftest = await self._sandbox.run_skill_selftest(
            code,
            self_tests,
            timeout_s=effective_timeout,
        )
        if not selftest.ok or selftest.failed > 0 or selftest.passed <= 0:
            err = selftest.error or "self-tests failed"
            if selftest.failures:
                first = selftest.failures[0]
                err = f"{err} ({first.test_name}: {first.error_type}: {first.message})"
            return SkillSaveResult(
                ok=False,
                slug=valid_slug,
                saved=False,
                code_sha256=verdict.sha256,
                error=err,
                violations=selftest.violations,
                selftest=selftest,
            )

        save_op = self._memory.save_skill_analyzer(
            valid_slug,
            code,
            window_hints=window_hints,
            enabled=enabled,
            last_test_ok=True,
            notes=notes,
        )
        if not save_op.ok:
            return SkillSaveResult(
                ok=False,
                slug=valid_slug,
                saved=False,
                code_sha256=verdict.sha256,
                error=save_op.message or save_op.code,
                selftest=selftest,
            )

        self._health.pop(valid_slug, None)
        return SkillSaveResult(
            ok=True,
            slug=valid_slug,
            saved=True,
            code_sha256=save_op.message or verdict.sha256,
            selftest=selftest,
        )


__all__ = [
    "DEFAULT_DEGRADE_THRESHOLD",
    "DEFAULT_MAX_PROMPT_CHARS",
    "SkillAnalysisResult",
    "SkillAnalyzerRuntime",
    "SkillSaveResult",
]
