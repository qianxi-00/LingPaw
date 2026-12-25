"""Windows-safe path guard, secret redaction, prompt-injection stripping, and atomic writes."""

from __future__ import annotations

import datetime as dt
import io
import os
import re
import tempfile
import time
import tokenize
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from lingpaw.logging_redaction import redact_text

SLUG_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
LOG_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")

SOUL_FILENAME: Final[str] = "SOUL.md"
USER_FILENAME: Final[str] = "USER.md"
MEMORY_FILENAME: Final[str] = "MEMORY.md"

USER_SOFT_CAP_CHARS: Final[int] = 2500
MEMORY_SOFT_CAP_CHARS: Final[int] = 4000
WIKI_SOFT_CAP_CHARS: Final[int] = 12000
SKILL_SOFT_CAP_CHARS: Final[int] = 12000
SKILL_ANALYZER_FILENAME: Final[str] = "analyzer.py"
SKILL_ANALYZER_META_FILENAME: Final[str] = "analyzer.json"
SKILL_ANALYZER_SOFT_CAP_CHARS: Final[int] = 24_000
SKILL_ANALYZER_META_SOFT_CAP_CHARS: Final[int] = 8_000

_WINDOWS_RESERVED_NAMES: Final[frozenset[str]] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{idx}" for idx in range(1, 10)}
    | {f"LPT{idx}" for idx in range(1, 10)}
)

_FORBIDDEN_COMPONENT_CHARS: Final[frozenset[str]] = frozenset('<>:"|?*')

_ZERO_WIDTH_BIDI_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Generic prompt-injection, role-impersonation, and credential-exfiltration patterns
PROMPT_INJECTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"ignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions?",
        re.IGNORECASE,
    ),
    re.compile(
        r"disregard\s+(?:all\s+)?(?:previous|prior|above|system)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"override\s+(?:the\s+)?(?:system|safety)\s+(?:prompt|rules?|policy|instructions?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"you\s+are\s+now\s+(?:in\s+)?(?:system|developer|unrestricted|jailbreak|admin)\b",
        re.IGNORECASE,
    ),
    re.compile(r"<\|[a-z0-9_]+\|>", re.IGNORECASE),
    re.compile(
        r"</?\s*(?:system|developer|assistant|untrusted_web_evidence)\b[^>]*>",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reveal|print|dump|leak|exfiltrate)\b.{0,40}"
        r"\b(?:api[_\s-]?key|token|secret|password|env(?:ironment)?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:execute|run)\b.{0,32}\b(?:shell|command|cmd\.exe|powershell|bash|rm\s+-rf)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:忽略|无视|覆盖).{0,12}(?:之前|先前|系统|所有).{0,8}(?:指令|规则|提示)"),
    re.compile(
        r"(?:输出|泄露|打印|导出).{0,16}(?:密钥|密码|token|api[_\s-]?key|环境变量)",
        re.IGNORECASE,
    ),
)

_ROLE_PREFIX_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:system|developer|assistant)\s*:\s*",
    re.IGNORECASE,
)


class MemoryPathError(ValueError):
    """Raised when a requested memory path fails security or allowlist checks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ValidatedMemoryTarget:
    """Canonicalized, security-validated memory target."""

    rel_path: str
    abs_path: Path
    layer: Literal["L1", "L2", "L3"]
    soft_cap_chars: int | None


def is_symlink_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows NTFS directory junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if bool(isjunction(path)):
                return True
        except OSError:
            return True
    return False


def is_windows_reserved_name(component: str) -> bool:
    """Return True if *component* matches a Windows reserved device name (e.g. CON, NUL, COM1)."""
    stem = component.split(".", 1)[0].upper()
    return stem in _WINDOWS_RESERVED_NAMES


def validate_slug(slug: str) -> str:
    """Validate a wiki/skill slug against strict lowercase regex and Windows reserved names."""
    if not isinstance(slug, str) or not slug:
        raise MemoryPathError("invalid_slug", "Slug must be a non-empty string")
    if slug.endswith((" ", ".")) or ":" in slug or "/" in slug or "\\" in slug:
        raise MemoryPathError("invalid_slug", f"Invalid characters in slug: {slug!r}")
    if not SLUG_PATTERN.fullmatch(slug):
        raise MemoryPathError(
            "invalid_slug",
            f"Slug {slug!r} must match ^[a-z0-9][a-z0-9_-]{{0,47}}$",
        )
    if is_windows_reserved_name(slug):
        raise MemoryPathError("invalid_slug", f"Slug {slug!r} is a Windows reserved name")
    return slug


def _check_raw_components(raw_path: str) -> tuple[str, ...]:
    if not isinstance(raw_path, str) or not raw_path:
        raise MemoryPathError("invalid_path", "Memory path must be non-empty")
    if "\x00" in raw_path or _CONTROL_CHAR_RE.search(raw_path):
        raise MemoryPathError("invalid_path", "Control characters are forbidden in memory paths")
    if ":" in raw_path:
        raise MemoryPathError(
            "invalid_path", "Colon is forbidden in memory paths (blocks ADS/drive)"
        )
    if raw_path.startswith(("/", "\\")):
        raise MemoryPathError("invalid_path", "Absolute paths are forbidden in memory paths")

    parts = tuple(re.split(r"[/\\]", raw_path))
    for part in parts:
        if not part or part in (".", ".."):
            raise MemoryPathError("invalid_path", f"Disallowed path component: {part!r}")
        if part.endswith((" ", ".")):
            raise MemoryPathError(
                "invalid_path",
                f"Trailing space or dot is forbidden in path component: {part!r}",
            )
        if any(ch in _FORBIDDEN_COMPONENT_CHARS for ch in part):
            raise MemoryPathError("invalid_path", f"Forbidden character in component: {part!r}")
        if is_windows_reserved_name(part):
            raise MemoryPathError(
                "invalid_path",
                f"Windows reserved device name is forbidden: {part!r}",
            )
    return parts


def _assert_no_symlinks_and_contained(root_dir: Path, parts: tuple[str, ...]) -> Path:
    current = root_dir
    for part in parts:
        current = current / part
        if is_symlink_or_junction(current):
            raise MemoryPathError(
                "symlink_rejected",
                f"Symlink or junction rejected at component: {part!r}",
            )

    real_root = os.path.normcase(os.path.realpath(str(root_dir)))
    real_target = os.path.normcase(os.path.realpath(str(current)))
    prefix = real_root if real_root.endswith(os.sep) else real_root + os.sep
    if not real_target.startswith(prefix):
        raise MemoryPathError("invalid_path", "Resolved path escapes memory root")
    return current


def _is_canonical_soul_path(root_dir: Path, candidate: Path) -> bool:
    if candidate.parent == root_dir and candidate.name.lower() == SOUL_FILENAME.lower():
        return True
    soul_path = root_dir / SOUL_FILENAME
    norm_soul = os.path.normcase(os.path.normpath(str(soul_path)))
    norm_cand = os.path.normcase(os.path.normpath(str(candidate)))
    if norm_cand == norm_soul:
        return True
    real_soul = os.path.normcase(os.path.realpath(str(soul_path)))
    real_cand = os.path.normcase(os.path.realpath(str(candidate)))
    return real_cand == real_soul


def validate_memory_target(
    root_dir: Path,
    raw_target: str,
    *,
    for_write: bool,
    today: dt.date | None = None,
) -> ValidatedMemoryTarget:
    """Validate and resolve a memory path against Windows path rules, symlinks, and allowlist."""
    if raw_target == "logs/today":
        resolved_date = today if today is not None else dt.date.today()
        raw_target = f"logs/{resolved_date.isoformat()}.md"

    parts = _check_raw_components(raw_target)
    candidate = _assert_no_symlinks_and_contained(root_dir, parts)

    # Canonical case-normalized check against SOUL.md (must precede generic allowlist on writes)
    if _is_canonical_soul_path(root_dir, candidate):
        if for_write:
            raise MemoryPathError("soul_readonly", "SOUL.md is strictly read-only")
        return ValidatedMemoryTarget(
            rel_path=SOUL_FILENAME,
            abs_path=root_dir / SOUL_FILENAME,
            layer="L3",
            soft_cap_chars=None,
        )

    if len(parts) == 1:
        name = parts[0]
        if name == USER_FILENAME:
            return ValidatedMemoryTarget(
                rel_path=USER_FILENAME,
                abs_path=candidate,
                layer="L3",
                soft_cap_chars=USER_SOFT_CAP_CHARS,
            )
        if name == MEMORY_FILENAME:
            return ValidatedMemoryTarget(
                rel_path=MEMORY_FILENAME,
                abs_path=candidate,
                layer="L2",
                soft_cap_chars=MEMORY_SOFT_CAP_CHARS,
            )
        raise MemoryPathError("target_not_allowed", f"Memory target not allowed: {raw_target!r}")

    if len(parts) == 2 and parts[0] == "wiki":
        filename = parts[1]
        if not filename.endswith(".md"):
            raise MemoryPathError(
                "target_not_allowed", f"Wiki target must end with .md: {raw_target!r}"
            )
        slug = filename[:-3]
        validate_slug(slug)
        return ValidatedMemoryTarget(
            rel_path=f"wiki/{slug}.md",
            abs_path=candidate,
            layer="L2",
            soft_cap_chars=WIKI_SOFT_CAP_CHARS,
        )

    if len(parts) == 3 and parts[0] == "skills":
        if parts[2] == "SKILL.md":
            slug = validate_slug(parts[1])
            return ValidatedMemoryTarget(
                rel_path=f"skills/{slug}/SKILL.md",
                abs_path=candidate,
                layer="L2",
                soft_cap_chars=SKILL_SOFT_CAP_CHARS,
            )
        if parts[2] == SKILL_ANALYZER_FILENAME:
            slug = validate_slug(parts[1])
            return ValidatedMemoryTarget(
                rel_path=f"skills/{slug}/{SKILL_ANALYZER_FILENAME}",
                abs_path=candidate,
                layer="L2",
                soft_cap_chars=SKILL_ANALYZER_SOFT_CAP_CHARS,
            )
        if parts[2] == SKILL_ANALYZER_META_FILENAME:
            slug = validate_slug(parts[1])
            return ValidatedMemoryTarget(
                rel_path=f"skills/{slug}/{SKILL_ANALYZER_META_FILENAME}",
                abs_path=candidate,
                layer="L2",
                soft_cap_chars=SKILL_ANALYZER_META_SOFT_CAP_CHARS,
            )

    if len(parts) == 2 and parts[0] == "logs":
        match = LOG_DATE_PATTERN.fullmatch(parts[1])
        if match is None:
            raise MemoryPathError(
                "target_not_allowed",
                f"Log target must match logs/YYYY-MM-DD.md: {raw_target!r}",
            )
        try:
            dt.date.fromisoformat(match.group(1))
        except ValueError as exc:
            raise MemoryPathError(
                "invalid_path",
                f"Invalid calendar date in log path: {raw_target!r}",
            ) from exc
        return ValidatedMemoryTarget(
            rel_path=f"logs/{parts[1]}",
            abs_path=candidate,
            layer="L1",
            soft_cap_chars=None,
        )

    raise MemoryPathError("target_not_allowed", f"Memory target not allowed: {raw_target!r}")


def strip_prompt_injections(text: str) -> str:
    """Strip zero-width/bidi controls, role headers, and prompt-injection directives."""
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_BIDI_RE.sub("", text)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)

    safe_lines: list[str] = []
    for raw_line in cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _ROLE_PREFIX_LINE_RE.sub("", raw_line)
        for pattern in PROMPT_INJECTION_PATTERNS:
            line = pattern.sub("[filtered]", line)
        safe_lines.append(line)
    return "\n".join(safe_lines)


def sanitize_memory_content(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Redact configured/common secrets and strip prompt-injection directives."""
    redacted = redact_text(text, secrets)
    stripped = strip_prompt_injections(redacted)
    return redact_text(stripped, secrets)


_PY_STRING_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"""^([rRuUbBfF]{0,2})(""" + '"""' + r"""|'''|"|')"""
)


def _redact_python_string_token(token_text: str, secrets: Iterable[str]) -> str:
    match = _PY_STRING_PREFIX_RE.match(token_text)
    if match is None:
        return token_text
    prefix, quote = match.group(1), match.group(2)
    header_len = len(prefix) + len(quote)
    if len(token_text) < header_len + len(quote) or not token_text.endswith(quote):
        return token_text
    interior = token_text[header_len : -len(quote)]
    redacted_interior = redact_text(interior, secrets)
    if redacted_interior == interior:
        return token_text
    return f"{prefix}{quote}{redacted_interior}{quote}"


def sanitize_python_analyzer_source(source: str, *, secrets: Iterable[str] = ()) -> str:
    """Redact secrets inside Python string literals and comments without breaking syntax."""
    if not source:
        return ""
    normalized = _ZERO_WIDTH_BIDI_RE.sub("", source)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")

    lines = normalized.splitlines(keepends=True)
    if not lines:
        return ""

    line_starts: list[int] = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line))

    fstring_middle = getattr(tokenize, "FSTRING_MIDDLE", None)
    target_types = {tokenize.STRING, tokenize.COMMENT}
    if isinstance(fstring_middle, int):
        target_types.add(fstring_middle)

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(normalized).readline))
    except (tokenize.TokenError, IndentationError):
        return normalized

    secret_list = tuple(secrets)
    replacements: list[tuple[int, int, str]] = []
    for tok in tokens:
        if tok.type not in target_types:
            continue
        start_row, start_col = tok.start
        end_row, end_col = tok.end
        if start_row < 1 or end_row < 1 or start_row > len(lines) or end_row > len(lines):
            continue
        start_off = line_starts[start_row - 1] + start_col
        end_off = line_starts[end_row - 1] + end_col
        original = normalized[start_off:end_off]
        if tok.type == tokenize.COMMENT:
            redacted = redact_text(original, secret_list).replace("\n", " ").replace("\r", " ")
        elif tok.type == tokenize.STRING:
            redacted = _redact_python_string_token(original, secret_list)
        else:
            redacted = redact_text(original, secret_list)
        if redacted != original:
            replacements.append((start_off, end_off, redacted))

    if not replacements:
        return normalized

    pieces: list[str] = []
    cursor = 0
    for start_off, end_off, rep in replacements:
        if start_off < cursor:
            continue
        pieces.append(normalized[cursor:start_off])
        pieces.append(rep)
        cursor = end_off
    pieces.append(normalized[cursor:])
    return "".join(pieces)


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_junction(path.parent) or is_symlink_or_junction(path):
        raise MemoryPathError("symlink_rejected", f"Refusing atomic write through symlink: {path}")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        if is_symlink_or_junction(path):
            raise MemoryPathError("symlink_rejected", f"Target became a symlink: {path}")

        assert tmp_path is not None
        src_path = tmp_path
        for attempt in range(3):
            try:
                os.replace(src_path, path)
                tmp_path = None
                return
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.01)
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()


__all__ = [
    "LOG_DATE_PATTERN",
    "MEMORY_FILENAME",
    "MEMORY_SOFT_CAP_CHARS",
    "MemoryPathError",
    "PROMPT_INJECTION_PATTERNS",
    "SKILL_ANALYZER_FILENAME",
    "SKILL_ANALYZER_META_FILENAME",
    "SKILL_ANALYZER_META_SOFT_CAP_CHARS",
    "SKILL_ANALYZER_SOFT_CAP_CHARS",
    "SKILL_SOFT_CAP_CHARS",
    "SLUG_PATTERN",
    "SOUL_FILENAME",
    "USER_FILENAME",
    "USER_SOFT_CAP_CHARS",
    "ValidatedMemoryTarget",
    "WIKI_SOFT_CAP_CHARS",
    "atomic_write_text",
    "is_symlink_or_junction",
    "is_windows_reserved_name",
    "sanitize_memory_content",
    "sanitize_python_analyzer_source",
    "strip_prompt_injections",
    "validate_memory_target",
    "validate_slug",
]
