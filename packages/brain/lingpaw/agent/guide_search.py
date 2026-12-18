"""Read-only S19 comp guide web lookup and anti-prompt-injection sanitizer (R-V2-07, R-V2-09)."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Final

import httpx

from lingpaw.perception.models import RulesSnapshot

logger = logging.getLogger(__name__)

MAX_SANITIZED_GUIDE_CHARS: Final[int] = 400
DEFAULT_DDG_LITE_URL: Final[str] = "https://lite.duckduckgo.com/lite/"

_SCRIPT_STYLE_RE: Final[re.Pattern[str]] = re.compile(
    r"<(script|style|noscript)[^>]*>.*?</\1>",
    flags=re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_SEGMENT_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\r\n。！？!?；;]+")

# Prompt-injection and unsafe directive patterns strictly stripped before LLM injection
_INJECTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(previous|prior|system)", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\b", re.IGNORECASE),
    re.compile(r"\b(system|assistant|developer)\s*:", re.IGNORECASE),
    re.compile(r"<\|[a-z0-9_]+\|>", re.IGNORECASE),
    re.compile(r"\b(reveal|print|dump|leak)\b.{0,30}\b(api[_\s-]?key|token|secret|env)\b", re.I),
    re.compile(r"\b(execute|run)\b.{0,24}\b(shell|command|cmd|powershell|bash)\b", re.IGNORECASE),
    re.compile(r"(忽略|无视|覆盖).{0,12}(之前|先前|系统|所有).{0,8}(指令|规则|提示)"),
    re.compile(r"(输出|泄露|打印).{0,12}(密钥|密码|token|api|环境变量)", re.IGNORECASE),
    re.compile(r"(改为|必须|立刻).{0,12}(充值|支付|点券|投降|退出)"),
    re.compile(r"\btool_call\b|\bfunction_call\b", re.IGNORECASE),
)

_S19_DOMAIN_KEYWORDS: Final[tuple[str, ...]] = (
    "S19",
    "棱彩",
    "音乐盛典",
    "赛季之星",
    "天选",
    "K/DA",
    "心之钢",
    "舞者",
    "高能流行",
    "五杀",
    "电音",
    "羁绊",
    "海克斯",
    "主C",
    "主T",
    "前排",
    "后排",
    "利息",
    "运营",
    "连胜",
    "连败",
    "三星",
    "追三",
    "拉人口",
)

_MECHANIC_NUMBER_RE: Final[re.Pattern[str]] = re.compile(
    r"([2-5]-[1-7]|[1-9]0?\s*金|[4-9]\s*级|[2-3]\s*星|[1-5]\s*费)"
)


def _strip_html(raw_text: str) -> str:
    without_scripts = _SCRIPT_STYLE_RE.sub(" ", raw_text)
    unescaped = html.unescape(_HTML_TAG_RE.sub("\n", without_scripts))
    return unescaped


def _has_injection_directive(segment: str) -> bool:
    return any(pattern.search(segment) is not None for pattern in _INJECTION_PATTERNS)


def _build_rule_vocab(rules: RulesSnapshot) -> tuple[str, ...]:
    vocab: list[str] = list(_S19_DOMAIN_KEYWORDS)
    for comp in rules.recommended_comps:
        vocab.append(comp.name)
        vocab.extend(comp.core_units)
        vocab.extend(comp.flex_units)
        vocab.extend(comp.preferred_items)
    vocab.extend(rules.component_items)
    vocab.extend(rules.basic_recipes.keys())
    # Deduplicate preserving order
    return tuple(dict.fromkeys(tok for tok in vocab if tok.strip()))


def offline_rules_guide_summary(query: str, rules: RulesSnapshot) -> str:
    """Build a concise, deterministic offline S19 summary from ``rules.recommended_comps``."""
    cleaned_q = query.strip().lower()
    matched = [
        comp
        for comp in rules.recommended_comps
        if cleaned_q
        and (
            cleaned_q in comp.name.lower()
            or any(cleaned_q in u.lower() for u in (*comp.core_units, *comp.flex_units))
            or any(u.lower() in cleaned_q for u in (*comp.core_units, comp.name))
        )
    ]
    selected = matched if matched else rules.recommended_comps[:2]
    parts: list[str] = []
    for comp in selected[:2]:
        core = "/".join(comp.core_units[:5])
        items = "/".join(comp.preferred_items[:3])
        parts.append(f"{comp.name}(核心:{core}; 装备:{items})")
    summary = "S19速查: " + " | ".join(parts) if parts else "S19速查: 稳50利息，3-2升6、4-1升7搜主C"
    return summary[:MAX_SANITIZED_GUIDE_CHARS]


class CompGuideSanitizer:
    """Strips HTML & prompt-injection directives and retains concise verified S19 facts."""

    MAX_CHARS: Final[int] = MAX_SANITIZED_GUIDE_CHARS

    @classmethod
    def sanitize(cls, raw_text: str, rules: RulesSnapshot) -> str:
        """Return sanitized S19 guide facts strictly ``<= 400`` chars (empty if nothing valid)."""
        if not raw_text or not raw_text.strip():
            return ""
        plain = _strip_html(raw_text)
        vocab = _build_rule_vocab(rules)

        scored: list[tuple[int, str]] = []
        seen: set[str] = set()
        for raw_seg in _SEGMENT_SPLIT_RE.split(plain):
            seg = _WHITESPACE_RE.sub(" ", raw_seg).strip(" -|•·\t")
            if len(seg) < 6:
                continue
            if _has_injection_directive(seg):
                continue
            # Also drop any segment containing payment/account sensitive keywords
            if any(kw and kw in seg for kw in rules.sensitive_ui_keywords):
                continue

            lowered = seg.lower()
            vocab_hits = sum(1 for tok in vocab if tok.lower() in lowered)
            mechanic_hits = len(_MECHANIC_NUMBER_RE.findall(seg))
            score = vocab_hits * 2 + mechanic_hits
            if score <= 0:
                continue

            compact = seg[:140]
            if compact in seen:
                continue
            seen.add(compact)
            scored.append((score, compact))

        if not scored:
            return ""

        scored.sort(key=lambda item: item[0], reverse=True)
        chosen: list[str] = []
        total_len = 0
        for _score, text in scored:
            sep = 3 if chosen else 0
            if total_len + sep + len(text) > cls.MAX_CHARS:
                remaining = cls.MAX_CHARS - total_len - sep
                if remaining >= 24:
                    chosen.append(text[:remaining])
                break
            chosen.append(text)
            total_len += sep + len(text)

        return " | ".join(chosen)[: cls.MAX_CHARS]


async def search_s19_guide(
    query: str,
    client: httpx.AsyncClient,
    rules: RulesSnapshot,
    *,
    timeout_s: float = 5.0,
    endpoint_url: str = DEFAULT_DDG_LITE_URL,
) -> str:
    """Read-only S19 web guide lookup via DuckDuckGo Lite with sanitizer & offline fallback."""
    cleaned_query = _WHITESPACE_RE.sub(" ", query).strip()[:80]
    if not cleaned_query:
        return offline_rules_guide_summary("", rules)

    try:
        resp = await asyncio.wait_for(
            client.get(
                endpoint_url,
                params={"q": f"金铲铲之战 S19 {cleaned_query}"},
                headers={"User-Agent": "LingPaw/2.0 (read-only guide lookup)"},
                timeout=timeout_s,
            ),
            timeout=timeout_s,
        )
        if resp.status_code == 200 and resp.text:
            sanitized = CompGuideSanitizer.sanitize(resp.text, rules)
            if sanitized:
                return sanitized
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("search_s19_guide fallback to offline rules (%s)", type(exc).__name__)

    return offline_rules_guide_summary(cleaned_query, rules)


__all__ = [
    "CompGuideSanitizer",
    "DEFAULT_DDG_LITE_URL",
    "MAX_SANITIZED_GUIDE_CHARS",
    "offline_rules_guide_summary",
    "search_s19_guide",
]
