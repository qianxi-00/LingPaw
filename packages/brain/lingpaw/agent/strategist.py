"""Background Slow Strategist track with 2-method StrategistBackend Protocol (R-V2-07/09)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lingpaw.agent.guide_search import offline_rules_guide_summary, search_s19_guide
from lingpaw.config import LingPawSettings, get_settings
from lingpaw.llm.gateway_probe import build_chat_completions_url, extract_json_object
from lingpaw.logging_redaction import redact_text
from lingpaw.perception.models import CompactObservation, RulesSnapshot

logger = logging.getLogger(__name__)

DEFAULT_STRATEGIST_TIMEOUT_S: Final[float] = 14.0
DEFAULT_GUIDE_TIMEOUT_S: Final[float] = 5.0
_STRATEGIST_POOL_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=8,
    max_keepalive_connections=4,
)

_STRATEGIST_SYSTEM_PROMPT: Final[str] = (
    "你是国服《金铲铲之战》S19棱彩音乐盛典的后台慢思考军师（COMBAT空窗期调用）。"
    "仅输出单个合法JSON对象，严禁Markdown或多余键，键必须严格为："
    '{"target_comp": "<=40字目标阵容", '
    '"econ_plan": "<=80字利息与拉人口节奏", '
    '"next_prep_focus": "<=100字下回合备战优先动作", '
    '"guide_notes": "<=140字精选S19机制/阵容要点"}。'
)


class StrategyBrief(BaseModel):
    """Structured strategic brief injected atomically into ``MatchPlaybookMemory``."""

    model_config = ConfigDict(extra="forbid")

    target_comp: str = Field(..., min_length=1, max_length=60)
    econ_plan: str = Field(..., min_length=1, max_length=100)
    next_prep_focus: str = Field(..., min_length=1, max_length=120)
    guide_notes: str = Field(default="", max_length=200)

    def to_brief_text(self) -> str:
        """Render a compact single-line brief (`<= 240` chars) for ``MatchPlaybookMemory``."""
        base = f"阵容:{self.target_comp} | 经济:{self.econ_plan} | 下回合:{self.next_prep_focus}"
        if self.guide_notes.strip():
            base = f"{base} | 攻略:{self.guide_notes.strip()}"
        return " ".join(base.split())[:240]


@dataclass(frozen=True)
class CombatContext:
    """Immutable snapshot handed to ``StrategistBackend.analyze_combat``."""

    obs: CompactObservation
    playbook_entries: tuple[str, ...]
    current_brief: str
    rules: RulesSnapshot
    guide_query: str | None = None


@runtime_checkable
class StrategistBackend(Protocol):
    """Minimal 2-method pluggable Slow Strategist protocol (ADR-009, R-V2-09)."""

    async def analyze_combat(self, snapshot: CombatContext) -> StrategyBrief: ...

    async def close(self) -> None: ...


def fallback_strategy_brief(
    snapshot: CombatContext,
    *,
    guide_notes: str = "",
) -> StrategyBrief:
    """Deterministic offline strategy brief when deep model is unreachable or times out."""
    rules = snapshot.rules
    obs = snapshot.obs
    shop_names = {c.name for c in obs.parsed_shop_cards() if not c.empty and c.name}
    best_comp = rules.recommended_comps[0] if rules.recommended_comps else None
    if best_comp is not None and shop_names:
        best_score = -1
        for comp in rules.recommended_comps:
            score = sum(2 for u in comp.core_units if u in shop_names) + sum(
                1 for u in comp.flex_units if u in shop_names
            )
            if score > best_score:
                best_score = score
                best_comp = comp

    target_comp = best_comp.name if best_comp is not None else "S19灵活运营"
    gold = obs.gold if obs.gold is not None else 0
    hp = obs.hp if obs.hp is not None else 100
    lvl = obs.lvl if obs.lvl is not None else 4

    if hp < 40:
        econ_plan = "低血保命：下回合适度D牌提质量锁血"
    elif gold >= 50:
        econ_plan = f"稳守50金吃满利息，溢出金币升{min(rules.max_level, lvl + 1)}级"
    else:
        econ_plan = "存钱吃10/20/50利息，不盲目刷新商店"

    core_preview = "/".join(best_comp.core_units[:4]) if best_comp is not None else "高星前排与主C"
    next_focus = f"优先拿{core_preview}，保持满人口上阵并检查可合装备"
    notes = guide_notes.strip()[:200] if guide_notes.strip() else offline_rules_guide_summary(
        target_comp, rules
    )[:200]
    return StrategyBrief(
        target_comp=target_comp[:60],
        econ_plan=econ_plan[:100],
        next_prep_focus=next_focus[:120],
        guide_notes=notes,
    )


def _should_lookup_guide(
    snapshot: CombatContext,
    searched_queries: set[str],
) -> str | None:
    if snapshot.guide_query and snapshot.guide_query.strip():
        q = snapshot.guide_query.strip()
        return None if q in searched_queries else q

    round_tag = (snapshot.obs.round or "").strip()
    is_opening = round_tag.startswith("1-") or round_tag == "2-1"
    if is_opening and not searched_queries:
        if snapshot.rules.recommended_comps:
            return snapshot.rules.recommended_comps[0].name
        return "棱彩音乐盛典 阵容"
    return None


class DirectMagpieStrategist:
    """Built-in v2 Slow Strategist calling ``settings.deep_model`` with ``reasoning_effort=low``.

    - Shares a persistent ``httpx.AsyncClient`` connection pool (``R-V2-07``);
    - Enforces hard ``timeout_s=14.0`` and propagates ``asyncio.CancelledError`` immediately;
    - Optionally invokes 1x read-only ``search_s19_guide`` on opening / unfamiliar S19 trait.
    """

    def __init__(
        self,
        settings: LingPawSettings | None = None,
        *,
        model: str | None = None,
        timeout_s: float = DEFAULT_STRATEGIST_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        enable_guide_search: bool = True,
        guide_timeout_s: float = DEFAULT_GUIDE_TIMEOUT_S,
        guide_endpoint_url: str | None = None,
    ) -> None:
        if timeout_s <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s}")
        self._settings = settings if settings is not None else get_settings()
        self._model = (model or self._settings.deep_model).strip()
        if not self._model:
            raise ValueError("DirectMagpieStrategist model name must not be empty.")
        self._timeout_s = timeout_s
        self._client = client
        self._transport = transport
        self._owned_client: httpx.AsyncClient | None = None
        self._enable_guide_search = enable_guide_search
        self._guide_timeout_s = guide_timeout_s
        self._guide_endpoint_url = guide_endpoint_url
        self._searched_queries: set[str] = set()

        self._calls = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._cached_tokens = 0

    @property
    def model(self) -> str:
        return self._model

    @property
    def token_usage(self) -> dict[str, int]:
        return {
            "calls": self._calls,
            "prompt_tokens": self._prompt_tokens,
            "completion_tokens": self._completion_tokens,
            "cached_tokens": self._cached_tokens,
        }

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                timeout=self._timeout_s,
                transport=self._transport,
                limits=_STRATEGIST_POOL_LIMITS,
            )
        return self._owned_client

    async def close(self) -> None:
        """Close the owned persistent HTTP client (never closes an injected shared client)."""
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None

    async def analyze_combat(self, snapshot: CombatContext) -> StrategyBrief:
        """Run combat-window deep analysis with optional 1x sanitized guide lookup."""
        guide_notes = ""
        client = self._get_client()

        if self._enable_guide_search:
            query = _should_lookup_guide(snapshot, self._searched_queries)
            if query is not None:
                self._searched_queries.add(query)
                if self._guide_endpoint_url is not None:
                    guide_notes = await search_s19_guide(
                        query,
                        client,
                        snapshot.rules,
                        timeout_s=self._guide_timeout_s,
                        endpoint_url=self._guide_endpoint_url,
                    )
                else:
                    guide_notes = await search_s19_guide(
                        query,
                        client,
                        snapshot.rules,
                        timeout_s=self._guide_timeout_s,
                    )

        base_url = self._settings.llm_base_url.strip()
        if not base_url:
            return fallback_strategy_brief(snapshot, guide_notes=guide_notes)

        url = build_chat_completions_url(base_url)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._settings.llm_api_key is not None:
            api_key = self._settings.llm_api_key.get_secret_value().strip()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        obs = snapshot.obs
        recent_history = "\n".join(snapshot.playbook_entries[-8:]) or "(开局)"
        user_content = (
            f"当前回合: {obs.round or '?'} | HP={obs.hp} | 金币={obs.gold} | "
            f"等级={obs.lvl} | 场上={obs.board_cnt}\n"
            f"商店: {obs.shop} | 装备: {obs.items}\n"
            f"当前策略: {snapshot.current_brief or '(无)'}\n"
            f"历史摘要:\n{recent_history}\n"
            f"S19攻略要点: {guide_notes or offline_rules_guide_summary('', snapshot.rules)}"
        )

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": _STRATEGIST_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.2,
            "max_tokens": 300,
            "reasoning_effort": "low",
            "response_format": {"type": "json_object"},
        }

        try:
            resp = await asyncio.wait_for(
                client.post(url, headers=headers, json=payload, timeout=self._timeout_s),
                timeout=self._timeout_s,
            )
            resp.raise_for_status()
            data = resp.json()
            self._calls += 1
            usage = data.get("usage")
            if isinstance(usage, dict):
                self._prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self._completion_tokens += int(usage.get("completion_tokens") or 0)
                details = usage.get("prompt_tokens_details")
                if isinstance(details, dict):
                    self._cached_tokens += int(details.get("cached_tokens") or 0)

            choices = data.get("choices") or []
            raw_content = ""
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    raw_content = msg["content"]
            parsed = extract_json_object(raw_content)
            if not isinstance(parsed, dict):
                return fallback_strategy_brief(snapshot, guide_notes=guide_notes)

            normalized = {
                "target_comp": str(parsed.get("target_comp") or "").strip()[:60],
                "econ_plan": str(parsed.get("econ_plan") or "").strip()[:100],
                "next_prep_focus": str(parsed.get("next_prep_focus") or "").strip()[:120],
                "guide_notes": (
                    str(parsed.get("guide_notes") or guide_notes).strip()[:200]
                ),
            }
            return StrategyBrief.model_validate(normalized)
        except asyncio.CancelledError:
            raise
        except (
            httpx.HTTPError,
            TimeoutError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
        ) as exc:
            redacted = redact_text(str(exc), self._settings.secret_values())
            logger.warning("DirectMagpieStrategist fallback (%s: %s)", type(exc).__name__, redacted)
            return fallback_strategy_brief(snapshot, guide_notes=guide_notes)


__all__ = [
    "CombatContext",
    "DEFAULT_GUIDE_TIMEOUT_S",
    "DEFAULT_STRATEGIST_TIMEOUT_S",
    "DirectMagpieStrategist",
    "StrategistBackend",
    "StrategyBrief",
    "fallback_strategy_brief",
]
