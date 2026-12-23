"""Desktop safety rules: window allowlist, UAC hard-stop, and UI/key-only ConfirmGate."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from lingpaw.cartridges.base import EffectClass, PreDispatchVerdict
from lingpaw.core.safety.confirm_gate import (
    ConfirmGate,
    ConfirmRequest,
    ConfirmSource,
    ConfirmStatus,
    NormalizedBox,
)
from lingpaw.core.safety.grants import TaskScopeGrantManager

SENSITIVE_LABEL_PATTERN: re.Pattern[str] = re.compile(
    r"发送|删除|清空|卸载|格式化|支付|付款|购买|转账|提交订单|确认删除"
    r"|delete|remove|send|pay|purchase|uninstall|format",
    re.IGNORECASE,
)

_UAC_WINDOW_PATTERN: re.Pattern[str] = re.compile(
    r"用户帐户控制|user account control|consentui|credential dialog xaml host|secure desktop",
    re.IGNORECASE,
)

_POINTER_TOOLS: frozenset[str] = frozenset({"pointer_click", "pointer_drag", "scroll"})
_ALLOWED_CONFIRM_SOURCES: frozenset[str] = frozenset({"ui_click", "physical_key"})


def _as_coord(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _extract_pointer_points(
    tool_name: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> tuple[tuple[float, float], ...]:
    points: list[tuple[float, float]] = []
    if tool_name == "pointer_drag":
        x1 = _as_coord(kwargs.get("x1") if "x1" in kwargs else (args[0] if len(args) > 0 else None))
        y1 = _as_coord(kwargs.get("y1") if "y1" in kwargs else (args[1] if len(args) > 1 else None))
        x2 = _as_coord(kwargs.get("x2") if "x2" in kwargs else (args[2] if len(args) > 2 else None))
        y2 = _as_coord(kwargs.get("y2") if "y2" in kwargs else (args[3] if len(args) > 3 else None))
        if x1 is not None and y1 is not None:
            points.append((x1, y1))
        if x2 is not None and y2 is not None:
            points.append((x2, y2))
        return tuple(points)

    if tool_name in _POINTER_TOOLS:
        x = _as_coord(kwargs.get("x") if "x" in kwargs else (args[0] if len(args) > 0 else None))
        y = _as_coord(kwargs.get("y") if "y" in kwargs else (args[1] if len(args) > 1 else None))
        if x is not None and y is not None:
            points.append((x, y))
    return tuple(points)


def _point_in_norm_box(x: float, y: float, norm_box: Any) -> bool:
    if not isinstance(norm_box, (list, tuple)) or len(norm_box) != 4:
        return False
    coords = [_as_coord(v) for v in norm_box]
    if any(v is None for v in coords):
        return False
    left, top, right, bottom = (
        coords[0],
        coords[1],
        coords[2],
        coords[3],
    )
    assert left is not None and top is not None and right is not None and bottom is not None
    return left <= x <= right and top <= y <= bottom


def _extract_target_controls(
    tool_name: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    latest_meta: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    controls = latest_meta.get("controls")
    if not isinstance(controls, (list, tuple)):
        return ()
    first_arg = args[0] if args and isinstance(args[0], str) else ""
    target_aid = str(kwargs.get("aid", "") or first_arg)
    target_name = str(kwargs.get("name", "") or kwargs.get("label", ""))
    pointer_points = _extract_pointer_points(tool_name, args, kwargs)

    matched: list[Mapping[str, Any]] = []
    for ctrl in controls:
        if not isinstance(ctrl, Mapping):
            continue
        by_id = bool(target_aid and str(ctrl.get("aid", "")) == target_aid)
        by_name = bool(target_name and str(ctrl.get("name", "")) == target_name)
        by_point = any(
            _point_in_norm_box(px, py, ctrl.get("norm_box")) for px, py in pointer_points
        )
        if by_id or by_name or by_point:
            matched.append(ctrl)
    return tuple(matched)


def _collect_text_candidates(
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    latest_meta: Mapping[str, Any],
    controls: tuple[Mapping[str, Any], ...],
) -> tuple[str, ...]:
    texts: list[str] = []
    for key in ("window_title", "title", "target_label", "label"):
        val = latest_meta.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    for control in controls:
        for key in ("name", "aid", "role"):
            val = control.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val)
    for item in args:
        if isinstance(item, str) and item.strip():
            texts.append(item)
    for val in kwargs.values():
        if isinstance(val, str) and val.strip():
            texts.append(val)
    return tuple(texts)


class DesktopSafetyGuard:
    """Enforces window_allowlist grants, UAC/elevated hard stops, and ConfirmGate approvals."""

    def __init__(
        self,
        grant_manager: TaskScopeGrantManager,
        confirm_gate: ConfirmGate,
        *,
        cartridge_id: str = "windows_desktop",
    ) -> None:
        self._grants = grant_manager
        self._confirm = confirm_gate
        self._cartridge_id = cartridge_id

    @property
    def grant_manager(self) -> TaskScopeGrantManager:
        return self._grants

    @property
    def confirm_gate(self) -> ConfirmGate:
        return self._confirm

    @staticmethod
    def is_uac_or_elevated(latest_meta: Mapping[str, Any]) -> bool:
        if (
            latest_meta.get("is_elevated") is True
            or latest_meta.get("is_secure_desktop") is True
            or latest_meta.get("uac_active") is True
        ):
            return True
        for key in ("window_title", "title", "class_name"):
            val = latest_meta.get(key)
            if isinstance(val, str) and _UAC_WINDOW_PATTERN.search(val):
                return True
        return False

    @staticmethod
    def match_sensitive_text(texts: tuple[str, ...]) -> str | None:
        for text in texts:
            match = SENSITIVE_LABEL_PATTERN.search(text)
            if match is not None:
                return match.group(0)
        return None

    @classmethod
    def is_high_risk_args(cls, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> bool:
        if kwargs.get("is_password") is True:
            return True
        texts = tuple(
            v
            for v in (*args, *kwargs.values())
            if isinstance(v, str) and v.strip()
        )
        return cls.match_sensitive_text(texts) is not None

    def evaluate(
        self,
        tool_name: str,
        effect_class: EffectClass,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        latest_meta: Mapping[str, Any],
    ) -> PreDispatchVerdict:
        """Evaluate window safety, allowlist, occlusion, password, and mutating rules."""
        # 1. UAC / elevated / secure desktop ALWAYS hard-stops first.
        if self.is_uac_or_elevated(latest_meta):
            return PreDispatchVerdict(
                allow=False,
                hard_stop=True,
                abort_reason="uac_or_elevated_window",
            )

        # 2. Enforce active TaskScopeGrant(policy="window_allowlist").
        grant = self._grants.current_grant()
        window_title = str(latest_meta.get("window_title") or latest_meta.get("title") or "")
        if grant is None or grant.policy != "window_allowlist":
            return PreDispatchVerdict(
                allow=False,
                hard_stop=False,
                abort_reason="missing_window_allowlist_grant",
            )
        if tool_name == "focus_window":
            raw_target = kwargs.get("title") if "title" in kwargs else (args[0] if args else "")
            target_title = raw_target.strip() if isinstance(raw_target, str) else ""
            if not target_title or not grant.is_window_allowed(target_title):
                return PreDispatchVerdict(
                    allow=False,
                    hard_stop=False,
                    abort_reason="window_not_in_allowlist",
                )
        elif not window_title or not grant.is_window_allowed(window_title):
            return PreDispatchVerdict(
                allow=False,
                hard_stop=False,
                abort_reason="window_not_in_allowlist",
            )

        # 3. Refuse blind pointer dispatch when window is occluded or epoch invalidated.
        if latest_meta.get("epoch_invalidated") is True and effect_class != "read_only":
            return PreDispatchVerdict(
                allow=False,
                hard_stop=False,
                abort_reason="window_epoch_invalidated",
            )
        if latest_meta.get("occluded") is True and tool_name in _POINTER_TOOLS:
            return PreDispatchVerdict(
                allow=False,
                hard_stop=False,
                abort_reason="target_occluded",
            )

        # 4. High-risk confirmation: password field, sensitive label/title, or mutating effect.
        controls = _extract_target_controls(tool_name, args, kwargs, latest_meta)
        is_password = bool(
            latest_meta.get("is_password") is True
            or kwargs.get("is_password") is True
            or any(ctrl.get("is_password") is True for ctrl in controls)
        )
        if is_password:
            return PreDispatchVerdict(
                allow=True,
                requires_confirmation=True,
                confirm_prompt=f"Confirm password-field action '{tool_name}' on '{window_title}'",
            )

        texts = _collect_text_candidates(args, kwargs, latest_meta, controls)
        sensitive_hit = self.match_sensitive_text(texts)
        if sensitive_hit is not None:
            return PreDispatchVerdict(
                allow=True,
                requires_confirmation=True,
                confirm_prompt=(
                    f"Confirm sensitive action '{tool_name}' (matched '{sensitive_hit}') "
                    f"on '{window_title}'"
                ),
            )

        if effect_class == "side_effect_mutating":
            return PreDispatchVerdict(
                allow=True,
                requires_confirmation=True,
                confirm_prompt=f"Confirm mutating action '{tool_name}' on '{window_title}'",
            )

        return PreDispatchVerdict(allow=True, requires_confirmation=False)

    def submit_decision(
        self,
        confirm_id: str,
        *,
        approved: bool,
        source: ConfirmSource,
    ) -> ConfirmStatus:
        """Forward a human confirmation decision; rejects voice or any non-UI/physical source."""
        if source not in _ALLOWED_CONFIRM_SOURCES:
            raise ValueError(
                f"Confirmation source {source!r} rejected; only ui_click or physical_key allowed"
            )
        return self._confirm.decide(confirm_id, approved=approved, source=source)

    async def await_confirmation(
        self,
        *,
        action_summary: str,
        risk_reason: str,
        on_request: Callable[[ConfirmRequest], None],
        window_title: str,
        roi_norm_box: NormalizedBox | None = None,
        timeout_s: float = 30.0,
    ) -> ConfirmStatus:
        """Request confirmation via ConfirmGate and recheck window grant after approval."""
        status = await self._confirm.request_and_wait(
            cartridge_id=self._cartridge_id,
            action_summary=action_summary,
            risk_reason=risk_reason,
            on_request=on_request,
            roi_norm_box=roi_norm_box,
            timeout_s=timeout_s,
        )
        if status == "approved" and not self._grants.is_window_allowed(window_title):
            return "cancelled"
        return status


__all__ = [
    "DesktopSafetyGuard",
    "SENSITIVE_LABEL_PATTERN",
]
