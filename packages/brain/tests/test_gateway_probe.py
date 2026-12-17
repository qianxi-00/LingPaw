"""Offline unit tests for `lingpaw.llm.gateway_probe` using `httpx.MockTransport`."""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from lingpaw.config import LingPawSettings
from lingpaw.llm import gateway_probe
from lingpaw.llm.gateway_probe import (
    GatewayConfigError,
    _resolve_input_path,
    _resolve_output_path,
    _write_sanitized_json,
    build_chat_completions_url,
    load_probe_image_base64,
    main,
    percentile,
    require_gateway_credentials,
    run_compat_probe,
    run_stress_probe,
    summarize_latencies,
)
from lingpaw.logging_redaction import REDACTED, configure_logging
from lingpaw.schemas.turn_directive import TurnDirective

FAKE_SECRET = "sk-test-lingpaw-secret-9876543210"

VALID_DIRECTIVE: dict[str, Any] = {
    "target_units": ["Jinx", "Vi"],
    "gold_floor": 30,
    "target_level": 6,
    "board_plan": [
        {"unit": "Garen", "row": 0, "col": 2},
        {"unit": "Jinx", "row": 3, "col": 0},
    ],
    "item_plan": [
        {"item": "Giant Slayer", "unit": "Jinx", "priority": 1},
    ],
    "pet_comment": "Hold 30 gold and look for Jinx pair.",
}

VALID_DIRECTIVE_JSON = json.dumps(VALID_DIRECTIVE, ensure_ascii=False)


def _make_settings(
    *,
    base_url: str = "https://gateway.local/v1/",
    api_key: str | None = FAKE_SECRET,
) -> LingPawSettings:
    return LingPawSettings(
        _env_file=None,  # type: ignore[call-arg]
        llm_base_url=base_url,
        llm_api_key=SecretStr(api_key) if api_key is not None else None,
        fast_model="deepseek-v4.1-flash",
    )


def _sse_body(events: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def test_build_url_and_credentials_validation() -> None:
    assert (
        build_chat_completions_url("https://api.example.com/v1/")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        build_chat_completions_url("https://api.example.com/v1")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        build_chat_completions_url("https://api.example.com/v1/chat/completions/")
        == "https://api.example.com/v1/chat/completions"
    )
    with pytest.raises(GatewayConfigError):
        build_chat_completions_url("   ")

    missing_both = _make_settings(base_url="", api_key=None)
    with pytest.raises(GatewayConfigError, match="LLM_BASE_URL, LLM_API_KEY"):
        require_gateway_credentials(missing_both)

    missing_key = _make_settings(base_url="https://api.example.com/v1", api_key=None)
    with pytest.raises(GatewayConfigError, match="LLM_API_KEY"):
        require_gateway_credentials(missing_key)


def test_cli_fails_fast_when_credentials_missing(capsys: pytest.CaptureFixture[str]) -> None:
    missing = _make_settings(base_url="", api_key=None)
    rc = main(["compat"], settings=missing)
    assert rc == 2
    err = capsys.readouterr().err
    assert "LLM_BASE_URL" in err
    assert "LLM_API_KEY" in err


def test_percentile_and_latency_summary() -> None:
    assert percentile([], 50.0) is None
    assert percentile([12.5], 99.0) == 12.5
    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert percentile(values, 0.0) == 10.0
    assert percentile(values, 50.0) == 30.0
    assert percentile(values, 95.0) == pytest.approx(48.0)
    assert percentile(values, 100.0) == 50.0

    summary = summarize_latencies(values)
    assert summary["count"] == 5
    assert summary["min_ms"] == 10.0
    assert summary["p50_ms"] == 30.0
    assert summary["p95_ms"] == 48.0
    assert summary["max_ms"] == 50.0
    assert summary["mean_ms"] == 30.0

    empty = summarize_latencies([])
    assert empty["count"] == 0
    assert empty["p50_ms"] is None


async def test_compat_probe_matrix_and_payload_structures(tmp_path: Path) -> None:
    recorded_payloads: list[dict[str, Any]] = []
    recorded_urls: list[str] = []
    expected_tool_name = TurnDirective.openai_tool_definition()["function"]["name"]

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_urls.append(str(request.url))
        assert request.headers["Authorization"] == f"Bearer {FAKE_SECRET}"
        payload = json.loads(request.content.decode("utf-8"))
        recorded_payloads.append(payload)

        usage = {
            "prompt_tokens": 120,
            "completion_tokens": 60,
            "total_tokens": 180,
            "prompt_tokens_details": {"cached_tokens": 40},
        }

        if "tools" in payload:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": expected_tool_name,
                                            "arguments": VALID_DIRECTIVE_JSON,
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": usage,
                },
            )

        thinking = payload.get("thinking")
        message: dict[str, Any] = {"role": "assistant", "content": VALID_DIRECTIVE_JSON}
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            message["reasoning_content"] = "Evaluating econ floor vs rolling at 3-2."

        return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})

    custom_png = tmp_path / "sample.png"
    custom_png.write_bytes(b"\x89PNG\r\n\x1a\nmockpngbytes")

    settings = _make_settings()
    report = await run_compat_probe(
        settings,
        calls_per_capability=5,
        image_path=custom_png,
        transport=httpx.MockTransport(handler),
    )

    assert report["total_calls"] == 20
    assert len(recorded_payloads) == 20
    assert all(u == "https://gateway.local/v1/chat/completions" for u in recorded_urls)

    # Verify image_url payload structure (calls 5..9)
    image_payload = recorded_payloads[5]
    user_content = image_payload["messages"][1]["content"]
    assert isinstance(user_content, list)
    img_part = user_content[1]
    assert img_part["type"] == "image_url"
    expected_b64 = base64.b64encode(custom_png.read_bytes()).decode("ascii")
    assert img_part["image_url"]["url"] == f"data:image/png;base64,{expected_b64}"

    # Verify tool_calls payload structure (calls 10..14)
    tool_payload = recorded_payloads[10]
    assert tool_payload["tools"][0]["function"]["name"] == expected_tool_name
    assert tool_payload["tool_choice"]["function"]["name"] == expected_tool_name

    # Verify thinking toggle payloads (calls 15..16 thinking disabled, 17..18 reasoning_effort=none,
    # 19 enabled)
    assert recorded_payloads[15]["thinking"] == {"type": "disabled"}
    assert recorded_payloads[17]["reasoning_effort"] == "none"
    assert recorded_payloads[19]["thinking"] == {"type": "enabled"}

    caps = report["capabilities"]
    assert caps["text_json"]["schema_pass_rate"] == 1.0
    assert caps["image_url"]["schema_pass_rate"] == 1.0
    assert caps["image_url"]["image_meta"]["source"] == "file"
    assert caps["tool_calls"]["schema_pass_rate"] == 1.0
    assert caps["thinking_toggle"]["parameter_accepted"] is True
    assert caps["thinking_toggle"]["disabled"]["reasoning_content_count"] == 0
    assert caps["thinking_toggle"]["reasoning_effort_none"]["reasoning_content_count"] == 0
    assert caps["thinking_toggle"]["enabled"]["reasoning_content_count"] == 1
    assert caps["thinking_toggle"]["disabled_suppresses_reasoning"] is True
    assert caps["thinking_toggle"]["reasoning_effort_none_suppresses_reasoning"] is True
    assert report["recommendations"]["image_url_supported"] is True
    assert report["recommendations"]["tool_calls_supported"] is True
    assert report["recommendations"]["thinking_disabled"] is True
    assert report["recommendations"]["thinking_disable_param"] == "thinking"


async def test_compat_probe_synthetic_image_and_error_handling() -> None:
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        payload = json.loads(request.content.decode("utf-8"))
        # Fail image_url with HTTP 400 and fail tool_calls with invalid schema (extra field)
        user_content = payload["messages"][1]["content"]
        if isinstance(user_content, list):
            assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            return httpx.Response(400, text="image_url not supported by upstream")
        if "tools" in payload:
            bad = {**VALID_DIRECTIVE, "unexpected_key": True}
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_bad",
                                        "type": "function",
                                        "function": {
                                            "name": "emit_turn_directive",
                                            "arguments": json.dumps(bad),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": VALID_DIRECTIVE_JSON}}]},
        )

    report = await run_compat_probe(
        _make_settings(),
        calls_per_capability=2,
        image_path=None,
        transport=httpx.MockTransport(handler),
    )

    assert report["total_calls"] == 8
    caps = report["capabilities"]
    assert caps["image_url"]["image_meta"]["source"] == "synthetic"
    assert caps["image_url"]["supported"] is False
    assert caps["image_url"]["failure_breakdown"] == {"http_400": 2}
    assert caps["tool_calls"]["supported"] is False
    assert caps["tool_calls"]["failure_breakdown"] == {"schema_validation_error": 2}
    assert report["recommendations"]["structured_mode"] == "json_mode"


async def test_stress_probe_sse_streaming_ttft_usage_and_fallback() -> None:
    seen_stream_options: list[bool] = []
    half = len(VALID_DIRECTIVE_JSON) // 2
    part1, part2 = VALID_DIRECTIVE_JSON[:half], VALID_DIRECTIVE_JSON[half:]

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        has_opts = "stream_options" in payload
        seen_stream_options.append(has_opts)
        assert payload["stream"] is True
        assert payload["thinking"] == {"type": "disabled"}

        # First call rejects stream_options to verify graceful fallback
        if has_opts:
            return httpx.Response(400, text="Unsupported parameter: stream_options.include_usage")

        events = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": part1}}]},
            {"choices": [{"delta": {"content": part2}}]},
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 80,
                    "total_tokens": 280,
                    "prompt_cache_hit_tokens": 150,
                },
            },
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(events),
        )

    report = await run_stress_probe(
        _make_settings(),
        count=4,
        concurrency=2,
        stream=True,
        mode="json_mode",
        thinking_disabled=True,
        transport=httpx.MockTransport(handler),
    )

    # First call tried stream_options=True (rejected), retried False, next 3 calls used False
    assert seen_stream_options == [True, False, False, False, False]
    assert report["config"]["stream_options_fallback_triggered"] is True
    assert report["config"]["stream_options_used"] is False
    assert report["completed_calls"] == 4
    assert report["http_success_rate"] == 1.0
    assert report["schema_pass_rate"] == 1.0
    assert report["ttft_ms"]["count"] == 4
    assert report["ttft_ms"]["min_ms"] is not None
    assert report["total_latency_ms"]["count"] == 4
    assert report["total_latency_ms"]["min_ms"] >= report["ttft_ms"]["min_ms"]
    assert report["usage"]["prompt_tokens_total"] == 800
    assert report["usage"]["completion_tokens_total"] == 320
    assert report["usage"]["cached_tokens_total"] == 600
    assert report["usage"]["cached_tokens_avg"] == 150.0


async def test_stress_probe_streaming_tool_calls_mode() -> None:
    mid = len(VALID_DIRECTIVE_JSON) // 2
    chunk_a, chunk_b = VALID_DIRECTIVE_JSON[:mid], VALID_DIRECTIVE_JSON[mid:]

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert "tools" in payload
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}

        events = [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_stream",
                                    "type": "function",
                                    "function": {
                                        "name": "emit_turn_directive",
                                        "arguments": chunk_a,
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 1,
                                    "function": {"arguments": '{"ignored": "second_call"}'},
                                },
                                {
                                    "index": 0,
                                    "function": {"arguments": chunk_b},
                                },
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 150,
                    "completion_tokens": 50,
                    "total_tokens": 200,
                    "prompt_tokens_details": {"cached_tokens": 75},
                },
            },
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(events),
        )

    report = await run_stress_probe(
        _make_settings(),
        count=3,
        concurrency=1,
        stream=True,
        mode="tool_calls",
        thinking_disabled=False,
        transport=httpx.MockTransport(handler),
    )

    assert report["completed_calls"] == 3
    assert report["schema_pass_rate"] == 1.0
    assert report["ttft_ms"]["count"] == 3
    assert report["usage"]["cached_tokens_total"] == 225


async def test_stress_probe_non_streaming_fenced_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert "stream" not in payload
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": f"```json\n{VALID_DIRECTIVE_JSON}\n```",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 45, "total_tokens": 145},
            },
        )

    report = await run_stress_probe(
        _make_settings(),
        count=2,
        concurrency=1,
        stream=False,
        mode="json_mode",
        transport=httpx.MockTransport(handler),
    )

    assert report["completed_calls"] == 2
    assert report["schema_pass_rate"] == 1.0
    assert report["ttft_ms"]["count"] == 0
    assert report["total_latency_ms"]["count"] == 2
    assert report["usage"]["prompt_tokens_total"] == 200


async def test_secret_redaction_in_reports_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _make_settings()
    configure_logging(settings, level="DEBUG")

    def handler(request: httpx.Request) -> httpx.Response:
        # Simulate an adversarial/verbose upstream echoing the Bearer token in an error body
        return httpx.Response(
            401,
            text=f"Unauthorized for Authorization: Bearer {FAKE_SECRET} (api_key={FAKE_SECRET})",
        )

    with caplog.at_level(logging.DEBUG):
        report = await run_stress_probe(
            settings,
            count=2,
            concurrency=1,
            stream=True,
            transport=httpx.MockTransport(handler),
        )
        logging.getLogger("lingpaw.llm.gateway_probe").warning(
            "Probe failed with key=%s", FAKE_SECRET
        )

    out_file = tmp_path / "stress_redacted.json"
    _write_sanitized_json(report, out_file, settings.secret_values())
    written = out_file.read_text(encoding="utf-8")

    assert FAKE_SECRET not in written
    assert FAKE_SECRET not in json.dumps(report)
    assert REDACTED in written
    assert FAKE_SECRET not in caplog.text


def test_relative_output_and_input_path_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_repo = tmp_path / "repo"
    subdir = fake_repo / "packages" / "brain"
    captures = fake_repo / "captures" / "m0a"
    subdir.mkdir(parents=True)
    captures.mkdir(parents=True)
    sample_png = captures / "lobby.png"
    sample_png.write_bytes(b"\x89PNG\r\n\x1a\nrepo-root-sample")

    monkeypatch.setattr(gateway_probe, "REPO_ROOT", fake_repo)
    monkeypatch.chdir(subdir)

    # Relative --out resolves under REPO_ROOT, not CWD (packages/brain)
    resolved_out = _resolve_output_path(Path("captures/m0a/gateway_compat.json"))
    assert resolved_out == (fake_repo / "captures/m0a/gateway_compat.json").resolve()

    # Absolute --out stays untouched
    abs_out = tmp_path / "custom.json"
    assert _resolve_output_path(abs_out) == abs_out

    # Relative --image falls back to REPO_ROOT when missing from CWD
    rel_img = Path("captures/m0a/lobby.png")
    assert _resolve_input_path(rel_img) == sample_png.resolve()
    b64, meta = load_probe_image_base64(rel_img)
    assert meta["source"] == "file"
    assert meta["filename"] == "lobby.png"
    assert base64.b64decode(b64) == b"\x89PNG\r\n\x1a\nrepo-root-sample"

    # Relative --image prefers CWD file when present
    local_img = subdir / "local.png"
    local_img.write_bytes(b"\x89PNG\r\n\x1a\nlocal-sample")
    assert _resolve_input_path(Path("local.png")) == Path("local.png")


async def test_compat_detects_reasoning_effort_none_when_thinking_ignored() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        # Simulate OpenAI-compatible gateway that ignores `thinking` but obeys `reasoning_effort`
        msg: dict[str, Any] = {"role": "assistant", "content": VALID_DIRECTIVE_JSON}
        if payload.get("reasoning_effort") != "none":
            msg["reasoning_content"] = "Default reasoning trace when reasoning_effort != none."
        if "tools" in payload:
            msg = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "emit_turn_directive",
                            "arguments": VALID_DIRECTIVE_JSON,
                        },
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    report = await run_compat_probe(
        _make_settings(),
        calls_per_capability=3,
        transport=httpx.MockTransport(handler),
    )

    tt = report["capabilities"]["thinking_toggle"]
    assert tt["disabled_suppresses_reasoning"] is False
    assert tt["reasoning_effort_none_suppresses_reasoning"] is True
    assert report["recommendations"]["thinking_disable_param"] == "reasoning_effort"

    seen_effort: list[str | None] = []

    def stress_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_effort.append(payload.get("reasoning_effort"))
        assert "thinking" not in payload
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body([{"choices": [{"delta": {"content": VALID_DIRECTIVE_JSON}}]}]),
        )

    stress = await run_stress_probe(
        _make_settings(),
        count=2,
        stream=True,
        thinking_disabled=True,
        thinking_param="reasoning_effort",
        transport=httpx.MockTransport(stress_handler),
    )
    assert seen_effort == ["none", "none"]
    assert stress["config"]["thinking_param"] == "reasoning_effort"
    assert stress["schema_pass_rate"] == 1.0
