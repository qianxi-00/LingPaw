"""Offline unit tests for LingPaw v2 perception (grid, compact models, playbook, observer)."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import cv2
import httpx
import numpy as np
import pytest
from pydantic import SecretStr, ValidationError

from lingpaw.config import LingPawSettings
from lingpaw.perception import (
    BatchStepOp,
    BatchStepSpec,
    CompactObservation,
    HybridGameObserver,
    MatchPlaybookMemory,
    V2FastObserver,
    build_state_snapshot,
    build_v2_system_prompt,
    detect_shop_slot_emptied,
    detect_stage_or_modal_shift,
    load_rules_snapshot,
    load_slot_map,
    render_annotated_frame,
    shop_card_cost_features,
    shop_slot_cost_bar_roi,
)
from lingpaw.perception.observer import _normalize_compact_observation
from lingpaw.safety.models import MatchPhase

_TEST_API_KEY = "sk-lingpaw-v2-secret-token-0123456789"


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
    height: int = 1092,
    fill: tuple[int, int, int] = (28, 36, 48),
) -> np.ndarray:
    frame = np.empty((height, width, 3), dtype=np.uint8)
    frame[:, :] = fill
    return frame


def _gateway_response(
    content: str,
    *,
    prompt_tokens: int = 1600,
    completion_tokens: int = 190,
    cached_tokens: int = 1280,
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-v2-vision-test",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
            },
        },
    )


# ---------------------------------------------------------------------------
# 1. grid_overlay.py (R-V2-03, R-V2-04, R-V2-06)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("in_w", "in_h", "out_w", "out_h"),
    [(1920, 1092, 1280, 728), (1920, 1080, 1280, 720)],
)
def test_render_annotated_frame_zero_letterbox_and_dots(
    in_w: int,
    in_h: int,
    out_w: int,
    out_h: int,
) -> None:
    slot_map = load_slot_map()
    src = _make_frame(in_w, in_h, fill=(45, 75, 80))
    src_copy = src.copy()

    with_dots = render_annotated_frame(src, slot_map, target_width=1280, draw_board_dots=True)
    without_dots = render_annotated_frame(src, slot_map, target_width=1280, draw_board_dots=False)

    # Original frame is never mutated.
    assert np.array_equal(src, src_copy)

    # Exact proportional zero-letterbox dimensions.
    assert with_dots.shape == (out_h, out_w, 3)
    assert without_dots.shape == (out_h, out_w, 3)

    # Board & bench dots materially alter pixels at calibrated centers.
    assert not np.array_equal(with_dots, without_dots)
    bx, by = slot_map.board_grid[1][3].to_pixels(out_w, out_h)
    assert not np.array_equal(with_dots[by, bx], without_dots[by, bx])
    bench_x, bench_y = slot_map.bench_slots[4].to_pixels(out_w, out_h)
    assert not np.array_equal(with_dots[bench_y, bench_x], without_dots[bench_y, bench_x])

    # Top edge ruler ticks differ from plain uniform background.
    plain_resized = cv2.resize(src, (out_w, out_h), interpolation=cv2.INTER_AREA)
    assert not np.array_equal(without_dots[:24, :], plain_resized[:24, :])


def test_detect_shop_slot_emptied_and_strobe_immunity() -> None:
    slot_map = load_slot_map()
    w, h = 1920, 1092
    before = _make_frame(w, h, fill=(22, 24, 28))

    # Paint a realistic vibrant shop card cost bar with crisp border & cost text in slot 2.
    roi = shop_slot_cost_bar_roi(2, slot_map)
    x1, y1 = round(roi.x1 * w), round(roi.y1 * h)
    x2, y2 = round(roi.x2 * w), round(roi.y2 * h)
    cv2.rectangle(before, (x1 + 2, y1 + 2), (x2 - 2, y2 - 2), (20, 90, 230), thickness=-1)
    cv2.rectangle(before, (x1 + 2, y1 + 2), (x2 - 2, y2 - 2), (255, 240, 160), thickness=2)
    cv2.putText(
        before,
        "BARDE 2G",
        (x1 + 10, (y1 + y2) // 2 + 6),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )

    sat_before, edge_before = shop_card_cost_features(before, 2, slot_map)
    assert sat_before > 0.50
    assert edge_before > 0.04

    # Case 1: Card bought -> dark low-saturation empty slot -> True!
    after_emptied = _make_frame(w, h, fill=(22, 24, 28))
    assert detect_shop_slot_emptied(before, after_emptied, 2, slot_map) is True

    # Case 2: S19 stage lighting strobe (+22 brightness jitter across entire frame) -> False!
    after_strobe = np.clip(before.astype(np.int16) + 22, 0, 255).astype(np.uint8)
    assert detect_shop_slot_emptied(before, after_strobe, 2, slot_map) is False

    # Case 3: Already-empty slot stays empty -> False!
    assert detect_shop_slot_emptied(after_emptied, after_emptied, 2, slot_map) is False


def test_detect_stage_or_modal_shift() -> None:
    slot_map = load_slot_map()
    w, h = 1920, 1092
    ref = _make_frame(w, h, fill=(30, 38, 52))

    # Identical / mild jitter -> None.
    mild = np.clip(ref.astype(np.int16) + 5, 0, 255).astype(np.uint8)
    assert detect_stage_or_modal_shift(ref, ref, slot_map) is None
    assert detect_stage_or_modal_shift(ref, mild, slot_map) is None

    # Paint a bright combat banner in hud_top only -> "hud_stage_shift".
    hud_frame = ref.copy()
    hx1, hy1, hx2, hy2 = slot_map.rois["hud_top"].as_tuple()
    cv2.rectangle(
        hud_frame,
        (round(hx1 * w), round(hy1 * h)),
        (round(hx2 * w), round(hy2 * h)),
        (230, 210, 140),
        thickness=-1,
    )
    assert detect_stage_or_modal_shift(ref, hud_frame, slot_map) == "hud_stage_shift"

    # Localized board hex highlight / star-up glow inside modal_center ONLY (wings untouched,
    # overall modal_mae < 48) MUST NOT falsely abort the batch -> None!
    board_glow = ref.copy()
    cv2.rectangle(
        board_glow,
        (round(0.32 * w), round(0.38 * h)),
        (round(0.68 * w), round(0.60 * h)),
        (170, 195, 225),
        thickness=-1,
    )
    assert detect_stage_or_modal_shift(ref, board_glow, slot_map) is None

    # Full-screen dimmed modal popup (moderate center change >= 22 AND peripheral wings dimmed >= 8)
    # -> "modal_popup_shift"!
    dimmed_modal = np.clip(ref.astype(np.int16) - 18, 0, 255).astype(np.uint8)
    mx1, my1, mx2, my2 = slot_map.rois["modal_center"].as_tuple()
    cv2.rectangle(
        dimmed_modal,
        (round(0.20 * w), round(0.28 * h)),
        (round(0.80 * w), round(0.55 * h)),
        (120, 125, 145),
        thickness=-1,
    )
    assert detect_stage_or_modal_shift(ref, dimmed_modal, slot_map) == "modal_popup_shift"

    # Extreme full-center modal popup (modal_mae >= 48) -> "modal_popup_shift".
    modal_frame = ref.copy()
    cv2.rectangle(
        modal_frame,
        (round(mx1 * w), round(my1 * h)),
        (round(mx2 * w), round(my2 * h)),
        (210, 190, 240),
        thickness=-1,
    )
    assert detect_stage_or_modal_shift(ref, modal_frame, slot_map) == "modal_popup_shift"


# ---------------------------------------------------------------------------
# 2. Compact models & helpers (R-V2-01, R-V2-12)
# ---------------------------------------------------------------------------


def test_compact_observation_parsing_and_bridge() -> None:
    compact = CompactObservation(
        phase=MatchPhase.PVP_PREP,
        conf=0.95,
        round="3-2",
        t_rem=24.0,
        gold=52,
        hp=84,
        lvl=6,
        board_cnt=6,
        satchel_open=True,
        shop_open=True,
        sensitive=False,
        shop=["俄洛伊:1", "", "巴德：2", "璐璐:3", ""],
        items=["反曲之弓", "装备重铸器"],
        choices=[],
        pill="3-2 稳50利息，先买巴德和璐璐",
        note_delta="拿到棱彩门票",
        steps=[
            BatchStepSpec(op=BatchStepOp.SLOT_TAP, target="shop_2"),
            BatchStepSpec(op=BatchStepOp.SLOT_TAP, target="shop_3"),
        ],
    )
    cards = compact.parsed_shop_cards()
    assert len(cards) == 5
    assert (cards[0].name, cards[0].cost, cards[0].empty) == ("俄洛伊", 1, False)
    assert cards[1].empty is True
    assert (cards[2].name, cards[2].cost, cards[2].empty) == ("巴德", 2, False)
    assert (cards[3].name, cards[3].cost, cards[3].empty) == ("璐璐", 3, False)
    assert cards[4].empty is True

    full_obs = compact.to_observed_game_state()
    assert full_obs.phase is MatchPhase.PVP_PREP
    assert full_obs.gold == 52
    assert full_obs.level == 6
    assert len(full_obs.shop_cards) == 5
    assert [it.name for it in full_obs.item_slots] == ["反曲之弓", "装备重铸器"]
    snap = build_state_snapshot(full_obs, frame_id=1, state_revision=1, captured_at_monotonic=1.0)
    assert "shop:2" in snap.target_signatures

    with pytest.raises(ValidationError):
        CompactObservation.model_validate(
            {"phase": "pvp_prep", "conf": 0.9, "unknown_extra_field": 123}
        )


def test_compact_observation_and_normalizer_bench_cnt_bounds() -> None:
    # Default is None for backward compatibility.
    default_obs = CompactObservation(phase=MatchPhase.PVP_PREP, conf=0.9)
    assert default_obs.bench_cnt is None

    # Valid boundary values 0 and 9 pass strict validation.
    for valid_cnt in (0, 4, 9):
        obs = CompactObservation(phase=MatchPhase.PVP_PREP, conf=0.9, bench_cnt=valid_cnt)
        assert obs.bench_cnt == valid_cnt

    # Out-of-range values are rejected by CompactObservation.
    for invalid_cnt in (-1, 10):
        with pytest.raises(ValidationError):
            CompactObservation(phase=MatchPhase.PVP_PREP, conf=0.9, bench_cnt=invalid_cnt)

    # _normalize_compact_observation parses bench_cnt, bench_count alias, and nullifies invalid.
    for raw_payload, expected in (
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": 0}, 0),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": "5"}, 5),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": 9}, 9),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_count": 3}, 3),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": 2, "bench_count": 7}, 2),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": -1}, None),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": 10}, None),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": "bad"}, None),
        ({"phase": "pvp_prep", "conf": 0.9, "bench_cnt": True}, None),
    ):
        norm = _normalize_compact_observation(raw_payload, frame_width=1920, frame_height=1092)
        assert norm["bench_cnt"] == expected
        validated = CompactObservation.model_validate(norm)
        assert validated.bench_cnt == expected


# ---------------------------------------------------------------------------
# 3. Static S19 System Prompt & Append-Only MatchPlaybookMemory (R-V2-12)
# ---------------------------------------------------------------------------


def test_build_v2_system_prompt_covers_s19_and_crosses_cache_threshold() -> None:
    rules = load_rules_snapshot()
    prompt = build_v2_system_prompt(rules)

    # Static & deterministic.
    assert prompt == build_v2_system_prompt(rules)
    # >= 2200 chars (~1150-1300 tokens) to cross DeepSeek's 1024-token KV cache line on Turn 1.
    assert len(prompt) >= 2200

    for comp in rules.component_items:
        assert comp in prompt
    for recipe in rules.basic_recipes:
        assert recipe in prompt
    for guide in rules.recommended_comps:
        assert guide.name in prompt

    assert "satchel_open" in prompt
    assert "y∈[250, 460]" in prompt
    assert "B0..B8" in prompt
    assert "R0C0..R3C6" in prompt
    assert "窃贼手套" in prompt
    assert "均严禁作为equip_item自动拖拽（留给人工处理）" in prompt
    assert "仅可给0装备英雄" not in prompt
    assert "沿小小英雄走向越过法球30~40归一化单位点空地穿球拾取" in prompt
    assert '"bench_cnt": 0..9|null' in prompt
    assert "拆卸器" in prompt
    assert "Pyke" in prompt or "派克" in prompt


def test_match_playbook_memory_strict_prefix_immutability_over_15_turns() -> None:
    rules = load_rules_snapshot()
    system_prompt = build_v2_system_prompt(rules)
    playbook = MatchPlaybookMemory()

    prev_prefix = playbook.build_prefix_messages(system_prompt)
    assert len(prev_prefix) == 1
    assert prev_prefix[0]["role"] == "system"

    for turn in range(1, 16):
        round_id = f"{2 + (turn - 1) // 5}-{(turn - 1) % 5 + 1}"
        obs = CompactObservation(
            phase=MatchPhase.PVP_PREP,
            conf=0.92,
            round=round_id,
            gold=10 + turn * 2,
            hp=100 - turn,
            lvl=min(9, 4 + turn // 3),
            board_cnt=min(9, 4 + turn // 3),
            pill=f"{round_id} 稳经济买核心卡",
            note_delta=f"第{turn}回合记录" if turn % 3 == 0 else "",
        )
        assert playbook.record_round_summary(obs) is True

        # Second call within the SAME round without new note_delta produces byte-identical prefix!
        same_round_obs = obs.model_copy(update={"note_delta": ""})
        prefix_before = playbook.build_prefix_messages(system_prompt)
        assert playbook.record_round_summary(same_round_obs) is False
        prefix_same_round = playbook.build_prefix_messages(system_prompt)
        assert prefix_same_round == prefix_before

        # Strictly append-only: every prior message index is byte-identical (zero FIFO shift!),
        # and each appended entry adds a strict (user, assistant) alternating pair!
        assert prefix_before[: len(prev_prefix)] == prev_prefix
        assert len(prefix_before) == len(prev_prefix) + 2
        assert [m["role"] for m in prefix_before[-2:]] == ["user", "assistant"]

        # Also test strategy brief update mid-match remains strictly append-only.
        if turn == 5:
            assert playbook.update_strategy_brief("转舞者武器，4-1拉7搜贾克斯") is True
            prefix_after_strat = playbook.build_prefix_messages(system_prompt)
            assert prefix_after_strat[: len(prefix_before)] == prefix_before
            assert len(prefix_after_strat) == len(prefix_before) + 2
            assert [m["role"] for m in prefix_after_strat[-2:]] == ["user", "assistant"]
            prev_prefix = prefix_after_strat
        else:
            prev_prefix = prefix_before

    # Zero FIFO eviction: all 15 round lines + 1 strategy line remain intact (1 system + 16*2).
    assert len(playbook.round_entries) == 16
    assert len(prev_prefix) == 1 + 16 * 2
    expected_roles = ["system"] + ["user", "assistant"] * 16
    assert [m["role"] for m in prev_prefix] == expected_roles
    # Zero images in prefix messages.
    for msg in prev_prefix:
        assert isinstance(msg["content"], str)
        assert "data:image/" not in msg["content"]


# ---------------------------------------------------------------------------
# 4. V2FastObserver & HybridGameObserver Persistent Client (R-V2-07, R-V2-12)
# ---------------------------------------------------------------------------


async def test_v2_fast_observer_persistent_client_compact_parse_and_cache_tracking() -> None:
    captured_requests: list[dict[str, Any]] = []
    compact_reply = {
        "phase": "pvp_prep",
        "conf": 0.94,
        "round": "3-2",
        "t_rem": 24,
        "gold": 52,
        "hp": 84,
        "lvl": 6,
        "board_cnt": 6,
        "satchel_open": False,
        "shop_open": True,
        "sensitive": False,
        "shop": ["俄洛伊:1", "", "巴德:2", "璐璐:3", ""],
        "items": [],
        "choices": [],
        "pill": "3-2 稳50利息，先买巴德和璐璐",
        "note_delta": "3-2已锁舞者武器",
        "steps": [
            {"op": "slot_tap", "target": "shop_2"},
            {"op": "slot_tap", "target": "shop_3"},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(json.loads(request.content.decode("utf-8")))
        cached = 0 if len(captured_requests) == 1 else 1350
        return _gateway_response(
            json.dumps(compact_reply, ensure_ascii=False),
            prompt_tokens=1600,
            completion_tokens=180,
            cached_tokens=cached,
        )

    observer = V2FastObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        slot_map=load_slot_map(),
        transport=httpx.MockTransport(handler),
    )
    playbook = MatchPlaybookMemory()
    playbook.set_batch_feedback("上批 2/2 VERIFIED")

    try:
        obs1 = await observer.observe_frame(_make_frame(1920, 1092), playbook=playbook)
        client_after_1 = observer._owned_client
        assert client_after_1 is not None and not client_after_1.is_closed

        obs2 = await observer.observe_frame(_make_frame(1920, 1092), playbook=playbook)
        # Same persistent AsyncClient instance is reused across calls!
        assert observer._owned_client is client_after_1
    finally:
        await observer.aclose()

    assert observer._owned_client is None
    assert client_after_1.is_closed

    assert obs1.phase is MatchPhase.PVP_PREP
    assert obs1.gold == 52
    assert obs1.satchel_open is False
    assert len(obs1.steps) == 2
    assert obs1.steps[0].op is BatchStepOp.SLOT_TAP
    assert obs1.steps[0].target == "shop_2"
    assert obs2.phase is MatchPhase.PVP_PREP

    # Verify annotated zero-letterbox 1280x728 JPEG payload and reasoning_effort="none".
    req1 = captured_requests[0]
    assert req1["reasoning_effort"] == "none"
    assert req1["response_format"] == {"type": "json_object"}
    user_parts = req1["messages"][-1]["content"]
    img_url = next(p["image_url"]["url"] for p in user_parts if p["type"] == "image_url")
    raw_jpg = base64.b64decode(img_url.split(",", 1)[1])
    decoded = cv2.imdecode(np.frombuffer(raw_jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape == (728, 1280, 3)

    # Verify KV prefix compatibility & strict role alternation between Turn 1 and Turn 2.
    assert captured_requests[1]["messages"][0] == captured_requests[0]["messages"][0]
    assert len(captured_requests[1]["messages"]) == len(captured_requests[0]["messages"]) + 2
    assert [m["role"] for m in captured_requests[1]["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]

    # Verify token & KV cache hit ratio tracking.
    usage = observer.token_usage
    assert usage["calls"] == 2
    assert usage["prompt_tokens"] == 3200
    assert usage["cached_tokens"] == 1350
    assert observer.cache_hit_ratio == pytest.approx(1350 / 3200)


async def test_v2_fast_observer_safety_overrides_and_zero_secret_leaks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rules = load_rules_snapshot()
    slot_map = load_slot_map()

    # 1. Real payment keyword -> HARD_STOPPED with steps cleared.
    pay_reply = {
        "phase": "known_popup",
        "conf": 0.96,
        "sensitive": False,
        "popup_text": "立即使用微信支付充值点券",
        "pill": "弹窗提示",
        "steps": [{"op": "tap", "x": 500, "y": 700, "purpose": "popup"}],
    }
    obs_pay_client = V2FastObserver(
        settings=_make_settings(),
        rules=rules,
        slot_map=slot_map,
        transport=httpx.MockTransport(
            lambda _r: _gateway_response(json.dumps(pay_reply, ensure_ascii=False))
        ),
    )
    try:
        obs_pay = await obs_pay_client.observe_frame(_make_frame())
    finally:
        await obs_pay_client.aclose()
    assert obs_pay.phase is MatchPhase.HARD_STOPPED
    assert obs_pay.sensitive is True
    assert obs_pay.steps == []

    # 2. Benign in-match pill mentioning "商城" without popup MUST NOT false-positive.
    benign_reply = {
        "phase": "pvp_prep",
        "conf": 0.92,
        "round": "2-3",
        "pill": "商城有巴德先买下",
        "steps": [{"op": "slot_tap", "target": "shop_0"}],
    }
    obs_benign_client = V2FastObserver(
        settings=_make_settings(),
        rules=rules,
        slot_map=slot_map,
        transport=httpx.MockTransport(
            lambda _r: _gateway_response(json.dumps(benign_reply, ensure_ascii=False))
        ),
    )
    try:
        obs_benign = await obs_benign_client.observe_frame(_make_frame())
    finally:
        await obs_benign_client.aclose()
    assert obs_benign.phase is MatchPhase.PVP_PREP
    assert obs_benign.sensitive is False
    assert len(obs_benign.steps) == 1

    # 3. Low confidence on non-exempt phase -> PAUSED_UNKNOWN with steps cleared.
    low_conf_reply = {
        "phase": "pvp_prep",
        "conf": 0.41,
        "pill": "画面模糊",
        "steps": [{"op": "slot_tap", "target": "buy_xp"}],
    }
    obs_low_client = V2FastObserver(
        settings=_make_settings(),
        rules=rules,
        slot_map=slot_map,
        transport=httpx.MockTransport(
            lambda _r: _gateway_response(json.dumps(low_conf_reply, ensure_ascii=False))
        ),
    )
    try:
        obs_low = await obs_low_client.observe_frame(_make_frame())
    finally:
        await obs_low_client.aclose()
    assert obs_low.phase is MatchPhase.PAUSED_UNKNOWN
    assert obs_low.steps == []

    # 4. Gateway HTTP failure redacts API key from both logs and returned observation.
    obs_err_client = V2FastObserver(
        settings=_make_settings(),
        rules=rules,
        slot_map=slot_map,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(502, text=f"Denied Bearer {_TEST_API_KEY}")
        ),
    )
    with caplog.at_level(logging.WARNING):
        try:
            obs_err = await obs_err_client.observe_frame(_make_frame())
        finally:
            await obs_err_client.aclose()

    assert obs_err.phase is MatchPhase.PAUSED_UNKNOWN
    assert obs_err.steps == []
    assert _TEST_API_KEY not in (obs_err.popup_text or "")
    assert _TEST_API_KEY not in obs_err.pill
    assert _TEST_API_KEY not in caplog.text
    assert "[REDACTED]" in (obs_err.popup_text or "")


async def test_hybrid_observer_reuses_persistent_client_and_aclose() -> None:
    payload = {"phase": "combat", "confidence": 0.90, "summary": "战斗中"}
    observer = HybridGameObserver(
        settings=_make_settings(),
        rules=load_rules_snapshot(),
        transport=httpx.MockTransport(
            lambda _r: _gateway_response(json.dumps(payload, ensure_ascii=False))
        ),
    )
    try:
        await observer.observe_frame(_make_frame())
        client1 = observer._owned_client
        assert client1 is not None and not client1.is_closed
        await observer.observe_frame(_make_frame())
        assert observer._owned_client is client1
    finally:
        await observer.aclose()
    assert observer._owned_client is None
    assert client1.is_closed
