"""Unit tests for universal visual grounding (Phase 1 v4.1)."""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.core.vision_cache import (
    LocalOcrBridge,
    SceneGrounder,
    annotate_som_frame,
    compute_scene_hash,
    render_som_frame,
)

_FORBIDDEN_WORDS_RE = re.compile(
    r"doudizhu|斗地主|地主|王炸|欢乐豆|xiangqi|象棋|gomoku|五子棋"
    r"|jcc|hextech|satchel|carousel|金铲铲|海克斯",
    re.IGNORECASE,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_REAL_CAP_DIR = _REPO_ROOT / "captures" / "live_desktop" / "20261224_170200_task-4bc"


def _make_uniform_grid_15x15() -> tuple[NDArray[np.uint8], list[int], list[int]]:
    canvas = np.full((900, 1200, 3), (60, 70, 80), dtype=np.uint8)
    cv2.rectangle(canvas, (220, 60), (980, 820), (140, 195, 225), -1)
    xs = [260 + i * 48 for i in range(15)]
    ys = [100 + i * 48 for i in range(15)]
    for x in xs:
        cv2.line(canvas, (x, ys[0]), (x, ys[-1]), (40, 50, 60), 2)
    for y in ys:
        cv2.line(canvas, (xs[0], y), (xs[-1], y), (40, 50, 60), 2)
    # Dark discs at H8 (7, 7) and H9 (7, 8)
    cv2.circle(canvas, (xs[7], ys[7]), 17, (25, 25, 25), -1)
    cv2.circle(canvas, (xs[7], ys[8]), 17, (25, 25, 25), -1)
    # Light discs at A1 (0, 0) and I8 (8, 7)
    cv2.circle(canvas, (xs[0], ys[0]), 17, (245, 245, 245), -1)
    cv2.circle(canvas, (xs[8], ys[7]), 17, (245, 245, 245), -1)
    return canvas, xs, ys


def _make_split_half_grid_9x10(
    middle_gap_mult: float = 1.6,
) -> tuple[NDArray[np.uint8], list[int], list[int]]:
    canvas = np.full((960, 1000, 3), (50, 60, 70), dtype=np.uint8)
    cv2.rectangle(canvas, (150, 50), (850, 910), (145, 200, 230), -1)
    xs = [210 + i * 72 for i in range(9)]
    pitch = 76
    ys_top = [90 + i * pitch for i in range(5)]
    ys_bot = [ys_top[-1] + round(pitch * middle_gap_mult) + i * pitch for i in range(5)]
    ys = ys_top + ys_bot
    for y in ys:
        cv2.line(canvas, (xs[0], y), (xs[-1], y), (35, 45, 55), 2)
    cv2.line(canvas, (xs[0], ys[0]), (xs[0], ys[-1]), (35, 45, 55), 2)
    cv2.line(canvas, (xs[-1], ys[0]), (xs[-1], ys[-1]), (35, 45, 55), 2)
    for x in xs[1:-1]:
        cv2.line(canvas, (x, ys_top[0]), (x, ys_top[-1]), (35, 45, 55), 2)
        cv2.line(canvas, (x, ys_bot[0]), (x, ys_bot[-1]), (35, 45, 55), 2)
    # Colored-rim token at E1 (col 4, row 0) and dark-rim token at E10 (col 4, row 9)
    cv2.circle(canvas, (xs[4], ys[0]), 26, (235, 240, 245), -1)
    cv2.circle(canvas, (xs[4], ys[0]), 22, (30, 30, 220), 6)
    cv2.circle(canvas, (xs[4], ys[9]), 26, (235, 240, 245), -1)
    cv2.circle(canvas, (xs[4], ys[9]), 22, (25, 25, 25), 6)
    return canvas, xs, ys


def _make_strip_and_buttons_scene(
    *,
    num_items: int = 8,
    raised_indices: tuple[int, ...] = (2, 5),
    include_action_buttons: bool = True,
) -> NDArray[np.uint8]:
    """Synthesize a desktop frame with an overlapping horizontal strip and optional buttons."""
    w, h = 1280, 720
    # Smooth teal-blue workspace surface
    canvas = np.full((h, w, 3), (185, 130, 55), dtype=np.uint8)

    # Overlapping horizontal strip near bottom
    pitch = 64
    item_w = 112
    item_h = 165
    base_top = 485
    raise_px = 26
    total_w = (num_items - 1) * pitch + item_w
    start_x = (w - total_w) // 2

    for i in range(num_items):
        x1 = start_x + i * pitch
        y1 = base_top - (raise_px if i in raised_indices else 0)
        x2 = x1 + item_w
        y2 = min(h - 15, y1 + item_h)
        cv2.rectangle(canvas, (x1, y1), (x2, y2), (246, 246, 248), -1)
        cv2.rectangle(canvas, (x1, y1), (x2, y2), (80, 80, 95), 2)
        # Small interior glyph inside upper-left corner to ensure top-edge walk bridges ink
        cv2.putText(
            canvas,
            str(i + 1),
            (x1 + 10, y1 + 36),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.85,
            (30, 30, 30),
            2,
            cv2.LINE_AA,
        )

    if include_action_buttons:
        # Left bright-blue pill button & right orange pill button in central action bar
        cv2.rectangle(canvas, (350, 365), (510, 425), (250, 175, 85), -1)
        cv2.rectangle(canvas, (350, 365), (510, 425), (255, 255, 255), 2)
        cv2.rectangle(canvas, (730, 365), (890, 425), (45, 165, 248), -1)
        cv2.rectangle(canvas, (730, 365), (890, 425), (255, 255, 255), 2)

    # Corner chrome button (bottom-right, should NOT be marked action_bar=True)
    cv2.rectangle(canvas, (1155, 665), (1255, 708), (55, 195, 120), -1)
    cv2.rectangle(canvas, (1155, 665), (1255, 708), (240, 240, 240), 2)
    return canvas


def _ocr_box(x1: int, y1: int, x2: int, y2: int, text: str, score: float = 0.98) -> list[Any]:
    return [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]], text, score]


def test_uniform_15x15_grid_detection_and_clustering() -> None:
    frame, xs, ys = _make_uniform_grid_15x15()
    grounder = SceneGrounder(enable_ocr=False)
    _ = grounder.ground(frame)  # warm up OpenCV threadpool
    pkt = grounder.ground(frame)

    assert pkt.grid is not None
    assert pkt.grid.cols == 15
    assert pkt.grid.rows == 15
    assert pkt.cv_ms < 70.0

    # Check exact sub-pixel resolution for H8 (index 7, 7)
    expected_h8 = (
        round(xs[7] * 1000 / (frame.shape[1] - 1)),
        round(ys[7] * 1000 / (frame.shape[0] - 1)),
    )
    resolved_h8 = pkt.resolve_target(grid="h8")
    assert resolved_h8 is not None
    assert abs(resolved_h8[0] - expected_h8[0]) <= 2
    assert abs(resolved_h8[1] - expected_h8[1]) <= 2
    assert pkt.grid.resolve("A0") is None
    assert pkt.grid.resolve("Z99") is None
    assert pkt.grid.resolve("invalid") is None

    # Occupancy and 2-class clustering
    assert set(pkt.grid.cells.keys()) == {"A1", "H8", "H9", "I8"}
    assert pkt.grid.cells["H8"]["state"] == pkt.grid.cells["H9"]["state"]
    assert pkt.grid.cells["A1"]["state"] == pkt.grid.cells["I8"]["state"]
    assert pkt.grid.cells["H8"]["state"] != pkt.grid.cells["I8"]["state"]


@pytest.mark.parametrize("gap_mult", [1.0, 1.6])
def test_split_half_9x10_grid_with_middle_gap_and_ocr_binding(gap_mult: float) -> None:
    frame, xs, ys = _make_split_half_grid_9x10(middle_gap_mult=gap_mult)

    # Mock OCR returning labels centered on E1 and E10 (scaled to max_side=736 internally)
    scale = min(1.0, 736.0 / max(frame.shape[1], frame.shape[0]))
    e1_x, e1_y = round(xs[4] * scale), round(ys[0] * scale)
    e10_x, e10_y = round(xs[4] * scale), round(ys[9] * scale)

    def fake_engine(_img: NDArray[np.uint8], **_kwargs: Any) -> tuple[list[list[Any]], list[float]]:
        return (
            [
                _ocr_box(e1_x - 10, e1_y - 10, e1_x + 10, e1_y + 10, "ALPHA"),
                _ocr_box(e10_x - 10, e10_y - 10, e10_x + 10, e10_y + 10, "OMEGA"),
            ],
            [0.001, 0.0, 0.001],
        )

    bridge = LocalOcrBridge(enable_ocr=True, max_side=736, engine_factory=lambda: fake_engine)
    grounder = SceneGrounder(enable_ocr=True, ocr_bridge=bridge)
    pkt = grounder.ground(frame)

    assert pkt.grid is not None
    assert pkt.grid.cols == 9
    assert pkt.grid.rows == 10
    assert "E1" in pkt.grid.cells and "E10" in pkt.grid.cells
    assert pkt.grid.cells["E1"]["state"] != pkt.grid.cells["E10"]["state"]
    assert pkt.grid.cells["E1"]["label"] == "ALPHA"
    assert pkt.grid.cells["E10"]["label"] == "OMEGA"
    assert pkt.resolve_target(grid="E1") is not None
    assert pkt.resolve_target(grid="E10") is not None


def test_overlapping_strip_raised_detection_and_majority_raised() -> None:
    # Standard 2 of 8 raised
    frame = _make_strip_and_buttons_scene(num_items=8, raised_indices=(2, 5))
    grounder = SceneGrounder(enable_ocr=False)
    pkt = grounder.ground(frame)

    assert pkt.grid is None
    assert len(pkt.strip_items) == 8
    raised_ids = [m.mark_id for m in pkt.strip_items if m.raised]
    assert raised_ids == ["S3", "S6"]

    # Every exposed center_norm must lie strictly inside its own bbox_norm and increase in x.
    prev_x = -1
    for item in pkt.strip_items:
        x1, y1, x2, y2 = item.bbox_norm
        cx, cy = item.center_norm
        assert x1 < cx < x2
        assert y1 < cy < y2
        assert cx > prev_x
        prev_x = cx

    # Majority raised (5 of 8 raised): p80 resting baseline must still detect all 5 raised items!
    frame_maj = _make_strip_and_buttons_scene(num_items=8, raised_indices=(0, 1, 2, 3, 4))
    pkt_maj = grounder.ground(frame_maj)
    assert len(pkt_maj.strip_items) == 8
    assert [m.mark_id for m in pkt_maj.strip_items if m.raised] == ["S1", "S2", "S3", "S4", "S5"]


def test_buttons_mock_ocr_binding_multi_slice_and_controls_only() -> None:
    frame = _make_strip_and_buttons_scene(
        num_items=8,
        raised_indices=(1,),
        include_action_buttons=True,
    )
    frame_wait = _make_strip_and_buttons_scene(
        num_items=8,
        raised_indices=(),
        include_action_buttons=False,
    )

    # Fast detect_controls_only (< 15ms warm) and action-bar signature delta
    grounder_fast = SceneGrounder(enable_ocr=False)
    _ = grounder_fast.detect_controls_only(frame)  # warm up OpenCV threadpool
    t0 = time.perf_counter()
    ctrls = grounder_fast.detect_controls_only(frame)
    ctrl_ms = (time.perf_counter() - t0) * 1000.0
    assert ctrl_ms < 25.0
    action_ctrls = [c for c in ctrls if c.action_bar]
    assert len(action_ctrls) == 2

    sig_active = grounder_fast.control_signature(frame)
    sig_wait = grounder_fast.control_signature(frame_wait)
    assert len(sig_active) == 2
    assert len(sig_wait) == 0

    # Mock OCR binding to buttons, single strip slice, multi-slice strip run, and unattached T*
    scale = min(1.0, 736.0 / 1280.0)
    b1_x1, b1_y1 = round(380 * scale), round(380 * scale)
    b1_x2, b1_y2 = round(480 * scale), round(410 * scale)
    b2_x1, b2_y1 = round(760 * scale), round(380 * scale)
    b2_x2, b2_y2 = round(860 * scale), round(410 * scale)
    # Strip items start at x = (1280 - (7*64 + 112)) // 2 = 360, pitch = 64, y ~ 490..540
    s1_x1, s1_x2 = round(370 * scale), round(410 * scale)
    # Multi-slice wide token covering S3, S4, S5 (x=488..680)
    ms_x1, ms_x2 = round(494 * scale), round(670 * scale)
    sy1, sy2 = round(495 * scale), round(535 * scale)

    def fake_ocr(_img: NDArray[np.uint8], **_kwargs: Any) -> tuple[list[list[Any]], list[float]]:
        return (
            [
                _ocr_box(b1_x1, b1_y1, b1_x2, b1_y2, "Cancel"),
                _ocr_box(b2_x1, b2_y1, b2_x2, b2_y2, "Submit"),
                _ocr_box(s1_x1, sy1, s1_x2, sy2, "A"),
                _ocr_box(ms_x1, sy1, ms_x2, sy2, "J 10 10"),
                _ocr_box(
                    round(580 * scale),
                    round(60 * scale),
                    round(700 * scale),
                    round(95 * scale),
                    "TIMER 18",
                ),
            ],
            [0.002, 0.0, 0.002],
        )

    bridge = LocalOcrBridge(enable_ocr=True, max_side=736, engine_factory=lambda: fake_ocr)
    grounder = SceneGrounder(enable_ocr=True, ocr_bridge=bridge)
    pkt = grounder.ground(frame)

    action_labels = {b.label for b in pkt.action_bar_buttons}
    assert action_labels == {"Cancel", "Submit"}
    assert pkt.marks["S1"].label == "A"
    assert pkt.marks["S3"].label == "J"
    assert pkt.marks["S4"].label == "10"
    assert pkt.marks["S5"].label == "10"
    assert any(t.label == "TIMER 18" for t in pkt.text_anchors)
    assert pkt.resolve_target(mark="b1") == pkt.marks["B1"].center_norm
    assert pkt.resolve_target(mark="S3") == pkt.marks["S3"].center_norm
    assert pkt.resolve_target(mark="NOPE") is None


def test_packet_diff_prompt_serialization_and_som_rendering() -> None:
    frame_a = _make_strip_and_buttons_scene(
        num_items=8,
        raised_indices=(),
        include_action_buttons=False,
    )
    frame_b = _make_strip_and_buttons_scene(
        num_items=7,
        raised_indices=(1,),
        include_action_buttons=True,
    )
    grounder = SceneGrounder(enable_ocr=False)

    pkt_a = grounder.ground(frame_a)
    pkt_b = grounder.ground(frame_b)

    assert pkt_a.diff_against(None) == "Initial grounded frame."
    assert "unchanged" in pkt_a.diff_against(pkt_a).lower()
    delta = pkt_b.diff_against(pkt_a)
    assert "buttons(" in delta
    assert "strip(8->7" in delta
    assert "S2" in delta

    prompt_txt = pkt_b.to_compact_prompt_text(max_chars=2400)
    assert "[SCENE_GROUNDING]" in prompt_txt
    assert "Buttons" in prompt_txt
    assert "RAISED" in prompt_txt
    assert len(pkt_b.to_compact_prompt_text(max_chars=120)) <= 120

    sandbox_dict = pkt_b.to_sandbox_dict()
    encoded = json.dumps(sandbox_dict, ensure_ascii=False)
    decoded = json.loads(encoded)
    assert decoded["scene_hash"] == pkt_b.scene_hash
    assert len(decoded["strip"]) == 7
    assert decoded["strip"][1]["raised"] is True

    # SoM JPEG rendering (unpadded + square padded)
    b64, (rw, rh) = render_som_frame(
        frame_b,
        pkt_b,
        canvas_size=1280,
        pad_to_square=False,
        quality=82,
    )
    assert b64 and rw == 1280 and rh == 720
    raw = np.frombuffer(base64.b64decode(b64), dtype=np.uint8)
    decoded_img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    assert decoded_img is not None and decoded_img.shape[:2] == (rh, rw)

    b64_sq, (sw, sh) = render_som_frame(
        frame_b,
        pkt_b,
        canvas_size=640,
        pad_to_square=True,
        quality=80,
    )
    assert b64_sq and (sw, sh) == (640, 640)

    # Verify green highlight was painted on raised S2 in annotated BGR frame
    ann, _ = annotate_som_frame(frame_b, pkt_b, canvas_size=1280, pad_to_square=False)
    s2 = pkt_b.marks["S2"]
    x1 = round(s2.bbox_norm[0] * 1279 / 1000)
    y1 = round(s2.bbox_norm[1] * 719 / 1000)
    patch = ann[max(0, y1 - 3) : min(720, y1 + 4), max(0, x1 - 3) : min(1280, x1 + 4)]
    assert int(np.max(patch[:, :, 1])) > 200  # green channel highlighted


def test_local_ocr_bridge_graceful_fallback_and_hash_cache() -> None:
    frame = _make_strip_and_buttons_scene(num_items=6, raised_indices=())

    # 1. Init failure degrades cleanly
    def broken_factory() -> Any:
        raise ImportError("missing rapidocr_onnxruntime")

    bridge_broken = LocalOcrBridge(enable_ocr=True, engine_factory=broken_factory)
    pkt = SceneGrounder(enable_ocr=True, ocr_bridge=bridge_broken).ground(frame)
    assert pkt.ocr_tokens == ()
    assert len(pkt.strip_items) == 6

    # 2. Runtime inference failure degrades cleanly
    def failing_engine(_img: NDArray[np.uint8], **_kwargs: Any) -> Any:
        raise RuntimeError("onnx runtime boom")

    bridge_fail = LocalOcrBridge(enable_ocr=True, engine_factory=lambda: failing_engine)
    pkt2 = SceneGrounder(enable_ocr=True, ocr_bridge=bridge_fail).ground(frame)
    assert pkt2.ocr_tokens == ()

    # 3. enable_ocr=False skips engine entirely; hash cache avoids duplicate OCR on identical frame
    calls = 0

    def counting_engine(
        _img: NDArray[np.uint8],
        **_kwargs: Any,
    ) -> tuple[list[list[Any]], list[float]]:
        nonlocal calls
        calls += 1
        return ([_ocr_box(10, 10, 80, 30, "OK")], [0.001, 0.0, 0.001])

    bridge_cnt = LocalOcrBridge(enable_ocr=True, engine_factory=lambda: counting_engine)
    grounder = SceneGrounder(enable_ocr=True, ocr_bridge=bridge_cnt)
    p0 = grounder.ground(frame, enable_ocr=False)
    assert calls == 0 and p0.ocr_tokens == ()
    p1 = grounder.ground(frame, enable_ocr=True)
    p2 = grounder.ground(frame, enable_ocr=True)
    assert calls == 1
    assert p1.scene_hash == p2.scene_hash == compute_scene_hash(frame)
    assert len(p2.ocr_tokens) == 1


def test_roi_ocr_mode_binds_buttons_strip_and_grid_without_full_det() -> None:
    """ocr_mode='roi' runs rec-only on B*, S* corners, and occupied grid cells with crop cache."""
    frame_sb = _make_strip_and_buttons_scene(
        num_items=6,
        raised_indices=(1,),
        include_action_buttons=True,
    )
    rec_calls: list[dict[str, Any]] = []

    def fake_rec_engine(
        crop: NDArray[np.uint8],
        **kwargs: Any,
    ) -> tuple[list[tuple[str, float]], list[float]]:
        rec_calls.append({"shape": crop.shape, "kwargs": kwargs})
        # Distinguish wider button crops (>=95px) vs narrow strip corner crops (~64-74px).
        w_c = int(crop.shape[1])
        label = f"BTN_{len(rec_calls)}" if w_c >= 95 else f"IT_{len(rec_calls)}"
        return ([(label, 0.96)], [0.001])

    bridge = LocalOcrBridge(enable_ocr=True, engine_factory=lambda: fake_rec_engine)
    grounder = SceneGrounder(enable_ocr=True, ocr_bridge=bridge)

    # 1. enable_ocr=False makes zero calls even in roi mode
    pkt_off = grounder.ground(frame_sb, enable_ocr=False, ocr_mode="roi")
    assert len(rec_calls) == 0
    assert pkt_off.ocr_tokens == ()

    # 2. First roi call invokes rec-only (use_det=False, use_cls=False, use_rec=True)
    pkt_roi = grounder.ground(frame_sb, enable_ocr=True, ocr_mode="roi")
    first_call_count = len(rec_calls)
    assert first_call_count == len(pkt_roi.buttons) + len(pkt_roi.strip_items)
    assert all(
        c["kwargs"].get("use_det") is False
        and c["kwargs"].get("use_cls") is False
        and c["kwargs"].get("use_rec") is True
        for c in rec_calls
    )
    assert all(b.label.startswith("BTN_") for b in pkt_roi.action_bar_buttons)
    assert all(s.label.startswith("IT_") for s in pkt_roi.strip_items)
    assert pkt_roi.text_anchors == ()
    assert len(pkt_roi.ocr_tokens) == first_call_count

    # 3. Identical frame hits per-crop cache -> zero additional engine calls
    pkt_roi_cached = grounder.ground(frame_sb, enable_ocr=True, ocr_mode="roi")
    assert len(rec_calls) == first_call_count
    assert [s.label for s in pkt_roi_cached.strip_items] == [s.label for s in pkt_roi.strip_items]

    # 4. Occupied grid cells also bind cleanly under ocr_mode='roi'
    grid_frame, _, _ = _make_split_half_grid_9x10(middle_gap_mult=1.6)
    grid_calls = 0

    def fake_grid_rec(
        _crop: NDArray[np.uint8],
        **kwargs: Any,
    ) -> tuple[list[tuple[str, float]], list[float]]:
        nonlocal grid_calls
        assert kwargs.get("use_det") is False and kwargs.get("use_rec") is True
        grid_calls += 1
        return ([(f"CELL_{grid_calls}", 0.95)], [0.001])

    grid_grounder = SceneGrounder(
        enable_ocr=True,
        ocr_bridge=LocalOcrBridge(enable_ocr=True, engine_factory=lambda: fake_grid_rec),
    )
    pkt_grid = grid_grounder.ground(grid_frame, ocr_mode="roi")
    assert pkt_grid.grid is not None
    assert grid_calls == len(pkt_grid.grid.cells)
    assert pkt_grid.grid.cells["E1"]["label"].startswith("CELL_")
    assert pkt_grid.grid.cells["E10"]["label"].startswith("CELL_")

    # 5. Invalid ocr_mode raises ValueError, and broken engine degrades gracefully
    with pytest.raises(ValueError):
        grounder.ground(frame_sb, ocr_mode="invalid")  # type: ignore[arg-type]

    broken_grounder = SceneGrounder(
        enable_ocr=True,
        ocr_bridge=LocalOcrBridge(
            enable_ocr=True,
            engine_factory=lambda: (_ for _ in ()).throw(ImportError("no ocr")),
        ),
    )
    pkt_deg = broken_grounder.ground(frame_sb, ocr_mode="roi")
    assert pkt_deg.ocr_tokens == ()
    assert len(pkt_deg.strip_items) == 6


def test_zero_game_words_firewall_in_vision_cache() -> None:
    vision_dir = _REPO_ROOT / "packages" / "brain" / "lingpaw" / "core" / "vision_cache"
    for py_file in (vision_dir / "scene_grounding.py", vision_dir / "__init__.py"):
        content = py_file.read_text(encoding="utf-8")
        hits = _FORBIDDEN_WORDS_RE.findall(content)
        assert hits == [], f"Forbidden domain words found in {py_file.name}: {hits}"


@pytest.mark.skipif(
    not _REAL_CAP_DIR.exists(),
    reason="Local live_desktop capture fixture not present",
)
def test_real_capture_pure_cv_regression() -> None:
    """Pure-CV sanity regression against saved real captures when available locally."""
    grounder = SceneGrounder(enable_ocr=False)
    expectations = [
        ("step_08_raw.png", 2, 20, []),
        ("step_09_raw.png", 0, 18, []),
        ("step_10_raw.png", 3, 18, []),
        ("step_28_raw.png", 1, 10, []),
        ("step_29_raw.png", 3, 6, ["S1", "S2"]),
    ]
    for filename, exp_action_btns, exp_strip_n, exp_raised in expectations:
        path = _REAL_CAP_DIR / filename
        if not path.exists():
            continue
        frame = np.asarray(cv2.imread(str(path)), dtype=np.uint8)
        pkt = grounder.ground(frame)
        assert pkt.grid is None, f"Unexpected grid on {filename}"
        assert len(pkt.action_bar_buttons) == exp_action_btns, (
            f"Action buttons mismatch on {filename}"
        )
        assert len(pkt.strip_items) == exp_strip_n, f"Strip count mismatch on {filename}"
        assert [m.mark_id for m in pkt.strip_items if m.raised] == exp_raised, (
            f"Raised mismatch on {filename}"
        )
        assert pkt.cv_ms < 70.0, f"CV latency too high on {filename}: {pkt.cv_ms:.2f}ms"


_TASK388_CAP_DIR = _REPO_ROOT / "captures" / "live_desktop" / "20261224_181649_task-388"


@pytest.mark.skipif(
    not _TASK388_CAP_DIR.exists(),
    reason="Local task-388 capture fixture not present",
)
def test_real_capture_task388_hard_frames_regression() -> None:
    """Regression for task-388 strip collapse, upper bubble action_bar, and vertical OCR."""
    grounder = SceneGrounder(enable_ocr=False)

    # Step 16: toast/selection must NOT collapse 20-item strip down to 5 or emit y>895 fake buttons
    f16 = np.asarray(cv2.imread(str(_TASK388_CAP_DIR / "step_16_raw.png")), dtype=np.uint8)
    p16 = grounder.ground(f16)
    assert len(p16.strip_items) >= 18, f"Step 16 strip collapsed to {len(p16.strip_items)}"
    assert len(p16.action_bar_buttons) == 1
    assert not any(
        b.center_norm[1] > 895 and b.label == "" and 100 <= b.center_norm[0] <= 880
        for b in p16.buttons
    )

    # Step 20 & Step 27: upper-half floating status badges (y~380) must NOT be action_bar=True
    for fname in ("step_20_raw.png", "step_27_raw.png"):
        f_wait = np.asarray(cv2.imread(str(_TASK388_CAP_DIR / fname)), dtype=np.uint8)
        p_wait = grounder.ground(f_wait)
        assert len(p_wait.action_bar_buttons) == 0, (
            f"Upper bubble misclassified as action_bar on {fname}: {p_wait.action_bar_buttons}"
        )
        assert len(grounder.control_signature(f_wait)) == 0

    # Step 29 & Step 30: endgame small strip must NOT lock onto 17-21 norm-unit fake sub-harmonics
    for fname in ("step_29_raw.png", "step_30_raw.png"):
        f_end = np.asarray(cv2.imread(str(_TASK388_CAP_DIR / fname)), dtype=np.uint8)
        p_end = grounder.ground(f_end)
        assert len(p_end.action_bar_buttons) == 1, f"Wrong action_bar on {fname}"
        assert len(p_end.strip_items) >= 3
        med_w = float(np.median([m.bbox_norm[2] - m.bbox_norm[0] for m in p_end.strip_items]))
        assert med_w >= 35.0, f"Sub-harmonic strip collapse on {fname}: med_w={med_w:.1f}"

    # Step 11 ROI OCR: vertical stacked labels on S1/S2 must not truncate to plain single 'J'
    f11 = np.asarray(cv2.imread(str(_TASK388_CAP_DIR / "step_11_raw.png")), dtype=np.uint8)
    grounder_ocr = SceneGrounder(enable_ocr=True)
    p11 = grounder_ocr.ground(f11, enable_ocr=True, ocr_mode="roi")
    assert len(p11.strip_items) == 20
    assert p11.marks["S1"].label != "J" and len(p11.marks["S1"].label) >= 3
    assert p11.marks["S2"].label != "J" and len(p11.marks["S2"].label) >= 3
    assert p11.marks["S10"].label == "J"
    assert [m.mark_id for m in p11.strip_items if m.label == "K"] == ["S6", "S7"]


_TASK223_CAP_DIR = (
    Path(__file__).resolve().parents[3] / "captures" / "live_desktop" / "20261224_203944_task-223"
)


@pytest.mark.skipif(
    not (_TASK223_CAP_DIR / "step_13_raw.png").is_file(),
    reason="Real task-223 capture frames not present in workspace",
)
def test_real_capture_task223_rejects_floating_text_stamp_as_button() -> None:
    """Borderless floating status text stamps must NOT be misclassified as action_bar buttons."""
    grounder = SceneGrounder(enable_ocr=False)
    p12 = grounder.ground(np.asarray(cv2.imread(str(_TASK223_CAP_DIR / "step_12_raw.png"))))
    assert len(p12.action_bar_buttons) == 3

    for fname in ("step_13_raw.png", "step_15_raw.png", "step_26_raw.png", "step_30_raw.png"):
        p_stamp = grounder.ground(np.asarray(cv2.imread(str(_TASK223_CAP_DIR / fname))))
        assert len(p_stamp.action_bar_buttons) == 0, (
            f"Floating text stamp misclassified as action_bar on {fname}: "
            f"{p_stamp.action_bar_buttons}"
        )


# ---------------------------------------------------------------------------
# P1-15 Regression Tests: 1-2 item endgame strip detection & hint lifecycle
# ---------------------------------------------------------------------------


def _make_empty_settlement_scene() -> NDArray[np.uint8]:
    """Synthesize a 1280x720 empty-tray settlement screen with upper summary and short pill."""
    w, h = 1280, 720
    canvas = np.full((h, w, 3), (185, 130, 55), dtype=np.uint8)
    # Upper-center settlement summary card
    cv2.rectangle(canvas, (380, 110), (900, 320), (242, 238, 228), -1)
    cv2.rectangle(canvas, (380, 110), (900, 320), (70, 70, 85), 2)
    # Short centered continue pill button in lower half (height=56px <= 0.14 * 720)
    cv2.rectangle(canvas, (550, 555), (730, 611), (45, 165, 248), -1)
    cv2.rectangle(canvas, (550, 555), (730, 611), (255, 255, 255), 2)
    return canvas


def _make_lower_tray_short_pills_scene(*, touching: bool = False) -> NDArray[np.uint8]:
    """Synthesize 2 short pill buttons (height <= 0.14 * 720) inside the lower tray band."""
    w, h = 1280, 720
    canvas = np.full((h, w, 3), (185, 130, 55), dtype=np.uint8)
    # Match strip foreground color/border so height <= 0.14 * h is the decisive rejection guard.
    pill_h = 96  # 96 / 720 = 0.1333 <= 0.14
    y1 = 540
    y2 = y1 + pill_h
    if touching:
        boxes = ((518, y1, 640, y2), (640, y1, 762, y2))
    else:
        boxes = ((465, y1, 605, y2), (675, y1, 815, y2))
    for x1, by1, x2, by2 in boxes:
        cv2.rectangle(canvas, (x1, by1), (x2, by2), (246, 246, 248), -1)
        cv2.rectangle(canvas, (x1, by1), (x2, by2), (80, 80, 95), 2)
    return canvas


def test_strip_warm_sequential_tracking_5_3_2_1_0_and_settlement() -> None:
    grounder = SceneGrounder(enable_ocr=False)
    frames_and_expected: list[tuple[NDArray[np.uint8], int, list[str]]] = [
        (
            _make_strip_and_buttons_scene(
                num_items=5, raised_indices=(), include_action_buttons=True
            ),
            5,
            [],
        ),
        (
            _make_strip_and_buttons_scene(
                num_items=3, raised_indices=(), include_action_buttons=True
            ),
            3,
            [],
        ),
        (
            _make_strip_and_buttons_scene(
                num_items=2, raised_indices=(0,), include_action_buttons=True
            ),
            2,
            ["S1"],
        ),
        (
            _make_strip_and_buttons_scene(
                num_items=1, raised_indices=(0,), include_action_buttons=True
            ),
            1,
            ["S1"],
        ),
        (_make_empty_settlement_scene(), 0, []),
    ]

    counts: list[int] = []
    for frame, exp_count, exp_raised in frames_and_expected:
        pkt = grounder.ground(frame)
        assert pkt.grid is None
        counts.append(len(pkt.strip_items))
        assert len(pkt.strip_items) == exp_count
        assert [m.mark_id for m in pkt.strip_items if m.raised] == exp_raised
        prev_cx = -1
        for item in pkt.strip_items:
            x1, y1, x2, y2 = item.bbox_norm
            cx, cy = item.center_norm
            assert x1 < cx < x2
            assert y1 < cy < y2
            assert cx > prev_cx
            prev_cx = cx

    assert counts == [5, 3, 2, 1, 0]


def test_strip_hint_invalidation_after_two_empty_frames_prevents_resurrection() -> None:
    grounder = SceneGrounder(enable_ocr=False)
    frame_a = _make_strip_and_buttons_scene(
        num_items=5, raised_indices=(), include_action_buttons=True
    )
    frame_empty = _make_empty_settlement_scene()
    # A single lower-tray widget matching frame_a's geometry/color that would falsely match
    # the warm 1-item residual path if the stale hint were still alive.
    frame_different_lower_widget = _make_strip_and_buttons_scene(
        num_items=1, raised_indices=(), include_action_buttons=False
    )

    # Warm hint populated on frame A
    pkt_a = grounder.ground(frame_a)
    assert len(pkt_a.strip_items) == 5
    assert grounder._strip._last_strip_hint is not None
    assert grounder._strip._last_strip_hint.miss_streak == 0

    # 1st empty frame increments miss_streak to 1 (single-frame flicker tolerance)
    pkt_e1 = grounder.ground(frame_empty)
    assert len(pkt_e1.strip_items) == 0
    assert grounder._strip._last_strip_hint is not None
    assert grounder._strip._last_strip_hint.miss_streak == 1

    # 2nd consecutive empty frame invalidates the hint completely
    pkt_e2 = grounder.ground(frame_empty)
    assert len(pkt_e2.strip_items) == 0
    assert grounder._strip._last_strip_hint is None

    # Subsequent lower widget MUST NOT resurrect the invalidated hint (A -> empty x2 -> widget)
    pkt_widget = grounder.ground(frame_different_lower_widget)
    assert len(pkt_widget.strip_items) == 0
    assert grounder._strip._last_strip_hint is None


def test_detect_strip_only_does_not_populate_or_mutate_hint() -> None:
    frame_5 = _make_strip_and_buttons_scene(num_items=5, raised_indices=())
    frame_3 = _make_strip_and_buttons_scene(num_items=3, raised_indices=())
    frame_empty = _make_empty_settlement_scene()

    # Cold grounder: detect_strip_only must NOT populate _last_strip_hint.
    cold = SceneGrounder(enable_ocr=False)
    assert cold._strip._last_strip_hint is None
    cold_items = cold.detect_strip_only(frame_5)
    assert len(cold_items) == 5
    assert cold._strip._last_strip_hint is None

    # Warm grounder: detect_strip_only must NOT mutate or invalidate _last_strip_hint.
    warm = SceneGrounder(enable_ocr=False)
    assert len(warm.ground(frame_5).strip_items) == 5
    hint_before = warm._strip._last_strip_hint
    assert hint_before is not None

    for _ in range(3):
        assert warm.detect_strip_only(frame_empty) == ()
        assert warm._strip._last_strip_hint is hint_before
        assert warm._strip._last_strip_hint.miss_streak == 0

    items_3 = warm.detect_strip_only(frame_3)
    assert len(items_3) == 3
    assert warm._strip._last_strip_hint is hint_before


def test_scene_grounder_reset_hint_clears_cached_hint() -> None:
    grounder = SceneGrounder(enable_ocr=False)
    frame_5 = _make_strip_and_buttons_scene(num_items=5, raised_indices=())
    frame_1 = _make_strip_and_buttons_scene(num_items=1, raised_indices=(0,))

    assert len(grounder.ground(frame_5).strip_items) == 5
    assert grounder._strip._last_strip_hint is not None
    assert len(grounder.detect_strip_only(frame_1)) == 1

    grounder.reset_hint()
    assert grounder._strip._last_strip_hint is None
    assert len(grounder.ground(frame_1).strip_items) == 0


@pytest.mark.parametrize(
    ("raised_indices", "expected_raised"),
    [((0,), ["S1"]), ((1,), ["S2"])],
)
def test_cold_start_two_item_strip_with_raised_item(
    raised_indices: tuple[int, ...],
    expected_raised: list[str],
) -> None:
    # Fresh detector with zero prior hint on 1280x720 2-item strip (26px raise)
    grounder = SceneGrounder(enable_ocr=False)
    assert grounder._strip._last_strip_hint is None

    frame_2 = _make_strip_and_buttons_scene(
        num_items=2,
        raised_indices=raised_indices,
        include_action_buttons=True,
    )
    pkt = grounder.ground(frame_2)
    assert len(pkt.strip_items) == 2
    assert [m.mark_id for m in pkt.strip_items if m.raised] == expected_raised
    assert grounder._strip._last_strip_hint is None
    assert pkt.strip_items[0].center_norm[0] < pkt.strip_items[1].center_norm[0]
    for item in pkt.strip_items:
        x1, y1, x2, y2 = item.bbox_norm
        cx, cy = item.center_norm
        assert x1 < cx < x2
        assert y1 < cy < y2


@pytest.mark.parametrize("touching", [False, True])
def test_negative_two_short_pill_buttons_in_lower_tray_never_detected_as_strip(
    touching: bool,
) -> None:
    frame_pills = _make_lower_tray_short_pills_scene(touching=touching)
    frame_5 = _make_strip_and_buttons_scene(num_items=5, raised_indices=())

    # Cold path: fresh detector must return 0 strip items.
    cold = SceneGrounder(enable_ocr=False)
    pkt_cold = cold.ground(frame_pills)
    assert len(pkt_cold.strip_items) == 0

    # Warm path: even immediately after a matching-color 5-item strip, short pills (<=0.14*h)
    # must NEVER be falsely detected as strip items.
    warm = SceneGrounder(enable_ocr=False)
    assert len(warm.ground(frame_5).strip_items) == 5
    assert warm._strip._last_strip_hint is not None
    pkt_warm = warm.ground(frame_pills)
    assert len(pkt_warm.strip_items) == 0


def test_detect_controls_only_remains_fast_under_25ms() -> None:
    grounder = SceneGrounder(enable_ocr=False)
    frames = (
        _make_strip_and_buttons_scene(num_items=5, raised_indices=(), include_action_buttons=True),
        _make_strip_and_buttons_scene(
            num_items=2, raised_indices=(0,), include_action_buttons=True
        ),
        _make_strip_and_buttons_scene(
            num_items=1, raised_indices=(0,), include_action_buttons=True
        ),
        _make_empty_settlement_scene(),
    )
    _ = grounder.detect_controls_only(frames[0])  # warm up OpenCV threadpool
    for idx, frame in enumerate(frames):
        t0 = time.perf_counter()
        ctrls = grounder.detect_controls_only(frame)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 25.0, f"detect_controls_only took {elapsed_ms:.2f}ms on frame {idx}"
        assert len([c for c in ctrls if c.action_bar]) >= 1
