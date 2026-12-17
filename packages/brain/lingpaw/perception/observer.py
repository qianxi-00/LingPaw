"""M2 safe anchor resolver and hybrid multimodal game-state observer."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from collections.abc import Mapping
from typing import Any, Final

import httpx
import numpy as np
from pydantic import ValidationError

from lingpaw.config import LingPawSettings, get_settings
from lingpaw.llm.gateway_probe import (
    build_chat_completions_url,
    extract_json_object,
    require_gateway_credentials,
)
from lingpaw.logging_redaction import redact_text
from lingpaw.perception.change_gate import encode_frame_jpeg_b64
from lingpaw.perception.models import (
    ItemCategory,
    ItemSlot,
    NormalizedBox,
    NormalizedPoint,
    ObservedGameState,
    RulesSnapshot,
    SlotMap,
    load_rules_snapshot,
)
from lingpaw.safety.models import MatchPhase

logger = logging.getLogger(__name__)

ALLOWLISTED_DYNAMIC_BUTTONS: Final[frozenset[str]] = frozenset(
    {
        "start_match",
        "accept_queue",
        "end_return_lobby",
        "close_known_popup",
        "confirm_reconnect",
    }
)

LOW_CONFIDENCE_EXEMPT_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.LOADING,
        MatchPhase.COMBAT,
        MatchPhase.STOPPED,
        MatchPhase.HARD_STOPPED,
    }
)

_VALID_PHASE_VALUES: Final[frozenset[str]] = frozenset(p.value for p in MatchPhase)

_OBSERVER_SYSTEM_PROMPT: Final[str] = (
    "你是国服《金铲铲之战》（S19 棱彩音乐盛典 · 标准匹配）的只读画面观测器。"
    "根据截图严格输出单个 JSON 对象（禁止输出 Markdown 或解释文字）。\n"
    "phase 必须为以下枚举之一："
    "idle, lobby, queue_searching, queue_accept, loading, encounter_or_portal, "
    "carousel, augment_or_anvil, pve_prep, pvp_prep, combat, end_screen, "
    "known_popup, disconnected, paused_unknown, hard_stopped。\n"
    "安全红线：如画面包含充值/点券/商城/支付/微信支付/支付宝/分解/实名/账号安全，"
    "必须设 sensitive_detected=true 且 phase='hard_stopped'；画面不确定时设低 confidence。\n"
    "JSON 字段：\n"
    "- phase (str), confidence (float 0..1), stage_round (str|null, 如 '3-2'), "
    "t_rem_seconds (float|null), gold (int|null), hp (int|null), level (int|null 1..10), "
    "xp_progress (str|null), board_count (int|null), shop_open (bool), shop_locked (bool), "
    "free_refresh_available (bool)\n"
    "- shop_cards: [{slot 0..4, name, cost, empty}]\n"
    "- bench_units: [{slot 0..8, name, star 1..4, item_count 0..3, has_thief_gloves}]\n"
    "- board_units: [{row 0..3(0前排..3后排), col 0..6, name, star 1..4, item_count 0..3, "
    "has_thief_gloves}]\n"
    "- item_slots: [{slot 0..9, name, "
    "category: component|completed|thief_gloves|consumable|unknown}]\n"
    "- choice_cards: [{index 0..2, title, description}]\n"
    "- popup_text (str|null), sensitive_detected (bool)\n"
    "- action_anchors: 可选动态归一化按钮中心，键仅限 start_match, accept_queue, "
    "end_return_lobby, close_known_popup, confirm_reconnect, choice_0, choice_1, choice_2，"
    "值为 [nx, ny] (0..1)\n"
    "- summary (str, 简洁中文摘要 <= 80字)"
)


class SafeAnchorResolver:
    """Resolve allowlisted semantic UI targets to pixels for any live frame resolution.

    Dynamic VLM-supplied anchors are accepted ONLY for explicitly allowlisted buttons
    with a configured `clamp_box` in `profiles/jcc_16_9.json`. Any dynamic anchor falling
    outside its allowlisted clamp box is rejected and falls back to the static default.
    """

    def __init__(self, slot_map: SlotMap) -> None:
        self._slot_map = slot_map

    @property
    def slot_map(self) -> SlotMap:
        return self._slot_map

    @staticmethod
    def _pick_anchors(
        obs: ObservedGameState | None,
        anchors: Mapping[str, NormalizedPoint] | None,
    ) -> Mapping[str, NormalizedPoint] | None:
        if anchors is not None:
            return anchors
        if obs is not None:
            return obs.action_anchors
        return None

    @staticmethod
    def _resolve_with_optional_clamp(
        default_point: NormalizedPoint,
        clamp_box: NormalizedBox | None,
        dynamic_point: NormalizedPoint | None,
        width: int,
        height: int,
    ) -> tuple[int, int]:
        chosen = default_point
        if (
            dynamic_point is not None
            and clamp_box is not None
            and clamp_box.contains(dynamic_point)
        ):
            chosen = clamp_box.clamp(dynamic_point)
        elif clamp_box is not None:
            chosen = clamp_box.clamp(default_point)
        return chosen.to_pixels(width, height)

    def button(
        self,
        name: str,
        width: int,
        height: int,
        *,
        obs: ObservedGameState | None = None,
        anchors: Mapping[str, NormalizedPoint] | None = None,
    ) -> tuple[int, int]:
        """Resolve an allowlisted named button to `(x, y)` pixels."""
        layout = self._slot_map.buttons.get(name)
        if layout is None:
            raise ValueError(f"Button target '{name}' is not in the allowlisted SlotMap.")

        resolved_anchors = self._pick_anchors(obs, anchors)
        dynamic_pt: NormalizedPoint | None = None
        if (
            name in ALLOWLISTED_DYNAMIC_BUTTONS
            and layout.clamp_box is not None
            and resolved_anchors is not None
        ):
            dynamic_pt = resolved_anchors.get(name)

        return self._resolve_with_optional_clamp(
            layout.point,
            layout.clamp_box,
            dynamic_pt,
            width,
            height,
        )

    def shop_slot(self, index: int, width: int, height: int) -> tuple[int, int]:
        """Resolve shop card slot `0..4`."""
        if not 0 <= index < len(self._slot_map.shop_slots):
            raise ValueError(f"shop_slot index out of range: {index}")
        return self._slot_map.shop_slots[index].to_pixels(width, height)

    def bench_slot(self, index: int, width: int, height: int) -> tuple[int, int]:
        """Resolve bench slot `0..8`."""
        if not 0 <= index < len(self._slot_map.bench_slots):
            raise ValueError(f"bench_slot index out of range: {index}")
        return self._slot_map.bench_slots[index].to_pixels(width, height)

    def board_cell(self, row: int, col: int, width: int, height: int) -> tuple[int, int]:
        """Resolve 4x7 hex board cell `(row 0..3, col 0..6)`."""
        if not 0 <= row < len(self._slot_map.board_grid):
            raise ValueError(f"board_cell row out of range: {row}")
        row_pts = self._slot_map.board_grid[row]
        if not 0 <= col < len(row_pts):
            raise ValueError(f"board_cell col out of range: {col}")
        return row_pts[col].to_pixels(width, height)

    def item_slot(self, index: int, width: int, height: int) -> tuple[int, int]:
        """Resolve left item bench slot `0..9`."""
        if not 0 <= index < len(self._slot_map.item_slots):
            raise ValueError(f"item_slot index out of range: {index}")
        return self._slot_map.item_slots[index].to_pixels(width, height)

    def choice_slot(
        self,
        index: int,
        width: int,
        height: int,
        *,
        obs: ObservedGameState | None = None,
        anchors: Mapping[str, NormalizedPoint] | None = None,
    ) -> tuple[int, int]:
        """Resolve augment/anvil/encounter choice slot `0..2` with optional clamped anchor."""
        if not 0 <= index < len(self._slot_map.choice_slots):
            raise ValueError(f"choice_slot index out of range: {index}")

        default_pt = self._slot_map.choice_slots[index]
        clamp_box = self._slot_map.choice_clamp_boxes[index]
        resolved_anchors = self._pick_anchors(obs, anchors)
        dynamic_pt: NormalizedPoint | None = None
        if resolved_anchors is not None:
            dynamic_pt = resolved_anchors.get(f"choice_{index}") or resolved_anchors.get(
                f"choice:{index}"
            )

        return self._resolve_with_optional_clamp(
            default_pt,
            clamp_box,
            dynamic_pt,
            width,
            height,
        )

    def carousel_ring(self, index: int, width: int, height: int) -> tuple[int, int]:
        """Resolve carousel ring point `0..len-1`."""
        if not 0 <= index < len(self._slot_map.carousel_ring):
            raise ValueError(f"carousel_ring index out of range: {index}")
        return self._slot_map.carousel_ring[index].to_pixels(width, height)

    def resolve_target(
        self,
        target: str,
        width: int,
        height: int,
        *,
        obs: ObservedGameState | None = None,
        anchors: Mapping[str, NormalizedPoint] | None = None,
    ) -> tuple[int, int]:
        """Resolve a named allowlisted button or `choice_0/1/2` key."""
        if target in self._slot_map.buttons:
            return self.button(target, width, height, obs=obs, anchors=anchors)
        if target.startswith("choice_") and target[7:].isdigit():
            return self.choice_slot(int(target[7:]), width, height, obs=obs, anchors=anchors)
        raise ValueError(f"Target '{target}' is not in the allowlisted SlotMap.")


def classify_item_category(
    name: str,
    rules: RulesSnapshot,
    current: ItemCategory = ItemCategory.UNKNOWN,
) -> ItemCategory:
    """Deterministically classify left-bar items using versioned `RulesSnapshot` keywords.

    Safety categories (`THIEF_GLOVES`, `CONSUMABLE`) always override VLM guesses.
    """
    cleaned = name.strip()
    if not cleaned:
        return current

    for kw in rules.thief_gloves_keywords:
        if kw and kw in cleaned:
            return ItemCategory.THIEF_GLOVES

    for kw in rules.consumable_keywords:
        if kw and kw in cleaned:
            return ItemCategory.CONSUMABLE

    if current in (ItemCategory.THIEF_GLOVES, ItemCategory.CONSUMABLE):
        return current

    for comp in rules.component_items:
        if comp and (comp == cleaned or comp in cleaned):
            return ItemCategory.COMPONENT

    for recipe_name in rules.basic_recipes:
        if recipe_name and (recipe_name == cleaned or recipe_name in cleaned):
            return ItemCategory.COMPLETED

    return current


def _hits_sensitive_keyword(obs: ObservedGameState, rules: RulesSnapshot) -> bool:
    haystacks = [obs.popup_text or "", obs.summary]
    for choice in obs.choice_cards:
        haystacks.append(choice.title)
        haystacks.append(choice.description)
    combined = "\n".join(h for h in haystacks if h)
    if not combined:
        return False
    return any(kw and kw in combined for kw in rules.sensitive_ui_keywords)


def apply_safety_overrides(
    obs: ObservedGameState,
    rules: RulesSnapshot,
    *,
    low_confidence_threshold: float = 0.55,
) -> ObservedGameState:
    """Apply deterministic safety overrides and item classification to an observation."""
    classified_items = [
        ItemSlot(
            slot=item.slot,
            name=item.name,
            category=classify_item_category(item.name, rules, item.category),
        )
        for item in obs.item_slots
    ]

    updates: dict[str, Any] = {"item_slots": classified_items}

    if obs.sensitive_detected or _hits_sensitive_keyword(obs, rules):
        updates["phase"] = MatchPhase.HARD_STOPPED
        updates["sensitive_detected"] = True
    elif (
        obs.confidence < low_confidence_threshold
        and obs.phase not in LOW_CONFIDENCE_EXEMPT_PHASES
    ):
        updates["phase"] = MatchPhase.PAUSED_UNKNOWN

    return obs.model_copy(update=updates)


def _extract_message_content(body: dict[str, Any]) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("Gateway response missing choices[0]")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("Gateway response missing message")
    content = message.get("content")
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Gateway response returned empty content")
    return content


_VALID_ITEM_CATEGORIES: Final[frozenset[str]] = frozenset(c.value for c in ItemCategory)
_NESTED_LIST_FIELDS: Final[dict[str, frozenset[str]]] = {
    "shop_cards": frozenset({"slot", "name", "cost", "empty"}),
    "bench_units": frozenset({"slot", "name", "star", "item_count", "has_thief_gloves"}),
    "board_units": frozenset({"row", "col", "name", "star", "item_count", "has_thief_gloves"}),
    "item_slots": frozenset({"slot", "name", "category"}),
    "choice_cards": frozenset({"index", "title", "description"}),
}


def _normalize_raw_observation(
    raw: dict[str, Any],
    *,
    frame_width: int,
    frame_height: int,
) -> dict[str, Any]:
    """Keep known `ObservedGameState` fields and normalize phase/dimensions safely."""
    allowed_keys = set(ObservedGameState.model_fields.keys())
    filtered: dict[str, Any] = {k: v for k, v in raw.items() if k in allowed_keys}

    filtered["frame_width"] = frame_width
    filtered["frame_height"] = frame_height

    raw_phase = filtered.get("phase")
    if isinstance(raw_phase, str):
        norm_phase = raw_phase.strip().lower()
        if norm_phase in _VALID_PHASE_VALUES:
            filtered["phase"] = norm_phase
        else:
            filtered["phase"] = MatchPhase.PAUSED_UNKNOWN.value
            existing_conf = filtered.get("confidence")
            if isinstance(existing_conf, (int, float)):
                filtered["confidence"] = min(float(existing_conf), 0.4)
            else:
                filtered["confidence"] = 0.0
    elif not isinstance(raw_phase, MatchPhase):
        filtered["phase"] = MatchPhase.PAUSED_UNKNOWN.value
        filtered["confidence"] = 0.0

    raw_conf = filtered.get("confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        filtered["confidence"] = min(1.0, max(0.0, float(raw_conf)))
    else:
        filtered["confidence"] = 0.0

    for list_key, allowed_subkeys in _NESTED_LIST_FIELDS.items():
        items = filtered.get(list_key)
        if isinstance(items, list):
            cleaned_items: list[dict[str, Any]] = []
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                sub = {k: v for k, v in entry.items() if k in allowed_subkeys}
                if list_key == "item_slots" and isinstance(sub.get("category"), str):
                    cat = sub["category"].strip().lower()
                    sub["category"] = (
                        cat if cat in _VALID_ITEM_CATEGORIES else ItemCategory.UNKNOWN.value
                    )
                cleaned_items.append(sub)
            filtered[list_key] = cleaned_items

    # Filter action_anchors to valid [0, 1] points so one bad anchor never breaks the whole frame.
    raw_anchors = filtered.get("action_anchors")
    if isinstance(raw_anchors, dict):
        clean_anchors: dict[str, Any] = {}
        for key, val in raw_anchors.items():
            if not isinstance(key, str):
                continue
            try:
                clean_anchors[key] = NormalizedPoint.model_validate(val)
            except ValidationError:
                continue
        filtered["action_anchors"] = clean_anchors
    elif "action_anchors" in filtered:
        filtered["action_anchors"] = {}

    return filtered


class HybridGameObserver:
    """Multimodal VLM frame observer backed by the local OpenAI-compatible gateway.

    Always passes `reasoning_effort: "none"` (verified 6-8x faster on Magpie in M0-A),
    encodes compact JPEG frames, applies deterministic `RulesSnapshot` safety overrides,
    and redacts all secrets from logs and error summaries.
    """

    def __init__(
        self,
        settings: LingPawSettings | None = None,
        rules: RulesSnapshot | None = None,
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
        jpeg_max_width: int = 1280,
        jpeg_quality: int = 82,
        low_confidence_threshold: float = 0.55,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings if settings is not None else get_settings()
        self._rules = rules if rules is not None else load_rules_snapshot()
        self._model = (model or self._settings.fast_model).strip()
        if not self._model:
            raise ValueError("Observer model name must not be empty.")
        self._timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else self._settings.llm_timeout_seconds
        )
        self._jpeg_max_width = jpeg_max_width
        self._jpeg_quality = jpeg_quality
        self._low_confidence_threshold = low_confidence_threshold
        self._transport = transport
        self._client = client

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    @property
    def model(self) -> str:
        return self._model

    def _build_payload(
        self,
        jpeg_b64: str,
        width: int,
        height: int,
        extra_hint: str,
    ) -> dict[str, Any]:
        user_text = f"当前画面分辨率 {width}x{height}。请解析当前对局状态并仅返回 JSON。"
        hint = extra_hint.strip()
        if hint:
            user_text = f"{user_text}\n补充提示：{hint}"
        return {
            "model": self._model,
            "temperature": 0,
            "reasoning_effort": "none",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _OBSERVER_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"},
                        },
                    ],
                },
            ],
        }

    def _fail_closed_state(
        self,
        width: int,
        height: int,
        reason: str,
        secrets: list[str],
    ) -> ObservedGameState:
        safe_reason = redact_text(reason, secrets).replace("\r", " ").replace("\n", " ").strip()
        if len(safe_reason) > 200:
            safe_reason = f"{safe_reason[:200]}..."
        logger.warning("HybridGameObserver fail-closed to PAUSED_UNKNOWN: %s", safe_reason)
        return ObservedGameState(
            phase=MatchPhase.PAUSED_UNKNOWN,
            confidence=0.0,
            frame_width=width,
            frame_height=height,
            summary=f"observer_error: {safe_reason}",
        )

    async def observe_frame(
        self,
        bgr_frame: np.ndarray,
        *,
        extra_hint: str = "",
    ) -> ObservedGameState:
        """Observe one BGR frame asynchronously and return a safety-validated state."""
        if bgr_frame.size == 0 or bgr_frame.ndim not in (2, 3):
            raise ValueError(f"Expected non-empty 2D/3D frame, got shape={bgr_frame.shape}")

        height, width = int(bgr_frame.shape[0]), int(bgr_frame.shape[1])
        url, api_key = require_gateway_credentials(self._settings)
        # Normalize again defensively in case settings changed.
        endpoint = build_chat_completions_url(url)
        secrets = list(dict.fromkeys([api_key, *self._settings.secret_values()]))

        jpeg_b64 = encode_frame_jpeg_b64(
            bgr_frame,
            max_width=self._jpeg_max_width,
            quality=self._jpeg_quality,
        )
        payload = self._build_payload(jpeg_b64, width, height, extra_hint)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        try:
            if self._client is not None:
                response = await self._client.post(endpoint, headers=headers, json=payload)
            else:
                async with httpx.AsyncClient(
                    timeout=self._timeout_seconds,
                    transport=self._transport,
                ) as client:
                    response = await client.post(endpoint, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            return self._fail_closed_state(
                width,
                height,
                f"http_error:{type(exc).__name__}:{exc}",
                secrets,
            )

        if response.status_code != 200:
            return self._fail_closed_state(
                width,
                height,
                f"http_{response.status_code}:{response.text}",
                secrets,
            )

        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Gateway response JSON root is not an object")
            raw_content = _extract_message_content(body)
            raw_obs = extract_json_object(raw_content)
            normalized = _normalize_raw_observation(
                raw_obs,
                frame_width=width,
                frame_height=height,
            )
            obs = ObservedGameState.model_validate(normalized)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            return self._fail_closed_state(
                width,
                height,
                f"parse_error:{type(exc).__name__}:{exc}",
                secrets,
            )

        return apply_safety_overrides(
            obs,
            self._rules,
            low_confidence_threshold=self._low_confidence_threshold,
        )

    def observe_frame_sync(
        self,
        bgr_frame: np.ndarray,
        *,
        extra_hint: str = "",
    ) -> ObservedGameState:
        """Synchronous convenience wrapper around `observe_frame` for worker threads."""
        coro = self.observe_frame(bgr_frame, extra_hint=extra_hint)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()


__all__ = [
    "ALLOWLISTED_DYNAMIC_BUTTONS",
    "LOW_CONFIDENCE_EXEMPT_PHASES",
    "HybridGameObserver",
    "SafeAnchorResolver",
    "apply_safety_overrides",
    "classify_item_category",
]
