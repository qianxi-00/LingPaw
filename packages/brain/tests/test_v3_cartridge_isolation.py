"""Offline checks for the environment boundary and one-cycle import compatibility."""

from __future__ import annotations

from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest

from lingpaw.cartridges import base
from lingpaw.cartridges.base import CartridgeManifest, CartridgeRegistry, EnvironmentCartridge
from lingpaw.cartridges.jcc_s19 import JccS19Cartridge, observer
from lingpaw.cartridges.jcc_s19.batch_runner import (
    BatchTranslator,
    PlannedBatchStep,
    StepExecutionTrace,
)
from lingpaw.cartridges.jcc_s19.perception_models import (
    BatchStepSpec,
    CompactObservation,
    load_rules_snapshot,
    load_slot_map,
)
from lingpaw.cartridges.jcc_s19.v2_loop import V2ObservationSource
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import MatchPhase, VerifyStatus


def test_registry_selection_does_not_implicitly_replace_an_active_cartridge() -> None:
    cartridge: EnvironmentCartridge = JccS19Cartridge()
    assert isinstance(cartridge, EnvironmentCartridge)
    assert cartridge.manifest.cartridge_id == "jcc_s19"
    assert cartridge.manifest.grant_policy == "single_match"
    other = Mock(
        spec=EnvironmentCartridge,
        manifest=CartridgeManifest(
            cartridge_id="desktop",
            display_name="Desktop",
            compact_tool_signature="read()",
            grant_policy="window_allowlist",
        ),
    )
    registry = CartridgeRegistry()
    registry.register(cartridge)
    registry.register(other)
    assert registry.active is None
    assert registry.list() == (cartridge.manifest, other.manifest)
    assert registry.get("jcc_s19") is cartridge
    assert registry.switch("jcc_s19") is cartridge
    with pytest.raises(ValueError):
        registry.register(cartridge)
    with pytest.raises(KeyError):
        registry.switch("missing")
    assert registry.active is cartridge
    assert registry.switch("desktop") is other
    assert registry.active is other


async def test_capture_wraps_the_bound_source_and_surfaces_hard_pause() -> None:
    source = Mock(spec=V2ObservationSource)
    obs = CompactObservation(phase=MatchPhase.PVP_PREP, conf=0.97, round="3-2", gold=10)
    source.observe.side_effect = [
        (obs, np.zeros((16, 32, 3), dtype=np.uint8)),
        (obs.model_copy(update={"popup_text": "微信支付"}), None),
    ]
    cartridge: EnvironmentCartridge = JccS19Cartridge(source)
    jpeg, meta, events = await cartridge.capture_and_extract()
    assert jpeg.startswith(bytes.fromhex("ffd8"))
    assert meta == obs.model_dump(mode="json")
    assert not events
    frame, meta, events = await cartridge.capture_and_extract()
    assert frame == b""
    assert meta["sensitive"] is True
    assert meta["phase"] == "hard_stopped"
    assert len(events) == 1
    assert events[0].cartridge_id == cartridge.manifest.cartridge_id
    assert events[0].policy == "hard_pause"
    assert events[0].event_type == "hard_stopped"
    assert source.observe.await_count == 2
    with pytest.raises(RuntimeError, match="V2ObservationSource"):
        await JccS19Cartridge().capture_and_extract()


@pytest.mark.parametrize(
    "meta",
    [
        {"sensitive": True},
        {"phase": "hard_stopped"},
        {"popup_text": "确认分解"},
        {"phase": "pvp_prep", "conf": 0.98, "choices": ["商城"]},
        {"gold": -1, "popup_text": "立即微信支付"},
        {"sensitive_detected": False, "popup_text": "确认分解"},
        {"gold": -1, "choices": [None, "商城"]},
        {"sensitive_detected": False, "choice_cards": [{"title": "购买点券"}]},
        {"sensitive_detected": False, "summary": "正在充值"},
        {"phase": "pvp_prep", "pill": "确认支付", "gold": -1},
        {"note_delta": "确认分解", "conf": 2},
        {"phase": "payment"},
        {"phase": "store"},
        {"phase": "disenchant"},
    ],
)
def test_sensitive_screen_preempts_tool_and_satchel_checks(meta: dict[str, Any]) -> None:
    verdict = JccS19Cartridge().pre_dispatch_guard("equip_item", (), {}, meta)
    assert not verdict.allow and verdict.hard_stop
    assert not verdict.requires_confirmation


def test_raw_screen_check_preserves_normal_shop_and_validation_rules() -> None:
    guard = JccS19Cartridge().pre_dispatch_guard
    meta = {"phase": "pvp_prep", "conf": 0.95, "pill": "商城有巴德先买下", "shop": ["巴德:1"]}
    assert guard("buy_shop_slot", (0,), {}, meta).allow
    invalid = guard("buy_shop_slot", (0,), {}, {**meta, "gold": -1})
    assert not invalid.allow and not invalid.hard_stop
    assert invalid.abort_reason == "invalid_observation"


def test_tool_intents_are_subject_to_the_same_preparation_and_satchel_rules() -> None:
    cartridge = JccS19Cartridge()
    guard = cartridge.pre_dispatch_guard
    tools = cartridge.get_ptc_toolbox()
    equip = tools["equip_item"]
    assert equip.effect_class == "side_effect_mutating"
    args = (0, 500, 500)
    assert BatchStepSpec.model_validate(equip.handler(*args)).purpose == equip.name
    meta = {"phase": "pvp_prep", "conf": 0.98, "items": ["暴风大剑"], "satchel_open": True}
    assert guard(equip.name, args, {}, meta).allow
    closed = guard(equip.name, args, {}, {**meta, "satchel_open": False})
    assert not closed.allow and not closed.hard_stop and closed.abort_reason == "satchel_closed"
    assert not guard(equip.name, args, {}, {**meta, "conf": 0.1}).allow
    assert not guard(equip.name, args, {}, {**meta, "popup_text": "未知弹窗"}).allow
    assert not guard(equip.name, args, {}, {**meta, "phase": "end_screen"}).allow
    assert not guard(equip.name, (0, 1001, 0), {}, meta).allow
    assert not guard(equip.name, (1, 500, 500), {}, meta).allow
    assert not guard("unknown", (), {}, meta).allow
    assert not guard("buy_xp", (), {}, {**meta, "gold": 0}).allow
    assert guard("buy_shop_slot", (), {"slot": 0}, {**meta, "shop": ["武器:1"]}).allow


def _trace(index: int, planned: PlannedBatchStep, status: VerifyStatus) -> dict[str, Any]:
    record = ExecutionRecord(
        action_id=f"act-{index}",
        status=status,
        cancel_reason=None,
        enqueued_at=1.0,
        dispatched_at=1.01,
        finished_at=1.05,
        fresh_capture_triggered=False,
        cleanup_clean=True,
        executor_thread_ident=1,
    )
    return asdict(StepExecutionTrace(index, planned, record, record.action_id))


async def test_receipt_uses_ledger_evidence_not_raw_success_or_free_text() -> None:
    cartridge = JccS19Cartridge()
    step = BatchStepSpec.model_validate(cartridge.get_ptc_toolbox()["buy_xp"].handler())
    obs = CompactObservation(phase=MatchPhase.PVE_PREP, conf=0.97, gold=20, steps=[step])
    translator = BatchTranslator(load_slot_map(), load_rules_snapshot())
    planned = translator.translate(obs).steps[0]
    log = [_trace(0, planned, VerifyStatus.VERIFIED)]
    before = obs.model_dump(mode="json")
    after = {**before, "gold": 20 - translator.rules.xp_cost}
    verified = await cartridge.verify_and_summarize(before, after, log)
    rejected = await cartridge.verify_and_summarize(before, before, log)
    untrusted = [{"ok": True, "message": "自由文本" * 500}]
    uncertain = await cartridge.verify_and_summarize(before, before, untrusted)
    assert "verified" in verified
    assert "rejected" in rejected
    assert "uncertain" in uncertain
    for receipt in (verified, rejected, uncertain):
        assert 0 < len(receipt.encode("ascii")) <= 80


async def test_mixed_receipts_identify_uncertain_writes_and_cancelled_steps() -> None:
    cartridge = JccS19Cartridge()
    tools = cartridge.get_ptc_toolbox()
    obs = CompactObservation(
        phase=MatchPhase.PVP_PREP,
        conf=0.97,
        gold=30,
        shop=["巴德:1"],
        steps=[
            BatchStepSpec.model_validate(tools["buy_shop_slot"].handler(0)),
            BatchStepSpec.model_validate({**tools["buy_xp"].handler(), "repeat": 5}),
        ],
    )
    planned = BatchTranslator(load_slot_map(), load_rules_snapshot()).translate(obs).steps
    before = obs.model_dump(mode="json")
    low_conf = {**before, "conf": 0.4}
    first = _trace(0, planned[0], VerifyStatus.VERIFIED)
    rejected = _trace(1, planned[1], VerifyStatus.REJECTED)
    cancelled = _trace(1, planned[1], VerifyStatus.CANCELLED)
    mixed = await cartridge.verify_and_summarize(before, low_conf, [first, rejected])
    assert mixed.startswith("uncertain_write[0]")
    assert "rejected[1]" in mixed and "batch[rejected]" in mixed
    bought = {**before, "shop": [""], "gold": 29}
    partial = await cartridge.verify_and_summarize(before, bought, [first, cancelled])
    assert "batch[verified]" in partial and "cancelled[1]" in partial
    assert "uncertain_write" not in partial
    statuses = [VerifyStatus.VERIFIED, VerifyStatus.REJECTED, VerifyStatus.CANCELLED] * 2
    log = [_trace(index, step, statuses[index]) for index, step in enumerate(planned)]
    full = await cartridge.verify_and_summarize(before, low_conf, log)
    assert full.startswith("uncertain_write[0,3]")
    assert "rejected[1,4]" in full and "cancelled[2,5]" in full
    for receipt in (mixed, partial, full):
        assert len(receipt.encode("ascii")) <= 80


@pytest.mark.parametrize(
    "legacy",
    [
        "agent.batch_runner",
        "agent.guide_search",
        "agent.match_loop",
        "agent.planner",
        "agent.rule_engine",
        "agent.strategist",
        "agent.v2_loop",
        "agent.verifier",
        "drivers.m0c_touch_probe",
        "drivers.m4_mechanics_smoke",
        "drivers.mumu_ipc",
        "drivers.mumu_probe",
        "perception.grid_overlay",
        "perception.models",
        "perception.observer",
    ],
)
def test_legacy_shim_is_the_authoritative_module(legacy: str) -> None:
    name = "perception_models" if legacy == "perception.models" else legacy.split(".")[1]
    original = import_module(f"lingpaw.{legacy}")
    target = import_module(f"lingpaw.cartridges.jcc_s19.{name}")
    assert original is target
    for symbol in getattr(target, "__all__", ()):
        assert getattr(original, symbol) is getattr(target, symbol)


def test_legacy_patch_updates_the_canonical_module(monkeypatch: pytest.MonkeyPatch) -> None:
    replacement = Mock()
    monkeypatch.setattr("lingpaw.perception.observer._normalize_compact_observation", replacement)
    assert observer._normalize_compact_observation is replacement


def test_base_has_no_environment_specific_references() -> None:
    source = Path(base.__file__).read_text(encoding="utf-8").lower()
    for term in ("jcc", "s19", "mumu", "hextech", "satchel", "carousel", "金铲铲", "海克斯"):
        assert term not in source


def test_generic_mumu_drivers_are_canonical_and_game_keyword_free() -> None:
    drivers_dir = Path(__file__).resolve().parents[1] / "lingpaw" / "drivers"
    for filename in ("mumu_ipc.py", "mumu_probe.py", "mumu_transport.py"):
        path = drivers_dir / filename
        assert path.is_file(), f"Missing canonical driver {path}"
        content = path.read_text(encoding="utf-8").lower()
        assert "jcc_s19" not in content
        for term in (
            "doudizhu",
            "斗地主",
            "地主",
            "王炸",
            "欢乐豆",
            "jcc",
            "hextech",
            "satchel",
            "carousel",
            "金铲铲",
            "海克斯",
        ):
            assert term not in content, f"Forbidden term {term!r} found in {path}"
