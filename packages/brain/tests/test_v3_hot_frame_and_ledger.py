"""Offline tests for stabilized frames, bounded event fan-out and static prompt history."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from lingpaw.core.orchestrator import (
    EnvResponsePolicy,
    PrefixLockedLedger,
    UnifiedEnvEvent,
    UnifiedEnvEventBus,
)
from lingpaw.core.vision_cache import (
    DirtyWindowChangeGate,
    EmbodimentLevel,
    HotFrameEntry,
    HotFrameRing,
    cadence_fps,
)

_RECT = (30, 40, 1630, 940)


def _entry(epoch: int, timestamp: float) -> HotFrameEntry:
    return HotFrameEntry(
        frame_epoch_id=epoch,
        captured_at_mono=timestamp,
        window_hwnd=91,
        client_rect_phys=_RECT,
        perceptual_hash=f"hash-{epoch}",
        jpeg_b64=f"frame-{epoch}",
        meta_snapshot={"labels": ["original"]},
    )


@pytest.mark.parametrize(("level", "low", "high"), [("L1", 2, 5), ("L2", 2, 5), ("L3", 10, 15)])
def test_cadence_clamps_to_policy(level: EmbodimentLevel, low: int, high: int) -> None:
    assert cadence_fps(level, 0) == low
    assert low <= cadence_fps(level) <= high
    assert cadence_fps(level, 99) == high
    with pytest.raises(ValueError):
        cadence_fps(level, float("nan"))


def test_l0_is_checked_before_capture_or_encoding() -> None:
    ring = HotFrameRing()
    assert cadence_fps("L0", 999) == 0.0
    for timestamp in (0, 1, 30, 3600):
        assert not ring.capture_if_due(
            "L0",
            timestamp,
            lambda: pytest.fail("L0 captured"),
            lambda frame: pytest.fail("L0 encoded"),
            requested_fps=15,
        )
    assert not ring.snapshots()


def test_gate_stabilizes_changes_not_just_elapsed_time() -> None:
    gate = DirtyWindowChangeGate()
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    assert not gate.should_publish(frame, 0)
    assert not gate.should_publish(frame, 0.079)
    assert gate.should_publish(frame, 0.080)
    assert not gate.should_publish(frame, 0.3)
    frame[30:40, 60:70] = 90
    assert not gate.should_publish(frame, 0.4)
    frame[30:40, 60:70] = 180
    assert not gate.should_publish(frame, 0.45)
    assert not gate.should_publish(frame, 0.5)
    assert gate.should_publish(frame, 0.54)
    frame[30:40, 60:70] = 179
    assert not gate.should_publish(frame, 0.65)
    assert not gate.should_publish(frame, 0.8)


def test_edge_channel_detects_equal_luminance_changes_and_discards_transients() -> None:
    gate = DirtyWindowChangeGate()
    flat = np.full((90, 160), 120, dtype=np.uint8)
    striped = flat.copy()
    striped[:, ::2] = 0
    striped[:, 1::2] = 240
    assert flat.mean() == striped.mean()
    assert not gate.should_publish(flat, 1.0)
    assert gate.should_publish(flat, 1.1)
    assert not gate.should_publish(striped, 1.2)
    assert not gate.should_publish(flat, 1.25)
    assert not gate.should_publish(striped, 1.3)
    assert gate.should_publish(striped, 1.4)


def test_only_stable_changes_are_encoded_and_inserted() -> None:
    ring = HotFrameRing()
    frame = np.zeros((90, 160, 4), dtype=np.uint8)
    sampled: list[float] = []
    encoded: list[float] = []

    def capture() -> np.ndarray:
        sampled.append(timestamp)
        return frame

    def snapshot(stable: np.ndarray) -> HotFrameEntry:
        assert stable is frame
        encoded.append(timestamp)
        return _entry(len(encoded), timestamp)

    for timestamp in (0.0, 0.02, 0.11, 0.22, 0.33, 0.44, 0.55):
        if timestamp == 0.33:
            frame.fill(200)
        ring.capture_if_due("L3", timestamp, capture, snapshot, requested_fps=10)
    assert sampled == [0.0, 0.11, 0.22, 0.33, 0.44, 0.55]
    assert encoded == [0.11, 0.44]
    assert [item.frame_epoch_id for item in ring.snapshots()] == [1, 2]


def test_ring_age_rect_and_epoch_invalidation() -> None:
    with pytest.raises(ValueError):
        HotFrameRing(0)
    ring = HotFrameRing()
    assert ring.get_fresh(1.0, _RECT) is None
    for epoch in range(1, 6):
        assert ring.push(_entry(epoch, float(epoch)))
    assert [item.frame_epoch_id for item in ring.snapshots()] == [3, 4, 5]
    assert ring.get_fresh(4.99, _RECT) is None
    assert ring.get_fresh(5.15, _RECT) == _entry(5, 5.0)
    assert ring.get_fresh(5.151, _RECT) is None
    assert ring.get_fresh(5.151, _RECT, 200) == _entry(5, 5.0)
    assert ring.push(replace(_entry(5, 5.2), frame_epoch_id=6))
    assert [item.frame_epoch_id for item in ring.snapshots()] == [3, 4, 6]
    assert ring.get_fresh(5.21, (31, 40, 1631, 940)) is None
    assert ring.get_fresh(5.22, _RECT) is None
    assert not ring.push(_entry(5, 5.23))
    assert ring.push(_entry(7, 5.24))
    assert ring.get_fresh(5.25, _RECT, current_hwnd=92) is None
    assert not ring.snapshots()


def test_external_push_invalidates_old_pixels_and_in_flight_capture() -> None:
    ring = HotFrameRing()
    frame = np.zeros((90, 160), dtype=np.uint8)

    def sample(timestamp: float, epoch: int) -> bool:
        return ring.capture_if_due(
            "L3", timestamp, lambda: frame, lambda _: _entry(epoch, timestamp)
        )

    assert not sample(0.0, 1)
    assert sample(0.2, 1)
    assert not ring.push(_entry(1, 0.3))
    assert not sample(0.4, 2) and not sample(0.6, 2)
    assert ring.push(_entry(2, 0.7))
    assert not sample(0.8, 3)
    assert sample(1.0, 3)
    frame.fill(255)
    assert not sample(1.2, 4)

    def interleaved_push(_: np.ndarray) -> HotFrameEntry:
        assert ring.push(_entry(4, 1.4))
        return _entry(5, 1.4)

    assert not ring.capture_if_due("L3", 1.4, lambda: frame, interleaved_push)
    assert ring.snapshots()[-1].frame_epoch_id == 4


def test_uia_snapshot_and_meta_snapshot_share_one_owned_value() -> None:
    payload = {"labels": ["original"]}
    entry = HotFrameEntry(1, 0.0, 91, _RECT, "hash-1", "frame-1", uia_snapshot=payload)
    assert entry == _entry(1, 0.0)
    assert entry.uia_snapshot is entry.meta_snapshot
    assert _entry(1, 0.0).uia_snapshot == payload
    ring = HotFrameRing()
    assert ring.push(entry)
    payload["labels"].clear()
    fresh = ring.get_fresh(0.01, _RECT)
    assert fresh is not None and fresh.uia_snapshot == {"labels": ["original"]}
    fresh.uia_snapshot.clear()
    assert ring.snapshots() == (_entry(1, 0.0),)


def test_move_discards_in_flight_encoding_and_rearms_gate_for_identical_pixels() -> None:
    ring = HotFrameRing()
    assert ring.push(_entry(1, 0.0))
    moved = (31, 40, 1631, 940)
    frame = np.zeros((90, 160), dtype=np.uint8)

    def snapshot(stable: np.ndarray) -> HotFrameEntry:
        assert ring.get_fresh(0.2, moved) is None
        return _entry(2, 0.2)

    assert not ring.capture_if_due("L3", 0.0, lambda: frame, snapshot)
    assert not ring.capture_if_due("L3", 0.2, lambda: frame, snapshot)
    assert not ring.snapshots()
    entry = replace(_entry(3, 0.6), client_rect_phys=moved)
    assert not ring.capture_if_due("L3", 0.4, lambda: frame, lambda stable: entry)
    assert ring.capture_if_due("L3", 0.6, lambda: frame, lambda stable: entry)
    assert ring.get_fresh(0.61, moved) == entry


def test_ring_owns_metadata_and_never_regresses_under_concurrent_producers() -> None:
    ring = HotFrameRing()
    original = _entry(1, 0.0)
    ring.push(original)
    original.meta_snapshot["labels"].clear()
    fresh = ring.get_fresh(0.01, _RECT)
    assert fresh == _entry(1, 0.0)
    fresh.meta_snapshot["labels"].clear()
    assert ring.snapshots() == (_entry(1, 0.0),)
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda epoch: ring.push(_entry(epoch, float(epoch))), range(2, 200)))
    epochs = [item.frame_epoch_id for item in ring.snapshots()]
    assert epochs == sorted(set(epochs)) and len(epochs) <= 3 and epochs[-1] == 199


async def test_event_bus_fanout_is_bounded_and_isolates_subscribers() -> None:
    with pytest.raises(ValueError):
        UnifiedEnvEventBus(0)
    bus = UnifiedEnvEventBus(maxsize=1)
    first, second = bus.subscribe(), bus.subscribe()
    event = UnifiedEnvEvent(source="test", kind="changed", payload={"status": "ready"})
    assert event.policy == EnvResponsePolicy.SILENT_CONTEXT
    await bus.publish(event)
    assert first.full() and second.full()
    blocked = asyncio.create_task(bus.publish(event))
    await asyncio.sleep(0)
    assert not blocked.done()
    (await first.get()).payload["status"] = "changed"
    assert (await second.get()).payload["status"] == "ready"
    await asyncio.wait_for(blocked, timeout=1.0)
    bus.unsubscribe(first)
    assert first.empty()
    pause = UnifiedEnvEvent(source="test", kind="stopped", policy=EnvResponsePolicy.HARD_PAUSE)
    await asyncio.wait_for(bus.publish(pause), timeout=1.0)
    assert await second.get() == pause and first.empty()
    with pytest.raises(ValidationError):
        UnifiedEnvEvent.model_validate({"source": "test", "kind": "event", "policy": "unknown"})


@pytest.mark.parametrize("pause", [False, True])
async def test_event_bus_releases_all_superseded_publishers(pause: bool) -> None:
    bus = UnifiedEnvEventBus(maxsize=2)
    queue = bus.subscribe()
    old = UnifiedEnvEvent(source="test", kind="old", policy=EnvResponsePolicy.URGENT_OVERLAY)
    await bus.publish(old)
    await bus.publish(old)
    waiting = [asyncio.create_task(bus.publish(old)) for _ in range(5)]
    await asyncio.sleep(0)
    assert not any(task.done() for task in waiting)
    if pause:
        stop = UnifiedEnvEvent(source="test", kind="stop", policy=EnvResponsePolicy.HARD_PAUSE)
        await asyncio.wait_for(bus.publish(stop), timeout=1.0)
    else:
        bus.unsubscribe(queue)
    await asyncio.wait_for(asyncio.gather(*waiting), timeout=1.0)
    if pause:
        assert queue.get_nowait() == stop
        queue.task_done()
        await bus.publish(old)
        assert queue.get_nowait() == old
        queue.task_done()
    assert queue.empty()
    await asyncio.wait_for(queue.join(), timeout=1.0)


async def test_pause_supersedes_stale_fanout_even_for_later_subscribers() -> None:
    bus = UnifiedEnvEventBus(maxsize=1)
    queues = [bus.subscribe() for _ in range(3)]
    old = UnifiedEnvEvent(source="test", kind="old")
    await bus.publish(old)
    blocked = asyncio.create_task(bus.publish(old))
    await asyncio.sleep(0)
    stop = UnifiedEnvEvent(source="test", kind="stop", policy=EnvResponsePolicy.HARD_PAUSE)
    await asyncio.wait_for(bus.publish(stop), timeout=1.0)
    await asyncio.wait_for(blocked, timeout=1.0)
    for queue in queues:
        assert queue.get_nowait() == stop
        queue.task_done()
        assert queue.empty()


def test_static_prefix_is_byte_identical_and_only_request_tail_has_an_image() -> None:
    signatures = ["first()", "second()", "third()"]
    ledger = PrefixLockedLedger(signatures)
    prefix = json.dumps(ledger.messages[0]).encode()
    signatures.clear()
    assert "third()" in ledger.messages[0]["content"]
    ledger.append_receipt("[ok: observed]")
    previous = ledger.messages
    ledger.record_cartridge_switch("other")
    assert ledger.messages[:-1] == previous
    assert ledger.messages[-1]["content"] == "[CartridgeSwitched: other]"
    request = ledger.build_request_messages("Zmlyc3Q=", "Observe this")
    assert request[:-1] == ledger.messages
    assert request[-1]["content"] == [
        {"type": "text", "text": "Observe this"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,Zmlyc3Q="}},
    ]
    request[0]["content"] = "tampered"
    request[1]["content"] = {"image_url": "not allowed"}
    ledger.record_cartridge_switch("initial")
    next_request = ledger.build_request_messages(None, "Check")
    assert json.dumps(next_request[0]).encode() == prefix
    assert "image_url" not in json.dumps(next_request) and "Zmlyc3Q=" not in json.dumps(
        ledger.messages
    )
    for invalid in ("data:image/png;base64,AA", '{"type":"image_url"}', ""):
        with pytest.raises(ValueError):
            ledger.append_receipt(invalid)


def test_checkpoint_requires_idle_and_strict_threshold_and_preserves_tail() -> None:
    ledger = PrefixLockedLedger()
    for number in range(12):
        ledger.append_receipt(str(number).ljust(4000))
    assert ledger.estimated_text_tokens == 12000
    assert not ledger.compact_if_idle(idle=True, summarize=lambda block: pytest.fail("too early"))
    ledger.append_receipt("latest")
    before = ledger.messages
    assert not ledger.compact_if_idle(idle=False, summarize=lambda block: pytest.fail("busy"))
    with pytest.raises(ValueError):
        ledger.compact_if_idle(idle=True, summarize=lambda block: "image_url")
    assert ledger.messages == before
    assert ledger.compact_if_idle(idle=True, summarize=lambda block: f"{len(block)} earlier steps")
    assert ledger.messages[0] == before[0]
    assert ledger.messages[1]["content"] == "[Checkpoint: 7 earlier steps]"
    assert ledger.messages[2:] == before[8:] and ledger.estimated_text_tokens < 12000


def test_usage_fallback_requires_five_consecutive_low_turns_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    ledger = PrefixLockedLedger(usage_path=path)
    original = ledger.messages[0]
    assert 1250 <= len(original["content"].encode()) / 4 <= 1450
    for hits in [39] * 4 + [40] + [39] * 4:
        assert ledger.record_usage(100, hits) == hits / 100
        assert ledger.messages[0] == original and not ledger.using_compact_header
    ledger.append_receipt("keep")
    assert ledger.record_usage(100, 0) == 0.0
    assert ledger.cache_hit_rate == pytest.approx((8 * 39 + 40) / 1000)
    assert ledger.using_compact_header
    compact = ledger.messages[0]
    assert 400 <= len(compact["content"].encode()) / 4 <= 500
    ledger.record_cartridge_switch("another")
    ledger.record_usage(100, 95)
    assert ledger.messages[0] == compact and ledger.messages[1]["content"] == "keep"
    samples = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(samples) == 11
    assert samples[-1] == {"prompt_tokens": 100, "cached_tokens": 95, "hit_rate": 0.95}
    for prompt, cached in ((0, 0), (10, -1), (100, 101)):
        with pytest.raises(ValueError):
            ledger.record_usage(prompt, cached)


def test_strict_ledger_relaxed_bounds_and_image_ref_sanitization() -> None:
    ledger = PrefixLockedLedger(
        system_prompt_override="Unified general agent prompt",
        user_anchor="Window: Browser\nDoc mentions image_url and data:image/png",
        auto_compact_header=False,
    )
    long_summary = "A" * 1300
    long_receipt = "Web snippet about image_url and data:image/jpeg;base64,xyz " + ("B" * 1600)
    ledger.append_turn(long_summary, long_receipt)

    msgs = ledger.messages
    assert len(msgs) == 4
    assert len(msgs[2]["content"]) == 1200
    assert len(msgs[3]["content"]) == 1500
    for msg in msgs:
        low = str(msg["content"]).lower()
        assert "image_url" not in low
        assert "data:image/" not in low
    assert "[redacted-image-ref]" in msgs[1]["content"]
    assert "[redacted-image-ref]" in msgs[3]["content"]


def test_strict_ledger_recent_frames_b64_only_in_transient_tail() -> None:
    ledger = PrefixLockedLedger(
        system_prompt_override="Unified prompt",
        user_anchor="Window: Demo\nGoal: Test multi-frame",
        auto_compact_header=False,
    )
    ledger.append_turn("Observed initial state", "step=1 status=ok")

    req = ledger.build_request_messages(
        "CURR_B64",
        "Frame 3 (NOW, 0..1000 grid):",
        recent_frames_b64=[
            ("Frame 1 (t-2, clean):", "OLD_B64_1"),
            ("Frame 2 (t-1, clean):", "OLD_B64_2"),
        ],
    )
    assert [m["role"] for m in req] == ["system", "user", "assistant", "user"]
    tail = req[-1]["content"]
    assert isinstance(tail, list)
    img_urls = [b["image_url"]["url"] for b in tail if b.get("type") == "image_url"]
    assert img_urls == [
        "data:image/jpeg;base64,OLD_B64_1",
        "data:image/jpeg;base64,OLD_B64_2",
        "data:image/jpeg;base64,CURR_B64",
    ]
    # Also supports calling without positional current_frame_b64
    req2 = ledger.build_request_messages(
        recent_frames_b64=[("Frame 1:", "AAA"), ("Frame 2:", "BBB")],
        current_prompt="Decide now",
    )
    tail2 = req2[-1]["content"]
    assert [b["type"] for b in tail2] == ["text", "image_url", "text", "image_url", "text"]
    # Stored history stays 100% pure text
    assert all(type(m["content"]) is str for m in ledger.messages)
    assert "OLD_B64_1" not in json.dumps(ledger.messages)


def test_strict_ledger_compact_strict_and_flush_threshold() -> None:
    ledger = PrefixLockedLedger(
        system_prompt_override="Unified prompt",
        user_anchor="Window: Demo\nGoal: Long session",
        auto_compact_header=False,
        zero_cache_fallback_after=2,
        recent_turn_window=10,
    )
    for step in range(1, 29):
        ledger.append_turn(f"intent_{step}_" + ("x" * 160), f"receipt_{step}_" + ("y" * 240))

    assert ledger.turn_count == 28
    assert ledger.total_turn_count == 28
    assert ledger.should_flush_before_compact(fixed_overhead_tokens=2000) is True
    assert ledger.should_flush_before_compact(
        fixed_overhead_tokens=23500, soft_token_limit=24000, max_turns=99
    ) is True

    # Simulate zero-cache degradation before compaction
    ledger.record_usage(2000, 0)
    ledger.record_usage(2000, 0)
    assert ledger.zero_cache_degraded is True

    tokens_before = ledger.estimated_text_tokens
    assert ledger.compact_strict("Consolidated turns 1..18 with key facts.", keep_recent=10)
    assert ledger.turn_count == 10
    assert ledger.compacted_turn_count == 18
    assert ledger.total_turn_count == 28
    assert ledger.estimated_text_tokens < tokens_before
    assert ledger.zero_cache_degraded is False
    assert ledger.should_flush_before_compact(fixed_overhead_tokens=2000) is False

    msgs = ledger.messages
    roles = [str(m["role"]) for m in msgs]
    assert roles[0] == "system"
    assert roles[1] == "user"
    assert all(roles[i] != roles[i + 1] for i in range(len(roles) - 1))
    assert "[CompactedTurns 1..18] Consolidated turns 1..18 with key facts." in msgs[1]["content"]
    assert "intent_19_" in msgs[2]["content"]
    assert "receipt_28_" in msgs[-1]["content"]

    # Too few active turns to compact again -> deterministic False
    assert ledger.compact_strict("Another summary", keep_recent=10) is False

    # Legacy mode rejects compact_strict
    legacy = PrefixLockedLedger()
    with pytest.raises(RuntimeError):
        legacy.compact_strict("nope")
