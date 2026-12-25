"""Persistent Win32JobObject compute sandbox, AST policy, and verified skill runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lingpaw.core.compute.ast_policy import (
    ALLOWED_COMPUTE_MODULES,
    ALLOWED_COMPUTE_SUBMODULES,
    ALLOWED_DUNDER_NAMES,
    FORBIDDEN_ATTRIBUTES,
    FORBIDDEN_BUILTINS,
    FORBIDDEN_MODULES,
    MAX_COMPUTE_SOURCE_CHARS,
    MAX_EXPONENT_LITERAL,
    MAX_SHIFT_LITERAL,
    AstPolicyVerdict,
    compute_source_sha256,
    validate_compute_source,
)

if TYPE_CHECKING:
    from lingpaw.core.compute.sandbox import (
        DEFAULT_CALC_TIMEOUT_S,
        DEFAULT_MAX_LINE_BYTES,
        DEFAULT_MEMORY_LIMIT_BYTES,
        DEFAULT_SELFTEST_TIMEOUT_S,
        DEFAULT_SKILL_TIMEOUT_S,
        DEFAULT_STARTUP_TIMEOUT_S,
        ComputeExecResult,
        SelftestFailure,
        SelftestResult,
        WarmComputeSandbox,
    )
    from lingpaw.core.compute.skill_runtime import (
        DEFAULT_DEGRADE_THRESHOLD,
        DEFAULT_MAX_PROMPT_CHARS,
        SkillAnalysisResult,
        SkillAnalyzerRuntime,
        SkillSaveResult,
    )

_SANDBOX_EXPORTS = frozenset(
    {
        "ComputeExecResult",
        "DEFAULT_CALC_TIMEOUT_S",
        "DEFAULT_MAX_LINE_BYTES",
        "DEFAULT_MEMORY_LIMIT_BYTES",
        "DEFAULT_SELFTEST_TIMEOUT_S",
        "DEFAULT_SKILL_TIMEOUT_S",
        "DEFAULT_STARTUP_TIMEOUT_S",
        "SelftestFailure",
        "SelftestResult",
        "WarmComputeSandbox",
    }
)

_SKILL_RUNTIME_EXPORTS = frozenset(
    {
        "DEFAULT_DEGRADE_THRESHOLD",
        "DEFAULT_MAX_PROMPT_CHARS",
        "SkillAnalysisResult",
        "SkillAnalyzerRuntime",
        "SkillSaveResult",
    }
)


def __getattr__(name: str) -> Any:
    """Lazily load sandbox/runtime modules so ``worker_proc`` stays isolated & stdlib-only."""
    if name in _SANDBOX_EXPORTS:
        from lingpaw.core.compute import sandbox as _sandbox

        return getattr(_sandbox, name)
    if name in _SKILL_RUNTIME_EXPORTS:
        from lingpaw.core.compute import skill_runtime as _skill_runtime

        return getattr(_skill_runtime, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ALLOWED_COMPUTE_MODULES",
    "ALLOWED_COMPUTE_SUBMODULES",
    "ALLOWED_DUNDER_NAMES",
    "AstPolicyVerdict",
    "ComputeExecResult",
    "DEFAULT_CALC_TIMEOUT_S",
    "DEFAULT_DEGRADE_THRESHOLD",
    "DEFAULT_MAX_LINE_BYTES",
    "DEFAULT_MAX_PROMPT_CHARS",
    "DEFAULT_MEMORY_LIMIT_BYTES",
    "DEFAULT_SELFTEST_TIMEOUT_S",
    "DEFAULT_SKILL_TIMEOUT_S",
    "DEFAULT_STARTUP_TIMEOUT_S",
    "FORBIDDEN_ATTRIBUTES",
    "FORBIDDEN_BUILTINS",
    "FORBIDDEN_MODULES",
    "MAX_COMPUTE_SOURCE_CHARS",
    "MAX_EXPONENT_LITERAL",
    "MAX_SHIFT_LITERAL",
    "SelftestFailure",
    "SelftestResult",
    "SkillAnalysisResult",
    "SkillAnalyzerRuntime",
    "SkillSaveResult",
    "WarmComputeSandbox",
    "compute_source_sha256",
    "validate_compute_source",
]
