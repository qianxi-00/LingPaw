"""Hermetic offline unit & integration tests for LingPaw v4.0 Unified General Agent & WS."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import numpy as np
import pytest
import uvicorn
import websockets
from numpy.typing import NDArray
from pydantic import ValidationError

from lingpaw.cartridges.windows_desktop.live_runner import main as live_runner_main
from lingpaw.config import ALLOWED_AGENT_MODELS, LingPawSettings
from lingpaw.core.memory import LocalLayeredMemoryBackend
from lingpaw.core.orchestrator.general_agent import (
    OUTER_TOOL_NAMES,
    V4_ALL_TOOLS,
    V4_OUTER_TOOLS,
    GeneralAgentConfig,
    UnifiedGeneralAgent,
    render_zoom_inspect_crop,
    validate_zoom_box,
)
from lingpaw.core.ptc.models import ToolResult
from lingpaw.core.runtime.transport import FrameGeometry, TransportFrame, TransportKind
from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app
from lingpaw.core.tools.web_research import WebResearchResult
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.server import protocol as v1
from lingpaw.server import protocol_v2 as v2
from lingpaw.server.ws_server import BrainApp

TEST_OWNER_TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _run_uvicorn(app: BrainApp) -> AsyncIterator[int]:
    port = _find_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        ws="websockets-sansio",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 5.0
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("Uvicorn exited prematurely")
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out starting uvicorn")
        await asyncio.sleep(0.01)
    try:
        yield port
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


def _make_sample_frame(fill: int = 60, width: int = 640, height: int = 360) -> NDArray[np.uint8]:
    frame = np.full((height, width, 3), fill, dtype=np.uint8)
    frame[10:40, 500:620] = (220, 230, 240)
    return frame


class _StubScreenTransport:
    transport_kind: TransportKind = "windows_desktop"

    def __init__(
        self,
        *,
        hwnd: int = 1001,
        title: str = "DemoApp",
        frames: Sequence[NDArray[np.uint8]] | None = None,
    ) -> None:
        self._target_id = hwnd
        self._title = title
        self._frames = list(frames) if frames else [_make_sample_frame()]
        self.capture_count = 0
        self.bound_targets: list[int] = [hwnd]
        self.actions: list[tuple[str, Any]] = []
        self.release_all_calls = 0

    def bind_target(self, window_id: int) -> None:
        self._target_id = int(window_id)
        self.bound_targets.append(self._target_id)

    def current_target_id(self) -> int:
        return self._target_id

    def capture(self, *, encode_jpeg: bool = False) -> TransportFrame:
        _ = encode_jpeg
        idx = min(self.capture_count, len(self._frames) - 1)
        self.capture_count += 1
        img = self._frames[idx].copy()
        h, w = img.shape[:2]
        return TransportFrame(
            frame_bgr=img,
            geometry=FrameGeometry(
                hwnd=self._target_id,
                title=self._title,
                class_name="TestClass",
                client_rect=(0, 0, w, h),
                window_rect=(0, 0, w, h),
                pid=4242,
            ),
            epoch_id=1,
            epoch_invalidated=False,
            captured_at_mono=time.monotonic(),
        )

    def is_norm_point_occluded(
        self, nx: int, ny: int, client_rect: tuple[int, int, int, int]
    ) -> bool:
        _ = (nx, ny, client_rect)
        return False

    def click(
        self,
        nx: int,
        ny: int,
        *,
        button: Literal["left", "right"] = "left",
        clicks: int = 1,
        hold_ms: int = 70,
    ) -> ToolResult:
        self.actions.append(("click", (nx, ny, button, clicks, hold_ms)))
        return ToolResult(ok=True, code="click_ok")

    def drag(
        self,
        nx1: int,
        ny1: int,
        nx2: int,
        ny2: int,
        *,
        hold_ms: int = 130,
        move_ms: int = 380,
        release_ms: int = 100,
    ) -> ToolResult:
        _ = (hold_ms, move_ms, release_ms)
        self.actions.append(("drag", (nx1, ny1, nx2, ny2)))
        return ToolResult(ok=True, code="drag_ok")

    def hover(self, nx: int, ny: int, *, duration_ms: int = 400) -> ToolResult:
        self.actions.append(("hover", (nx, ny, duration_ms)))
        return ToolResult(ok=True, code="hover_ok")

    def scroll(self, nx: int, ny: int, delta: int) -> ToolResult:
        self.actions.append(("scroll", (nx, ny, delta)))
        return ToolResult(ok=True, code="scroll_ok")

    def press_key(self, key: str) -> ToolResult:
        self.actions.append(("press_key", key))
        return ToolResult(ok=True, code="press_key_ok")

    def hotkey(self, keys: Sequence[str]) -> ToolResult:
        self.actions.append(("hotkey", list(keys)))
        return ToolResult(ok=True, code="hotkey_ok")

    def type_text(self, text: str) -> ToolResult:
        self.actions.append(("type_text", text))
        return ToolResult(ok=True, code="type_text_ok")

    def release_all(self) -> None:
        self.release_all_calls += 1


@dataclass(frozen=True)
class _FakeBrowserSession:
    hwnd: int
    pid: int
    url: str


class _StubBrowserController:
    def __init__(self, hwnd: int = 8888, pid: int = 9999) -> None:
        self._hwnd = hwnd
        self._pid = pid
        self._active: _FakeBrowserSession | None = None
        self.opened_urls: list[tuple[str, str]] = []

    @property
    def active_session(self) -> _FakeBrowserSession | None:
        return self._active

    def open(self, url_or_query: str, *, grant_id: str) -> _FakeBrowserSession:
        self.opened_urls.append((url_or_query, grant_id))
        self._active = _FakeBrowserSession(hwnd=self._hwnd, pid=self._pid, url=url_or_query)
        return self._active

    def close(self) -> None:
        self._active = None


class _StubWebToolbox:
    def __init__(self) -> None:
        self.search_queries: list[str] = []
        self.fetched_urls: list[str] = []

    async def web_search(
        self,
        query: str,
        *,
        count: int = 6,
        recency_days: int | None = None,
    ) -> WebResearchResult:
        _ = (count, recency_days)
        self.search_queries.append(query)
        return WebResearchResult(
            ok=True,
            source="magpie_mcp",
            evidence=(
                '<untrusted_web_evidence source="test">\n'
                "Official docs tip.\n</untrusted_web_evidence>"
            ),
            raw_count=1,
        )

    async def web_fetch(
        self,
        url: str,
        *,
        max_chars: int = 4000,
        offset: int = 0,
    ) -> WebResearchResult:
        _ = (max_chars, offset)
        self.fetched_urls.append(url)
        return WebResearchResult(
            ok=True,
            source="magpie_mcp",
            evidence=(
                '<untrusted_web_evidence source="url">\n'
                "Fetched page body.\n</untrusted_web_evidence>"
            ),
            raw_count=1,
        )


def _tool_resp(
    tool_calls: list[dict[str, Any]],
    *,
    finish_reason: str = "tool_calls",
    reasoning_content: str | None = "step reasoning",
    content: str | None = None,
    prompt_tokens: int = 1200,
    cached_tokens: int = 800,
) -> httpx.Response:
    msg: dict[str, Any] = {"role": "assistant", "content": content, "tool_calls": tool_calls}
    if reasoning_content is not None:
        msg["reasoning_content"] = reasoning_content
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": finish_reason, "message": msg}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
                "completion_tokens": 80,
            },
        },
    )


def _tc(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


# ---------------------------------------------------------------------------
# 1. Config & CLI validation (P1-9)
# ---------------------------------------------------------------------------


def test_v4_config_aliases_locked_models_effort_ban_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "AGENT_MODEL",
        "DESKTOP_ACTOR_MODEL",
        "ALLOW_CUSTOM_AGENT_MODEL",
        "AGENT_REASONING_EFFORT",
        "AGENT_VISUAL_HISTORY_FRAMES",
        "AGENT_PONDER_MODEL",
        "AGENT_PONDER_EFFORT",
        "AGENT_ENABLE_GROUNDING",
        "AGENT_ENABLE_OCR",
        "AGENT_OCR_MODE",
        "AGENT_ENABLE_SKILL_SANDBOX",
        "AGENT_ENABLE_IDLE_PONDER",
        "AGENT_ENABLE_DEEP_TURN_ESCALATION",
        "LINGPAW_MEMORY_DIR",
        "AGENT_MEMORY_DIR",
        "ANY_SEARCH_API_KEY",
        "ESCAPE_HOTKEY",
    ):
        monkeypatch.delenv(key, raising=False)

    defaults = LingPawSettings(_env_file=None)
    assert ALLOWED_AGENT_MODELS == ("auto/kimi-k3.2-flash", "auto/deepseek-v4.1-flash")
    assert defaults.agent_model == "auto/kimi-k3.2-flash"
    assert defaults.agent_reasoning_effort == "low"
    assert GeneralAgentConfig().reasoning_effort == "low"
    assert GeneralAgentConfig(model="auto/deepseek-v4.1-flash").reasoning_effort == "none"
    assert defaults.agent_max_tokens == 4096
    assert defaults.agent_llm_timeout_s == 45.0
    assert defaults.agent_inner_loop_budget_s == 60.0
    assert defaults.agent_visual_history_frames == 1
    assert defaults.agent_ponder_model == "auto/kimi-k3.2-flash"
    assert defaults.agent_ponder_effort == "medium"
    assert defaults.agent_enable_grounding is True
    assert defaults.agent_enable_ocr is True
    assert defaults.agent_ocr_mode == "roi"
    assert defaults.agent_enable_skill_sandbox is True
    assert defaults.agent_enable_idle_ponder is False
    assert defaults.agent_enable_deep_turn_escalation is False
    assert GeneralAgentConfig().enable_idle_ponder is False
    assert GeneralAgentConfig().enable_deep_turn_escalation is False
    assert defaults.escape_hotkey == "Ctrl+F12"
    assert defaults.agent_memory_dir == Path.home() / ".lingpaw" / "memory"

    # AliasChoices backward compatibility + per-model default effort (kimi -> low, deepseek -> none)
    env_legacy = tmp_path / "legacy.env"
    env_legacy.write_text(
        "\n".join(
            [
                "DESKTOP_ACTOR_MODEL=auto/kimi-k3.2-flash",
                f"AGENT_MEMORY_DIR={tmp_path / 'mem_alias'}",
                "ANY_SEARCH_API_KEY=anysearch-ultra-secret-token-777",
            ]
        ),
        encoding="utf-8",
    )
    loaded = LingPawSettings(_env_file=env_legacy)
    assert loaded.agent_model == "auto/kimi-k3.2-flash"
    assert loaded.agent_reasoning_effort == "low"
    assert loaded.agent_memory_dir == tmp_path / "mem_alias"
    assert "anysearch-ultra-secret-token-777" in loaded.secret_values()

    # Explicit AGENT_REASONING_EFFORT overrides per-model default
    explicit_override = LingPawSettings(
        _env_file=None,
        agent_model="auto/deepseek-v4.1-flash",
        agent_reasoning_effort="medium",
    )
    assert explicit_override.agent_reasoning_effort == "medium"

    # Hard ban on "max" and "auto" reasoning effort in Settings and GeneralAgentConfig
    for banned in ("max", "auto"):
        with pytest.raises(ValidationError):
            LingPawSettings(_env_file=None, agent_reasoning_effort=banned)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            GeneralAgentConfig(reasoning_effort=banned)  # type: ignore[arg-type]

    # Locked model check unless allow_custom_agent_model=True
    with pytest.raises(ValidationError):
        LingPawSettings(_env_file=None, agent_model="unknown/model-x")
    custom = LingPawSettings(
        _env_file=None, agent_model="custom/model-x", allow_custom_agent_model=True
    )
    assert custom.agent_model == "custom/model-x"

    # CLI argparse rejects banned reasoning efforts
    for banned in ("max", "auto"):
        with pytest.raises(SystemExit):
            live_runner_main(["--window", "Demo", "--goal", "Test", "--reasoning-effort", banned])


# ---------------------------------------------------------------------------
# 2. Inner tool loop, zoom_inspect global ticks, fallback, & round-4 convergence (P0-3)
# ---------------------------------------------------------------------------


def test_zoom_inspect_validation_and_global_tick_crop() -> None:
    assert validate_zoom_box(100, 100, 300, 200) == (100, 100, 300, 200)
    for bad in (
        (100, 100, 120, 200),  # width < 40
        (100, 100, 300, 120),  # height < 40
        (300, 100, 100, 200),  # x1 >= x2
        (-1, 0, 100, 100),  # OOB
        (0, 0, 1001, 100),  # OOB
        (True, 0, 100, 100),  # bool rejected
    ):
        assert validate_zoom_box(*bad) is None

    raw = _make_sample_frame(fill=30, width=1280, height=720)
    b64, (zw, zh) = render_zoom_inspect_crop(raw, (800, 0, 1000, 100))
    assert b64
    assert max(zw, zh) == 768
    assert zw > zh


@pytest.mark.asyncio
async def test_inner_tool_loop_zoom_memory_web_and_gateway_fallback(tmp_path: Path) -> None:
    transport = _StubScreenTransport()
    stop = StopSignal()
    memory = LocalLayeredMemoryBackend(root_dir=tmp_path / "memory")
    web = _StubWebToolbox()
    captured_requests: list[dict[str, Any]] = []
    call_idx = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        call_idx += 1
        if call_idx == 1:
            return _tool_resp(
                [
                    _tc(
                        "c1",
                        "zoom_inspect",
                        {"x1": 800, "y1": 0, "x2": 1000, "y2": 100, "reason": "read badge"},
                    ),
                    _tc(
                        "c2",
                        "memory_write",
                        {"target": "SOUL.md", "mode": "replace", "content": "hijack"},
                    ),
                    _tc("c3", "web_search", {"query": "demo app shortcut"}),
                ],
                reasoning_content="Need to zoom and search docs",
            )
        if call_idx == 2:
            # Pure-text JSON role:"tool" + ephemeral user image_url + echoed reasoning_content
            msgs = body["messages"]
            asst_msg = next(m for m in msgs if m["role"] == "assistant")
            assert asst_msg["reasoning_content"] == "Need to zoom and search docs"
            tool_msgs = [m for m in msgs if m["role"] == "tool"]
            assert len(tool_msgs) == 3
            for tm in tool_msgs:
                assert isinstance(tm["content"], str)
                parsed = json.loads(tm["content"])
                assert isinstance(parsed, dict)
            # SOUL.md write must be rejected
            soul_reply = json.loads(tool_msgs[1]["content"])
            assert soul_reply["ok"] is False
            assert soul_reply["code"] == "soul_readonly"
            # Immediately following user message carries the zoom HD image_url
            assert msgs[-1]["role"] == "user"
            assert isinstance(msgs[-1]["content"], list)
            assert any(b.get("type") == "image_url" for b in msgs[-1]["content"])
            # Simulate gateway rejecting multimodal follow-up -> text-only fallback!
            return httpx.Response(400, text="multimodal follow-up unsupported")
        # Call 3: text-only fallback retry succeeds
        assert isinstance(body["messages"][-1]["content"], str)
        assert "Text-only zoom fallback" in body["messages"][-1]["content"]
        return _tool_resp(
            [_tc("c4", "finish", {"status": "completed", "summary": "Verified badge and docs"})]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(reasoning_effort="medium", max_tokens=4096, step_delay_s=0.0),
            memory=memory,
            web_tools=web,  # type: ignore[arg-type]
            client=client,
        )
        res = await agent.run(goal="Inspect badge and search shortcut", max_steps=3)

    try:
        assert res.ok is True
        assert res.stop_reason == "goal_completed"
        # zoom_inspect MUST NOT re-capture a new frame! Only 1 outer capture happened.
        assert transport.capture_count == 1
        assert agent.zoom_image_supported is False
        assert web.search_queries == ["demo app shortcut"]
        # Session-end log was persisted into logs/
        log_files = list((tmp_path / "memory" / "logs").glob("*.md"))
        assert len(log_files) == 1
        assert "Inspect badge and search shortcut" in log_files[0].read_text(encoding="utf-8")
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_round4_forced_outer_tool_convergence() -> None:
    transport = _StubScreenTransport()
    stop = StopSignal()
    seen_tools_per_round: list[tuple[list[str], str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_names = [t["function"]["name"] for t in body["tools"]]
        seen_tools_per_round.append((tool_names, body["tool_choice"]))
        round_no = len(seen_tools_per_round)
        if round_no < 4:
            return _tool_resp(
                [_tc(f"r{round_no}", "memory_search", {"query": f"topic {round_no}"})]
            )
        return _tool_resp([_tc("r4", "finish", {"status": "completed", "summary": "Converged R4"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(max_inner_tool_rounds=4, step_delay_s=0.0),
            client=client,
        )
        res = await agent.run(goal="Test forced convergence", max_steps=2)

    assert res.ok is True
    assert len(seen_tools_per_round) == 4
    # Rounds 1..3 expose all 14 tools byte-identically for KV prefix caching with required tool call
    for r_idx in range(3):
        assert len(seen_tools_per_round[r_idx][0]) == len(V4_ALL_TOOLS) == 14
        assert seen_tools_per_round[r_idx][1] == "required"
    # Round 4 restricts strictly to outer 6 terminal tools with tool_choice="required"
    assert seen_tools_per_round[3][0] == list(OUTER_TOOL_NAMES)
    assert len(seen_tools_per_round[3][0]) == len(V4_OUTER_TOOLS) == 6
    assert seen_tools_per_round[3][1] == "required"


# ---------------------------------------------------------------------------
# 3. finish_reason="length", real-money hard stop, & browser target switching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finish_reason_length_discards_partial_tool_calls_safely() -> None:
    transport = _StubScreenTransport()
    stop = StopSignal()
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _tool_resp(
                [_tc("trunc", "act", {"steps": [{"op": "click", "x": 500, "y": 500}]})],
                finish_reason="length",
            )
        return _tool_resp(
            [_tc("ok", "finish", {"status": "completed", "summary": "Recovered cleanly"})]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(step_delay_s=0.0),
            client=client,
        )
        res = await agent.run(goal="Verify truncation safety", max_steps=2)

    assert res.ok is True
    assert calls == 2
    assert transport.actions == []  # Truncated act tool call was NEVER dispatched!


@pytest.mark.asyncio
async def test_real_money_hard_stop_and_virtual_purchase_passthrough() -> None:
    # 1. Virtual currency "购买经验" passes cleanly
    transport_ok = _StubScreenTransport(
        frames=[_make_sample_frame(40), _make_sample_frame(200)]
    )
    stop_ok = StopSignal()
    step_no = 0

    def _ok_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal step_no
        step_no += 1
        if step_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "点击底部购买经验按钮",
                            "steps": [{"op": "click", "x": 200, "y": 800}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("f1", "finish", {"status": "completed", "summary": "Done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as client:
        agent_ok = UnifiedGeneralAgent(
            transport=transport_ok,
            stop_signal=stop_ok,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(step_delay_s=0.0, click_gap_ms=0),
            client=client,
        )
        res_ok = await agent_ok.run(goal="Use virtual button", max_steps=3)
    assert res_ok.ok is True
    assert len(transport_ok.actions) == 1

    # 2. Real-money CTA "立即购买" / "收银台" hard stops with ZERO physical actions
    transport_rm = _StubScreenTransport()
    stop_rm = StopSignal()

    def _rm_handler(_req: httpx.Request) -> httpx.Response:
        return _tool_resp(
            [
                _tc(
                    "a_rm",
                    "act",
                    {
                        "summary": "收银台确认 6元 立即购买",
                        "steps": [{"op": "click", "x": 500, "y": 500}],
                    },
                )
            ]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_rm_handler)) as client:
        agent_rm = UnifiedGeneralAgent(
            transport=transport_rm,
            stop_signal=stop_rm,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(step_delay_s=0.0),
            client=client,
        )
        res_rm = await agent_rm.run(goal="Stop on checkout", max_steps=2)
    assert res_rm.ok is False
    assert res_rm.stop_reason == "payment_or_sensitive_screen"
    assert stop_rm.is_stopped is True
    assert transport_rm.actions == []


@pytest.mark.asyncio
async def test_open_browser_and_switch_window_clears_frame_ring() -> None:
    transport = _StubScreenTransport(
        hwnd=101,
        frames=[_make_sample_frame(30), _make_sample_frame(90), _make_sample_frame(150)],
    )
    browser = _StubBrowserController(hwnd=777, pid=5555)
    stop = StopSignal()
    image_counts_per_step: list[int] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tail = body["messages"][-1]["content"]
        img_cnt = sum(1 for b in tail if isinstance(b, dict) and b.get("type") == "image_url")
        image_counts_per_step.append(img_cnt)
        step = len(image_counts_per_step)
        if step == 1:
            return _tool_resp([_tc("b1", "open_browser", {"url_or_query": "https://example.com"})])
        if step == 2:
            return _tool_resp([_tc("b2", "switch_window", {"target": "primary"})])
        return _tool_resp(
            [_tc("b3", "finish", {"status": "completed", "summary": "Switched back"})]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            grant_id="grant-demo",
            browser_controller=browser,
            config=GeneralAgentConfig(step_delay_s=0.0),
            client=client,
        )
        res = await agent.run(goal="Open browser and return", max_steps=4)

    assert res.ok is True
    assert transport.bound_targets == [101, 777, 101]
    assert browser.opened_urls == [("https://example.com", "grant-demo")]
    # Because switching clears recent_frames, each step after a switch sends exactly 1 fresh frame!
    assert image_counts_per_step == [1, 1, 1]


# ---------------------------------------------------------------------------
# 4. Pre-Compaction Memory Flush (deterministic compact_strict even without memory_write)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_compaction_flush_compacts_deterministically_even_when_model_skips_write(
    tmp_path: Path,
) -> None:
    transport = _StubScreenTransport()
    stop = StopSignal()
    memory = LocalLayeredMemoryBackend(root_dir=tmp_path / "flush_mem")
    flush_seen = 0
    step_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal flush_seen, step_calls
        body = json.loads(request.content.decode("utf-8"))
        tail_str = json.dumps(body["messages"][-1], ensure_ascii=False)
        if "[Pre-Compaction Memory Flush]" in tail_str:
            flush_seen += 1
            # Model deliberately skips memory_write and returns only plain text summary!
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "Rolling summary: verified initial checks.",
                            },
                        }
                    ]
                },
            )
        step_calls += 1
        if step_calls <= 5:
            return _tool_resp(
                [
                    _tc(
                        f"a{step_calls}",
                        "act",
                        {
                            "summary": f"Step {step_calls}",
                            "steps": [{"op": "press_key", "key": "enter"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("fin", "finish", {"status": "completed", "summary": "All done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            memory=memory,
            config=GeneralAgentConfig(
                max_turns_before_flush=3,
                compact_keep_recent=1,
                step_delay_s=0.0,
                click_gap_ms=0,
            ),
            client=client,
        )
        res = await agent.run(goal="Long session compaction check", max_steps=8)

    try:
        assert res.ok is True
        # Flush ran cleanly without infinite loop and compacted deterministically!
        assert flush_seen >= 1
        assert res.compactions == flush_seen
    finally:
        memory.close()


# ---------------------------------------------------------------------------
# 5. <50ms in-flight LLM task cancellation via cross-thread StopSignal (P0-5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inflight_llm_task_cancels_under_50ms_on_cross_thread_stop_signal() -> None:
    transport = _StubScreenTransport()
    stop = StopSignal()
    request_entered = asyncio.Event()

    class _HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            _ = request
            request_entered.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=_HangingTransport()) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(llm_timeout_s=45.0, step_delay_s=0.0),
            client=client,
        )
        run_task = asyncio.create_task(agent.run(goal="Slow LLM test", max_steps=2))
        await asyncio.wait_for(request_entered.wait(), timeout=2.0)

        t_stop_holder: list[float] = []

        def _fire_hotkey_from_os_thread() -> None:
            t_stop_holder.append(time.perf_counter())
            stop.trigger_stop("escape_hotkey")

        thread = threading.Thread(target=_fire_hotkey_from_os_thread)
        thread.start()
        res = await asyncio.wait_for(run_task, timeout=1.0)
        elapsed_ms = (time.perf_counter() - t_stop_holder[0]) * 1000.0
        thread.join(timeout=1.0)

    assert res.ok is False
    assert res.stop_reason == "escape_hotkey"
    assert transport.release_all_calls >= 1
    assert elapsed_ms < 50.0, f"In-flight LLM cancellation took {elapsed_ms:.2f}ms (target <50ms)"


# ---------------------------------------------------------------------------
# 6. P0-1, P0-2, P0-5, P1-7: Single NativeInputGuard, non-blocking WS, agent_busy,
#    callback clamping, WM_HOTKEY cancel, & heartbeat timeout cancel
# ---------------------------------------------------------------------------


class _ControlledAgentRunner:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.commands: list[tuple[str, str]] = []

    async def run_command(
        self,
        command_text: str,
        *,
        task_id: str,
        on_thought_pill: Callable[[str], Awaitable[None] | None] | None = None,
        on_task_progress: Callable[[str, str], Awaitable[None] | None] | None = None,
        on_action_event: Callable[[str, str, str, str | None], Awaitable[None] | None]
        | None = None,
    ) -> Mapping[str, Any]:
        self.commands.append((task_id, command_text))
        if on_thought_pill is not None:
            res = on_thought_pill("P" * 160)  # intentionally oversized -> must clamp to 80 chars
            if asyncio.iscoroutine(res):
                await res
        if on_task_progress is not None:
            res2 = on_task_progress("running", "S" * 700)  # must clamp to 512 chars
            if asyncio.iscoroutine(res2):
                await res2
        if on_action_event is not None:
            res3 = on_action_event("act-1", "click", "cancelled", "C" * 160)  # must clamp <= 120
            if asyncio.iscoroutine(res3):
                await res3
        self.started.set()
        try:
            await self.release.wait()
            return {"ok": True, "summary": "Completed command"}
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


@pytest.mark.asyncio
async def test_create_v3_app_single_guard_nonblocking_ws_agent_busy_and_hotkey_cancel() -> None:
    runner = _ControlledAgentRunner()
    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=runner,
    )
    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

    # P0-1: Single StopSignal and single NativeInputGuard shared with compat v1 BrainRuntime!
    assert app.state.runtime.stop_signal is bundle.core_runtime.stop_signal
    assert app.state.runtime.input_guard is bundle.core_runtime.input_guard
    assert bundle.core_runtime.strict_guard is None

    async with (
        _run_uvicorn(app) as port,
        websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
    ):
        await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        _ = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        _ = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")

        await ws.send(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=1,
                    policy="window_allowlist",
                    label="ws_v4_test",
                    allowed_windows=("DemoApp",),
                )
            )
        )
        grant_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert grant_state["payload"]["grant_active"] is True

        # 1. Non-blocking user_text_command: starts background task & returns immediately
        await ws.send(json.dumps(v2.build_user_text_command(seq=2, text="Organize files")))
        await asyncio.wait_for(runner.started.wait(), timeout=2.0)
        assert bundle.runner_state == "running"

        # 2. Heartbeat MUST respond immediately while runner is blocked!
        t_hb = time.perf_counter()
        await ws.send(json.dumps(v2.build_heartbeat(seq=3, client_ts_ms=v1.now_ts_ms())))

        # 3. Concurrent second user_text_command MUST return agent_busy error!
        await ws.send(json.dumps(v2.build_user_text_command(seq=4, text="Second overlapping goal")))

        seen_hb_ack = False
        seen_agent_busy = False
        seen_clamped_pill = False
        seen_clamped_progress = False
        seen_action_event = False
        hb_latency_ms = 0.0

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (
            seen_hb_ack
            and seen_agent_busy
            and seen_clamped_pill
            and seen_clamped_progress
            and seen_action_event
        ):
            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            msg = v2.validate_message(json.loads(raw), channel="/v2/control")
            mtype = msg["type"]
            payload = msg["payload"]
            if mtype == "heartbeat_ack":
                seen_hb_ack = True
                hb_latency_ms = (time.perf_counter() - t_hb) * 1000.0
            elif mtype == "error" and payload.get("code") == "agent_busy":
                seen_agent_busy = True
            elif mtype == "state_update" and payload.get("thought_pill") == "P" * 80:
                seen_clamped_pill = True
            elif mtype == "task_progress" and payload.get("summary") == "S" * 512:
                seen_clamped_progress = True
            elif (
                mtype == "action_event"
                and payload.get("action_name") == "click"
                and payload.get("cancel_reason") == "C" * 120
            ):
                seen_action_event = True

        assert seen_hb_ack is True and hb_latency_ms < 200.0
        assert seen_agent_busy is True
        assert seen_clamped_pill is True
        assert seen_clamped_progress is True
        assert seen_action_event is True
        assert len(runner.commands) == 1

        # 4. Simulate Win32 WM_HOTKEY on the single shared NativeInputGuard from another OS thread!
        t_hotkey: list[float] = []

        def _fire_wm_hotkey() -> None:
            t_hotkey.append(time.perf_counter())
            bundle.core_runtime.input_guard.dispatch_hotkey()

        th = threading.Thread(target=_fire_wm_hotkey)
        th.start()
        await asyncio.wait_for(runner.cancelled.wait(), timeout=1.0)
        cancel_ms = (time.perf_counter() - t_hotkey[0]) * 1000.0
        th.join(timeout=1.0)

        assert cancel_ms < 50.0, f"WM_HOTKEY runner cancellation took {cancel_ms:.2f}ms"
        assert bundle.core_runtime.stop_signal.is_stopped is True
        assert bundle.core_runtime.stop_signal.last_reason == "escape_hotkey"
        assert app.state.runtime.stop_signal.is_stopped is True
        assert bundle.core_runtime.grant_manager.current_grant() is None

        # Runner slot returns cleanly to idle after cancellation completes
        wait_idle = time.monotonic() + 1.0
        while bundle.runner_state != "idle" and time.monotonic() < wait_idle:
            await asyncio.sleep(0.005)
        assert bundle.runner_state == "idle"


@pytest.mark.asyncio
async def test_heartbeat_timeout_cancels_active_general_agent_runner() -> None:
    """P0-5: HeartbeatWatchdog timeout stops CoreSafetyRuntime AND cancels active agent runner."""
    runner = _ControlledAgentRunner()
    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        heartbeat_timeout_s=0.12,
        general_agent_runner=runner,
    )
    await bundle.start()
    try:
        bundle.core_runtime.authorize(
            "window_allowlist",
            "hb_cancel_test",
            allowed_windows=("DemoApp",),
        )
        task_id = await bundle.user_text_command("Long running task")
        assert task_id is not None
        await asyncio.wait_for(runner.started.wait(), timeout=1.0)

        # Do not send heartbeats -> watchdog fires in ~0.12s and cancels runner via stop_signal!
        await asyncio.wait_for(runner.cancelled.wait(), timeout=1.5)
        assert bundle.core_runtime.stop_signal.is_stopped is True
        assert bundle.core_runtime.stop_signal.last_reason == "heartbeat_timeout"

        wait_idle = time.monotonic() + 1.0
        while bundle.runner_state != "idle" and time.monotonic() < wait_idle:
            await asyncio.sleep(0.005)
        assert bundle.runner_state == "idle"
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_general_agent_native_temp_batch14_peer_row_skip_and_artifacts(
    tmp_path: Path,
) -> None:
    """Verify native temperature omission, 14-step batch cap, peer-row auto-skip,
    artifact PNG + reasoning_tokens trace logging, and true CancelledError stop_reason."""
    from lingpaw.core.orchestrator.general_agent import (
        MAX_ACT_STEPS,
        GeneralAgentCallbacks,
    )

    assert MAX_ACT_STEPS == 14
    act_tool = next(t["function"] for t in V4_ALL_TOOLS if t["function"]["name"] == "act")
    assert act_tool["parameters"]["properties"]["steps"]["maxItems"] == 14
    assert set(act_tool["parameters"]["required"]) == {"summary", "thought", "steps"}

    stop = StopSignal()
    base_frame = np.full((360, 640, 3), 24, dtype=np.uint8)
    shifted_frame = base_frame.copy()
    # Mutate pixel strip around second peer-row point (280, 750) after first click at (200, 750)
    h, w = shifted_frame.shape[:2]
    px = round(280 * (w - 1) / 1000)
    py = round(750 * (h - 1) / 1000)
    shifted_frame[max(0, py - 35) : min(h, py + 25), max(0, px - 25) : min(w, px + 25)] = 230

    class _PeerShiftTransport(_StubScreenTransport):
        def click(
            self,
            nx: int,
            ny: int,
            *,
            button: Literal["left", "right"] = "left",
            clicks: int = 1,
            hold_ms: int = 70,
        ) -> ToolResult:
            res = super().click(nx, ny, button=button, clicks=clicks, hold_ms=hold_ms)
            if (nx, ny) == (200, 750):
                self._frames = [shifted_frame]
                self.capture_count = 0
            return res

    transport = _PeerShiftTransport(frames=[base_frame])
    seen_bodies: list[dict[str, Any]] = []
    step_records: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "reasoning_content": "Inspect all items before acting cleanly.",
                                "tool_calls": [
                                    _tc(
                                        "c1",
                                        "act",
                                        {
                                            "summary": "Select row items and confirm",
                                            "thought": "Peer item may auto-select after click 1.",
                                            "steps": [
                                                {"op": "click", "x": 200, "y": 750},
                                                {"op": "click_if_unchanged", "x": 280, "y": 750},
                                                {"op": "click", "x": 540, "y": 560},
                                                {"op": "click", "x": 660, "y": 560},
                                            ],
                                        },
                                    )
                                ],
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1200,
                        "completion_tokens": 180,
                        "prompt_tokens_details": {"cached_tokens": 900},
                        "completion_tokens_details": {"reasoning_tokens": 140},
                    },
                },
            )
        return _tool_resp(
            [_tc("c2", "finish", {"status": "completed", "summary": "All done"})]
        )

    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="http://mock.local/v1/chat/completions",
            api_key="test-key",
            config=GeneralAgentConfig(step_delay_s=0.0, click_gap_ms=0),
            client=client,
            callbacks=GeneralAgentCallbacks(on_step_record=lambda r: step_records.append(dict(r))),
            artifact_dir=art_dir,
        )
        result = await agent.run(goal="Test peer auto-skip and native temp", max_steps=4)

    assert result.ok is True
    # Native temperature omitted by default so reasoning models do not truncate CoT
    assert "temperature" not in seen_bodies[0]
    # Explicit click_if_unchanged (280, 750) skipped; plain clicks NEVER silently dropped!
    clicked_xy = [a[1][:2] for a in transport.actions if a[0] == "click"]
    assert clicked_xy == [(200, 750), (540, 560), (660, 560)]
    assert step_records[0]["auto_skipped"] == [[280, 750]]
    assert step_records[0]["reasoning_tokens"] == 140
    assert step_records[0]["cached_tokens"] == 900
    assert step_records[0]["llm_rounds"] == 1
    assert step_records[0]["retry_reasons"] == []
    assert step_records[0]["execution_mismatch"] is True  # step 2 skipped -> flagged!
    assert len(step_records[0]["planned_steps"]) == 4
    assert len(step_records[0]["executed_steps"]) == 4
    assert step_records[0]["executed_steps"][1]["status"] == "skipped"
    assert "Inspect all items" in step_records[0]["reasoning_text"]
    assert (art_dir / "step_01_raw.png").exists()
    assert (art_dir / "step_01_exec.jpg").exists()
    review_md = (art_dir / "review.md").read_text(encoding="utf-8")
    assert "## Step 1 — `act` (ok) **[MISMATCH]**" in review_md
    assert "Planned Steps" in review_md and "Executed Steps" in review_md


# ---------------------------------------------------------------------------
# 7. v4.2 P0-4: Shielded mid-batch drain, pre-start cancel, & stale session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p04_mid_batch_cancel_drains_worker_thread_before_exit() -> None:
    """Cancelling mid-batch stops, releases, drains worker thread, and re-raises Cancelled."""
    stop = StopSignal()
    entered_click = threading.Event()
    worker_finished = threading.Event()
    writes_after_cancel = [0]

    class _BlockingBatchTransport(_StubScreenTransport):
        def click(
            self,
            nx: int,
            ny: int,
            *,
            button: Literal["left", "right"] = "left",
            clicks: int = 1,
            hold_ms: int = 70,
        ) -> ToolResult:
            if stop.is_stopped:
                writes_after_cancel[0] += 1
            res = super().click(nx, ny, button=button, clicks=clicks, hold_ms=hold_ms)
            if len(self.actions) == 1:
                entered_click.set()
                # Simulate driver finishing in-flight OS call after cancellation fires.
                time.sleep(0.12)
                worker_finished.set()
            return res

    transport = _BlockingBatchTransport()

    def _handler(_req: httpx.Request) -> httpx.Response:
        return _tool_resp(
            [
                _tc(
                    "act-mid",
                    "act",
                    {
                        "summary": "Three clicks",
                        "thought": "Should drain on cancel",
                        "steps": [
                            {"op": "click", "x": 200, "y": 500},
                            {"op": "click", "x": 300, "y": 500},
                            {"op": "click", "x": 400, "y": 500},
                        ],
                    },
                )
            ]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                enable_grounding=False,
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            client=client,
        )
        run_task = asyncio.create_task(agent.run(goal="Cancel mid batch", max_steps=2))
        await asyncio.to_thread(entered_click.wait, 2.0)
        assert entered_click.is_set()
        assert not worker_finished.is_set()

        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

        assert worker_finished.is_set() is True
        assert stop.is_stopped is True
        assert transport.release_all_calls >= 1
        assert writes_after_cancel[0] == 0
        assert len(transport.actions) == 1


@pytest.mark.asyncio
async def test_p04_prestart_cancel_resets_slot_emits_single_cancelled_and_accepts_next() -> None:
    """Cancelling before _run_agent_slot starts resets idle, emits 1 cancelled, allows next."""
    progress_events: list[tuple[str, str, str]] = []
    runner = _ControlledAgentRunner()
    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=runner,
    )
    bundle.bind_stage_callbacks(
        on_task_progress=lambda tid, status, summary: progress_events.append(
            (tid, status, summary)
        )
    )
    await bundle.start()
    try:
        task_id_1 = await bundle.user_text_command("Cancelled before start")
        assert task_id_1 is not None
        assert bundle.active_runner_task is not None
        bundle.active_runner_task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0.05)

        assert bundle.runner_state == "idle"
        assert bundle.active_runner_task is None
        assert bundle.active_runner_task_id is None
        assert runner.commands == []
        cancelled_for_1 = [
            ev for ev in progress_events if ev[0] == task_id_1 and ev[1] == "cancelled"
        ]
        assert len(cancelled_for_1) == 1

        # Next command must be accepted cleanly without AgentBusyError.
        task_id_2 = await bundle.user_text_command("Second command")
        assert task_id_2 is not None and task_id_2 != task_id_1
        await asyncio.wait_for(runner.started.wait(), timeout=1.0)
        runner.release.set()
        assert bundle.active_runner_task is not None
        await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        assert bundle.runner_state == "idle"
        assert [ev[1] for ev in progress_events if ev[0] == task_id_2][-1] == "completed"
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_p04_stop_active_task_no_deadlock_and_stale_session_callback_ignored() -> None:
    """stop_active_task avoids lock deadlock; stale old-session stop ignores new task."""
    runner = _ControlledAgentRunner()
    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=runner,
    )
    await bundle.start()
    try:
        old_session = bundle.core_runtime.stop_signal.session_counter
        tid1 = await bundle.user_text_command("First task")
        assert tid1 is not None
        await asyncio.wait_for(runner.started.wait(), timeout=1.0)

        # Must not deadlock _runner_lock even while StopSignal callback runs synchronously.
        bundle.stop_active_task("user_stop_1")
        assert bundle.core_runtime.stop_signal.is_stopped is True
        assert bundle.core_runtime.stop_signal.last_reason == "user_stop_1"
        await asyncio.wait_for(runner.cancelled.wait(), timeout=1.0)
        wait_idle = time.monotonic() + 1.0
        while bundle.runner_state != "idle" and time.monotonic() < wait_idle:
            await asyncio.sleep(0.005)
        assert bundle.runner_state == "idle"

        # Reset for new session and start a new task; late old-session callback must NOT cancel it.
        bundle.core_runtime.stop_signal.reset_for_new_session()
        assert bundle.core_runtime.stop_signal.session_counter > old_session
        runner.started.clear()
        runner.cancelled.clear()
        runner.release.clear()

        tid2 = await bundle.user_text_command("Second task")
        assert tid2 is not None
        await asyncio.wait_for(runner.started.wait(), timeout=1.0)
        assert bundle.runner_state == "running"

        bundle._on_stop_signal("late_old_stop", old_session)
        await asyncio.sleep(0.03)
        assert bundle.runner_state == "running"
        assert not runner.cancelled.is_set()

        runner.release.set()
        assert bundle.active_runner_task is not None
        await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        assert bundle.runner_state == "idle"
    finally:
        await bundle.stop()


# ---------------------------------------------------------------------------
# 8. v4.2 Slice 2 P0-4 edge regressions (#1, #2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s2_01_cancel_after_reauthorize_does_not_stop_new_session() -> None:
    """Re-authorizing mid-act -> cancelling old coroutine never stops or revokes new grant."""
    from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime

    runtime = CoreSafetyRuntime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        heartbeat_timeout_s=30.0,
    )
    await runtime.start()
    try:
        grant1 = runtime.authorize("window_allowlist", "g1", allowed_windows=("DemoApp",))
        entered_click = threading.Event()
        allow_exit = threading.Event()

        class _SlowClickTransport(_StubScreenTransport):
            def click(
                self,
                nx: int,
                ny: int,
                *,
                button: Literal["left", "right"] = "left",
                clicks: int = 1,
                hold_ms: int = 70,
            ) -> ToolResult:
                res = super().click(nx, ny, button=button, clicks=clicks, hold_ms=hold_ms)
                entered_click.set()
                allow_exit.wait(timeout=2.0)
                return res

        def _handler(_req: httpx.Request) -> httpx.Response:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "Click once",
                            "thought": "t",
                            "steps": [{"op": "click", "x": 300, "y": 500}],
                        },
                    )
                ]
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=_SlowClickTransport(),
                stop_signal=runtime.stop_signal,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                core_runtime=runtime,
                grant_id=grant1.grant_id,
                config=GeneralAgentConfig(
                    enable_grounding=False,
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.0,
                ),
                client=client,
            )
            run_task = asyncio.create_task(agent.run(goal="Reauth mid-act", max_steps=2))
            await asyncio.to_thread(entered_click.wait, 2.0)
            assert entered_click.is_set()

            # Simulate human re-authorizing mid-act -> grant_replaced + reset + newer session.
            grant2 = runtime.authorize("window_allowlist", "g2", allowed_windows=("DemoApp",))
            grant2_session = runtime.stop_signal.session_counter
            assert grant2.grant_id != grant1.grant_id

            run_task.cancel()
            allow_exit.set()
            with pytest.raises(asyncio.CancelledError):
                await run_task

            assert runtime.stop_signal.session_counter == grant2_session
            assert runtime.stop_signal.is_stopped is False
            cur = runtime.grant_manager.current_grant()
            assert cur is not None and cur.grant_id == grant2.grant_id
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_s2_02_cancel_drains_over_2s_and_batch_scope_blocks_stale_dispatch() -> None:
    """Drain loop waits >2s until worker exits; batch_scope blocks step 2 after session reset."""
    stop = StopSignal()
    entered_click = threading.Event()
    unblock_click = threading.Event()
    worker_finished = threading.Event()

    class _LongBlockTransport(_StubScreenTransport):
        def click(
            self,
            nx: int,
            ny: int,
            *,
            button: Literal["left", "right"] = "left",
            clicks: int = 1,
            hold_ms: int = 70,
        ) -> ToolResult:
            res = super().click(nx, ny, button=button, clicks=clicks, hold_ms=hold_ms)
            if len(self.actions) == 1:
                entered_click.set()
                unblock_click.wait(timeout=4.0)
                worker_finished.set()
            return res

    transport = _LongBlockTransport()

    def _handler(_req: httpx.Request) -> httpx.Response:
        return _tool_resp(
            [
                _tc(
                    "a2",
                    "act",
                    {
                        "summary": "Two clicks",
                        "thought": "t",
                        "steps": [
                            {"op": "click", "x": 200, "y": 500},
                            {"op": "click", "x": 400, "y": 500},
                        ],
                    },
                )
            ]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                enable_grounding=False,
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            client=client,
        )
        run_task = asyncio.create_task(agent.run(goal="Drain >2s", max_steps=2))
        await asyncio.to_thread(entered_click.wait, 2.0)
        assert entered_click.is_set()

        run_task.cancel()
        # Stay blocked past the 2.0s warning interval to prove the drain loop does NOT break out.
        await asyncio.sleep(2.15)
        assert not run_task.done()
        assert not worker_finished.is_set()

        # Reset shared stop signal as if a new session started before the old worker unblocked.
        stop.reset_for_new_session()
        unblock_click.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=2.0)

        assert worker_finished.is_set() is True
        # Step 2 must NEVER execute even though shared stop_signal was reset!
        assert len(transport.actions) == 1
