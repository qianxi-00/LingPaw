"""Contracts shared by the restricted interpreter and trusted tool adapters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StopAbortedError(BaseException):
    def __init__(self, reason: str = "stop_requested") -> None:
        super().__init__(reason)
        self.reason = reason
        self.report: PTCExecutionReport | None = None


class FatalPolicyError(Exception):
    def __init__(self, code: str = "policy_denied") -> None:
        super().__init__(code)
        self.code = code


class ToolResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    data: Any = None
    code: str = ""
    message: str = ""
    candidates: tuple[str, ...] = ()


EffectClass = Literal["read_only", "idempotent_nav", "side_effect_mutating"]


@dataclass(frozen=True, slots=True)
class ToolDescriptor:
    """Blocking adapters must cancel within 250ms using a nonblocking hook.

    A returned Future completes only after operation and cleanup finish. Write cancellation
    must stop the underlying executor, never just cancel its public result Future.
    """

    name: str
    handler: Callable[..., Any]
    effect_class: EffectClass
    high_risk_matcher: Callable[..., str | None] | None = None
    requires_physical_lease: bool = False
    cancel_hook: Callable[[], None] | None = None


class PTCQuotaConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)

    max_source_bytes: int = Field(default=8192, ge=0, le=8192)
    max_ast_nodes: int = Field(default=300, ge=0, le=300)
    max_ast_depth: int = Field(default=8, ge=0, le=8)
    max_expr_depth: int = Field(default=16, ge=0, le=16)
    max_literal_len: int = Field(default=4096, ge=0, le=4096)
    max_statement_steps: int = Field(default=120, ge=0)
    max_write_calls: int = Field(default=12, ge=0, le=12)
    max_read_calls: int = Field(default=24, ge=0, le=24)
    max_loop_iterations: int = Field(default=16, ge=0, le=16)
    max_wall_time_s: float = Field(default=8.0, ge=0, le=8.0)
    max_int_abs: int = Field(default=10**9, ge=0)
    max_sequence_len: int = Field(default=4096, ge=0)
    max_string_len: int = Field(default=4096, ge=0)


DEFAULT_QUOTA = PTCQuotaConfig()


@dataclass(frozen=True, slots=True)
class PTCExecutionReport:
    ok: bool
    done_summary: str
    compact_receipt: str
    statements_executed: int
    read_calls: int
    write_calls: int
    elapsed_ms: float
    shadow_mode: bool
    aborted_reason: str | None
    tool_trace: tuple[str, ...]

    @property
    def fuel_used(self) -> int:
        return self.statements_executed + len(self.tool_trace)
