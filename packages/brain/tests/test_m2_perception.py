"""Offline unit tests for M2 perception profiles, ChangeGate, SafeAnchorResolver, and Observer."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import cv2
import httpx
import numpy as np
import pytest
from pydantic import SecretStr

from lingpaw.config import LingPawSettings
from lingpaw.perception import (
    ChangeGate,
    HybridGameObserver,
    ItemCategory,
    NormalizedPoint,
    ObservedGameState,
    SafeAnchorResolver,
    build_state_snapshot,
    encode_frame_jpeg_b64,
    load_rules_snapshot,
    load_slot_map,
    roi_mae_diff,
)
from lingpaw.safety.models import MatchPhase

_TEST_API_KEY = "sk-lingpaw-test-super-secret-9876543210"


def _make_settings() -> LingPawSettings:
    return LingPawSettings(
        _env_file=None,  # type: ignore[call-arg]
        llm_base_url="http://127.0.0.1:3425/v1",
        llm_api_key=SecretStr(_TEST_API_KEY),
        fast_model="auto/deepseek-v4.1-flash",
        llm_timeout_seconds=10.0,
    )


def _make_frame(
    width: int = 1920,
    height: int = 1080,
    fill: tuple[int, int, int] = (24, 30, 44),
) -> np.ndarray:
    frame = np.empty((height, width, 3), dtype=np.uint8)
    frame[:, :] = fill
    return frame


def _gateway_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-m2-test",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 320, "completion_tokens": 110, "total_tokens": 430},
        },
    )


# ---------------------------------------------------------------------------
# 1. Versioned Profiles & Snapshot Bridge
# ---------------------------------------------------------------------------


def test_load_slot_map_metadata_and_layout() -> None:
    slot_map = load_slot_map()
    assert slot_map.meta.game == "jcc"
    assert slot_map.meta.region == "cn"
    assert slot_map.meta.season == "S19_prism_music"
    assert slot_map.meta.patch == "2026-12"
    assert slot_map.meta.mode == "standard_match"
    assert slot_map.meta.source
    assert slot_map.meta.updated_at

    expected_buttons = {
        "start_match",
        "accept_queue",
        "buy_xp",
        "refresh_shop",
        "toggle_shop",
        "close_known_popup",
        "confirm_reconnect",
        "end_return_lobby",
        "sell_zone",
    }
    assert expected_buttons.issubset(slot_map.buttons.keys())
    assert len(slot_map.shop_slots) == 5
    assert len(slot_map.bench_slots) == 9
    assert len(slot_map.board_grid) == 4
    assert all(len(row) == 7 for row in slot_map.board_grid)
    assert len(slot_map.item_slots) == 10
    assert len(slot_map.choice_slots) == 3
    assert len(slot_map.choice_clamp_boxes) == 3
    assert len(slot_map.carousel_ring) >= 1
    expected_rois = {
        "hud_top",
        "shop_bar",
        "gold_box",
        "bench_bar",
        "board_area",
        "item_bar",
        "modal_center",
    }
    assert expected_rois <= set(slot_map.rois.keys())


def test_load_rules_snapshot_metadata_and_keywords() -> None:
    rules = load_rules_snapshot()
    assert rules.meta.game == "jcc"
    assert rules.meta.region == "cn"
    assert rules.meta.season == "S19_prism_music"
    assert rules.meta.patch == "2026-12"
    assert rules.meta.mode == "standard_match"
    assert rules.meta.source
    assert rules.meta.updated_at

    assert rules.star_up_copies == 3
    assert rules.max_level == 10
    assert rules.xp_cost == 4
    assert rules.refresh_cost == 2
    assert rules.max_bench_slots == 9
    assert rules.max_items_per_unit == 3
    assert "拆卸器" in rules.consumable_keywords
    assert "窃贼手套" in rules.thief_gloves_keywords
    assert "充值" in rules.sensitive_ui_keywords
    assert "微信支付" in rules.sensitive_ui_keywords
    assert len(rules.recommended_comps) >= 4
    assert len(rules.component_items) >= 8
    assert len(rules.basic_recipes) >= 10


def test_build_state_snapshot_deterministic_signatures() -> None:
    obs = ObservedGameState(
        phase=MatchPhase.PVP_PREP,
        confidence=0.92,
        frame_width=1920,
        frame_height=1080,
        gold=30,
        level=6,
        shop_cards=[{"slot": 0, "name": "阿狸", "cost": 4, "empty": False}],  # type: ignore[list-item]
        bench_units=[{"slot": 1, "name": "妮蔻", "star": 1, "item_count": 0}],  # type: ignore[list-item]
        board_units=[{"row": 0, "col": 3, "name": "贾克斯", "star": 2, "item_count": 1}],  # type: ignore[list-item]
        item_slots=[{"slot": 0, "name": "暴风大剑", "category": ItemCategory.COMPONENT}],  # type: ignore[list-item]
    )
    snap = build_state_snapshot(obs, frame_id=7, state_revision=3, captured_at_monotonic=10.5)
    assert snap.phase is MatchPhase.PVP_PREP
    assert "phase:pvp_prep" in snap.target_signatures
    assert "shop:0" in snap.target_signatures
    assert "bench:1" in snap.target_signatures
    assert "board:0:3" in snap.target_signatures
    assert "item:0" in snap.target_signatures


# ---------------------------------------------------------------------------
# 2. ChangeGate, roi_mae_diff, and encode_frame_jpeg_b64
# ---------------------------------------------------------------------------


def test_change_gate_static_debounce_and_force() -> None:
    gate = ChangeGate(diff_threshold=2.5, debounce_s=0.15)
    frame_a = _make_frame(fill=(20, 20, 20))
    frame_b = _make_frame(fill=(140, 140, 140))

    # First frame always accepted.
    ok, diff = gate.should_observe(frame_a, 1.00)
    assert ok is True
    assert diff >= 2.5

    # Static frame suppressed even well past debounce window.
    ok, diff = gate.should_observe(frame_a, 1.50)
    assert ok is False
    assert diff == pytest.approx(0.0)

    # Changed frame within 150ms debounce window after acceptance is suppressed.
    ok, diff = gate.should_observe(frame_b, 1.08)
    assert ok is False
    assert diff > 100.0

    # force=True bypasses debounce window and updates baseline.
    ok, diff = gate.should_observe(frame_b, 1.10, force=True)
    assert ok is True
    assert diff > 100.0

    # Same frame_b is now static and suppressed.
    ok, diff = gate.should_observe(frame_b, 1.40)
    assert ok is False
    assert diff == pytest.approx(0.0)

    # New change passes once >= 150ms elapsed since last accepted frame (1.10 -> 1.26).
    ok, diff = gate.should_observe(frame_a, 1.26)
    assert ok is True
    assert diff > 100.0

    # force=True also bypasses static threshold.
    ok, diff = gate.should_observe(frame_a, 1.27, force=True)
    assert ok is True
    assert diff == pytest.approx(0.0)


def test_roi_mae_diff_isolates_local_change() -> None:
    slot_map = load_slot_map()
    frame_a = _make_frame(1920, 1080, fill=(30, 30, 30))
    frame_b = frame_a.copy()

    # Paint a bright rectangle inside gold_box only.
    gx1, gy1, gx2, gy2 = slot_map.rois["gold_box"].as_tuple()
    cv2.rectangle(
        frame_b,
        (int(gx1 * 1920) + 5, int(gy1 * 1080) + 5),
        (int(gx2 * 1920) - 5, int(gy2 * 1080) - 5),
        (240, 240, 240),
        thickness=-1,
    )

    gold_diff = roi_mae_diff(frame_a, frame_b, slot_map.rois["gold_box"].as_tuple())
    hud_diff = roi_mae_diff(frame_a, frame_b, slot_map.rois["hud_top"].as_tuple())
    assert gold_diff > 100.0
    assert hud_diff == pytest.approx(0.0)


def test_encode_frame_jpeg_b64_resizes_and_is_compact() -> None:
    frame = _make_frame(1920, 1080, fill=(32, 48, 72))
    cv2.rectangle(frame, (100, 100), (1800, 950), (180, 150, 90), thickness=4)

    b64_str = encode_frame_jpeg_b64(frame, max_width=1280, quality=82)
    raw_bytes = base64.b64decode(b64_str)
    assert raw_bytes.startswith(b"\xff\xd8")  # JPEG SOI marker
    assert len(raw_bytes) < 150_000

    decoded = cv2.imdecode(np.frombuffer(raw_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape[1] == 1280
    assert decoded.shape[0] == 720


# ---------------------------------------------------------------------------
# 3. SafeAnchorResolver (1920x1080 & 1920x1092, clamping + fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("width", "height"), [(1920, 1080), (1920, 1092)])
def test_safe_anchor_resolver_all_targets_and_clamping(width: int, height: int) -> None:
    slot_map = load_slot_map()
    resolver = SafeAnchorResolver(slot_map)

    # Static allowlisted buttons scale cleanly across both resolutions.
    start_px = resolver.button("start_match", width, height)
    assert start_px == (round(0.9 * width), round(0.91 * height))
    assert resolver.button("buy_xp", width, height) == (
        round(0.227 * width),
        round(0.868 * height),
    )
    assert resolver.button("refresh_shop", width, height) == (
        round(0.227 * width),
        round(0.948 * height),
    )
    assert resolver.button("toggle_shop", width, height) == (
        round(0.86 * width),
        round(0.92 * height),
    )
    assert resolver.button("sell_zone", width, height) == (
        round(0.556 * width),
        round(0.91 * height),
    )
    assert resolver.button("satchel", width, height) == (
        round(0.026 * width),
        round(0.13 * height),
    )

    # Indexed slots resolve within frame bounds.
    sx, sy = resolver.shop_slot(2, width, height)
    assert 0 <= sx < width and 0 <= sy < height
    bx, by = resolver.bench_slot(8, width, height)
    assert 0 <= bx < width and 0 <= by < height
    gx, gy = resolver.board_cell(3, 6, width, height)
    assert 0 <= gx < width and 0 <= gy < height
    ix, iy = resolver.item_slot(9, width, height)
    assert 0 <= ix < width and 0 <= iy < height
    cx, cy = resolver.choice_slot(1, width, height)
    assert 0 <= cx < width and 0 <= cy < height
    rx, ry = resolver.carousel_ring(0, width, height)
    assert 0 <= rx < width and 0 <= ry < height

    # Dynamic anchor INSIDE allowlisted clamp box is accepted.
    in_bounds_anchors = {
        "start_match": NormalizedPoint(nx=0.85, ny=0.90),
        "accept_queue": NormalizedPoint(nx=0.48, ny=0.70),
        "end_return_lobby": NormalizedPoint(nx=0.45, ny=0.85),
        "close_known_popup": NormalizedPoint(nx=0.52, ny=0.72),
        "confirm_reconnect": NormalizedPoint(nx=0.51, ny=0.66),
        "choice_0": NormalizedPoint(nx=0.22, ny=0.38),
    }
    assert resolver.button("start_match", width, height, anchors=in_bounds_anchors) == (
        round(0.85 * width),
        round(0.90 * height),
    )
    assert resolver.button("accept_queue", width, height, anchors=in_bounds_anchors) == (
        round(0.48 * width),
        round(0.70 * height),
    )
    assert resolver.choice_slot(0, width, height, anchors=in_bounds_anchors) == (
        round(0.22 * width),
        round(0.38 * height),
    )

    # Dynamic anchor OUTSIDE allowlisted clamp box is REJECTED and falls back to default.
    out_of_bounds_anchors = {
        "start_match": NormalizedPoint(nx=0.10, ny=0.10),
        "end_return_lobby": NormalizedPoint(nx=0.95, ny=0.10),
        "choice_0": NormalizedPoint(nx=0.25, ny=0.52),  # below y=0.46 details-button guard
        # Fixed button without clamp_box must also ignore any dynamic anchor.
        "buy_xp": NormalizedPoint(nx=0.50, ny=0.50),
    }
    assert resolver.button("start_match", width, height, anchors=out_of_bounds_anchors) == start_px
    assert resolver.button("end_return_lobby", width, height, anchors=out_of_bounds_anchors) == (
        round(0.50 * width),
        round(0.88 * height),
    )
    assert resolver.choice_slot(0, width, height, anchors=out_of_bounds_anchors) == (
        round(0.25 * width),
        round(0.38 * height),
    )
    assert resolver.button("buy_xp", width, height, anchors=out_of_bounds_anchors) == (
        round(0.227 * width),
        round(0.868 * height),
    )


def test_safe_anchor_resolver_rejects_unknown_targets_and_bad_indices() -> None:
    resolver = SafeAnchorResolver(load_slot_map())
    with pytest.raises(ValueError, match="not in the allowlisted"):
        resolver.button("recharge_store", 1920, 1080)
    with pytest.raises(ValueError, match="not in the allowlisted"):
        resolver.resolve_target("free_click_anywhere", 1920, 1080)
    with pytest.raises(ValueError, match="out of range"):
        resolver.shop_slot(5, 1920, 1080)
    with pytest.raises(ValueError, match="out of range"):
        resolver.board_cell(4, 0, 1920, 1080)
    with pytest.raises(ValueError, match="out of range"):
        resolver.choice_slot(3, 1920, 1080)


# ---------------------------------------------------------------------------
# 4. HybridGameObserver (MockTransport offline verification)
# ---------------------------------------------------------------------------


async def test_observer_payload_and_pvp_prep_with_item_classification() -> None:
    captured_requests: list[dict[str, Any]] = []
    captured_headers: list[dict[str, str]] = []

    vlm_payload = {
        "phase": "pvp_prep",
        "confidence": 0.94,
        "stage_round": "3-2",
        "t_rem_seconds": 21.5,
        "gold": 34,
        "hp": 78,
        "level": 6,
        "xp_progress": "12/20",
        "board_count": 5,
        "shop_open": True,
        "shop_locked": False,
        "free_refresh_available": False,
        "shop_cards": [
            {"slot": 0, "name": "萨勒芬妮", "cost": 2, "empty": False},
            {"slot": 1, "name": "阿狸", "cost": 4, "empty": False},
            {"slot": 2, "name": "", "cost": 0, "empty": True},
        ],
        "bench_units": [
            {"slot": 0, "name": "妮蔻", "star": 1, "item_count": 0, "has_thief_gloves": False}
        ],
        "board_units": [
            {
                "row": 0,
                "col": 3,
                "name": "贾克斯",
                "star": 2,
                "item_count": 1,
                "has_thief_gloves": False,
            }
        ],
        "item_slots": [
            # Deliberately mislabeled as 'component' by VLM to verify deterministic override!
            {"slot": 0, "name": "装备拆卸器", "category": "component"},
            {"slot": 1, "name": "光明窃贼手套", "category": "completed"},
            {"slot": 2, "name": "暴风大剑", "category": "unknown"},
            {"slot": 3, "name": "正义之手", "category": "unknown"},
        ],
        "action_anchors": {"start_match": [0.88, 0.90]},
        "summary": "3-2 备战，经济良好",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        captured_requests.append(json.loads(request.content.decode("utf-8")))
        # Wrap in markdown fences to verify tolerant JSON extraction.
        fenced = f"```json\n{json.dumps(vlm_payload, ensure_ascii=False)}\n```"
        return _gateway_response(fenced)

    observer = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(handler),
    )
    frame = _make_frame(1920, 1092)
    obs = await observer.observe_frame(frame, extra_hint="prev=3-1")

    # Verify M0-A gateway request contract.
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["model"] == "auto/deepseek-v4.1-flash"
    assert req["reasoning_effort"] == "none"
    assert req["response_format"] == {"type": "json_object"}
    assert captured_headers[0]["authorization"] == f"Bearer {_TEST_API_KEY}"

    user_parts = req["messages"][1]["content"]
    assert isinstance(user_parts, list)
    image_part = next(p for p in user_parts if p["type"] == "image_url")
    assert image_part["image_url"]["url"].startswith("data:image/jpeg;base64,")

    # Verify parsed fields & frame dimensions.
    assert obs.phase is MatchPhase.PVP_PREP
    assert obs.confidence == pytest.approx(0.94)
    assert obs.frame_width == 1920
    assert obs.frame_height == 1092
    assert obs.gold == 34
    assert obs.level == 6
    assert len(obs.shop_cards) == 3
    assert len(obs.bench_units) == 1
    assert len(obs.board_units) == 1

    # Verify deterministic item classification overrides.
    by_slot = {item.slot: item.category for item in obs.item_slots}
    assert by_slot[0] is ItemCategory.CONSUMABLE
    assert by_slot[1] is ItemCategory.THIEF_GLOVES
    assert by_slot[2] is ItemCategory.COMPONENT
    assert by_slot[3] is ItemCategory.COMPLETED


async def test_observer_forces_hard_stopped_on_sensitive_keyword_and_flag() -> None:
    # Case 1: VLM says 'known_popup' with high confidence, but popup_text hits sensitive keyword.
    payload_kw = {
        "phase": "known_popup",
        "confidence": 0.95,
        "popup_text": "立即使用微信支付充值 6480 点券",
        "sensitive_detected": False,
        "summary": "弹窗提示",
    }

    observer_kw = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _req: _gateway_response(json.dumps(payload_kw, ensure_ascii=False))
        ),
    )
    obs_kw = await observer_kw.observe_frame(_make_frame(1920, 1080))
    assert obs_kw.phase is MatchPhase.HARD_STOPPED
    assert obs_kw.sensitive_detected is True

    # Case 2: Low confidence + sensitive_detected=True MUST still be HARD_STOPPED.
    payload_flag = {
        "phase": "lobby",
        "confidence": 0.30,
        "sensitive_detected": True,
        "summary": "疑似商城界面",
    }
    observer_flag = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _req: _gateway_response(json.dumps(payload_flag, ensure_ascii=False))
        ),
    )
    obs_flag = await observer_flag.observe_frame(_make_frame(1920, 1080))
    assert obs_flag.phase is MatchPhase.HARD_STOPPED
    assert obs_flag.sensitive_detected is True


async def test_observer_forces_paused_unknown_on_low_confidence() -> None:
    low_conf_prep = {
        "phase": "pvp_prep",
        "confidence": 0.42,
        "summary": "画面模糊",
    }
    observer = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _req: _gateway_response(json.dumps(low_conf_prep, ensure_ascii=False))
        ),
    )
    obs = await observer.observe_frame(_make_frame(1920, 1080))
    assert obs.phase is MatchPhase.PAUSED_UNKNOWN

    # Known loading/combat transition stays exempt from low-confidence pause.
    low_conf_loading = {
        "phase": "loading",
        "confidence": 0.45,
        "summary": "过场加载中",
    }
    observer_loading = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _req: _gateway_response(json.dumps(low_conf_loading, ensure_ascii=False))
        ),
    )
    obs_loading = await observer_loading.observe_frame(_make_frame(1920, 1080))
    assert obs_loading.phase is MatchPhase.LOADING


async def test_observer_never_leaks_api_key_in_errors_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            text=(
                f"Upstream rejected Authorization: Bearer {_TEST_API_KEY} "
                f"(api_key={_TEST_API_KEY})"
            ),
        )

    observer = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(failing_handler),
    )
    with caplog.at_level(logging.WARNING):
        obs = await observer.observe_frame(_make_frame(1920, 1080))

    assert obs.phase is MatchPhase.PAUSED_UNKNOWN
    assert obs.confidence == pytest.approx(0.0)
    assert _TEST_API_KEY not in obs.summary
    assert _TEST_API_KEY not in caplog.text
    assert "[REDACTED]" in obs.summary

    def raising_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed with Bearer {_TEST_API_KEY}")

    observer_net = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(raising_handler),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        obs_net = await observer_net.observe_frame(_make_frame(1920, 1080))

    assert obs_net.phase is MatchPhase.PAUSED_UNKNOWN
    assert _TEST_API_KEY not in obs_net.summary
    assert _TEST_API_KEY not in caplog.text
    assert "[REDACTED]" in obs_net.summary


def test_observer_sync_helper_works_offline() -> None:
    payload = {
        "phase": "lobby",
        "confidence": 0.91,
        "action_anchors": {"start_match": [0.90, 0.91]},
        "summary": "棱彩音乐盛典标准匹配大厅",
    }
    observer = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _req: _gateway_response(json.dumps(payload, ensure_ascii=False))
        ),
    )
    obs = observer.observe_frame_sync(_make_frame(1920, 1080))
    assert obs.phase is MatchPhase.LOBBY
    assert obs.action_anchors["start_match"].nx == pytest.approx(0.90)
