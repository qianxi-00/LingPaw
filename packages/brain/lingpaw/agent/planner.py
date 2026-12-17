"""LLM turn planner with 4.0s timeout, pet_comment clamping, and deterministic fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from typing import Any, Final

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from lingpaw.config import LingPawSettings
from lingpaw.llm.gateway_probe import build_chat_completions_url, extract_json_object
from lingpaw.logging_redaction import redact_text
from lingpaw.perception.models import (
    CompGuide,
    ItemCategory,
    ObservedGameState,
    RulesSnapshot,
)
from lingpaw.schemas.turn_directive import BoardPlacement, ItemAssignment, TurnDirective

logger = logging.getLogger(__name__)

DEFAULT_PLANNER_TIMEOUT_S: Final[float] = 4.0
MAX_PET_COMMENT_LEN: Final[int] = 120
MAX_REASON_LEN: Final[int] = 120

_TURN_SYSTEM_PROMPT: Final[str] = (
    "你是国服《金铲铲之战》S19棱彩音乐盛典的回合战术规划器。"
    "只输出严格合法的 JSON 对象，不得包含多余字段或 Markdown 说明。"
    "必需字段：target_units (list[str], <=20), gold_floor (int 0..100), "
    "target_level (int 1..10), board_plan (list[{unit, row 0..3, col 0..6}] 坐标不可重复), "
    "item_plan (list[{item, unit, priority 1..5}]), "
    "pet_comment (简短中文吐槽，严格不超过30个中文字符)。"
)

_CHOICE_SYSTEM_PROMPT: Final[str] = (
    "你是国服《金铲铲之战》S19棱彩音乐盛典的强化/锻造器/开局选择规划器。"
    "只输出严格合法的 JSON 对象，包含 exact keys: "
    "choice_index (int 0..2), reason (简短中文理由，不超过30个中文字符)。"
)


class ChoiceDecision(BaseModel):
    """Structured selection result for augments, anvils, or encounter portals."""

    model_config = ConfigDict(extra="forbid")

    choice_index: int = Field(..., ge=0, le=2, description="0-based index of chosen option.")
    reason: str = Field(..., min_length=1, max_length=MAX_REASON_LEN)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("reason must not be blank")
        return stripped


def _select_best_comp(obs: ObservedGameState, rules: RulesSnapshot) -> CompGuide | None:
    if not rules.recommended_comps:
        return None
    owned = Counter(u.name for u in obs.board_units) + Counter(u.name for u in obs.bench_units)
    shop = {c.name for c in obs.shop_cards if not c.empty and c.name.strip()}

    best_comp = rules.recommended_comps[0]
    best_score = -1.0
    for comp in rules.recommended_comps:
        score = 0.0
        for name in comp.core_units:
            score += 2.0 * owned.get(name, 0)
            if name in shop:
                score += 0.5
        for name in comp.flex_units:
            score += 1.0 * owned.get(name, 0)
            if name in shop:
                score += 0.25
        if score > best_score:
            best_score = score
            best_comp = comp
    return best_comp


def fallback_turn_directive(obs: ObservedGameState, rules: RulesSnapshot) -> TurnDirective:
    """Deterministic fallback TurnDirective so a preparation round never stalls."""
    comp = _select_best_comp(obs, rules)
    owned_names: list[str] = []
    seen_names: set[str] = set()
    for name in [u.name for u in obs.board_units] + [u.name for u in obs.bench_units]:
        cleaned = name.strip()
        if cleaned and cleaned not in seen_names:
            seen_names.add(cleaned)
            owned_names.append(cleaned)

    target_units: list[str] = list(owned_names)
    if comp is not None:
        for name in [*comp.core_units, *comp.flex_units]:
            cleaned = name.strip()
            if cleaned and cleaned not in seen_names:
                seen_names.add(cleaned)
                target_units.append(cleaned)
    target_units = target_units[:20]

    gold = obs.gold if obs.gold is not None else 0
    hp = obs.hp if obs.hp is not None else 100
    level = obs.level if obs.level is not None else 1

    if hp <= 30:
        gold_floor = 0
    elif gold >= 50:
        gold_floor = 50
    elif gold >= 30:
        gold_floor = 30
    elif gold >= 10:
        gold_floor = 10
    else:
        gold_floor = 0

    max_lvl = min(10, rules.max_level)
    if gold >= 24 and level < min(8, max_lvl):
        target_level = min(max_lvl, level + 1)
    else:
        target_level = min(max_lvl, max(1, level))

    board_plan: list[BoardPlacement] = []
    used_coords: set[tuple[int, int]] = set()
    for unit in obs.board_units:
        coord = (unit.row, unit.col)
        if coord in used_coords or len(board_plan) >= 12:
            continue
        used_coords.add(coord)
        board_plan.append(BoardPlacement(unit=unit.name, row=unit.row, col=unit.col))

    core_set = set(comp.core_units) if comp is not None else set()
    eligible_board = [
        u
        for u in obs.board_units
        if u.item_count < rules.max_items_per_unit and not u.has_thief_gloves
    ]
    eligible_board.sort(key=lambda u: (u.name not in core_set, -u.star, u.item_count))

    item_plan: list[ItemAssignment] = []
    if eligible_board:
        carry_name = eligible_board[0].name
        for idx, item in enumerate(obs.item_slots):
            if len(item_plan) >= 12:
                break
            if item.category not in (ItemCategory.COMPONENT, ItemCategory.COMPLETED):
                continue
            item_plan.append(
                ItemAssignment(
                    item=item.name,
                    unit=carry_name,
                    priority=min(5, idx + 1),
                )
            )

    comp_label = comp.name if comp is not None else "稳健运营"
    pet_comment = f"稳住节奏，走{comp_label}！"[:30]
    return TurnDirective(
        target_units=target_units,
        gold_floor=gold_floor,
        target_level=target_level,
        board_plan=board_plan,
        item_plan=item_plan,
        pet_comment=pet_comment,
    )


def _format_state_summary(obs: ObservedGameState, rules: RulesSnapshot) -> str:
    board_str = ", ".join(
        f"{u.name}{u.star}星({u.row},{u.col},装{u.item_count})" for u in obs.board_units
    ) or "空"
    bench_str = ", ".join(
        f"{u.name}{u.star}星(槽{u.slot})" for u in obs.bench_units
    ) or "空"
    shop_str = ", ".join(
        f"[{c.slot}]{'空' if c.empty else f'{c.name}({c.cost}费)'}" for c in obs.shop_cards
    ) or "无"
    items_str = ", ".join(
        f"[{it.slot}]{it.name}({it.category.value})" for it in obs.item_slots
    ) or "无"
    comps_str = "; ".join(
        f"{c.name}: 核心{'/'.join(c.core_units[:5])}, 推荐装{'/'.join(c.preferred_items[:3])}"
        for c in rules.recommended_comps
    )
    return (
        f"阶段={obs.stage_round or obs.phase.value} | 剩余={obs.t_rem_seconds}s | "
        f"等级={obs.level} | 金币={obs.gold} | 血量={obs.hp} | 上阵={obs.board_count}\n"
        f"棋盘: {board_str}\n"
        f"备战: {bench_str}\n"
        f"商店: {shop_str}\n"
        f"装备: {items_str}\n"
        f"S19推荐阵容: {comps_str}"
    )


def _format_choice_summary(obs: ObservedGameState, rules: RulesSnapshot) -> str:
    choices_str = "\n".join(
        f"[{c.index}] {c.title}: {c.description}" for c in obs.choice_cards
    ) or "[0] 默认选项"
    return f"{_format_state_summary(obs, rules)}\n可选项:\n{choices_str}"


def _clamp_turn_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Clamp pet_comment <= 120 chars before strict TurnDirective validation."""
    sanitized = dict(payload)
    raw_comment = sanitized.get("pet_comment")
    if isinstance(raw_comment, str):
        stripped = raw_comment.strip()
        sanitized["pet_comment"] = stripped[:MAX_PET_COMMENT_LEN] if stripped else "稳健运营中！"
    return sanitized


def _clamp_choice_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(payload)
    raw_reason = sanitized.get("reason")
    if isinstance(raw_reason, str):
        stripped = raw_reason.strip()
        sanitized["reason"] = stripped[:MAX_REASON_LEN] if stripped else "契合当前阵容"
    return sanitized


class TurnDirectivePlanner:
    """Async Magpie gateway planner producing TurnDirective and ChoiceDecision within 4.0s."""

    def __init__(
        self,
        settings: LingPawSettings,
        *,
        timeout_s: float = DEFAULT_PLANNER_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout_s <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s}")
        self._settings = settings
        self._timeout_s = timeout_s
        self._transport = transport
        self._external_client = client
        self._last_llm_first_token_ms: float | None = None
        self._last_llm_done_ms: float | None = None

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    @property
    def last_llm_timing_ms(self) -> tuple[float | None, float | None]:
        """Return `(t_llm_first_token_ms, t_llm_done_ms)` from the most recent call."""
        return (self._last_llm_first_token_ms, self._last_llm_done_ms)

    def _credentials(self) -> tuple[str, str] | None:
        base_url = self._settings.llm_base_url.strip()
        api_key = (
            self._settings.llm_api_key.get_secret_value().strip()
            if self._settings.llm_api_key is not None
            else ""
        )
        if not base_url or not api_key:
            return None
        return build_chat_completions_url(base_url), api_key

    async def _request_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> dict[str, Any] | None:
        self._last_llm_first_token_ms = None
        self._last_llm_done_ms = None

        creds = self._credentials()
        if creds is None:
            return None
        url, api_key = creds
        secrets = self._settings.secret_values()

        payload: dict[str, Any] = {
            "model": self._settings.fast_model,
            "temperature": 0,
            "reasoning_effort": "none",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async def _send() -> httpx.Response:
            if self._external_client is not None:
                return await self._external_client.post(
                    url, headers=headers, json=payload, timeout=self._timeout_s
                )
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_s),
                transport=self._transport,
            ) as client:
                return await client.post(url, headers=headers, json=payload)

        try:
            response = await asyncio.wait_for(_send(), timeout=self._timeout_s)
        except (TimeoutError, httpx.HTTPError) as exc:
            logger.warning(
                "TurnDirectivePlanner request failed (%s): %s",
                type(exc).__name__,
                redact_text(str(exc), secrets),
            )
            return None

        now_ms = round(time.monotonic() * 1000.0, 3)
        self._last_llm_first_token_ms = now_ms
        self._last_llm_done_ms = now_ms

        if response.status_code != 200:
            logger.warning(
                "TurnDirectivePlanner HTTP %d: %s",
                response.status_code,
                redact_text(response.text[:240], secrets),
            )
            return None

        try:
            body = response.json()
        except json.JSONDecodeError:
            return None

        if not isinstance(body, dict):
            return None
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if not isinstance(content, str) or not content.strip():
            return None

        try:
            return extract_json_object(content)
        except (json.JSONDecodeError, ValueError):
            return None

    async def plan_turn(
        self,
        obs: ObservedGameState,
        rules: RulesSnapshot,
    ) -> TurnDirective:
        """Generate a validated TurnDirective via gateway, falling back deterministically."""
        raw_obj = await self._request_json(
            system_prompt=_TURN_SYSTEM_PROMPT,
            user_prompt=_format_state_summary(obs, rules),
        )
        if raw_obj is None:
            return fallback_turn_directive(obs, rules)

        clamped = _clamp_turn_payload(raw_obj)
        try:
            return TurnDirective.model_validate(clamped)
        except ValidationError as exc:
            logger.warning("TurnDirective validation failed, using fallback: %s", exc.error_count())
            return fallback_turn_directive(obs, rules)

    async def plan_choice(
        self,
        obs: ObservedGameState,
        rules: RulesSnapshot,
    ) -> ChoiceDecision:
        """Select the best augment/anvil/encounter index (0..len-1) within 4.0s."""
        max_idx = min(2, max(0, len(obs.choice_cards) - 1)) if obs.choice_cards else 0
        raw_obj = await self._request_json(
            system_prompt=_CHOICE_SYSTEM_PROMPT,
            user_prompt=_format_choice_summary(obs, rules),
        )
        if raw_obj is None:
            return ChoiceDecision(choice_index=0, reason="默认保底选择首个强化")

        clamped = _clamp_choice_payload(raw_obj)
        try:
            decision = ChoiceDecision.model_validate(clamped)
        except ValidationError:
            return ChoiceDecision(choice_index=0, reason="解析异常，保底选择首个选项")

        if decision.choice_index > max_idx:
            return ChoiceDecision(choice_index=0, reason="索引越界，保底选择首个选项")
        return decision


__all__ = [
    "ChoiceDecision",
    "DEFAULT_PLANNER_TIMEOUT_S",
    "TurnDirectivePlanner",
    "fallback_turn_directive",
]
