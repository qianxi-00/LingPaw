"""Windows Desktop EnvironmentCartridge (UIA subprocess + DPI V2 capture + dual-tier safety)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Protocol

from lingpaw.cartridges.base import (
    CartridgeEvent,
    CartridgeManifest,
    CartridgeToolDescriptor,
    EffectClass,
    EnvironmentCartridge,
    PreDispatchVerdict,
)
from lingpaw.core.safety.confirm_gate import ConfirmRequest
from lingpaw.safety.models import VerifyStatus
from lingpaw.safety.stop_signal import StopSignal

from .capture import DesktopWindowCapturer, compute_roi_mae
from .models import (
    ClientRect,
    DesktopActionOutcome,
    NormPoint,
    UiaActionResult,
    UiaControl,
    UiaQueryResult,
    WindowGeometry,
)
from .pointer_fallback import DualTierEffectExecutor
from .safety_rules import DesktopSafetyGuard


class UiaClientLike(Protocol):
    def scan_controls(
        self,
        hwnd: int,
        *,
        client_rect: ClientRect | None = None,
        bypass_cache: bool = False,
    ) -> UiaQueryResult: ...
    def invoke(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult: ...
    def set_value(
        self, hwnd: int, aid: str, value: str, *, name: str = ""
    ) -> UiaActionResult: ...
    def get_text(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult: ...

_MANIFEST = CartridgeManifest(
    cartridge_id="windows_desktop",
    display_name="Windows Desktop",
    compact_tool_signature=(
        "list_controls(), uia_text(aid), active_window(), wait_until_control(name,ms), "
        "wait_until_change(ms), focus_window(title), uia_invoke(aid), scroll(x,y,d), "
        "pointer_click(x,y), uia_set_value(aid,val), uia_key(keys), "
        "uia_invoke_mutating(aid), pointer_drag(x1,y1,x2,y2)"
    ),
    grant_policy="window_allowlist",
)

_TOOL_EFFECT_CLASSES: Mapping[str, EffectClass] = MappingProxyType(
    {
        # Read-only
        "list_controls": "read_only",
        "uia_text": "read_only",
        "active_window": "read_only",
        "wait_until_control": "read_only",
        "wait_until_change": "read_only",
        # Idempotent navigation
        "focus_window": "idempotent_nav",
        "uia_invoke": "idempotent_nav",
        "scroll": "idempotent_nav",
        "pointer_click": "idempotent_nav",
        # Side-effect mutating
        "uia_set_value": "side_effect_mutating",
        "uia_key": "side_effect_mutating",
        "uia_invoke_mutating": "side_effect_mutating",
        "pointer_drag": "side_effect_mutating",
    }
)


class WindowsDesktopCartridge(EnvironmentCartridge):
    """Primary Windows 10/11 desktop cartridge implementing the 5-method EnvironmentCartridge."""

    def __init__(
        self,
        *,
        safety_guard: DesktopSafetyGuard | None = None,
        capturer: DesktopWindowCapturer | None = None,
        uia_client: UiaClientLike | None = None,
        executor: DualTierEffectExecutor | None = None,
        stop_signal: StopSignal | None = None,
        target_hwnd: int | None = None,
        focus_window_fn: Callable[[str], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._safety = safety_guard
        self._capturer = capturer
        self._uia = uia_client
        self._executor = executor
        self._stop = stop_signal
        self._target_hwnd = target_hwnd
        self._focus_window_fn = focus_window_fn
        self._clock = clock
        self._latest_controls: tuple[UiaControl, ...] = ()
        self._latest_geometry: WindowGeometry | None = None
        self._latest_meta: dict[str, Any] = {}
        self._exec_handlers: Mapping[str, Callable[..., Any]] = MappingProxyType(
            {
                "list_controls": self._tool_list_controls,
                "uia_text": self._tool_uia_text,
                "active_window": self._tool_active_window,
                "wait_until_control": self._tool_wait_until_control,
                "wait_until_change": self._tool_wait_until_change,
                "focus_window": self._exec_focus_window,
                "uia_invoke": self._exec_uia_invoke,
                "scroll": self._exec_scroll,
                "pointer_click": self._exec_pointer_click,
                "uia_set_value": self._exec_uia_set_value,
                "uia_key": self._exec_uia_key,
                "uia_invoke_mutating": self._exec_uia_invoke_mutating,
                "pointer_drag": self._exec_pointer_drag,
            }
        )
        self._tools: Mapping[str, CartridgeToolDescriptor] = self._build_toolbox()

    @property
    def manifest(self) -> CartridgeManifest:
        return _MANIFEST

    @property
    def target_hwnd(self) -> int | None:
        return self._target_hwnd

    def set_target_hwnd(self, hwnd: int) -> None:
        self._target_hwnd = int(hwnd)

    def _build_toolbox(self) -> Mapping[str, CartridgeToolDescriptor]:
        high_risk = DesktopSafetyGuard.is_high_risk_args
        descriptors = (
            CartridgeToolDescriptor("list_controls", self._tool_list_controls, "read_only"),
            CartridgeToolDescriptor("uia_text", self._tool_uia_text, "read_only"),
            CartridgeToolDescriptor("active_window", self._tool_active_window, "read_only"),
            CartridgeToolDescriptor(
                "wait_until_control", self._tool_wait_until_control, "read_only"
            ),
            CartridgeToolDescriptor("wait_until_change", self._tool_wait_until_change, "read_only"),
            CartridgeToolDescriptor(
                "focus_window", self._tool_focus_window, "idempotent_nav", high_risk
            ),
            CartridgeToolDescriptor(
                "uia_invoke", self._tool_uia_invoke, "idempotent_nav", high_risk
            ),
            CartridgeToolDescriptor("scroll", self._tool_scroll, "idempotent_nav", high_risk),
            CartridgeToolDescriptor(
                "pointer_click", self._tool_pointer_click, "idempotent_nav", high_risk
            ),
            CartridgeToolDescriptor(
                "uia_set_value", self._tool_uia_set_value, "side_effect_mutating", high_risk
            ),
            CartridgeToolDescriptor(
                "uia_key", self._tool_uia_key, "side_effect_mutating", high_risk
            ),
            CartridgeToolDescriptor(
                "uia_invoke_mutating",
                self._tool_uia_invoke_mutating,
                "side_effect_mutating",
                high_risk,
            ),
            CartridgeToolDescriptor(
                "pointer_drag", self._tool_pointer_drag, "side_effect_mutating", high_risk
            ),
        )
        return MappingProxyType({d.name: d for d in descriptors})

    def get_ptc_toolbox(self) -> Mapping[str, CartridgeToolDescriptor]:
        return self._tools

    async def capture_and_extract(self) -> tuple[bytes, dict[str, Any], list[CartridgeEvent]]:
        if self._capturer is None:
            raise RuntimeError("capture_and_extract requires a bound DesktopWindowCapturer")

        hwnd = self._target_hwnd
        if hwnd is None:
            active = self._capturer.backend.get_active_window()
            hwnd = active.hwnd
            self._target_hwnd = hwnd

        frame = self._capturer.capture(hwnd)
        geom = frame.geometry
        self._latest_geometry = geom

        events: list[CartridgeEvent] = []
        now = self._clock()

        if DesktopSafetyGuard.is_uac_or_elevated(
            {
                "window_title": geom.title,
                "class_name": geom.class_name,
                "is_elevated": geom.is_elevated,
                "is_secure_desktop": geom.is_secure_desktop,
            }
        ):
            events.append(
                CartridgeEvent(
                    event_id=uuid.uuid4().hex,
                    cartridge_id=self.manifest.cartridge_id,
                    timestamp_mono=now,
                    event_type="uac_or_elevated_window",
                    summary_text="Elevated or UAC window detected; hard pause",
                    policy="hard_pause",
                )
            )

        controls: tuple[UiaControl, ...] = ()
        degraded = False
        uia_error = ""
        epoch_invalidated = frame.epoch_invalidated

        if self._uia is not None and not events and not epoch_invalidated:
            uia_res = self._uia.scan_controls(hwnd, client_rect=geom.client_rect)
            # Re-verify geometry after UIA scan so window move/resize invalidates epoch!
            if not self._capturer.validate_geometry_epoch(hwnd, geom):
                epoch_invalidated = True
                degraded = True
                uia_error = "window_moved_or_resized"
            else:
                controls = tuple(uia_res.controls)
                degraded = bool(uia_res.degraded_visual_only)
                uia_error = str(uia_res.error)

        if frame.occluded:
            events.append(
                CartridgeEvent(
                    event_id=uuid.uuid4().hex,
                    cartridge_id=self.manifest.cartridge_id,
                    timestamp_mono=now,
                    event_type="window_occluded",
                    summary_text="Target window occluded; screen-crop aborted",
                    policy="hard_pause",
                )
            )

        self._latest_controls = controls
        meta: dict[str, Any] = {
            "hwnd": hwnd,
            "window_title": geom.title,
            "class_name": geom.class_name,
            "client_rect": list(geom.client_rect),
            "epoch_id": self._capturer.epoch_id,
            "epoch_invalidated": epoch_invalidated,
            "is_elevated": geom.is_elevated,
            "is_secure_desktop": geom.is_secure_desktop,
            "per_monitor_v2": geom.per_monitor_v2,
            "capture_path": frame.capture_path,
            "occluded": frame.occluded,
            "degraded_visual_only": degraded,
            "error": frame.error or uia_error,
            "controls": [c.to_primitive_dict() for c in controls],
        }
        self._latest_meta = meta
        return frame.jpeg_bytes, meta, events

    def pre_dispatch_guard(
        self,
        tool_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        latest_meta: Mapping[str, Any],
    ) -> PreDispatchVerdict:
        if tool_name not in _TOOL_EFFECT_CLASSES:
            return PreDispatchVerdict(allow=False, abort_reason="unknown_tool")
        if self._safety is None:
            return PreDispatchVerdict(allow=False, abort_reason="safety_guard_missing")
        effect_class = _TOOL_EFFECT_CLASSES[tool_name]
        return self._safety.evaluate(tool_name, effect_class, args, kwargs, latest_meta)

    async def dispatch_guarded(
        self,
        tool_name: str,
        *args: Any,
        latest_meta: Mapping[str, Any] | None = None,
        on_confirm_request: Callable[[ConfirmRequest], None] | None = None,
        confirm_timeout_s: float = 30.0,
        **kwargs: Any,
    ) -> DesktopActionOutcome:
        """Full guarded dispatch: pre_dispatch_guard -> ConfirmGate -> tool execution."""
        meta = latest_meta if latest_meta is not None else self._latest_meta
        effect_class = _TOOL_EFFECT_CLASSES.get(tool_name, "side_effect_mutating")
        verdict = self.pre_dispatch_guard(tool_name, args, kwargs, meta)
        if not verdict.allow:
            if verdict.hard_stop and self._stop is not None:
                self._stop.trigger_stop(verdict.abort_reason or "desktop_hard_stop")
            return DesktopActionOutcome(
                status=VerifyStatus.REJECTED,
                tool_name=tool_name,
                effect_class=effect_class,
                code=verdict.abort_reason or "dispatch_denied",
                message=verdict.abort_reason,
            )

        if verdict.requires_confirmation:
            if self._safety is None or on_confirm_request is None:
                return DesktopActionOutcome(
                    status=VerifyStatus.REJECTED,
                    tool_name=tool_name,
                    effect_class=effect_class,
                    code="confirmation_required_unavailable",
                )
            window_title = str(meta.get("window_title") or meta.get("title") or "")
            status = await self._safety.await_confirmation(
                action_summary=f"{tool_name}({args})",
                risk_reason=verdict.confirm_prompt or tool_name,
                on_request=on_confirm_request,
                window_title=window_title,
                timeout_s=confirm_timeout_s,
            )
            if status != "approved":
                return DesktopActionOutcome(
                    status=VerifyStatus.CANCELLED
                    if status == "cancelled"
                    else VerifyStatus.REJECTED,
                    tool_name=tool_name,
                    effect_class=effect_class,
                    code=f"confirmation_{status}",
                    message=f"Confirmation {status}; 0 OS actions executed",
                )

        result = self._exec_handlers[tool_name](*args, **kwargs)
        if isinstance(result, DesktopActionOutcome):
            return result
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED,
            tool_name=tool_name,
            effect_class=effect_class,
            code="ok",
            data=result,
        )

    async def verify_and_summarize(
        self,
        before_meta: Mapping[str, Any],
        after_meta: Mapping[str, Any],
        raw_log: Sequence[Mapping[str, Any]],
    ) -> str:
        """Build a concise <= 80 tok receipt surfacing uncertain mutating actions clearly."""
        uncertain_mut: list[str] = []
        uncertain_nav: list[str] = []
        rejected: list[str] = []
        cancelled: list[str] = []
        fallbacks = 0
        verified = 0

        for idx, entry in enumerate(raw_log):
            status = str(entry.get("status", VerifyStatus.UNCERTAIN.value))
            tool = str(entry.get("tool_name", "op"))
            effect = str(entry.get("effect_class", ""))
            if entry.get("used_pointer_fallback"):
                fallbacks += 1
            if status == VerifyStatus.VERIFIED.value:
                verified += 1
            elif status == VerifyStatus.REJECTED.value:
                rejected.append(f"{idx}:{tool}")
            elif status == VerifyStatus.CANCELLED.value:
                cancelled.append(f"{idx}:{tool}")
            else:
                tag = f"{idx}:{tool}"
                if effect == "side_effect_mutating":
                    uncertain_mut.append(tag)
                else:
                    uncertain_nav.append(tag)

        parts: list[str] = []
        if uncertain_mut:
            parts.append(f"UNCERTAIN_MUTATING[{','.join(uncertain_mut[:3])}]")
        if uncertain_nav:
            parts.append(f"uncertain[{','.join(uncertain_nav[:3])}]")
        if rejected:
            parts.append(f"rejected[{','.join(rejected[:3])}]")
        if cancelled:
            parts.append(f"cancelled[{','.join(cancelled[:3])}]")
        if before_meta.get("epoch_id") != after_meta.get("epoch_id"):
            parts.append("epoch_changed")
        overall = (
            "uncertain"
            if (uncertain_mut or uncertain_nav)
            else ("cancelled" if cancelled else ("rejected" if rejected else "verified"))
        )
        parts.append(f"desktop[{overall}] ok={verified}/{len(raw_log)}")
        if fallbacks:
            parts.append(f"fb={fallbacks}")
        receipt = " ".join(parts)
        return receipt[:180]

    # --- Internal PTC tool handlers (return bounded JSON primitives or DesktopActionOutcome) ---

    def _require_geometry(self) -> WindowGeometry:
        if self._capturer is not None and self._target_hwnd is not None:
            geom = self._capturer.backend.get_window_geometry(self._target_hwnd)
            self._latest_geometry = geom
            return geom
        if self._latest_geometry is not None:
            return self._latest_geometry
        raise RuntimeError("No active WindowGeometry bound")

    def _find_cached_control(self, aid: str) -> UiaControl | None:
        for ctrl in self._latest_controls:
            if ctrl.aid == aid or ctrl.name == aid:
                return ctrl
        return None

    def _read_state_snapshot(self, hwnd: int, geom: WindowGeometry) -> dict[str, Any]:
        if self._uia is None:
            return {"child_count": len(self._latest_controls)}
        res = self._uia.scan_controls(hwnd, client_rect=geom.client_rect, bypass_cache=True)
        self._latest_controls = tuple(res.controls)
        return {
            "child_count": len(res.controls),
            "controls": [(c.aid, c.name, c.norm_box) for c in res.controls],
        }

    def _tool_list_controls(self) -> list[dict[str, Any]]:
        if self._uia is not None and self._target_hwnd is not None:
            geom = self._require_geometry()
            res = self._uia.scan_controls(self._target_hwnd, client_rect=geom.client_rect)
            self._latest_controls = tuple(res.controls)
        return [c.to_primitive_dict() for c in self._latest_controls]

    def _tool_uia_text(self, aid: str) -> dict[str, Any]:
        ctrl = self._find_cached_control(aid)
        if ctrl is not None and ctrl.is_password:
            return {"ok": False, "aid": aid, "text": "", "error": "password_redacted"}
        if self._uia is not None and self._target_hwnd is not None:
            res = self._uia.get_text(self._target_hwnd, aid)
            return {"ok": res.ok, "aid": aid, "text": res.value, "error": res.error}
        return {"ok": ctrl is not None, "aid": aid, "text": ctrl.name if ctrl else ""}

    def _tool_active_window(self) -> dict[str, Any]:
        geom = (
            self._capturer.backend.get_active_window()
            if self._capturer is not None
            else self._require_geometry()
        )
        return {
            "hwnd": geom.hwnd,
            "title": geom.title,
            "class_name": geom.class_name,
            "client_rect": list(geom.client_rect),
            "is_elevated": geom.is_elevated,
        }

    def _tool_wait_until_control(self, name: str, timeout_ms: int = 1000) -> dict[str, Any]:
        deadline = self._clock() + max(0, min(timeout_ms, 5000)) / 1000.0
        while True:
            controls = self._tool_list_controls()
            for ctrl in controls:
                if ctrl["aid"] == name or ctrl["name"] == name:
                    return {"ok": True, "control": ctrl}
            if self._clock() >= deadline or (self._stop is not None and self._stop.is_stopped):
                return {"ok": False, "error": "control_wait_timeout"}
            if self._stop is not None:
                self._stop.event.wait(0.05)
            else:
                time.sleep(0.05)

    def _tool_wait_until_change(self, timeout_ms: int = 1000) -> dict[str, Any]:
        if self._capturer is None or self._target_hwnd is None:
            return {"ok": False, "error": "capturer_unbound"}
        before = self._capturer.capture(self._target_hwnd).frame_bgr
        deadline = self._clock() + max(0, min(timeout_ms, 5000)) / 1000.0
        while True:
            if self._clock() >= deadline or (self._stop is not None and self._stop.is_stopped):
                return {"ok": False, "changed": False}
            if self._stop is not None:
                self._stop.event.wait(0.05)
            else:
                time.sleep(0.05)
            after = self._capturer.capture(self._target_hwnd).frame_bgr
            mae = compute_roi_mae(before, after, (500, 500), half_size_px=200)
            if mae is not None and mae >= 2.0:
                return {"ok": True, "changed": True, "mae": round(mae, 2)}

    def _exec_focus_window(self, title: str) -> DesktopActionOutcome:
        ok = self._focus_window_fn(title) if self._focus_window_fn is not None else False
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED if ok else VerifyStatus.UNCERTAIN,
            tool_name="focus_window",
            effect_class="idempotent_nav",
            code="focus_ok" if ok else "focus_unconfirmed",
            data={"title": title},
        )

    def _tool_focus_window(self, title: str) -> dict[str, Any]:
        return self._exec_focus_window(title).to_log_dict()

    def _invoke_with_effect(
        self,
        tool_name: str,
        effect_class: EffectClass,
        aid: str,
        *,
        norm_xy: NormPoint | None = None,
    ) -> DesktopActionOutcome:
        capturer = self._capturer
        uia = self._uia
        executor = self._executor
        if executor is None or uia is None or capturer is None:
            raise RuntimeError(f"{tool_name} requires bound uia_client, capturer, and executor")
        geom = self._require_geometry()
        ctrl = self._find_cached_control(aid)
        target_xy: NormPoint = norm_xy or (ctrl.norm_xy if ctrl is not None else (500, 500))
        hwnd = geom.hwnd

        return executor.execute_uia_action(
            tool_name=tool_name,
            effect_class=effect_class,
            geometry=geom,
            target_norm_xy=target_xy,
            uia_action=lambda: uia.invoke(hwnd, aid),
            capture_frame=lambda: capturer.capture(hwnd).frame_bgr,
            read_uia_state=lambda: self._read_state_snapshot(hwnd, geom),
            check_occluded=lambda xy: capturer.is_norm_point_occluded(hwnd, xy, geom.client_rect),
        )

    def _exec_uia_invoke(
        self, aid: str, norm_xy: NormPoint | None = None
    ) -> DesktopActionOutcome:
        return self._invoke_with_effect("uia_invoke", "idempotent_nav", aid, norm_xy=norm_xy)

    def _tool_uia_invoke(
        self, aid: str, norm_xy: NormPoint | None = None
    ) -> dict[str, Any]:
        return self._exec_uia_invoke(aid, norm_xy=norm_xy).to_log_dict()

    def _exec_uia_invoke_mutating(
        self, aid: str, norm_xy: NormPoint | None = None
    ) -> DesktopActionOutcome:
        return self._invoke_with_effect(
            "uia_invoke_mutating", "side_effect_mutating", aid, norm_xy=norm_xy
        )

    def _tool_uia_invoke_mutating(
        self, aid: str, norm_xy: NormPoint | None = None
    ) -> dict[str, Any]:
        return self._exec_uia_invoke_mutating(aid, norm_xy=norm_xy).to_log_dict()

    def _exec_uia_set_value(self, aid: str, value: str) -> DesktopActionOutcome:
        capturer = self._capturer
        uia = self._uia
        executor = self._executor
        if executor is None or uia is None or capturer is None:
            raise RuntimeError("uia_set_value requires bound uia_client, capturer, and executor")
        geom = self._require_geometry()
        ctrl = self._find_cached_control(aid)
        target_xy: NormPoint = ctrl.norm_xy if ctrl is not None else (500, 500)
        hwnd = geom.hwnd

        return executor.execute_uia_action(
            tool_name="uia_set_value",
            effect_class="side_effect_mutating",
            geometry=geom,
            target_norm_xy=target_xy,
            uia_action=lambda: uia.set_value(hwnd, aid, value),
            capture_frame=lambda: capturer.capture(hwnd).frame_bgr,
            read_uia_state=lambda: self._read_state_snapshot(hwnd, geom),
        )

    def _tool_uia_set_value(self, aid: str, value: str) -> dict[str, Any]:
        return self._exec_uia_set_value(aid, value).to_log_dict()

    def _exec_uia_key(self, keys: str) -> DesktopActionOutcome:
        if self._executor is None:
            raise RuntimeError("uia_key requires a bound DualTierEffectExecutor")
        return self._executor.send_keys_leased(keys, tool_name="uia_key")

    def _tool_uia_key(self, keys: str) -> dict[str, Any]:
        return self._exec_uia_key(keys).to_log_dict()

    def _exec_scroll(self, x: int, y: int, delta: int) -> DesktopActionOutcome:
        capturer = self._capturer
        executor = self._executor
        if executor is None or capturer is None:
            raise RuntimeError("scroll requires bound capturer and executor")
        geom = self._require_geometry()
        return executor.scroll(
            geom,
            (int(x), int(y)),
            int(delta),
            check_occluded=lambda xy: capturer.is_norm_point_occluded(
                geom.hwnd, xy, geom.client_rect
            ),
        )

    def _tool_scroll(self, x: int, y: int, delta: int) -> dict[str, Any]:
        return self._exec_scroll(x, y, delta).to_log_dict()

    def _exec_pointer_click(self, x: int, y: int) -> DesktopActionOutcome:
        capturer = self._capturer
        executor = self._executor
        if executor is None or capturer is None:
            raise RuntimeError("pointer_click requires bound capturer and executor")
        geom = self._require_geometry()
        return executor.pointer_click(
            geom,
            (int(x), int(y)),
            check_occluded=lambda xy: capturer.is_norm_point_occluded(
                geom.hwnd, xy, geom.client_rect
            ),
        )

    def _tool_pointer_click(self, x: int, y: int) -> dict[str, Any]:
        return self._exec_pointer_click(x, y).to_log_dict()

    def _exec_pointer_drag(
        self, x1: int, y1: int, x2: int, y2: int
    ) -> DesktopActionOutcome:
        capturer = self._capturer
        executor = self._executor
        if executor is None or capturer is None:
            raise RuntimeError("pointer_drag requires bound capturer and executor")
        geom = self._require_geometry()
        return executor.pointer_drag(
            geom,
            (int(x1), int(y1)),
            (int(x2), int(y2)),
            check_occluded=lambda xy: capturer.is_norm_point_occluded(
                geom.hwnd, xy, geom.client_rect
            ),
        )

    def _tool_pointer_drag(self, x1: int, y1: int, x2: int, y2: int) -> dict[str, Any]:
        return self._exec_pointer_drag(x1, y1, x2, y2).to_log_dict()


__all__ = ["WindowsDesktopCartridge"]
