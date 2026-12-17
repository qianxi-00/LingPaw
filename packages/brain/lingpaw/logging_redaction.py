"""Global secret redaction filter and logging configuration."""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Iterable

from lingpaw.config import LingPawSettings, get_settings

REDACTED = "[REDACTED]"

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._\-~+/=]{4,})")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_KEY_VALUE_RE = re.compile(
    r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|paddle_ocr_api_token)"
    r"[\"']?\s*[:=]\s*[\"']?)([^\"'\s,&;}\]]+)([\"']?)"
)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask configured secret literals and common API key/bearer patterns."""
    result = text
    unique_secrets = sorted(
        {s for s in secrets if s and s.strip()},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        if secret in result:
            result = result.replace(secret, REDACTED)

    result = _BEARER_RE.sub(rf"\1{REDACTED}", result)
    result = _SK_TOKEN_RE.sub(REDACTED, result)
    result = _KEY_VALUE_RE.sub(rf"\1{REDACTED}\3", result)
    return result


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs secrets from messages, args, tracebacks, and stack info."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(
            sorted({s for s in secrets if s and s.strip()}, key=len, reverse=True)
        )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered, self._secrets)
        record.args = None

        if record.exc_text:
            record.exc_text = redact_text(record.exc_text, self._secrets)
        elif record.exc_info:
            exc_type, exc_value, exc_tb = record.exc_info
            if exc_type is not None:
                formatted = "".join(
                    traceback.format_exception(exc_type, exc_value, exc_tb)
                ).rstrip("\n")
                record.exc_text = redact_text(formatted, self._secrets)
            record.exc_info = None

        if record.stack_info:
            record.stack_info = redact_text(record.stack_info, self._secrets)

        return True


def _replace_filter(target: logging.Filterer, redactor: SecretRedactingFilter) -> None:
    for existing in list(target.filters):
        if isinstance(existing, SecretRedactingFilter):
            target.removeFilter(existing)
    target.addFilter(redactor)


def configure_logging(
    settings: LingPawSettings | None = None,
    *,
    level: str | int | None = None,
) -> SecretRedactingFilter:
    """Configure root logging with global secret redaction on root and all handlers."""
    resolved = settings if settings is not None else get_settings()
    effective_level = level if level is not None else resolved.lingpaw_log_level
    redactor = SecretRedactingFilter(resolved.secret_values())

    root = logging.getLogger()
    root.setLevel(effective_level)
    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        root.addHandler(stream_handler)

    _replace_filter(root, redactor)
    for handler in root.handlers:
        _replace_filter(handler, redactor)

    return redactor
