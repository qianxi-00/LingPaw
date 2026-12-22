"""M2 safe anchor resolver and hybrid multimodal game-state observer."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import logging
from collections.abc import Mapping
from typing import Any, Final

import cv2
import httpx
import numpy as np
from pydantic import ValidationError

from lingpaw.config import LingPawSettings, get_settings
from lingpaw.llm.gateway_probe import (
    TokenUsage,
    build_chat_completions_url,
    extract_json_object,
    parse_token_usage,
    require_gateway_credentials,
)
from lingpaw.logging_redaction import redact_text
from lingpaw.perception.change_gate import encode_frame_jpeg_b64
from lingpaw.perception.grid_overlay import render_annotated_frame
from lingpaw.perception.models import (
    BatchStepOp,
    BatchStepSpec,
    CompactObservation,
    ItemCategory,
    ItemSlot,
    NormalizedBox,
    NormalizedPoint,
    ObservedGameState,
    RulesSnapshot,
    SlotMap,
    load_rules_snapshot,
    load_slot_map,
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
_PHASE_ALIASES: Final[dict[str, str]] = {
    "prep": MatchPhase.PVP_PREP.value,
    "preparation": MatchPhase.PVP_PREP.value,
    "planning": MatchPhase.PVP_PREP.value,
    "pvp": MatchPhase.PVP_PREP.value,
    "pve": MatchPhase.PVE_PREP.value,
    "battle": MatchPhase.COMBAT.value,
    "fighting": MatchPhase.COMBAT.value,
    "augment": MatchPhase.AUGMENT_OR_ANVIL.value,
    "anvil": MatchPhase.AUGMENT_OR_ANVIL.value,
    "encounter": MatchPhase.ENCOUNTER_OR_PORTAL.value,
    "portal": MatchPhase.ENCOUNTER_OR_PORTAL.value,
    "queue": MatchPhase.QUEUE_SEARCHING.value,
    "matching": MatchPhase.QUEUE_SEARCHING.value,
    "match_found": MatchPhase.QUEUE_ACCEPT.value,
    "end": MatchPhase.END_SCREEN.value,
    "settlement": MatchPhase.END_SCREEN.value,
}
_VALID_BATCH_OPS: Final[frozenset[str]] = frozenset(op.value for op in BatchStepOp)
_IN_MATCH_GAMEPLAY_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.PVE_PREP,
        MatchPhase.PVP_PREP,
        MatchPhase.COMBAT,
        MatchPhase.CAROUSEL,
        MatchPhase.AUGMENT_OR_ANVIL,
        MatchPhase.ENCOUNTER_OR_PORTAL,
    }
)
_AMBIGUOUS_IN_MATCH_SUMMARY_KEYWORDS: Final[frozenset[str]] = frozenset({"商城"})
_HTTP_POOL_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=8,
    max_keepalive_connections=4,
)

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
        self._owned_client: httpx.AsyncClient | None = None

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    @property
    def model(self) -> str:
        return self._model

    def _get_client(self) -> httpx.AsyncClient:
        """Return caller-supplied or lazily-created persistent `httpx.AsyncClient`."""
        if self._client is not None:
            return self._client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._transport,
                limits=_HTTP_POOL_LIMITS,
            )
        return self._owned_client

    async def aclose(self) -> None:
        """Close the internally owned persistent `httpx.AsyncClient` if open."""
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None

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
            client = self._get_client()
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

        async def _run_and_cleanup() -> ObservedGameState:
            had_owned = self._owned_client is not None and not self._owned_client.is_closed
            try:
                return await self.observe_frame(bgr_frame, extra_hint=extra_hint)
            finally:
                if self._client is None and not had_owned:
                    await self.aclose()

        coro = _run_and_cleanup()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (stripped.isdigit() or (stripped[0] == "-" and stripped[1:].isdigit())):
            return int(stripped)
    return None


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def build_v2_system_prompt(rules: RulesSnapshot) -> str:
    """Build the immutable ~1,150-1,300 token v2 static system prompt (R-V2-12).

    Embedding the compact S19 rules cheat sheet, coordinate rules, batch-splitting rules,
    and golden compact JSON schema inside `messages[0]` keeps the prefix >= 1,024 tokens so
    DeepSeek activates KV prefix caching from Turn 1 and never forgets S19 item recipes.
    """
    components_str = "、".join(rules.component_items)
    recipes_str = "；".join(
        f"{name}={'+'.join(parts)}" for name, parts in rules.basic_recipes.items()
    )
    consumables_str = "、".join(rules.consumable_keywords)
    thief_str = "、".join(rules.thief_gloves_keywords)
    comps_lines = "\n".join(
        f"- {comp.name}: 核心({'/'.join(comp.core_units)}) 摇摆({'/'.join(comp.flex_units)}) "
        f"装备({'/'.join(comp.preferred_items)})"
        for comp in rules.recommended_comps
    )
    sensitive_str = "、".join(rules.sensitive_ui_keywords)

    return (
        f"你是国服《金铲铲之战》（{rules.meta.season}·棱彩音乐盛典·标准匹配）视觉观测与"
        "批处理决策器。仅根据带标尺截图与回合备忘输出单个合法JSON对象，严禁Markdown或解释。\n\n"
        "## 1. S19 规则速查表\n"
        f"- 规则：{rules.star_up_copies}张合星，最高{rules.max_level}级，"
        f"buy_xp={rules.xp_cost}金，refresh_shop={rules.refresh_cost}金，"
        f"备战{rules.max_bench_slots}格，单英雄最多{rules.max_items_per_unit}装。\n"
        "- 经济：守10/20/30/40/50利息；2-1升4、2-5升5、3-2升6、4-1/4-2拉7~8搜主C；"
        "HP<40果断提质量锁血，备战满先清无关1费卡。\n"
        f"- 8散件：{components_str}。\n"
        f"- 10成装：{recipes_str}。\n"
        f"- 装备黑名单：消耗品({consumables_str})与窃贼手套({thief_str})"
        "均严禁作为equip_item自动拖拽（留给人工处理）。\n"
        f"- 4核心阵容：\n{comps_lines}\n"
        "- S19要点：含棱彩阶/赛季之星(天选)双倍羁绊、K/DA格、心之钢/舞者/高能流行/五杀/电音；"
        "前排站R0、后排主C站R3防派克(Pyke)/刺客切后排；1-1非交互奇遇公告横幅输出"
        "phase='loading', conf>=0.85, steps=[]。\n\n"
        "## 2. 0..1000 标尺与底座圆点（R-V2-03）\n"
        "- 画面无黑边等比缩放并叠0..1000刻度、4x7棋盘底座圆点(R0C0..R3C6)与备战席点(B0..B8)。\n"
        "- 拖拽move_unit/equip_item/sell_unit必须瞄准英雄脚下底座圆点或下半身，"
        "严禁点头顶血条(高出60~90px)；卖牌拖到底部商店区(x2≈556,y2≈910)。\n\n"
        "## 3. 交互、抽屉与拆批规则（R-V2-01/02/08/10）\n"
        "- 装备抽屉satchel_open：左上(26,130)为常驻开关抽屉。"
        "satchel_open==false时严禁equip_item且items=[]，需穿装时批尾单发"
        "{\"op\":\"slot_tap\",\"target\":\"satchel\"}展开；"
        "仅satchel_open==true时读items并拖equip_item。"
        "展开后为2列x5行(左->右、上->下行优先编号0..9)，items按该顺序输出；"
        "穿装drag(purpose='equip_item')推荐同时传\"item_slot\":0..9(或瞄准槽中心如(32,225)/(75,225))，"
        "严禁把(26,130)背包开关当作装备拖拽起点。\n"
        "- 3/4/5选1弹窗(augment_or_anvil/encounter_or_portal)：tap(purpose='choice')必须落在"
        "卡面上半区x∈[80,920], y∈[250, 460]，严禁点y≈500..540「查看详情」。\n"
        "- 捡法球：tap(purpose='orb')沿小小英雄走向越过法球30~40归一化单位点空地穿球拾取，"
        "防误弹棋子面板，后接wait_ms(1600)。\n"
        "- 选秀(carousel)：屏障解除后主动tap(purpose='carousel')内圈旋转方向+35°提前量。\n"
        "- 拆批(steps<=6)：buy_xp(repeat 1..6)、同屏不同shop_0..4、独立站位、orb+wait_ms、"
        "抽屉已开的多件穿装可同批；refresh_shop/satchel/choice/start_match/accept_queue/"
        "end_return_lobby/confirm_reconnect为强制批尾Barrier Ops；"
        "含shop_0..4买卡的批次禁止后接move_unit/equip_item(防合星漂移)。\n\n"
        "## 4. 安全红线与裁剪\n"
        f"- 局内商店/法球/装备包为normal(sensitive=false)；真实敏感界面({sensitive_str})必须"
        "sensitive=true, phase='hard_stopped', steps=[]；画面模糊给低conf(<0.55)且steps=[]。\n"
        "- combat/loading/queue_searching阶段shop/items/choices/steps均输出[]。\n\n"
        "## 5. 紧凑JSON Schema（严禁多余键）\n"
        "{\n"
        '  "phase": "idle|lobby|queue_searching|queue_accept|loading|encounter_or_portal|'
        'carousel|augment_or_anvil|pve_prep|pvp_prep|combat|end_screen|known_popup|'
        'disconnected|paused_unknown|hard_stopped",\n'
        '  "conf": 0.0~1.0, "round": "3-2"|null, "t_rem": float|null,\n'
        '  "gold": int|null, "hp": int|null, "lvl": 1..10|null, '
        '"board_cnt": int|null, "bench_cnt": 0..9|null,\n'
        '  "satchel_open": bool, "shop_open": bool, "sensitive": false,\n'
        '  "shop": ["俄洛伊:1", "", "巴德:2", "璐璐:3", ""],\n'
        '  "items": ["反曲之弓"], "choices": ["选项1"],\n'
        '  "pill": "<=40字中文思路", "note_delta": "<=80字新增记忆或空串",\n'
        '  "popup_text": str|null,\n'
        '  "steps": [\n'
        '    {"op": "slot_tap", "target": "buy_xp|refresh_shop|shop_0..4|start_match|'
        'accept_queue|end_return_lobby|toggle_shop|satchel|close_known_popup|'
        'confirm_reconnect", "repeat": 1},\n'
        '    {"op": "tap", "x": 500, "y": 360, "hold_ms": 70, '
        '"purpose": "choice|orb|carousel|inspect|popup"},\n'
        '    {"op": "drag", "item_slot": 0, "x1": 32, "y1": 225, "x2": 505, "y2": 385, '
        '"pickup_hold_ms": 130, "duration_ms": 380, "drop_hover_ms": 250, '
        '"purpose": "move_unit|equip_item|sell_unit"},\n'
        '    {"op": "wait_ms", "ms": 1600}\n'
        "  ]\n"
        "}"
    )


class MatchPlaybookMemory:
    """Strictly append-only match memory that preserves KV-cache prefix immutability (R-V2-12).

    Never shifts, pops, or mutates earlier entries in `round_entries` over a full ~30-round
    match so `messages[0..K]` stays byte-identical across calls within a round and strictly
    prefix-compatible across rounds. Old frame images are never stored.
    """

    def __init__(self) -> None:
        self.round_entries: list[str] = []
        self.strategy_brief: str = ""
        self.last_batch_feedback: str = ""
        self._last_recorded_round: str | None = None
        self._last_recorded_delta: str = ""

    def append_round_entry(self, entry: str) -> bool:
        """Append one frozen compact text line (~35 tokens) strictly at the tail."""
        cleaned = " ".join(entry.split()).strip()[:140]
        if not cleaned:
            return False
        if self.round_entries and self.round_entries[-1] == cleaned:
            return False
        self.round_entries.append(cleaned)
        return True

    def update_strategy_brief(self, brief: str) -> bool:
        """Atomically update `strategy_brief` and append a frozen strategy note if changed."""
        cleaned = " ".join(brief.split()).strip()[:240]
        if not cleaned or cleaned == self.strategy_brief:
            return False
        self.strategy_brief = cleaned
        return self.append_round_entry(f"[策略] {cleaned[:120]}")

    def set_batch_feedback(self, feedback: str) -> None:
        """Set the latest batch verification receipt (injected only into tail user message)."""
        self.last_batch_feedback = " ".join(feedback.split()).strip()[:240]

    def record_round_summary(self, obs: CompactObservation) -> bool:
        """Append 1 frozen summary line on round transition or non-empty new `note_delta`.

        Calling repeatedly within the same round with no new `note_delta` leaves
        `round_entries` untouched so `build_prefix_messages()` stays byte-identical.
        """
        round_tag = (obs.round or "").strip() or None
        delta = " ".join(obs.note_delta.split()).strip()[:80]

        round_changed = round_tag is not None and round_tag != self._last_recorded_round
        delta_added = bool(delta) and delta != self._last_recorded_delta
        if not round_changed and not delta_added:
            return False

        parts: list[str] = [f"[{round_tag or obs.phase.value}]"]
        stats: list[str] = []
        if obs.lvl is not None:
            stats.append(f"L{obs.lvl}")
        if obs.gold is not None:
            stats.append(f"G{obs.gold}")
        if obs.hp is not None:
            stats.append(f"HP{obs.hp}")
        if obs.board_cnt is not None:
            stats.append(f"上{obs.board_cnt}")
        if stats:
            parts.append(" ".join(stats))
        if delta:
            parts.append(f"记:{delta}")
        elif obs.pill:
            parts.append(obs.pill.strip()[:40])

        appended = self.append_round_entry(" | ".join(parts))
        if round_tag is not None:
            self._last_recorded_round = round_tag
        if delta:
            self._last_recorded_delta = delta
        return appended

    def build_prefix_messages(self, system_prompt: str) -> list[dict[str, str]]:
        """Build immutable alternating user/assistant prefix `messages[0..2K]` (zero old images)."""
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for idx, entry in enumerate(self.round_entries, start=1):
            messages.append({"role": "user", "content": f"[回合归档#{idx}]"})
            messages.append({"role": "assistant", "content": entry})
        return messages

    def clear(self) -> None:
        """Reset all state when starting a brand-new match."""
        self.round_entries.clear()
        self.strategy_brief = ""
        self.last_batch_feedback = ""
        self._last_recorded_round = None
        self._last_recorded_delta = ""


def _hits_compact_sensitive_keyword(obs: CompactObservation, rules: RulesSnapshot) -> bool:
    strict_haystacks = [obs.popup_text or "", *obs.choices]
    strict_combined = "\n".join(h for h in strict_haystacks if h)
    if strict_combined and any(kw and kw in strict_combined for kw in rules.sensitive_ui_keywords):
        return True

    free_text = "\n".join(part for part in (obs.pill, obs.note_delta) if part)
    if not free_text:
        return False

    in_match_no_popup = (
        obs.phase in _IN_MATCH_GAMEPLAY_PHASES and not (obs.popup_text or "").strip()
    )
    for kw in rules.sensitive_ui_keywords:
        if not kw:
            continue
        if in_match_no_popup and kw in _AMBIGUOUS_IN_MATCH_SUMMARY_KEYWORDS:
            continue
        if kw in free_text:
            return True
    return False


def apply_compact_safety_overrides(
    obs: CompactObservation,
    rules: RulesSnapshot,
    *,
    low_confidence_threshold: float = 0.55,
) -> CompactObservation:
    """Apply deterministic `HARD_STOPPED` and `PAUSED_UNKNOWN` overrides to `CompactObservation`."""
    if obs.sensitive or _hits_compact_sensitive_keyword(obs, rules):
        return obs.model_copy(
            update={
                "phase": MatchPhase.HARD_STOPPED,
                "sensitive": True,
                "steps": [],
            }
        )
    if obs.conf < low_confidence_threshold and obs.phase not in LOW_CONFIDENCE_EXEMPT_PHASES:
        logger.info(
            "V2FastObserver low-confidence -> PAUSED_UNKNOWN (raw_phase=%s, conf=%.2f)",
            obs.phase.value,
            obs.conf,
        )
        return obs.model_copy(
            update={
                "phase": MatchPhase.PAUSED_UNKNOWN,
                "steps": [],
            }
        )
    return obs


def _sanitize_batch_steps(raw_steps: Any) -> list[BatchStepSpec]:
    if not isinstance(raw_steps, list):
        return []
    cleaned: list[BatchStepSpec] = []
    for item in raw_steps:
        if len(cleaned) >= 6:
            break
        if not isinstance(item, dict):
            continue
        raw_op = item.get("op")
        if not isinstance(raw_op, str):
            continue
        op_norm = raw_op.strip().lower()
        if op_norm not in _VALID_BATCH_OPS:
            continue

        candidate: dict[str, Any] = {"op": op_norm}
        raw_target = item.get("target")
        if isinstance(raw_target, str) and raw_target.strip():
            candidate["target"] = raw_target.strip().lower()

        repeat = _coerce_int(item.get("repeat"))
        if repeat is not None:
            candidate["repeat"] = min(6, max(1, repeat))

        item_slot = _coerce_int(item.get("item_slot"))
        if item_slot is not None and 0 <= item_slot <= 9:
            candidate["item_slot"] = item_slot

        for coord_key in ("x", "y", "x1", "y1", "x2", "y2"):
            val = _coerce_float(item.get(coord_key))
            if val is not None:
                candidate[coord_key] = min(1000.0, max(0.0, val))

        for ms_key in ("hold_ms", "pickup_hold_ms", "duration_ms", "drop_hover_ms", "ms"):
            ms_val = _coerce_int(item.get(ms_key))
            if ms_val is not None:
                candidate[ms_key] = min(5000, max(0, ms_val))

        raw_purpose = item.get("purpose")
        if isinstance(raw_purpose, str):
            candidate["purpose"] = raw_purpose.strip().lower()[:32]

        try:
            cleaned.append(BatchStepSpec.model_validate(candidate))
        except ValidationError:
            continue
    return cleaned


def _normalize_compact_observation(
    raw: dict[str, Any],
    *,
    frame_width: int,
    frame_height: int,
) -> dict[str, Any]:
    """Normalize raw VLM JSON into strict `CompactObservation` fields."""
    out: dict[str, Any] = {
        "frame_width": frame_width,
        "frame_height": frame_height,
    }

    raw_phase = raw.get("phase")
    raw_conf = raw.get("conf") if "conf" in raw else raw.get("confidence")
    conf_val = _coerce_float(raw_conf)
    out["conf"] = min(1.0, max(0.0, conf_val)) if conf_val is not None else 0.0

    if isinstance(raw_phase, str):
        norm_phase = raw_phase.strip().lower()
        norm_phase = _PHASE_ALIASES.get(norm_phase, norm_phase)
        if norm_phase in _VALID_PHASE_VALUES:
            out["phase"] = norm_phase
        else:
            out["phase"] = MatchPhase.PAUSED_UNKNOWN.value
            out["conf"] = min(out["conf"], 0.4)
    elif isinstance(raw_phase, MatchPhase):
        out["phase"] = raw_phase.value
    else:
        out["phase"] = MatchPhase.PAUSED_UNKNOWN.value
        out["conf"] = 0.0

    raw_round = raw.get("round") if "round" in raw else raw.get("stage_round")
    out["round"] = (
        raw_round.strip()[:16] if isinstance(raw_round, str) and raw_round.strip() else None
    )

    raw_trem = raw.get("t_rem") if "t_rem" in raw else raw.get("t_rem_seconds")
    trem_val = _coerce_float(raw_trem)
    out["t_rem"] = trem_val if trem_val is not None and trem_val >= 0.0 else None

    for key, alias, lo, hi in (
        ("gold", None, 0, None),
        ("hp", None, 0, 200),
        ("lvl", "level", 1, 10),
        ("board_cnt", "board_count", 0, 20),
        ("bench_cnt", "bench_count", 0, 9),
    ):
        src_val = raw.get(key) if key in raw else (raw.get(alias) if alias else None)
        ival = _coerce_int(src_val)
        if ival is None or ival < lo or (hi is not None and ival > hi):
            out[key] = None
        else:
            out[key] = ival

    out["satchel_open"] = bool(raw.get("satchel_open", False))
    raw_shop_open = raw.get("shop_open")
    out["shop_open"] = True if raw_shop_open is None else bool(raw_shop_open)
    raw_sensitive = raw.get("sensitive") if "sensitive" in raw else raw.get("sensitive_detected")
    out["sensitive"] = bool(raw_sensitive)

    raw_shop = raw.get("shop")
    if isinstance(raw_shop, list):
        out["shop"] = [str(entry).strip() if entry is not None else "" for entry in raw_shop[:5]]
    else:
        out["shop"] = []

    raw_items = raw.get("items")
    if isinstance(raw_items, list):
        out["items"] = [
            str(entry).strip()
            for entry in raw_items[:10]
            if entry is not None and str(entry).strip()
        ]
    else:
        out["items"] = []

    raw_choices = raw.get("choices")
    if isinstance(raw_choices, list):
        out["choices"] = [
            str(entry).strip()
            for entry in raw_choices[:6]
            if entry is not None and str(entry).strip()
        ]
    else:
        out["choices"] = []

    raw_pill = raw.get("pill") if "pill" in raw else raw.get("summary")
    out["pill"] = raw_pill.strip()[:40] if isinstance(raw_pill, str) else ""

    raw_delta = raw.get("note_delta")
    out["note_delta"] = raw_delta.strip()[:80] if isinstance(raw_delta, str) else ""

    raw_popup = raw.get("popup_text")
    out["popup_text"] = (
        raw_popup.strip()[:200] if isinstance(raw_popup, str) and raw_popup.strip() else None
    )

    out["steps"] = _sanitize_batch_steps(raw.get("steps"))
    return out


def _encode_bgr_jpeg_b64(bgr_frame: np.ndarray, *, quality: int = 80) -> str:
    ok, encoded = cv2.imencode(".jpg", bgr_frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("Failed to encode annotated frame as JPEG.")
    return base64.b64encode(encoded.tobytes()).decode("ascii")


class V2FastObserver:
    """v2 fast multimodal observer with annotated grid, append-only KV prefix, and pooled HTTP."""

    def __init__(
        self,
        settings: LingPawSettings | None = None,
        rules: RulesSnapshot | None = None,
        slot_map: SlotMap | None = None,
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
        target_width: int = 1280,
        jpeg_quality: int = 80,
        low_confidence_threshold: float = 0.55,
        draw_board_dots: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings if settings is not None else get_settings()
        self._rules = rules if rules is not None else load_rules_snapshot()
        self._slot_map = slot_map if slot_map is not None else load_slot_map()
        self._model = (model or self._settings.fast_model).strip()
        if not self._model:
            raise ValueError("V2FastObserver model name must not be empty.")
        self._timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else self._settings.llm_timeout_seconds
        )
        self._target_width = target_width
        self._jpeg_quality = jpeg_quality
        self._low_confidence_threshold = low_confidence_threshold
        self._draw_board_dots = draw_board_dots
        self._transport = transport
        self._client = client
        self._owned_client: httpx.AsyncClient | None = None
        self._system_prompt = build_v2_system_prompt(self._rules)

        self._calls = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._cached_tokens = 0
        self._last_usage: TokenUsage | None = None

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    @property
    def slot_map(self) -> SlotMap:
        return self._slot_map

    @property
    def model(self) -> str:
        return self._model

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    @property
    def last_usage(self) -> TokenUsage | None:
        return self._last_usage

    @property
    def cache_hit_ratio(self) -> float:
        """Cumulative KV-cache hit ratio (`cached_tokens / prompt_tokens`)."""
        if self._prompt_tokens <= 0:
            return 0.0
        return self._cached_tokens / float(self._prompt_tokens)

    @property
    def token_usage(self) -> dict[str, int | float]:
        """Return cumulative token counters and KV-cache hit ratio."""
        return {
            "calls": self._calls,
            "prompt_tokens": self._prompt_tokens,
            "completion_tokens": self._completion_tokens,
            "cached_tokens": self._cached_tokens,
            "cache_hit_ratio": round(self.cache_hit_ratio, 4),
        }

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._transport,
                limits=_HTTP_POOL_LIMITS,
            )
        return self._owned_client

    async def aclose(self) -> None:
        """Close the internally owned persistent `httpx.AsyncClient` if open."""
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None

    def _build_payload(
        self,
        jpeg_b64: str,
        width: int,
        height: int,
        extra_hint: str,
        playbook: MatchPlaybookMemory | None,
    ) -> dict[str, Any]:
        if playbook is not None:
            messages: list[dict[str, Any]] = list(
                playbook.build_prefix_messages(self._system_prompt)
            )
        else:
            messages = [{"role": "system", "content": self._system_prompt}]

        lines = [
            f"当前帧 {width}x{height}（已叠0..1000标尺与底座圆点），"
            "请输出紧凑JSON与1~6步计划。"
        ]
        if playbook is not None:
            if playbook.strategy_brief:
                lines.append(f"当前策略简报: {playbook.strategy_brief}")
            if playbook.last_batch_feedback:
                lines.append(f"上批真实回执: {playbook.last_batch_feedback}")
        hint = extra_hint.strip()
        if hint:
            lines.append(f"补充提示: {hint}")

        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "\n".join(lines)},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"},
                    },
                ],
            }
        )
        return {
            "model": self._model,
            "temperature": 0,
            "reasoning_effort": "none",
            "response_format": {"type": "json_object"},
            "messages": messages,
        }

    def _fail_closed_compact(
        self,
        width: int,
        height: int,
        reason: str,
        secrets: list[str],
    ) -> CompactObservation:
        safe_reason = redact_text(reason, secrets).replace("\r", " ").replace("\n", " ").strip()
        if len(safe_reason) > 200:
            safe_reason = f"{safe_reason[:200]}..."
        logger.warning("V2FastObserver fail-closed to PAUSED_UNKNOWN: %s", safe_reason)
        return CompactObservation(
            phase=MatchPhase.PAUSED_UNKNOWN,
            conf=0.0,
            frame_width=width,
            frame_height=height,
            pill="观测异常，已暂停",
            popup_text=f"observer_error: {safe_reason}"[:200],
            steps=[],
        )

    async def observe_frame(
        self,
        bgr_frame: np.ndarray,
        *,
        playbook: MatchPlaybookMemory | None = None,
        extra_hint: str = "",
        draw_board_dots: bool | None = None,
        auto_record_playbook: bool = True,
    ) -> CompactObservation:
        """Annotate and observe one BGR frame, returning a safety-validated `CompactObservation`."""
        if bgr_frame.size == 0 or bgr_frame.ndim not in (2, 3):
            raise ValueError(f"Expected non-empty 2D/3D frame, got shape={bgr_frame.shape}")

        height, width = int(bgr_frame.shape[0]), int(bgr_frame.shape[1])
        url, api_key = require_gateway_credentials(self._settings)
        endpoint = build_chat_completions_url(url)
        secrets = list(dict.fromkeys([api_key, *self._settings.secret_values()]))

        annotated = render_annotated_frame(
            bgr_frame,
            self._slot_map,
            target_width=self._target_width,
            draw_board_dots=self._draw_board_dots if draw_board_dots is None else draw_board_dots,
        )
        jpeg_b64 = _encode_bgr_jpeg_b64(annotated, quality=self._jpeg_quality)
        payload = self._build_payload(jpeg_b64, width, height, extra_hint, playbook)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        self._calls += 1
        self._last_usage = None
        try:
            client = self._get_client()
            response = await client.post(endpoint, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            return self._fail_closed_compact(
                width,
                height,
                f"http_error:{type(exc).__name__}:{exc}",
                secrets,
            )

        if response.status_code != 200:
            return self._fail_closed_compact(
                width,
                height,
                f"http_{response.status_code}:{response.text}",
                secrets,
            )

        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Gateway response JSON root is not an object")
            usage = parse_token_usage(body.get("usage"))
            self._last_usage = usage
            if usage is not None:
                self._prompt_tokens += usage.prompt_tokens or 0
                self._completion_tokens += usage.completion_tokens or 0
                self._cached_tokens += usage.cached_tokens or 0
            raw_content = _extract_message_content(body)
            raw_obs = extract_json_object(raw_content)
            normalized = _normalize_compact_observation(
                raw_obs,
                frame_width=width,
                frame_height=height,
            )
            obs = CompactObservation.model_validate(normalized)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            return self._fail_closed_compact(
                width,
                height,
                f"parse_error:{type(exc).__name__}:{exc}",
                secrets,
            )

        safe_obs = apply_compact_safety_overrides(
            obs,
            self._rules,
            low_confidence_threshold=self._low_confidence_threshold,
        )
        if (
            playbook is not None
            and auto_record_playbook
            and safe_obs.phase not in (MatchPhase.HARD_STOPPED, MatchPhase.PAUSED_UNKNOWN)
        ):
            playbook.record_round_summary(safe_obs)
        return safe_obs


__all__ = [
    "ALLOWLISTED_DYNAMIC_BUTTONS",
    "LOW_CONFIDENCE_EXEMPT_PHASES",
    "HybridGameObserver",
    "MatchPlaybookMemory",
    "SafeAnchorResolver",
    "V2FastObserver",
    "apply_compact_safety_overrides",
    "apply_safety_overrides",
    "build_v2_system_prompt",
    "classify_item_category",
]
