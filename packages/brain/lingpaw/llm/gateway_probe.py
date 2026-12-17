"""M0-A read-only LLM gateway compatibility and latency stress probe.

Calls an OpenAI-compatible `/chat/completions` endpoint using `httpx.AsyncClient`
to verify `TurnDirective` structured output, `image_url` multimodal pass-through,
native `tool_calls`, `thinking` toggle behavior, and SSE TTFT / total latency.

NEVER logs, prints, or persists `LLM_API_KEY` or Authorization headers.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import cv2
import httpx
import numpy as np
from pydantic import ValidationError

from lingpaw.config import REPO_ROOT, LingPawSettings, get_settings
from lingpaw.logging_redaction import configure_logging, redact_text
from lingpaw.schemas.turn_directive import TurnDirective

logger = logging.getLogger(__name__)

StructuredMode = Literal["json_mode", "tool_calls"]
ThinkingParam = Literal["thinking", "reasoning_effort", "both"]

_SYSTEM_PROMPT = (
    "You are a Golden Spatula (TFT) tactical planner. "
    "Return ONLY a valid JSON object matching the TurnDirective schema with exact keys: "
    "target_units (list[str]), gold_floor (int 0..100), target_level (int 1..10), "
    "board_plan (list[{unit, row 0..3, col 0..6}] with unique row/col), "
    "item_plan (list[{item, unit, priority 1..5}]), pet_comment (str 1..120). "
    "No extra keys and no markdown prose."
)

_SCENARIO_PROMPT = (
    "Stage 3-2 Prep (t_rem=24s). Level=6, Gold=34, HP=78. "
    "Board: Garen(0,2), Darius(0,4), Jinx(3,0), Lux(3,6). "
    "Bench: Vi, Ezreal. Items: B.F. Sword, Recurve Bow. "
    "Shop: [Jinx(2), Vi(2), Ahri(3), Leona(2), Caitlyn(1)]. "
    "Produce the TurnDirective for this turn."
)

_IMAGE_SCENARIO_PROMPT = (
    "Inspect this mock Golden Spatula prep screen and produce a valid TurnDirective JSON object "
    "for Stage 3-2 (Level 6, Gold 34, preserve >=30 gold interest)."
)


class GatewayConfigError(ValueError):
    """Raised when required gateway configuration is missing or invalid."""


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token usage metrics for one gateway completion."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None


@dataclass(frozen=True)
class CallOutcome:
    """Sanitized outcome of a single gateway probe call."""

    capability: str
    variant: str | None
    http_status: int | None
    http_ok: bool
    schema_valid: bool
    ttft_ms: float | None
    total_ms: float
    usage: TokenUsage | None
    has_reasoning_content: bool = False
    error_type: str | None = None
    error_message: str | None = None


def build_chat_completions_url(base_url: str) -> str:
    """Normalize `LLM_BASE_URL` into a `/chat/completions` endpoint URL."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise GatewayConfigError("LLM_BASE_URL is empty; configure it in .env.")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def require_gateway_credentials(settings: LingPawSettings) -> tuple[str, str]:
    """Validate that `LLM_BASE_URL` and `LLM_API_KEY` are configured."""
    missing: list[str] = []
    if not settings.llm_base_url.strip():
        missing.append("LLM_BASE_URL")
    api_key = settings.llm_api_key.get_secret_value().strip() if settings.llm_api_key else ""
    if not api_key:
        missing.append("LLM_API_KEY")
    if missing:
        joined = ", ".join(missing)
        raise GatewayConfigError(
            f"Missing required gateway setting(s) in .env: {joined}. "
            "Copy .env.example to .env and populate LLM_BASE_URL and LLM_API_KEY."
        )
    return build_chat_completions_url(settings.llm_base_url), api_key


def _safe_endpoint_label(url: str) -> str:
    """Return scheme://host/path without any query string or userinfo."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _auth_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _sanitize_error(text: str, secrets: Sequence[str], *, max_len: int = 240) -> str:
    cleaned = redact_text(text, secrets).replace("\r", " ").replace("\n", " ").strip()
    if len(cleaned) > max_len:
        return f"{cleaned[:max_len]}..."
    return cleaned


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute linear-interpolated percentile `pct` (0..100) for a numeric sequence."""
    if not values:
        return None
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"percentile must be within [0, 100], got {pct}")
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * frac)


def summarize_latencies(values: Sequence[float]) -> dict[str, float | int | None]:
    """Compute min/P50/P95/P99/max/mean summary statistics in milliseconds."""
    if not values:
        return {
            "count": 0,
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
            "mean_ms": None,
        }
    ordered = sorted(values)
    p50 = percentile(ordered, 50.0)
    p95 = percentile(ordered, 95.0)
    p99 = percentile(ordered, 99.0)
    return {
        "count": len(ordered),
        "min_ms": round(float(ordered[0]), 2),
        "p50_ms": round(p50, 2) if p50 is not None else None,
        "p95_ms": round(p95, 2) if p95 is not None else None,
        "p99_ms": round(p99, 2) if p99 is not None else None,
        "max_ms": round(float(ordered[-1]), 2),
        "mean_ms": round(sum(ordered) / len(ordered), 2),
    }


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def parse_token_usage(raw_usage: Any) -> TokenUsage | None:
    """Parse OpenAI/DeepSeek `usage` payloads including cached prompt tokens."""
    if not isinstance(raw_usage, dict):
        return None
    prompt_tokens = _as_int(raw_usage.get("prompt_tokens"))
    completion_tokens = _as_int(raw_usage.get("completion_tokens"))
    total_tokens = _as_int(raw_usage.get("total_tokens"))

    cached_tokens: int | None = None
    prompt_details = raw_usage.get("prompt_tokens_details")
    if isinstance(prompt_details, dict):
        cached_tokens = _as_int(prompt_details.get("cached_tokens"))
    if cached_tokens is None:
        cached_tokens = _as_int(raw_usage.get("prompt_cache_hit_tokens"))

    if (
        prompt_tokens is None
        and completion_tokens is None
        and total_tokens is None
        and cached_tokens is None
    ):
        return None
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
    )


def summarize_usage(usages: Sequence[TokenUsage]) -> dict[str, int | float | None]:
    """Aggregate prompt, completion, and cached token usage across calls."""
    prompt_vals = [u.prompt_tokens for u in usages if u.prompt_tokens is not None]
    comp_vals = [u.completion_tokens for u in usages if u.completion_tokens is not None]
    cached_vals = [u.cached_tokens for u in usages if u.cached_tokens is not None]

    return {
        "samples_with_usage": len(usages),
        "prompt_tokens_total": sum(prompt_vals),
        "prompt_tokens_avg": (
            round(sum(prompt_vals) / len(prompt_vals), 2) if prompt_vals else None
        ),
        "completion_tokens_total": sum(comp_vals),
        "completion_tokens_avg": round(sum(comp_vals) / len(comp_vals), 2) if comp_vals else None,
        "cached_tokens_samples": len(cached_vals),
        "cached_tokens_total": sum(cached_vals) if cached_vals else None,
        "cached_tokens_avg": (
            round(sum(cached_vals) / len(cached_vals), 2) if cached_vals else None
        ),
    }


def generate_synthetic_game_png(width: int = 640, height: int = 360) -> bytes:
    """Generate a deterministic synthetic game-mock PNG for multimodal probing."""
    canvas = np.full((height, width, 3), (28, 32, 42), dtype=np.uint8)
    # Top HUD bar (stage / gold / HP)
    cv2.rectangle(canvas, (16, 12), (width - 16, 48), (52, 64, 86), thickness=-1)
    cv2.putText(
        canvas,
        "STAGE 3-2  LV 6  GOLD 34  HP 78",
        (28, 36),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (235, 225, 160),
        1,
        cv2.LINE_AA,
    )
    # 4x7 mock board area
    board_x0, board_y0 = int(width * 0.16), int(height * 0.22)
    cell_w, cell_h = int(width * 0.095), int(height * 0.105)
    for row in range(4):
        for col in range(7):
            x1 = board_x0 + col * cell_w
            y1 = board_y0 + row * cell_h
            cv2.rectangle(canvas, (x1, y1), (x1 + cell_w - 4, y1 + cell_h - 4), (72, 92, 118), 1)
    # Bottom 5 shop card slots
    shop_y0, shop_y1 = int(height * 0.76), height - 14
    slot_w = int((width - 48) / 5)
    for idx in range(5):
        x1 = 24 + idx * slot_w
        cv2.rectangle(canvas, (x1, shop_y0), (x1 + slot_w - 8, shop_y1), (62, 74, 98), thickness=-1)
        cv2.rectangle(canvas, (x1, shop_y0), (x1 + slot_w - 8, shop_y1), (190, 170, 95), 1)
    ok, encoded = cv2.imencode(".png", canvas)
    if not ok:
        raise RuntimeError("Failed to encode synthetic game-mock PNG.")
    return encoded.tobytes()


def _resolve_output_path(path: Path) -> Path:
    """Resolve relative output paths under `REPO_ROOT` so CLI works from any CWD."""
    if path.is_absolute():
        return path
    return (REPO_ROOT / path).resolve()


def _resolve_input_path(path: Path) -> Path:
    """Resolve an input file path as given first, falling back to `REPO_ROOT / path`."""
    if path.is_absolute() or path.exists():
        return path
    repo_candidate = (REPO_ROOT / path).resolve()
    if repo_candidate.exists():
        return repo_candidate
    return path


def load_probe_image_base64(image_path: Path | None = None) -> tuple[str, dict[str, Any]]:
    """Load a real captured PNG or generate a synthetic game-mock PNG as base64."""
    if image_path is not None:
        resolved = _resolve_input_path(image_path)
        raw = resolved.read_bytes()
        meta: dict[str, Any] = {
            "source": "file",
            "filename": resolved.name,
            "bytes": len(raw),
        }
    else:
        raw = generate_synthetic_game_png(640, 360)
        meta = {
            "source": "synthetic",
            "width": 640,
            "height": 360,
            "bytes": len(raw),
        }
    return base64.b64encode(raw).decode("ascii"), meta


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from plain JSON or fenced ```json blocks."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def validate_turn_directive_text(
    raw_text: str,
) -> tuple[TurnDirective | None, str | None, str | None]:
    """Validate raw JSON text against the strict `TurnDirective` Pydantic model."""
    try:
        payload = extract_json_object(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"json_parse_error:{type(exc).__name__}", type(exc).__name__
    try:
        directive = TurnDirective.model_validate(payload)
    except ValidationError as exc:
        errs = exc.errors()
        summary = "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', ()))}:{e.get('type', 'invalid')}"
            for e in errs[:3]
        )
        return None, "schema_validation_error", summary or "validation_error"
    return directive, None, None


def _apply_thinking_fields(
    payload: dict[str, Any],
    *,
    thinking: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
) -> None:
    if thinking is not None:
        payload["thinking"] = thinking
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort


def _build_json_mode_payload(
    *,
    model: str,
    thinking: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    stream: bool = False,
    include_stream_options: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _SCENARIO_PROMPT},
        ],
        "response_format": {"type": "json_object"},
    }
    _apply_thinking_fields(payload, thinking=thinking, reasoning_effort=reasoning_effort)
    if stream:
        payload["stream"] = True
        if include_stream_options:
            payload["stream_options"] = {"include_usage": True}
    return payload


def _build_image_payload(*, model: str, image_b64: str) -> dict[str, Any]:
    return {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _IMAGE_SCENARIO_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                    },
                ],
            },
        ],
        "response_format": {"type": "json_object"},
    }


def _build_tool_calls_payload(
    *,
    model: str,
    thinking: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    stream: bool = False,
    include_stream_options: bool = False,
) -> dict[str, Any]:
    tool_def = TurnDirective.openai_tool_definition()
    tool_name = str(tool_def["function"]["name"])
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _SCENARIO_PROMPT},
        ],
        "tools": [tool_def],
        "tool_choice": {"type": "function", "function": {"name": tool_name}},
    }
    _apply_thinking_fields(payload, thinking=thinking, reasoning_effort=reasoning_effort)
    if stream:
        payload["stream"] = True
        if include_stream_options:
            payload["stream_options"] = {"include_usage": True}
    return payload


def _extract_non_stream_payload(
    body: dict[str, Any],
    *,
    expect_tool_call: bool,
) -> tuple[str | None, bool, TokenUsage | None, str | None]:
    usage = parse_token_usage(body.get("usage"))
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, False, usage, "missing_choices"
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, False, usage, "missing_message"

    reasoning = message.get("reasoning_content") or message.get("reasoning")
    has_reasoning = isinstance(reasoning, str) and bool(reasoning.strip())

    if expect_tool_call:
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            return None, has_reasoning, usage, "missing_tool_calls"
        first_call = tool_calls[0]
        if not isinstance(first_call, dict):
            return None, has_reasoning, usage, "invalid_tool_call"
        fn = first_call.get("function")
        if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
            return None, has_reasoning, usage, "missing_tool_arguments"
        return fn["arguments"], has_reasoning, usage, None

    content = message.get("content")
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        return None, has_reasoning, usage, "empty_content"
    return content, has_reasoning, usage, None


async def _execute_non_stream_call(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    capability: str,
    variant: str | None,
    expect_tool_call: bool,
    secrets: Sequence[str],
) -> CallOutcome:
    started = time.perf_counter()
    try:
        response = await client.post(url, headers=_auth_headers(api_key), json=payload)
    except httpx.HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CallOutcome(
            capability=capability,
            variant=variant,
            http_status=None,
            http_ok=False,
            schema_valid=False,
            ttft_ms=None,
            total_ms=elapsed_ms,
            usage=None,
            error_type=f"http_client_error:{type(exc).__name__}",
            error_message=_sanitize_error(str(exc), secrets),
        )

    if response.status_code != 200:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CallOutcome(
            capability=capability,
            variant=variant,
            http_status=response.status_code,
            http_ok=False,
            schema_valid=False,
            ttft_ms=None,
            total_ms=elapsed_ms,
            usage=None,
            error_type=f"http_{response.status_code}",
            error_message=_sanitize_error(response.text, secrets),
        )

    try:
        body = response.json()
    except json.JSONDecodeError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CallOutcome(
            capability=capability,
            variant=variant,
            http_status=200,
            http_ok=True,
            schema_valid=False,
            ttft_ms=None,
            total_ms=elapsed_ms,
            usage=None,
            error_type="response_json_error",
            error_message=_sanitize_error(str(exc), secrets),
        )

    if not isinstance(body, dict):
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CallOutcome(
            capability=capability,
            variant=variant,
            http_status=200,
            http_ok=True,
            schema_valid=False,
            ttft_ms=None,
            total_ms=elapsed_ms,
            usage=None,
            error_type="invalid_response_body",
            error_message="Response JSON root is not an object.",
        )

    raw_text, has_reasoning, usage, extract_err = _extract_non_stream_payload(
        body, expect_tool_call=expect_tool_call
    )
    if extract_err is not None or raw_text is None:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CallOutcome(
            capability=capability,
            variant=variant,
            http_status=200,
            http_ok=True,
            schema_valid=False,
            ttft_ms=None,
            total_ms=elapsed_ms,
            usage=usage,
            has_reasoning_content=has_reasoning,
            error_type=extract_err or "empty_output",
            error_message=None,
        )

    directive, val_err, val_detail = validate_turn_directive_text(raw_text)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return CallOutcome(
        capability=capability,
        variant=variant,
        http_status=200,
        http_ok=True,
        schema_valid=directive is not None,
        ttft_ms=None,
        total_ms=elapsed_ms,
        usage=usage,
        has_reasoning_content=has_reasoning,
        error_type=val_err,
        error_message=_sanitize_error(val_detail, secrets) if val_detail else None,
    )


async def _execute_streaming_call(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    mode: StructuredMode,
    secrets: Sequence[str],
) -> tuple[CallOutcome, bool]:
    """Execute one SSE streaming completion, returning (outcome, rejected_stream_options)."""
    started = time.perf_counter()
    ttft_ms: float | None = None
    chunks: list[str] = []
    usage: TokenUsage | None = None
    has_reasoning = False
    expect_tool = mode == "tool_calls"

    try:
        async with client.stream(
            "POST", url, headers=_auth_headers(api_key), json=payload
        ) as response:
            if response.status_code != 200:
                body_bytes = await response.aread()
                body_text = body_bytes.decode("utf-8", errors="replace")
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                lower_body = body_text.lower()
                rejected_stream_opts = (
                    "stream_options" in payload
                    and response.status_code in (400, 422)
                    and ("stream_options" in lower_body or "include_usage" in lower_body)
                )
                return (
                    CallOutcome(
                        capability=f"stress_{mode}",
                        variant="stream",
                        http_status=response.status_code,
                        http_ok=False,
                        schema_valid=False,
                        ttft_ms=None,
                        total_ms=elapsed_ms,
                        usage=None,
                        error_type=f"http_{response.status_code}",
                        error_message=_sanitize_error(body_text, secrets),
                    ),
                    rejected_stream_opts,
                )

            async for raw_line in response.aiter_lines():
                line = raw_line.strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                parsed_usage = parse_token_usage(event.get("usage"))
                if parsed_usage is not None:
                    usage = parsed_usage

                choices = event.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get("delta")
                if not isinstance(delta, dict):
                    continue

                reasoning_delta = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning_delta, str) and reasoning_delta:
                    has_reasoning = True

                if expect_tool:
                    tool_deltas = delta.get("tool_calls")
                    if isinstance(tool_deltas, list):
                        for tc in tool_deltas:
                            if not isinstance(tc, dict):
                                continue
                            if tc.get("index") not in (None, 0):
                                continue
                            fn = tc.get("function")
                            if not isinstance(fn, dict):
                                continue
                            arg_part = fn.get("arguments")
                            name_part = fn.get("name")
                            if (
                                ttft_ms is None
                                and (
                                    (isinstance(arg_part, str) and arg_part != "")
                                    or (isinstance(name_part, str) and name_part != "")
                                )
                            ):
                                ttft_ms = (time.perf_counter() - started) * 1000.0
                            if isinstance(arg_part, str) and arg_part:
                                chunks.append(arg_part)
                else:
                    content_part = delta.get("content")
                    if isinstance(content_part, str) and content_part:
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        chunks.append(content_part)
    except httpx.HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (
            CallOutcome(
                capability=f"stress_{mode}",
                variant="stream",
                http_status=None,
                http_ok=False,
                schema_valid=False,
                ttft_ms=ttft_ms,
                total_ms=elapsed_ms,
                usage=usage,
                has_reasoning_content=has_reasoning,
                error_type=f"http_client_error:{type(exc).__name__}",
                error_message=_sanitize_error(str(exc), secrets),
            ),
            False,
        )

    assembled = "".join(chunks)
    if not assembled.strip():
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (
            CallOutcome(
                capability=f"stress_{mode}",
                variant="stream",
                http_status=200,
                http_ok=True,
                schema_valid=False,
                ttft_ms=ttft_ms,
                total_ms=elapsed_ms,
                usage=usage,
                has_reasoning_content=has_reasoning,
                error_type="empty_stream_output",
                error_message=None,
            ),
            False,
        )

    directive, val_err, val_detail = validate_turn_directive_text(assembled)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return (
        CallOutcome(
            capability=f"stress_{mode}",
            variant="stream",
            http_status=200,
            http_ok=True,
            schema_valid=directive is not None,
            ttft_ms=ttft_ms,
            total_ms=elapsed_ms,
            usage=usage,
            has_reasoning_content=has_reasoning,
            error_type=val_err,
            error_message=_sanitize_error(val_detail, secrets) if val_detail else None,
        ),
        False,
    )


def _summarize_outcomes(outcomes: Sequence[CallOutcome]) -> dict[str, Any]:
    total = len(outcomes)
    http_ok = sum(1 for o in outcomes if o.http_ok)
    schema_ok = sum(1 for o in outcomes if o.schema_valid)
    failures = Counter(o.error_type for o in outcomes if o.error_type is not None)
    sample_errors = [
        {
            "http_status": o.http_status,
            "error_type": o.error_type,
            "error_message": o.error_message,
        }
        for o in outcomes
        if o.error_type is not None
    ][:5]
    usages = [o.usage for o in outcomes if o.usage is not None]
    return {
        "calls": total,
        "http_200_count": http_ok,
        "http_success_rate": round(http_ok / total, 4) if total else 0.0,
        "schema_valid_count": schema_ok,
        "schema_pass_rate": round(schema_ok / total, 4) if total else 0.0,
        "supported": schema_ok > 0 and http_ok == total,
        "latency": summarize_latencies([o.total_ms for o in outcomes]),
        "usage": summarize_usage(usages),
        "failure_breakdown": dict(failures),
        "sample_errors": sample_errors,
    }


async def run_compat_probe(
    settings: LingPawSettings,
    *,
    calls_per_capability: int = 5,
    model: str | None = None,
    image_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run the 4-capability compatibility probe (default 20 calls total)."""
    if calls_per_capability < 1:
        raise ValueError("calls_per_capability must be >= 1")

    url, api_key = require_gateway_credentials(settings)
    secrets = settings.secret_values()
    resolved_model = (model or settings.fast_model).strip()
    image_b64, image_meta = load_probe_image_base64(image_path)

    text_outcomes: list[CallOutcome] = []
    image_outcomes: list[CallOutcome] = []
    tool_outcomes: list[CallOutcome] = []
    thinking_disabled_outcomes: list[CallOutcome] = []
    reasoning_effort_none_outcomes: list[CallOutcome] = []
    thinking_enabled_outcomes: list[CallOutcome] = []

    if calls_per_capability >= 3:
        enabled_count = max(1, calls_per_capability // 3)
        rem = calls_per_capability - enabled_count
        disabled_count = (rem + 1) // 2
        effort_none_count = rem - disabled_count
    else:
        disabled_count = (calls_per_capability + 1) // 2
        effort_none_count = 0
        enabled_count = calls_per_capability - disabled_count

    timeout = httpx.Timeout(settings.llm_timeout_seconds)
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        for _ in range(calls_per_capability):
            text_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_json_mode_payload(model=resolved_model),
                    capability="text_json",
                    variant=None,
                    expect_tool_call=False,
                    secrets=secrets,
                )
            )

        for _ in range(calls_per_capability):
            image_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_image_payload(model=resolved_model, image_b64=image_b64),
                    capability="image_url",
                    variant=None,
                    expect_tool_call=False,
                    secrets=secrets,
                )
            )

        for _ in range(calls_per_capability):
            tool_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_tool_calls_payload(model=resolved_model),
                    capability="tool_calls",
                    variant=None,
                    expect_tool_call=True,
                    secrets=secrets,
                )
            )

        for _ in range(disabled_count):
            thinking_disabled_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_json_mode_payload(
                        model=resolved_model, thinking={"type": "disabled"}
                    ),
                    capability="thinking_toggle",
                    variant="disabled",
                    expect_tool_call=False,
                    secrets=secrets,
                )
            )

        for _ in range(effort_none_count):
            reasoning_effort_none_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_json_mode_payload(
                        model=resolved_model, reasoning_effort="none"
                    ),
                    capability="thinking_toggle",
                    variant="reasoning_effort_none",
                    expect_tool_call=False,
                    secrets=secrets,
                )
            )

        for _ in range(enabled_count):
            thinking_enabled_outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=_build_json_mode_payload(
                        model=resolved_model, thinking={"type": "enabled"}
                    ),
                    capability="thinking_toggle",
                    variant="enabled",
                    expect_tool_call=False,
                    secrets=secrets,
                )
            )

    text_summary = _summarize_outcomes(text_outcomes)
    image_summary = _summarize_outcomes(image_outcomes)
    image_summary["image_meta"] = image_meta
    tool_summary = _summarize_outcomes(tool_outcomes)

    thinking_all = [
        *thinking_disabled_outcomes,
        *reasoning_effort_none_outcomes,
        *thinking_enabled_outcomes,
    ]
    disabled_summary = _summarize_outcomes(thinking_disabled_outcomes)
    disabled_summary["reasoning_content_count"] = sum(
        1 for o in thinking_disabled_outcomes if o.has_reasoning_content
    )
    effort_none_summary = _summarize_outcomes(reasoning_effort_none_outcomes)
    effort_none_summary["reasoning_content_count"] = sum(
        1 for o in reasoning_effort_none_outcomes if o.has_reasoning_content
    )
    enabled_summary = _summarize_outcomes(thinking_enabled_outcomes)
    enabled_summary["reasoning_content_count"] = sum(
        1 for o in thinking_enabled_outcomes if o.has_reasoning_content
    )

    disabled_mean = disabled_summary["latency"]["mean_ms"]
    effort_none_mean = effort_none_summary["latency"]["mean_ms"]
    enabled_mean = enabled_summary["latency"]["mean_ms"]
    latency_delta_ms: float | None = None
    if isinstance(disabled_mean, (int, float)) and isinstance(enabled_mean, (int, float)):
        latency_delta_ms = round(float(enabled_mean) - float(disabled_mean), 2)
    effort_latency_delta_ms: float | None = None
    if isinstance(effort_none_mean, (int, float)) and isinstance(enabled_mean, (int, float)):
        effort_latency_delta_ms = round(float(enabled_mean) - float(effort_none_mean), 2)

    thinking_suppresses = (
        enabled_summary["reasoning_content_count"] > 0
        and disabled_summary["reasoning_content_count"] == 0
        if enabled_count > 0
        else None
    )
    effort_suppresses = (
        enabled_summary["reasoning_content_count"] > 0
        and effort_none_summary["reasoning_content_count"] == 0
        if enabled_count > 0 and effort_none_count > 0
        else None
    )

    thinking_summary = _summarize_outcomes(thinking_all)
    thinking_summary["parameter_accepted"] = (
        disabled_summary["http_200_count"] > 0
        and (enabled_count == 0 or enabled_summary["http_200_count"] > 0)
    )
    thinking_summary["disabled"] = disabled_summary
    thinking_summary["reasoning_effort_none"] = effort_none_summary
    thinking_summary["enabled"] = enabled_summary
    thinking_summary["latency_delta_enabled_minus_disabled_ms"] = latency_delta_ms
    thinking_summary["latency_delta_enabled_minus_effort_none_ms"] = effort_latency_delta_ms
    thinking_summary["disabled_suppresses_reasoning"] = thinking_suppresses
    thinking_summary["reasoning_effort_none_suppresses_reasoning"] = effort_suppresses

    recommended_thinking_param: ThinkingParam | None
    if effort_suppresses is True and thinking_suppresses is not True:
        recommended_thinking_param = "reasoning_effort"
    elif thinking_suppresses is True:
        recommended_thinking_param = "thinking"
    elif effort_none_count > 0 and effort_none_summary["http_200_count"] > 0:
        recommended_thinking_param = "reasoning_effort"
    elif disabled_summary["http_200_count"] > 0:
        recommended_thinking_param = "thinking"
    else:
        recommended_thinking_param = None

    # Choose recommended structured mode from observed schema pass rate & latency
    text_rate = float(text_summary["schema_pass_rate"])
    tool_rate = float(tool_summary["schema_pass_rate"])
    text_p50 = text_summary["latency"]["p50_ms"]
    tool_p50 = tool_summary["latency"]["p50_ms"]
    if tool_rate > text_rate:
        recommended_mode: StructuredMode = "tool_calls"
    elif (
        tool_rate == text_rate
        and tool_rate > 0
        and isinstance(tool_p50, (int, float))
        and isinstance(text_p50, (int, float))
        and tool_p50 < text_p50
    ):
        recommended_mode = "tool_calls"
    else:
        recommended_mode = "json_mode"

    all_outcomes = [*text_outcomes, *image_outcomes, *tool_outcomes, *thinking_all]
    return {
        "probe_type": "compat",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "endpoint": _safe_endpoint_label(url),
        "model": resolved_model,
        "total_calls": len(all_outcomes),
        "calls_per_capability": calls_per_capability,
        "capabilities": {
            "text_json": text_summary,
            "image_url": image_summary,
            "tool_calls": tool_summary,
            "thinking_toggle": thinking_summary,
        },
        "recommendations": {
            "structured_mode": recommended_mode,
            "thinking_disabled": recommended_thinking_param is not None,
            "thinking_disable_param": recommended_thinking_param,
            "image_url_supported": bool(image_summary["supported"]),
            "tool_calls_supported": bool(tool_summary["supported"]),
            "thinking_parameter_accepted": bool(thinking_summary["parameter_accepted"]),
        },
    }


async def run_stress_probe(
    settings: LingPawSettings,
    *,
    count: int = 120,
    concurrency: int = 1,
    stream: bool = True,
    mode: StructuredMode = "json_mode",
    thinking_disabled: bool = True,
    thinking_param: ThinkingParam = "thinking",
    model: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run latency stress probe measuring TTFT, total TurnDirective latency, and token usage."""
    if count < 1:
        raise ValueError("count must be >= 1")
    if not 1 <= concurrency <= 4:
        raise ValueError("concurrency must be between 1 and 4")

    url, api_key = require_gateway_credentials(settings)
    secrets = settings.secret_values()
    resolved_model = (model or settings.fast_model).strip()
    thinking = (
        {"type": "disabled"}
        if thinking_disabled and thinking_param in ("thinking", "both")
        else None
    )
    reasoning_effort = (
        "none"
        if thinking_disabled and thinking_param in ("reasoning_effort", "both")
        else None
    )

    def make_payload(*, include_stream_options: bool) -> dict[str, Any]:
        if mode == "tool_calls":
            return _build_tool_calls_payload(
                model=resolved_model,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
                stream=stream,
                include_stream_options=include_stream_options,
            )
        return _build_json_mode_payload(
            model=resolved_model,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            stream=stream,
            include_stream_options=include_stream_options,
        )

    outcomes: list[CallOutcome] = []
    stream_options_used = stream
    stream_options_fallback_triggered = False

    timeout = httpx.Timeout(settings.llm_timeout_seconds)
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        # Execute the first call eagerly to detect `stream_options` incompatibility once.
        if stream:
            first_outcome, rejected = await _execute_streaming_call(
                client,
                url=url,
                api_key=api_key,
                payload=make_payload(include_stream_options=True),
                mode=mode,
                secrets=secrets,
            )
            if rejected:
                logger.warning(
                    "Gateway rejected stream_options; falling back to streaming without "
                    "stream_options."
                )
                stream_options_used = False
                stream_options_fallback_triggered = True
                first_outcome, _ = await _execute_streaming_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=make_payload(include_stream_options=False),
                    mode=mode,
                    secrets=secrets,
                )
            outcomes.append(first_outcome)
        else:
            outcomes.append(
                await _execute_non_stream_call(
                    client,
                    url=url,
                    api_key=api_key,
                    payload=make_payload(include_stream_options=False),
                    capability=f"stress_{mode}",
                    variant="non_stream",
                    expect_tool_call=(mode == "tool_calls"),
                    secrets=secrets,
                )
            )

        remaining = count - 1
        if remaining > 0:
            sem = asyncio.Semaphore(concurrency)

            async def run_one() -> CallOutcome:
                async with sem:
                    if stream:
                        outcome, _ = await _execute_streaming_call(
                            client,
                            url=url,
                            api_key=api_key,
                            payload=make_payload(include_stream_options=stream_options_used),
                            mode=mode,
                            secrets=secrets,
                        )
                        return outcome
                    return await _execute_non_stream_call(
                        client,
                        url=url,
                        api_key=api_key,
                        payload=make_payload(include_stream_options=False),
                        capability=f"stress_{mode}",
                        variant="non_stream",
                        expect_tool_call=(mode == "tool_calls"),
                        secrets=secrets,
                    )

            if concurrency == 1:
                for _ in range(remaining):
                    outcomes.append(await run_one())
            else:
                batch = await asyncio.gather(*(run_one() for _ in range(remaining)))
                outcomes.extend(batch)

    total = len(outcomes)
    http_ok = sum(1 for o in outcomes if o.http_ok)
    schema_ok = sum(1 for o in outcomes if o.schema_valid)
    ttft_values = [o.ttft_ms for o in outcomes if o.ttft_ms is not None]
    total_values = [o.total_ms for o in outcomes]
    usages = [o.usage for o in outcomes if o.usage is not None]
    failures = Counter(o.error_type for o in outcomes if o.error_type is not None)
    sample_errors = [
        {
            "http_status": o.http_status,
            "error_type": o.error_type,
            "error_message": o.error_message,
        }
        for o in outcomes
        if o.error_type is not None
    ][:10]

    return {
        "probe_type": "stress",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "endpoint": _safe_endpoint_label(url),
        "model": resolved_model,
        "config": {
            "count": count,
            "concurrency": concurrency,
            "stream": stream,
            "stream_options_used": stream_options_used,
            "stream_options_fallback_triggered": stream_options_fallback_triggered,
            "mode": mode,
            "thinking_disabled": thinking_disabled,
            "thinking_param": thinking_param if thinking_disabled else None,
        },
        "completed_calls": total,
        "http_success_count": http_ok,
        "http_success_rate": round(http_ok / total, 4) if total else 0.0,
        "schema_valid_count": schema_ok,
        "schema_pass_rate": round(schema_ok / total, 4) if total else 0.0,
        "ttft_ms": summarize_latencies(ttft_values),
        "total_latency_ms": summarize_latencies(total_values),
        "usage": summarize_usage(usages),
        "failure_breakdown": dict(failures),
        "sample_errors": sample_errors,
    }


def _write_sanitized_json(report: dict[str, Any], out_path: Path, secrets: Sequence[str]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    sanitized = redact_text(rendered, secrets)
    out_path.write_text(sanitized + "\n", encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.llm.gateway_probe",
        description="LingPaw M0-A read-only LLM gateway compatibility and latency stress probe.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    compat_p = sub.add_parser("compat", help="Run 4-capability compatibility probe (default 20).")
    compat_p.add_argument(
        "--calls-per-cap",
        type=int,
        default=5,
        help="Calls per capability (default: 5 => 20 total).",
    )
    compat_p.add_argument(
        "--image",
        type=Path,
        default=None,
        help="Optional captured PNG path for image_url probe (defaults to synthetic 640x360 PNG).",
    )
    compat_p.add_argument("--model", type=str, default=None, help="Override FAST_MODEL from .env.")
    compat_p.add_argument(
        "--out",
        type=Path,
        default=Path("captures/m0a/gateway_compat.json"),
        help="Output JSON report path.",
    )

    stress_p = sub.add_parser("stress", help="Run SSE streaming latency stress probe.")
    stress_p.add_argument(
        "--count",
        type=int,
        default=120,
        help="Total requests (recommended 100..200, default: 120).",
    )
    stress_p.add_argument(
        "--concurrency",
        type=int,
        default=1,
        choices=(1, 2, 3, 4),
        help="Concurrent in-flight requests (1..4, default: 1).",
    )
    stress_p.add_argument(
        "--mode",
        type=str,
        default="json_mode",
        choices=("json_mode", "tool_calls"),
        help="Structured output mode (default: json_mode).",
    )
    stress_p.add_argument(
        "--stream",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable SSE streaming for TTFT measurement (default: enabled).",
    )
    stress_p.add_argument(
        "--thinking-disabled",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Disable reasoning/thinking during stress probe (default: enabled).",
    )
    stress_p.add_argument(
        "--thinking-param",
        type=str,
        default="thinking",
        choices=("thinking", "reasoning_effort", "both"),
        help=(
            'Parameter used to disable thinking: "thinking" (DeepSeek native), '
            '"reasoning_effort" (OpenAI reasoning_effort="none"), or "both".'
        ),
    )
    stress_p.add_argument("--model", type=str, default=None, help="Override FAST_MODEL from .env.")
    stress_p.add_argument(
        "--out",
        type=Path,
        default=Path("captures/m0a/gateway_stress.json"),
        help="Output JSON report path.",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, settings: LingPawSettings | None = None) -> int:
    """CLI entrypoint for `python -m lingpaw.llm.gateway_probe`."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    resolved_settings = settings if settings is not None else get_settings()
    configure_logging(resolved_settings)
    secrets = resolved_settings.secret_values()

    try:
        require_gateway_credentials(resolved_settings)
    except GatewayConfigError as exc:
        print(f"Configuration error: {redact_text(str(exc), secrets)}", file=sys.stderr)
        return 2

    if args.command == "compat":
        report = asyncio.run(
            run_compat_probe(
                resolved_settings,
                calls_per_capability=args.calls_per_cap,
                model=args.model,
                image_path=args.image,
            )
        )
    else:
        report = asyncio.run(
            run_stress_probe(
                resolved_settings,
                count=args.count,
                concurrency=args.concurrency,
                stream=args.stream,
                mode=args.mode,
                thinking_disabled=args.thinking_disabled,
                thinking_param=args.thinking_param,
                model=args.model,
            )
        )

    out_path = _resolve_output_path(args.out)
    _write_sanitized_json(report, out_path, secrets)
    logger.info("Saved %s probe report to %s", report["probe_type"], out_path)
    print(f"Probe '{report['probe_type']}' completed. Report written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
