"""Hermetic Wave 2 integration tests for LingPaw v4.1 low-latency neuro-symbolic loop."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import httpx
import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.cartridges.windows_desktop.live_runner import LiveGeneralAgentRunner
from lingpaw.config import LingPawSettings, default_reasoning_effort_for_model
from lingpaw.core.compute import SkillAnalyzerRuntime, WarmComputeSandbox
from lingpaw.core.memory import LocalLayeredMemoryBackend
from lingpaw.core.orchestrator.general_agent import (
    V4_ALL_TOOLS,
    V41_FULL_TOOLS,
    V41_SLIM_TOOLS,
    GeneralAgentCallbacks,
    GeneralAgentConfig,
    UnifiedGeneralAgent,
)
from lingpaw.core.orchestrator.ponderer import IdlePonderer, PonderSnapshot
from lingpaw.core.ptc.models import ToolResult
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.runtime.transport import FrameGeometry, TransportFrame, TransportKind
from lingpaw.core.vision_cache.scene_grounding import (
    DetectedGrid,
    OcrMode,
    ScenePerceptionPacket,
    VisualMark,
)
from lingpaw.safety.stop_signal import StopSignal


def _frame(fill: int = 50, w: int = 640, h: int = 360) -> NDArray[np.uint8]:
    img = np.full((h, w, 3), fill, dtype=np.uint8)
    img[20:60, 20:100] = (min(255, fill + 60), 120, 180)
    return img


def _tc(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def _tool_resp(calls: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": calls,
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 1100,
                "completion_tokens": 90,
                "prompt_tokens_details": {"cached_tokens": 700},
            },
        },
    )


def _make_packet(
    *,
    scene_hash: str,
    with_action_bar: bool = True,
    with_grid: bool = True,
    raised_s1: bool = False,
) -> ScenePerceptionPacket:
    marks: dict[str, VisualMark] = {
        "S1": VisualMark(
            mark_id="S1",
            kind="strip_item",
            center_norm=(210, 820),
            bbox_norm=(185, 760, 235, 880),
            label="7",
            raised=raised_s1,
            strip_index=1,
        ),
        "S2": VisualMark(
            mark_id="S2",
            kind="strip_item",
            center_norm=(270, 820),
            bbox_norm=(245, 760, 295, 880),
            label="8",
            raised=False,
            strip_index=2,
        ),
    }
    if with_action_bar:
        marks["B1"] = VisualMark(
            mark_id="B1",
            kind="button",
            center_norm=(380, 640),
            bbox_norm=(330, 615, 430, 665),
            label="Skip",
            action_bar=True,
        )
        marks["B2"] = VisualMark(
            mark_id="B2",
            kind="button",
            center_norm=(620, 640),
            bbox_norm=(570, 615, 670, 665),
            label="Confirm",
            action_bar=True,
        )
    grid: DetectedGrid | None = None
    if with_grid:
        cols = tuple(150 + i * 70 for i in range(9))
        rows = tuple(120 + i * 70 for i in range(9))
        grid = DetectedGrid(
            cols=9,
            rows=9,
            col_centers_norm=cols,
            row_centers_norm=rows,
            cells={"A1": {"state": "cluster_a", "label": "X", "xy": [cols[0], rows[0]]}},
            bbox_norm=(120, 90, 740, 710),
        )
    return ScenePerceptionPacket(
        scene_hash=scene_hash,
        width=640,
        height=360,
        marks=marks,
        grid=grid,
        ocr_tokens=(),
        cv_ms=14.2,
        ocr_ms=22.5,
    )


class _StubTransport:
    transport_kind: TransportKind = "windows_desktop"

    def __init__(
        self, frames: Sequence[NDArray[np.uint8]], *, title: str = "BoardWorkspace"
    ) -> None:
        self._frames = list(frames)
        self._title = title
        self._target_id = 707
        self.capture_count = 0
        self.actions: list[tuple[str, Any]] = []
        self.release_all_calls = 0

    def bind_target(self, window_id: int) -> None:
        self._target_id = int(window_id)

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
                class_name="WorkspaceCls",
                client_rect=(0, 0, w, h),
                window_rect=(0, 0, w, h),
                pid=4141,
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
        hold_ms: int = 45,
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


class _StubGrounder:
    def __init__(
        self,
        packets: Sequence[ScenePerceptionPacket],
        control_sigs: Sequence[frozenset[str]] | None = None,
    ) -> None:
        self._packets = list(packets)
        self._control_sigs = list(control_sigs) if control_sigs is not None else []
        self.ground_calls: list[tuple[bool | None, OcrMode]] = []
        self.probe_calls = 0

    def ground(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        enable_ocr: bool | None = None,
        ocr_mode: OcrMode = "full",
    ) -> ScenePerceptionPacket:
        _ = frame_bgr
        idx = min(len(self.ground_calls), len(self._packets) - 1)
        self.ground_calls.append((enable_ocr, ocr_mode))
        return self._packets[idx]

    def control_signature(self, frame_bgr: NDArray[np.uint8]) -> frozenset[str]:
        _ = frame_bgr
        idx = min(self.probe_calls, max(0, len(self._control_sigs) - 1))
        self.probe_calls += 1
        return self._control_sigs[idx] if self._control_sigs else frozenset()


# ---------------------------------------------------------------------------
# 1. Config defaults, model-specific effort, and toolset counts
# ---------------------------------------------------------------------------


def test_v41_config_defaults_and_toolset_constants() -> None:
    assert default_reasoning_effort_for_model("auto/deepseek-v4.1-flash") == "none"
    assert default_reasoning_effort_for_model("auto/kimi-k3.2-flash") == "low"
    assert len(V4_ALL_TOOLS) == 14
    assert len(V41_SLIM_TOOLS) == 6
    assert len(V41_FULL_TOOLS) == 16
    assert {t["function"]["name"] for t in V41_SLIM_TOOLS} == {
        "zoom_inspect",
        "python_calc",
        "act",
        "dismiss_modal",
        "wait_screen",
        "finish",
    }

    cfg = GeneralAgentConfig()
    assert cfg.model == "auto/kimi-k3.2-flash"
    assert cfg.reasoning_effort == "low"
    assert cfg.max_inner_tool_rounds == 2
    assert cfg.visual_history_frames == 1
    assert cfg.hold_ms == 45
    assert cfg.click_gap_ms == 25
    assert cfg.step_delay_s == 0.08
    assert cfg.post_batch_verify_wait_s == 0.12

    settings = LingPawSettings(_env_file=None)
    assert settings.agent_model == "auto/kimi-k3.2-flash"
    assert settings.agent_reasoning_effort == "low"
    assert settings.agent_ponder_model == "auto/kimi-k3.2-flash"
    assert settings.agent_ponder_effort == "medium"
    assert settings.agent_ocr_mode == "roi"


# ---------------------------------------------------------------------------
# 2. Symbolic mark/grid/drag resolution + invalid_mark_or_grid rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_symbolic_mark_grid_drag_resolution_and_invalid_mark_rejection(
    tmp_path: Path,
) -> None:
    pkt = _make_packet(scene_hash="h_sym_1", with_action_bar=True, with_grid=True)
    grounder = _StubGrounder([pkt, pkt, pkt])
    transport = _StubTransport([_frame(30), _frame(90), _frame(150), _frame(210)])
    stop = StopSignal()
    step_records: list[dict[str, Any]] = []
    call_idx = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "Click strip mark, grid cell, and drag mark->mark2",
                            "thought": "Use symbolic targets directly",
                            "steps": [
                                {"op": "click", "mark": "S1"},
                                {"op": "click", "grid": "C4"},
                                {"op": "drag", "mark": "S2", "mark2": "B2"},
                            ],
                        },
                    )
                ]
            )
        if call_idx == 2:
            # Invalid mark MUST fail cleanly with invalid_mark_or_grid and NEVER click (0, 0)!
            return _tool_resp(
                [
                    _tc(
                        "a2",
                        "act",
                        {
                            "summary": "Try unknown mark",
                            "thought": "Should be rejected",
                            "steps": [{"op": "click", "mark": "S99"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("fin", "finish", {"status": "completed", "summary": "Done"})])

    art_dir = tmp_path / "sym_artifacts"
    art_dir.mkdir()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                step_delay_s=0.0, click_gap_ms=0, post_batch_verify_wait_s=0.0
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
            callbacks=GeneralAgentCallbacks(on_step_record=lambda r: step_records.append(dict(r))),
            artifact_dir=art_dir,
        )
        res = await agent.run(goal="Test symbolic targeting", max_steps=4)

    assert res.ok is True
    assert pkt.grid is not None
    expected_c4 = pkt.grid.resolve("C4")
    assert expected_c4 is not None
    assert transport.actions == [
        ("click", (210, 820, "left", 1, 45)),
        ("click", (expected_c4[0], expected_c4[1], "left", 1, 45)),
        ("drag", (270, 820, 620, 640)),
    ]
    # Step 1 recorded resolved marks and per-stage timings
    assert len(step_records[0]["marks_resolved"]) == 4
    assert step_records[0]["marks_resolved"][0]["symbol"] == "mark:S1"
    assert step_records[0]["marks_resolved"][1]["symbol"] == "grid:C4"
    # Step 2 failed cleanly with invalid_mark_or_grid and 0 clicks
    assert step_records[1]["status"] == "rejected_or_error"
    assert step_records[1]["error"] == "invalid_mark_or_grid"
    assert step_records[1]["actions"] == 0
    # Verify per-stage telemetry in review.md & step_records
    for key in (
        "capture_ms",
        "grounding_cv_ms",
        "ocr_ms",
        "skill_eval_ms",
        "llm_ms",
        "exec_ms",
        "idle_wait_ms",
        "total_turn_ms",
        "tool_mode",
        "marks_resolved",
        "ponder_reason",
    ):
        assert key in step_records[0]
    review_text = (art_dir / "review.md").read_text(encoding="utf-8")
    assert "Marks Resolved" in review_text
    assert "cap=" in review_text and "exec=" in review_text


# ---------------------------------------------------------------------------
# 3. Slim vs full toolset auto-switching + ROI vs full OCR switching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slim_vs_full_toolset_and_ocr_mode_switching() -> None:
    pkt_hot = _make_packet(scene_hash="h1", with_action_bar=True, with_grid=False)
    pkt_idle = _make_packet(scene_hash="h2", with_action_bar=False, with_grid=False)
    grounder = _StubGrounder([pkt_hot, pkt_hot, pkt_hot, pkt_idle, pkt_hot])
    transport = _StubTransport([_frame(30), _frame(70), _frame(110), _frame(150), _frame(190)])
    stop = StopSignal()
    seen_tool_counts: list[int] = []
    seen_modes: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_tool_counts.append(len(body["tools"]))
        step = len(seen_tool_counts)
        if step == 1:
            return _tool_resp(
                [
                    _tc(
                        "s1",
                        "act",
                        {"summary": "ok", "thought": "t", "steps": [{"op": "click", "mark": "B1"}]},
                    )
                ]
            )
        if step == 2:
            # Trigger an invalid_mark_or_grid error so step 3 escalates back to full!
            return _tool_resp(
                [
                    _tc(
                        "s2",
                        "act",
                        {
                            "summary": "bad",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "NOPE"}],
                        },
                    )
                ]
            )
        if step == 3:
            return _tool_resp(
                [
                    _tc(
                        "s3",
                        "act",
                        {
                            "summary": "recover",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B2"}],
                        },
                    )
                ]
            )
        if step == 4:
            return _tool_resp(
                [_tc("s4", "finish", {"status": "completed", "summary": "done"})]
            )
        return _tool_resp([_tc("s5", "finish", {"status": "completed", "summary": "done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                ocr_mode="roi",
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
            callbacks=GeneralAgentCallbacks(
                on_step_record=lambda r: seen_modes.append(str(r["tool_mode"]))
            ),
        )
        res = await agent.run(goal="Advance workspace cleanly", max_steps=5)

    assert res.ok is True
    # Step 1: full (14 tools w/o sandbox); Step 2: slim (5 tools w/o sandbox);
    # Step 3: full (after step 2 error); Step 4: full (no action bar & no grid)
    assert seen_modes == ["full", "slim", "full", "full"]
    assert seen_tool_counts == [14, 5, 14, 14]
    # OCR mode: Step 1 -> full, Step 2 hot -> roi, Step 3 after error -> full, Step 4 -> roi
    assert [mode for _, mode in grounder.ground_calls] == ["full", "roi", "full", "roi"]


# ---------------------------------------------------------------------------
# 4. Zero redundant mid-batch captures on multi-click plain batches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_click_batch_eliminates_redundant_mid_batch_captures() -> None:
    frames = [_frame(30), _frame(80), _frame(180), _frame(220)]
    transport = _StubTransport(frames)
    stop = StopSignal()
    step = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        if step == 1:
            return _tool_resp(
                [
                    _tc(
                        "b5",
                        "act",
                        {
                            "summary": "Select 4 items and click confirm",
                            "thought": "5 plain clicks in one batch",
                            "steps": [
                                {"op": "click", "x": 100, "y": 800},
                                {"op": "click", "x": 200, "y": 800},
                                {"op": "click", "x": 300, "y": 800},
                                {"op": "click", "x": 400, "y": 800},
                                {"op": "click", "x": 600, "y": 600},
                            ],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("fin", "finish", {"status": "completed", "summary": "ok"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                step_delay_s=0.0, click_gap_ms=0, post_batch_verify_wait_s=0.0
            ),
            client=client,
        )
        res = await agent.run(goal="Batch click test", max_steps=3)

    assert res.ok is True
    assert len(transport.actions) == 5
    # Step 1 captures: (1) step baseline + (2) single pre-final-click capture + (3) post-batch
    # verify capture = 3 captures for Step 1, plus (4) Step 2 baseline = 4 total (NOT 7!).
    assert transport.capture_count == 4


# ---------------------------------------------------------------------------
# 5. python_calc + skill_analyzer_save inner tools + <30ms pre-run skill injection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_python_calc_skill_analyzer_save_and_prerun_injection(tmp_path: Path) -> None:
    stop = StopSignal()
    memory = LocalLayeredMemoryBackend(root_dir=tmp_path / "mem")
    sandbox = WarmComputeSandbox(stop_signal=stop)
    await sandbox.warmup()
    skill_runtime = SkillAnalyzerRuntime(memory=memory, sandbox=sandbox)

    pkt1 = _make_packet(scene_hash="h_sk_1", with_action_bar=True, with_grid=False)
    pkt2 = _make_packet(scene_hash="h_sk_2", with_action_bar=True, with_grid=False)
    grounder = _StubGrounder([pkt1, pkt2])
    transport = _StubTransport([_frame(40), _frame(140)], title="AlphaBoard")
    seen_prompts: list[str] = []
    seen_tool_replies: list[dict[str, Any]] = []
    step_records: list[dict[str, Any]] = []
    req_no = 0

    analyzer_code = (
        "def analyze(scene, history):\n"
        "    items = [mid for mid, m in scene.get('marks', {}).items() "
        "if m.get('kind') == 'strip_item']\n"
        "    return {'count': len(items), 'best_candidate': items[:2]}\n"
    )

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal req_no
        body = json.loads(req.content.decode("utf-8"))
        req_no += 1
        msgs = body["messages"]
        for m in msgs:
            if m["role"] == "tool":
                seen_tool_replies.append(json.loads(m["content"]))
        tail = msgs[-1]["content"]
        if isinstance(tail, list):
            seen_prompts.append(
                "\n".join(
                    b["text"] for b in tail if isinstance(b, dict) and b.get("type") == "text"
                )
            )
        if req_no == 1:
            # Round 1 of Step 1: call python_calc + failing skill_analyzer_save + passing save
            return _tool_resp(
                [
                    _tc("c1", "python_calc", {"code": "result = len(SCENE['marks']) * 10"}),
                    _tc(
                        "c2",
                        "skill_analyzer_save",
                        {
                            "slug": "bad_analyzer",
                            "code": "def analyze(scene, history):\n    return {'x': 1}\n",
                            "self_tests": ["assert analyze({}, [])['x'] == 999"],
                        },
                    ),
                    _tc(
                        "c3",
                        "skill_analyzer_save",
                        {
                            "slug": "alpha_helper",
                            "code": analyzer_code,
                            "self_tests": [
                                "r = analyze({'marks': {'S1': {'kind': 'strip_item'}}}, [])\n"
                                "assert r['count'] == 1"
                            ],
                            "window_hints": ["AlphaBoard"],
                            "notes": "Counts strip items",
                        },
                    ),
                ]
            )
        if req_no == 2:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "Click B1",
                            "thought": "Proceed to step 2",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        return _tool_resp(
            [_tc("fin", "finish", {"status": "completed", "summary": "Skill worked"})]
        )

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(
                    step_delay_s=0.0, click_gap_ms=0, post_batch_verify_wait_s=0.0
                ),
                memory=memory,
                grounder=grounder,  # type: ignore[arg-type]
                compute_sandbox=sandbox,
                skill_runtime=skill_runtime,
                client=client,
                callbacks=GeneralAgentCallbacks(
                    on_step_record=lambda r: step_records.append(dict(r))
                ),
            )
            res = await agent.run(goal="Learn rules and optimize AlphaBoard", max_steps=3)
    finally:
        await sandbox.aclose()
        memory.close()

    assert res.ok is True
    assert len(seen_tool_replies) == 3
    assert seen_tool_replies[0]["ok"] is True and seen_tool_replies[0]["result"] == 40
    assert seen_tool_replies[1]["ok"] is False and seen_tool_replies[1]["saved"] is False
    assert seen_tool_replies[2]["ok"] is True and seen_tool_replies[2]["saved"] is True

    # Step 2 prompt automatically contains [LOCAL_SKILL_ANALYSIS] computed in <30ms!
    step2_prompt = seen_prompts[-1]
    assert "[LOCAL_SKILL_ANALYSIS" in step2_prompt
    assert "best_candidate" in step2_prompt
    assert step_records[1]["skill_slug"] == "alpha_helper"
    assert step_records[1]["skill_eval_ms"] < 30.0


# ---------------------------------------------------------------------------
# 6. TurnReadyIdleGate + IdlePonderer hash-match vs hash-mismatch drop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("post_wait_hash", "expected_reason", "expect_used"),
    [
        ("hash_wait", "matched", True),
        ("hash_changed", "hash_mismatch_tactical_dropped", False),
    ],
)
async def test_turn_ready_wait_and_ponderer_hash_gating(
    post_wait_hash: str,
    expected_reason: str,
    expect_used: bool,
) -> None:
    stop = StopSignal()
    pkt_turn1 = _make_packet(scene_hash="hash_t1", with_action_bar=True, with_grid=False)
    pkt_wait = _make_packet(scene_hash="hash_wait", with_action_bar=False, with_grid=False)
    pkt_after = _make_packet(scene_hash=post_wait_hash, with_action_bar=True, with_grid=False)

    # During wait_screen, opponent frames show no controls first, then controls appear & settle!
    grounder = _StubGrounder(
        [pkt_turn1, pkt_wait, pkt_after],
        control_sigs=[
            frozenset(),
            frozenset(),
            frozenset({"B1", "B2"}),
            frozenset({"B1", "B2"}),
        ],
    )
    transport = _StubTransport(
        [_frame(30), _frame(60), _frame(90), _frame(120), _frame(150), _frame(180), _frame(210)]
    )

    async def _fast_ponder(snap: PonderSnapshot) -> dict[str, Any]:
        return {
            "strategic_note": f"Preserve reserve for {snap.goal}",
            "tactical_hint": "Click S1 then B2 immediately",
            "skill_patch_idea": "",
        }

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_fast_ponder)
    seen_prompts: list[str] = []
    step_records: list[dict[str, Any]] = []
    call_no = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        body = json.loads(req.content.decode("utf-8"))
        tail = body["messages"][-1]["content"]
        seen_prompts.append(
            "\n".join(b["text"] for b in tail if isinstance(b, dict) and b.get("type") == "text")
        )
        call_no += 1
        if call_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "s1",
                        "act",
                        {
                            "summary": "play",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        if call_no == 2:
            return _tool_resp(
                [
                    _tc(
                        "s2",
                        "wait_screen",
                        {
                            "duration_ms": 1500,
                            "reason": "wait for turn controls",
                            "summary": "Wait",
                            "thought": "Opponent turn",
                        },
                    )
                ]
            )
        return _tool_resp([_tc("fin", "finish", {"status": "completed", "summary": "Done"})])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(
                    enable_idle_ponder=True,
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.0,
                    turn_ready_poll_interval_s=0.01,
                    turn_ready_settle_polls=2,
                    turn_ready_max_wait_s=2.0,
                ),
                grounder=grounder,  # type: ignore[arg-type]
                ponderer=ponderer,
                client=client,
                callbacks=GeneralAgentCallbacks(
                    on_step_record=lambda r: step_records.append(dict(r))
                ),
            )
            res = await agent.run(goal="Complete match", max_steps=4)
    finally:
        await ponderer.aclose()

    assert res.ok is True
    assert grounder.probe_calls == 4
    # Step 3 woke from TurnReadyIdleGate ("controls_ready") with strict whole-note hash gating!
    assert "GateExitReason: controls_ready" in seen_prompts[2]
    assert ("[PONDER_NOTE" in seen_prompts[2]) is expect_used
    assert ("Preserve reserve for Complete match" in seen_prompts[2]) is expect_used
    assert ("Click S1 then B2 immediately" in seen_prompts[2]) is expect_used
    assert step_records[2]["ponder_reason"] == expected_reason
    assert step_records[2]["ponder_used"] is expect_used


# ---------------------------------------------------------------------------
# 7. LiveGeneralAgentRunner v4.1 assembly & guaranteed finally cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_general_agent_runner_wires_v41_and_cleans_up_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lingpaw.cartridges.windows_desktop.live_runner as lr

    events: list[str] = []

    class _FakeSandbox:
        def __init__(self, *, stop_signal: StopSignal) -> None:
            _ = stop_signal
            events.append("sandbox_init")

        async def warmup(self) -> bool:
            events.append("sandbox_warmup")
            return True

        async def aclose(self) -> None:
            events.append("sandbox_aclose")

    class _FakePonderer:
        def __init__(self, **_kw: Any) -> None:
            events.append("ponderer_init")

        async def aclose(self) -> None:
            events.append("ponderer_aclose")

    class _FakeAgent:
        def __init__(self, **kw: Any) -> None:
            assert kw["grounder"] is not None
            assert kw["compute_sandbox"] is not None
            assert kw["skill_runtime"] is not None
            assert kw["ponderer"] is not None
            assert kw["config"].ocr_mode == "roi"
            events.append("agent_init")

        async def run(self, *, goal: str, max_steps: int) -> Any:
            _ = (goal, max_steps)
            raise RuntimeError("simulated_crash")

    class _FakeTransport:
        transport_kind: TransportKind = "windows_desktop"

        def __init__(self, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            events.append("transport_close")

    monkeypatch.setattr(lr, "WarmComputeSandbox", _FakeSandbox)
    monkeypatch.setattr(lr, "IdlePonderer", _FakePonderer)
    monkeypatch.setattr(lr, "UnifiedGeneralAgent", _FakeAgent)
    monkeypatch.setattr(lr, "WindowsDesktopTransport", _FakeTransport)
    monkeypatch.setattr(
        lr,
        "find_visible_window",
        lambda title: lr.MatchedWindow(hwnd=123, title=title, class_name="Cls", pid=55),
    )
    monkeypatch.setattr(lr, "focus_hwnd_soft", lambda _hwnd: True)
    monkeypatch.setattr(lr, "Win32CaptureBackend", lambda: object())
    monkeypatch.setattr(lr, "DesktopWindowCapturer", lambda _b: object())
    monkeypatch.setattr(lr, "Win32SendInputDriver", lambda **_kw: object())

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        runtime.authorize("window_allowlist", "demo", allowed_windows=("DemoApp",))
        settings = LingPawSettings(
            _env_file=None,
            llm_base_url="https://mock.local/v1",
            llm_api_key="sk-fake-key-12345",
            agent_enable_idle_ponder=True,
            agent_memory_dir=tmp_path / "mem",
            lingpaw_captures_dir=tmp_path / "caps" / "m0a",
        )
        runner = LiveGeneralAgentRunner(settings=settings, core_runtime=runtime, max_steps=2)
        with pytest.raises(RuntimeError, match="simulated_crash"):
            await runner.run_command("Test task", task_id="task-xyz")
    finally:
        await runtime.stop()

    assert "sandbox_warmup" in events
    assert "ponderer_aclose" in events
    assert "sandbox_aclose" in events
    assert "transport_close" in events


# ---------------------------------------------------------------------------
# 9. Regression: hot-turn slim mode with notes goal, occlusion halt & inner err
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slim_mode_activates_even_when_goal_mentions_notes() -> None:
    pkt_hot = _make_packet(scene_hash="h_hot", with_action_bar=True, with_grid=False)
    pkt_idle = _make_packet(scene_hash="h_idle", with_action_bar=False, with_grid=False)
    grounder = _StubGrounder([pkt_hot, pkt_hot, pkt_idle])
    transport = _StubTransport([_frame(30), _frame(70), _frame(110), _frame(150)])
    stop = StopSignal()
    seen_modes: list[str] = []
    seen_tool_counts: list[int] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_tool_counts.append(len(body["tools"]))
        step = len(seen_tool_counts)
        if step <= 2:
            return _tool_resp(
                [
                    _tc(
                        f"s{step}",
                        "act",
                        {"summary": "ok", "thought": "t", "steps": [{"op": "click", "mark": "B1"}]},
                    )
                ]
            )
        return _tool_resp([_tc("s3", "finish", {"status": "completed", "summary": "done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                ocr_mode="roi",
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
            callbacks=GeneralAgentCallbacks(
                on_step_record=lambda r: seen_modes.append(str(r["tool_mode"]))
            ),
        )
        res = await agent.run(goal="完成任务并边做边总结经验记到笔记里", max_steps=4)

    assert res.ok is True
    # Step 1: full (initial setup), Step 2: slim (active action bar overrides notes goal!),
    # Step 3: full (no action bar -> settlement/lobby can write notes).
    assert seen_modes == ["full", "slim", "full"]
    assert seen_tool_counts == [14, 5, 14]


@pytest.mark.asyncio
async def test_consecutive_target_occluded_halts_session_without_looping() -> None:
    class _OccludedTransport(_StubTransport):
        def click(self, nx: int, ny: int, **_kw: Any) -> ToolResult:
            _ = (nx, ny)
            return ToolResult(ok=False, code="target_occluded", message="occluded")

    transport = _OccludedTransport([_frame(30), _frame(30), _frame(30), _frame(30)])
    stop = StopSignal()
    calls = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _tool_resp(
            [
                _tc(
                    f"occ_{calls}",
                    "act",
                    {
                        "summary": "click",
                        "thought": "t",
                        "steps": [{"op": "click", "x": 350, "y": 740}],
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
        res = await agent.run(goal="Click control", max_steps=10)

    assert res.ok is False
    assert res.stop_reason == "target_window_occluded"
    assert res.steps_completed == 2
    assert calls == 2


@pytest.mark.asyncio
async def test_inner_tool_error_detail_surfaced_in_notes() -> None:
    transport = _StubTransport([_frame(30), _frame(90)])
    stop = StopSignal()
    sandbox = WarmComputeSandbox(stop_signal=stop)
    records: list[dict[str, Any]] = []
    call_idx = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _tool_resp([_tc("c1", "python_calc", {"code": "result = undefined_var + 1"})])
        return _tool_resp([_tc("c2", "finish", {"status": "completed", "summary": "done"})])

    try:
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
                compute_sandbox=sandbox,
                client=client,
                callbacks=GeneralAgentCallbacks(on_step_record=lambda r: records.append(dict(r))),
            )
            res = await agent.run(goal="Test calc error", max_steps=2)
    finally:
        await sandbox.aclose()

    assert res.ok is True
    assert records and any(
        "python_calc:err(" in note and "NameError" in note for note in records[0]["inner_tools"]
    )


@pytest.mark.asyncio
async def test_post_act_auto_settle_and_settlement_full_mode() -> None:
    """Post-act settle waits locally for reappearing controls and unlocks full mode at end."""
    pkt_play = _make_packet(scene_hash="h_play", with_action_bar=True, with_grid=False)
    # Settlement screen: buttons exist (e.g. Replay/Close) but strip_items==0 and grid is None!
    pkt_settle = ScenePerceptionPacket(
        scene_hash="h_settle",
        width=1280,
        height=720,
        marks={
            "B1": VisualMark(
                mark_id="B1",
                kind="button",
                center_norm=(500, 620),
                bbox_norm=(420, 590, 580, 650),
                label="Continue",
                action_bar=True,
            )
        },
        grid=None,
        ocr_tokens=(),
        cv_ms=5.0,
        ocr_ms=5.0,
    )
    # After Step 1 act: first probe sees controls vanished (animation/opponent), then reappear!
    # Supply an extra pkt_play for Step 1's post_act_settle re-ground of after_frame.
    grounder = _StubGrounder(
        [pkt_play, pkt_play, pkt_play, pkt_settle],
        control_sigs=[
            frozenset(),  # after_ctrl check -> triggers post_act_settle!
            frozenset(),  # poll 1: still animating
            frozenset({"B1"}),  # poll 2: controls appeared
            frozenset({"B1"}),  # poll 3: settled -> controls_ready!
            frozenset({"B1"}),  # Step 2 after_ctrl check -> already visible
        ],
    )
    transport = _StubTransport([_frame(20 + i * 18) for i in range(12)])
    stop = StopSignal()
    seen_modes: list[str] = []
    seen_prompts: list[str] = []

    async def _slow_brain(snap: PonderSnapshot) -> dict[str, Any]:
        assert snap.frame_b64 != ""
        return {
            "strategic_note": "Keep top reserve for final control; shed smaller groups first.",
            "tactical_hint": "",
            "skill_patch_idea": "",
        }

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_slow_brain)
    call_no = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        body = json.loads(req.content.decode("utf-8"))
        tail = body["messages"][-1]["content"]
        seen_prompts.append(
            "\n".join(b["text"] for b in tail if isinstance(b, dict) and b.get("type") == "text")
        )
        call_no += 1
        if call_no <= 2:
            return _tool_resp(
                [
                    _tc(
                        f"a{call_no}",
                        "act",
                        {
                            "summary": "act",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("f3", "finish", {"status": "completed", "summary": "done"})])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(
                    enable_idle_ponder=True,
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.01,
                    post_act_settle_max_wait_s=1.0,
                    post_act_static_fallback_s=0.5,
                    turn_ready_poll_interval_s=0.01,
                    turn_ready_settle_polls=2,
                ),
                grounder=grounder,  # type: ignore[arg-type]
                ponderer=ponderer,
                client=client,
                callbacks=GeneralAgentCallbacks(
                    on_step_record=lambda r: seen_modes.append(str(r["tool_mode"]))
                ),
            )
            res = await agent.run(goal="Finish match and write notes", max_steps=4)
    finally:
        await ponderer.aclose()

    assert res.ok is True
    # Step 1: full, Step 2: slim (strip+buttons, woken by post_act_settle),
    # Step 3: full (settlement screen has buttons but NO strip -> memory_write unlocked!)
    assert seen_modes == ["full", "slim", "full"]
    assert "GateExitReason: controls_ready" in seen_prompts[1]
    assert "Keep top reserve for final control" in seen_prompts[1]
    # Cross-turn strategic reuse retired in v4.2: Step 3 must NOT inherit Step 1's ponder note.
    assert "Keep top reserve for final control" not in seen_prompts[2]
    assert "[PONDER_NOTE" not in seen_prompts[2]


@pytest.mark.asyncio
async def test_deep_turn_escalation_and_strip_smart_select_anti_deselect() -> None:
    """Opening/growth turns escalate to medium; smart-select guard skips auto-raised."""
    def _strip_pkt(scene_hash: str, n: int) -> ScenePerceptionPacket:
        marks: dict[str, VisualMark] = {
            f"S{i}": VisualMark(
                mark_id=f"S{i}",
                kind="strip_item",
                center_norm=(100 + i * 40, 780),
                bbox_norm=(80 + i * 40, 700, 120 + i * 40, 880),
                label="A" if i <= 2 else "K",
                raised=False,
                strip_index=i,
            )
            for i in range(1, n + 1)
        }
        marks["B1"] = VisualMark(
            mark_id="B1",
            kind="button",
            center_norm=(690, 560),
            bbox_norm=(640, 535, 740, 585),
            label="Play",
            action_bar=True,
        )
        return ScenePerceptionPacket(
            scene_hash=scene_hash,
            width=1280,
            height=720,
            marks=marks,
            grid=None,
            ocr_tokens=(),
            cv_ms=5.0,
            ocr_ms=5.0,
        )

    class _SmartSelectGrounder(_StubGrounder):
        def detect_strip_only(self, _frame_bgr: NDArray[np.uint8]) -> tuple[VisualMark, ...]:
            # Simulate app smart-select auto-raising S2 right after S1 is clicked!
            return (
                VisualMark(
                    mark_id="S1",
                    kind="strip_item",
                    center_norm=(140, 755),
                    bbox_norm=(120, 675, 160, 855),
                    label="A",
                    raised=True,
                    strip_index=1,
                ),
                VisualMark(
                    mark_id="S2",
                    kind="strip_item",
                    center_norm=(180, 755),
                    bbox_norm=(160, 675, 200, 855),
                    label="A",
                    raised=True,
                    strip_index=2,
                ),
            )

    # Step 1: 10 items (active -> medium!), Step 2: 12 items (active -> medium!),
    # Step 3: lobby/settlement with 0 strip items & no grid -> low!
    pkt_end = ScenePerceptionPacket(
        scene_hash="h3_end",
        width=1280,
        height=720,
        marks={},
        grid=None,
        ocr_tokens=(),
        cv_ms=5.0,
        ocr_ms=5.0,
    )
    grounder = _SmartSelectGrounder([_strip_pkt("h1", 10), _strip_pkt("h2", 12), pkt_end])
    transport = _StubTransport([_frame(30 + i * 20) for i in range(10)])
    stop = StopSignal()
    seen_efforts: list[str] = []
    seen_messages: list[list[dict[str, Any]]] = []
    records: list[dict[str, Any]] = []
    call_no = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        body = json.loads(req.content.decode("utf-8"))
        seen_efforts.append(str(body.get("reasoning_effort")))
        seen_messages.append(body["messages"])
        call_no += 1
        if call_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "s1",
                        "act",
                        {
                            "summary": "pair",
                            "thought": "t",
                            "board_obs": "Left played 8x2 (4 left), Right passed (12 left)",
                            "steps": [
                                {"op": "click", "mark": "S1"},
                                {"op": "click", "mark": "S2"},
                                {"op": "click", "mark": "B1"},
                            ],
                        },
                    )
                ]
            )
        if call_no == 2:
            return _tool_resp(
                [
                    _tc(
                        "s2",
                        "act",
                        {
                            "summary": "single",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("fin", "finish", {"status": "completed", "summary": "done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                model="auto/kimi-k3.2-flash",
                reasoning_effort="low",
                enable_deep_turn_escalation=True,
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
            callbacks=GeneralAgentCallbacks(on_step_record=lambda r: records.append(dict(r))),
        )
        res = await agent.run(goal="Play full round", max_steps=4)

    assert res.ok is True
    # Active interactive decision turns -> medium; non-active settlement/lobby -> low!
    assert seen_efforts == ["medium", "medium", "low"]
    # Step 1 board_obs is persisted verbatim into Step 3's episode ledger context!
    step3_history_text = json.dumps(seen_messages[2], ensure_ascii=False)
    assert "Left played 8x2 (4 left)" in step3_history_text
    # Step 1: S1 clicked, S2 auto-skipped (already raised by smart-select), B1 ALWAYS clicked!
    assert records[0]["clicks"] == [[140, 780], [690, 560]]
    assert records[0]["auto_skipped"] == [[180, 780]]
    assert records[0]["execution_mismatch"] is False


@pytest.mark.asyncio
async def test_default_deep_turn_escalation_false_keeps_active_turns_low() -> None:
    """Default enable_deep_turn_escalation=False keeps active strip turns at reasoning=low."""

    def _strip_pkt(scene_hash: str, n: int) -> ScenePerceptionPacket:
        marks: dict[str, VisualMark] = {
            f"S{i}": VisualMark(
                mark_id=f"S{i}",
                kind="strip_item",
                center_norm=(100 + i * 40, 780),
                bbox_norm=(80 + i * 40, 700, 120 + i * 40, 880),
                label="A",
                raised=False,
                strip_index=i,
            )
            for i in range(1, n + 1)
        }
        marks["B1"] = VisualMark(
            mark_id="B1",
            kind="button",
            center_norm=(690, 560),
            bbox_norm=(640, 535, 740, 585),
            label="Play",
            action_bar=True,
        )
        return ScenePerceptionPacket(
            scene_hash=scene_hash,
            width=1280,
            height=720,
            marks=marks,
            grid=None,
            ocr_tokens=(),
            cv_ms=5.0,
            ocr_ms=5.0,
        )

    grounder = _StubGrounder([_strip_pkt("h1", 10), _strip_pkt("h2", 12)])
    transport = _StubTransport([_frame(30), _frame(90), _frame(150)])
    stop = StopSignal()
    seen_efforts: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_efforts.append(str(body.get("reasoning_effort")))
        if len(seen_efforts) == 1:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "act",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("f2", "finish", {"status": "completed", "summary": "done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                model="auto/kimi-k3.2-flash",
                reasoning_effort="low",
                step_delay_s=0.0,
                click_gap_ms=0,
                post_batch_verify_wait_s=0.0,
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
        )
        res = await agent.run(goal="Stay low by default", max_steps=3)

    assert res.ok is True
    assert seen_efforts == ["low", "low"]


# ---------------------------------------------------------------------------
# 10. v4.2 P0-1, P0-3, P1-3 regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p01_post_act_settle_regrounds_after_frame_and_includes_step_in_history() -> None:
    """post_act_settle ponders re-grounded after_frame hash/strip_count with S1 in history."""

    def _pkt(scene_hash: str, strip_n: int, *, with_bar: bool) -> ScenePerceptionPacket:
        marks: dict[str, VisualMark] = {
            f"S{i}": VisualMark(
                mark_id=f"S{i}",
                kind="strip_item",
                center_norm=(100 + i * 40, 780),
                bbox_norm=(80 + i * 40, 700, 120 + i * 40, 880),
                label=str(i),
                raised=False,
                strip_index=i,
            )
            for i in range(1, strip_n + 1)
        }
        if with_bar:
            marks["B1"] = VisualMark(
                mark_id="B1",
                kind="button",
                center_norm=(500, 620),
                bbox_norm=(440, 590, 560, 650),
                label="Go",
                action_bar=True,
            )
        return ScenePerceptionPacket(
            scene_hash=scene_hash,
            width=640,
            height=360,
            marks=marks,
            grid=None,
            ocr_tokens=(),
            cv_ms=4.0,
            ocr_ms=2.0,
        )

    pkt_pre = _pkt("h_pre_action", 3, with_bar=True)
    pkt_after = _pkt("h_after_action", 1, with_bar=False)
    grounder = _StubGrounder(
        [pkt_pre, pkt_after, pkt_after],
        control_sigs=[frozenset(), frozenset({"B1"}), frozenset({"B1"})],
    )
    transport = _StubTransport([_frame(20 + i * 25) for i in range(8)])
    stop = StopSignal()
    captured_snaps: list[PonderSnapshot] = []

    async def _capture_ponder(snap: PonderSnapshot) -> dict[str, Any]:
        captured_snaps.append(snap)
        return {"strategic_note": "after note", "tactical_hint": "", "skill_patch_idea": ""}

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_capture_ponder)
    call_no = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        call_no += 1
        if call_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "Execute step one",
                            "thought": "t",
                            "board_obs": "pre-action board state",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        return _tool_resp([_tc("f2", "finish", {"status": "completed", "summary": "done"})])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(
                    enable_idle_ponder=True,
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.01,
                    post_act_settle_max_wait_s=0.5,
                    post_act_static_fallback_s=0.2,
                    turn_ready_poll_interval_s=0.01,
                    turn_ready_settle_polls=2,
                ),
                grounder=grounder,  # type: ignore[arg-type]
                ponderer=ponderer,
                client=client,
            )
            res = await agent.run(goal="Check post-act ponder", max_steps=3)
    finally:
        await ponderer.aclose()

    assert res.ok is True
    assert len(captured_snaps) == 1
    snap = captured_snaps[0]
    assert snap.source_scene_hash == "h_after_action"
    assert snap.source_strip_count == 1
    assert "S1(" in snap.history_tail
    assert "pre-action board state" in snap.history_tail
    # Second ground call must be the OCR-disabled ROI re-ground of after_frame.
    assert grounder.ground_calls[1] == (False, "roi")


@pytest.mark.asyncio
async def test_p01_window_switch_clears_ponder_resets_hint_isolates_history_and_no_mismatch(
) -> None:
    """open_browser/switch_window clears ponder, resets hint, isolates history, no mismatch."""

    class _ResetTrackingGrounder(_StubGrounder):
        def __init__(self, packets: Sequence[ScenePerceptionPacket]) -> None:
            super().__init__(packets)
            self.reset_hint_calls = 0

        def reset_hint(self) -> None:
            self.reset_hint_calls += 1

    class _FakeBrowserSession:
        def __init__(self, hwnd: int) -> None:
            self.hwnd = hwnd
            self.pid = 7777
            self.url = "https://example.com"

    class _FakeBrowser:
        def __init__(self) -> None:
            self.active_session: _FakeBrowserSession | None = None

        def open(self, url_or_query: str, *, grant_id: str) -> _FakeBrowserSession:
            _ = (url_or_query, grant_id)
            self.active_session = _FakeBrowserSession(hwnd=909)
            return self.active_session

        def close(self) -> None:
            self.active_session = None

    pkt = _make_packet(scene_hash="h_sw", with_action_bar=True, with_grid=False)
    grounder = _ResetTrackingGrounder([pkt])
    transport = _StubTransport([_frame(30 + i * 20) for i in range(10)])
    stop = StopSignal()
    captured_tails: list[str] = []
    step_records: list[dict[str, Any]] = []

    async def _ponder(snap: PonderSnapshot) -> dict[str, Any]:
        captured_tails.append(snap.history_tail)
        return {"strategic_note": "seeded note", "tactical_hint": "", "skill_patch_idea": ""}

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_ponder)
    browser = _FakeBrowser()
    call_no = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        call_no += 1
        if call_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "s1",
                        "wait_screen",
                        {
                            "duration_ms": 200,
                            "reason": "seed primary ponder",
                            "summary": "Primary step note",
                            "thought": "t",
                        },
                    )
                ]
            )
        if call_no == 2:
            return _tool_resp(
                [
                    _tc(
                        "s2",
                        "open_browser",
                        {"url_or_query": "https://example.com"},
                    )
                ]
            )
        if call_no == 3:
            return _tool_resp(
                [
                    _tc(
                        "s3",
                        "wait_screen",
                        {
                            "duration_ms": 200,
                            "reason": "browser wait",
                            "summary": "Browser step note",
                            "thought": "t",
                        },
                    )
                ]
            )
        if call_no == 4:
            return _tool_resp([_tc("s4", "switch_window", {"target": "primary"})])
        if call_no == 5:
            return _tool_resp(
                [
                    _tc(
                        "s5",
                        "wait_screen",
                        {
                            "duration_ms": 200,
                            "reason": "back on primary",
                            "summary": "Primary resumed note",
                            "thought": "t",
                        },
                    )
                ]
            )
        return _tool_resp([_tc("f6", "finish", {"status": "completed", "summary": "done"})])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                grant_id="grant-1",
                browser_controller=browser,
                config=GeneralAgentConfig(
                    enable_idle_ponder=True,
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.0,
                    turn_ready_poll_interval_s=0.01,
                    turn_ready_settle_polls=1,
                    turn_ready_max_wait_s=0.5,
                ),
                grounder=grounder,  # type: ignore[arg-type]
                ponderer=ponderer,
                client=client,
                callbacks=GeneralAgentCallbacks(
                    on_step_record=lambda r: step_records.append(dict(r))
                ),
            )
            res = await agent.run(goal="Switch windows cleanly", max_steps=7)
    finally:
        await ponderer.aclose()

    assert res.ok is True
    assert grounder.reset_hint_calls == 2
    assert step_records[1]["tool"] == "open_browser"
    assert step_records[1]["execution_mismatch"] is False
    assert step_records[3]["tool"] == "switch_window"
    assert step_records[3]["execution_mismatch"] is False
    # Browser wait sees ONLY browser history; resumed primary sees primary history without browser.
    assert len(captured_tails) == 3
    assert "Primary step note" in captured_tails[0]
    assert "Primary step note" not in captured_tails[1]
    assert "Browser step note" in captured_tails[1]
    assert "Primary step note" in captured_tails[2]
    assert "Browser step note" not in captured_tails[2]
    # Note produced before switch_window was cleared so step 5 did not consume stale note.
    assert step_records[4]["ponder_used"] is False


@pytest.mark.asyncio
async def test_p03_default_idle_ponder_disabled_triggers_zero_ponder_calls() -> None:
    """Default enable_idle_ponder=False triggers 0 ponder calls even with ponderer injected."""
    pkt = _make_packet(scene_hash="h_off", with_action_bar=True, with_grid=False)
    grounder = _StubGrounder([pkt, pkt], control_sigs=[frozenset(), frozenset({"B1"})])
    transport = _StubTransport([_frame(30), _frame(90), _frame(150)])
    stop = StopSignal()
    ponder_calls = [0]

    async def _never_called(_snap: PonderSnapshot) -> dict[str, Any]:
        ponder_calls[0] += 1
        return {"strategic_note": "unexpected", "tactical_hint": "", "skill_patch_idea": ""}

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_never_called)
    call_no = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_no
        call_no += 1
        if call_no == 1:
            return _tool_resp(
                [
                    _tc(
                        "a1",
                        "act",
                        {
                            "summary": "act",
                            "thought": "t",
                            "steps": [{"op": "click", "mark": "B1"}],
                        },
                    )
                ]
            )
        if call_no == 2:
            return _tool_resp(
                [
                    _tc(
                        "w2",
                        "wait_screen",
                        {"duration_ms": 200, "reason": "wait", "summary": "wait"},
                    )
                ]
            )
        return _tool_resp([_tc("f3", "finish", {"status": "completed", "summary": "done"})])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(
                    step_delay_s=0.0,
                    click_gap_ms=0,
                    post_batch_verify_wait_s=0.01,
                    post_act_settle_max_wait_s=0.2,
                    turn_ready_poll_interval_s=0.01,
                    turn_ready_settle_polls=1,
                ),
                grounder=grounder,  # type: ignore[arg-type]
                ponderer=ponderer,
                client=client,
            )
            res = await agent.run(goal="Default ponder off", max_steps=4)
    finally:
        await ponderer.aclose()

    assert res.ok is True
    assert ponder_calls[0] == 0
    assert ponderer.calls_started == 0


@pytest.mark.asyncio
async def test_p03_shared_gateway_lock_serializes_ponder_and_cancels_under_50ms() -> None:
    """Shared gateway_lock enforces max_in_flight==1 and StopSignal cancels lock wait <50ms."""
    stop = StopSignal()
    shared_lock = asyncio.Lock()
    in_flight = 0
    max_in_flight = 0
    post_entered = asyncio.Event()

    async def _slow_ponder(_snap: PonderSnapshot) -> dict[str, Any]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.06)
            return {"strategic_note": "ok", "tactical_hint": "", "skill_patch_idea": ""}
        finally:
            in_flight -= 1

    class _CountingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            _ = request
            post_entered.set()
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.04)
                return _tool_resp([_tc("f", "finish", {"status": "completed", "summary": "ok"})])
            finally:
                in_flight -= 1

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_slow_ponder, gateway_lock=shared_lock)
    transport = _StubTransport([_frame(40)])

    try:
        async with httpx.AsyncClient(transport=_CountingTransport()) as client:
            agent = UnifiedGeneralAgent(
                transport=transport,
                stop_signal=stop,
                endpoint_url="https://mock.local/v1/chat/completions",
                api_key="sk-test",
                config=GeneralAgentConfig(enable_idle_ponder=True, step_delay_s=0.0),
                ponderer=ponderer,
                gateway_lock=shared_lock,
                client=client,
            )
            assert ponderer.start(
                PonderSnapshot(
                    source_scene_hash="h_lock",
                    scene_text="scene",
                    history_tail="",
                    feedback_or_error="",
                    goal="serialize",
                    created_at_mono=time.monotonic(),
                    source_step=1,
                )
            )
            await asyncio.sleep(0.01)
            status, payload, err = await agent._post_llm(
                client,
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                tool_choice="auto",
                timeout_s=5.0,
            )
            assert status == 200 and payload is not None and err == ""
            assert max_in_flight == 1

            # Verify StopSignal cancels _post_llm blocked on _gateway_lock in <50ms.
            post_entered.clear()
            stop.register_callback(agent._on_stop_signal)
            await shared_lock.acquire()
            try:
                post_task = asyncio.create_task(
                    agent._post_llm(
                        client,
                        messages=[{"role": "user", "content": "blocked"}],
                        tools=[],
                        tool_choice="auto",
                        timeout_s=10.0,
                    )
                )
                await asyncio.sleep(0.02)
                t_stop_box: list[float] = []

                def _trigger() -> None:
                    t_stop_box.append(time.perf_counter())
                    stop.trigger_stop("escape_hotkey")

                th = threading.Thread(target=_trigger)
                th.start()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(post_task, timeout=1.0)
                elapsed_ms = (time.perf_counter() - t_stop_box[0]) * 1000.0
                th.join(timeout=1.0)
            finally:
                shared_lock.release()
                stop.unregister_callback(agent._on_stop_signal)

            assert elapsed_ms < 50.0, f"Waiting on _gateway_lock took {elapsed_ms:.2f}ms to cancel"
            assert not post_entered.is_set()
    finally:
        await ponderer.aclose()


@pytest.mark.asyncio
async def test_p13_zoom_fallback_retry_preserves_step_reasoning_effort() -> None:
    """zoom_fallback_retried preserves the step's escalated/configured reasoning_effort."""
    pkt = _make_packet(scene_hash="h_zoom", with_action_bar=True, with_grid=False)
    grounder = _StubGrounder([pkt])
    transport = _StubTransport([_frame(40)])
    stop = StopSignal()
    seen_efforts: list[str] = []
    call_idx = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        body = json.loads(req.content.decode("utf-8"))
        seen_efforts.append(str(body.get("reasoning_effort")))
        call_idx += 1
        if call_idx == 1:
            return _tool_resp(
                [
                    _tc(
                        "z1",
                        "zoom_inspect",
                        {"x1": 100, "y1": 100, "x2": 300, "y2": 300, "reason": "inspect"},
                    )
                ]
            )
        if call_idx == 2:
            return httpx.Response(400, text="multimodal follow-up unsupported")
        return _tool_resp([_tc("f1", "finish", {"status": "completed", "summary": "done"})])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        agent = UnifiedGeneralAgent(
            transport=transport,
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            config=GeneralAgentConfig(
                model="auto/kimi-k3.2-flash",
                reasoning_effort="low",
                enable_deep_turn_escalation=True,
                step_delay_s=0.0,
            ),
            grounder=grounder,  # type: ignore[arg-type]
            client=client,
        )
        res = await agent.run(goal="Verify zoom fallback effort", max_steps=2)

    assert res.ok is True
    assert agent.zoom_image_supported is False
    assert seen_efforts == ["medium", "medium", "medium"]


@pytest.mark.asyncio
async def test_p01_ponderer_truncated_length_returns_none_and_keeps_count() -> None:
    """IdlePonderer treats finish_reason='length' as None without incrementing calls_succeeded."""
    stop = StopSignal()

    def _truncated(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": '{"strategic_note":"cut'},
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_truncated)) as client:
        ponderer = IdlePonderer(
            stop_signal=stop,
            endpoint_url="https://mock.local/v1/chat/completions",
            api_key="sk-test",
            client=client,
        )
        try:
            assert ponderer.start(
                PonderSnapshot(
                    source_scene_hash="h_len",
                    scene_text="scene",
                    history_tail="",
                    feedback_or_error="",
                    goal="test",
                    created_at_mono=time.monotonic(),
                    source_step=1,
                )
            )
            await asyncio.sleep(0.05)
            assert ponderer.calls_succeeded == 0
            assert ponderer.latest_note is None
        finally:
            await ponderer.aclose()
