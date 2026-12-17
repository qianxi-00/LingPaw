"""Offline tests for centralized settings and global secret redaction."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest

from lingpaw.config import DEFAULT_ENV_FILE, REPO_ROOT, LingPawSettings, get_settings
from lingpaw.logging_redaction import (
    REDACTED,
    SecretRedactingFilter,
    configure_logging,
    redact_text,
)


def test_default_env_file_points_to_repo_root() -> None:
    assert DEFAULT_ENV_FILE == REPO_ROOT / ".env"
    assert (REPO_ROOT / ".env.example").is_file()


def test_settings_loads_from_env_file_and_coerces_empty_optionals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "MUMU_IPC_DLL_PATH",
        "MUMU_ADB_PATH",
        "LLM_API_KEY",
        "VISION_FALLBACK_API_KEY",
        "PADDLE_OCR_API_TOKEN",
        "LLM_BASE_URL",
        "LINGPAW_LOG_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "MUMU_INSTALL_DIR=D:\\MuMu",
                "MUMU_IPC_DLL_PATH=",
                "MUMU_ADB_PATH=   ",
                "LLM_BASE_URL=https://gateway.example.invalid/v1",
                "LLM_API_KEY=my-super-secret-gateway-key",
                "VISION_FALLBACK_API_KEY=",
                "PADDLE_OCR_API_TOKEN=ocr-tok-9876543210",
                "LINGPAW_LOG_LEVEL=debug",
                "LINGPAW_CAPTURES_DIR=captures/m0a",
            ]
        ),
        encoding="utf-8",
    )

    settings = LingPawSettings(_env_file=env_file)
    assert settings.mumu_ipc_dll_path is None
    assert settings.mumu_adb_path is None
    assert settings.vision_fallback_api_key is None
    assert settings.lingpaw_log_level == "DEBUG"
    assert settings.resolved_captures_dir() == (REPO_ROOT / "captures/m0a").resolve()

    assert settings.llm_api_key is not None
    assert "my-super-secret-gateway-key" not in repr(settings.llm_api_key)
    assert "my-super-secret-gateway-key" not in str(settings)
    assert settings.secret_values() == [
        "my-super-secret-gateway-key",
        "ocr-tok-9876543210",
    ]


def test_get_settings_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAST_MODEL", "custom-fast-model")
    get_settings.cache_clear()
    try:
        s1 = get_settings()
        s2 = get_settings()
        assert s1 is s2
        assert s1.fast_model == "custom-fast-model"
    finally:
        get_settings.cache_clear()


def test_redact_text_masks_configured_secrets_and_patterns() -> None:
    raw = (
        "cfg=customSecretValue123 "
        "Authorization: Bearer tok_live_abc123XYZ "
        "openai=sk-proj1234567890abcdef "
        "url=https://example.invalid?api_key=leak999&ok=1 "
        'json={"paddle_ocr_api_token": "paddle_secret_val"}'
    )
    redacted = redact_text(raw, secrets=["customSecretValue123"])

    for leaked in (
        "customSecretValue123",
        "tok_live_abc123XYZ",
        "sk-proj1234567890abcdef",
        "leak999",
        "paddle_secret_val",
    ):
        assert leaked not in redacted

    assert f"Bearer {REDACTED}" in redacted
    assert "ok=1" in redacted


def test_logging_filter_redacts_messages_args_and_tracebacks() -> None:
    secret = "ultra_secret_token_xyz"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_filters = list(root.filters)
    old_level = root.level

    try:
        root.handlers = [handler]
        root.filters = []
        settings = LingPawSettings(
            _env_file=None,
            llm_api_key=secret,  # type: ignore[arg-type]
            lingpaw_log_level="DEBUG",
        )
        redactor = configure_logging(settings)
        assert isinstance(redactor, SecretRedactingFilter)

        child = logging.getLogger("lingpaw.test.child")
        child.info("direct=%s count=%d", secret, 7)
        child.info("Authorization: Bearer %s", "dynamic_bearer_9999")
        child.warning("pattern sk-abcdefghijklmnop leaked")

        try:
            raise RuntimeError(f"gateway failed with key={secret} api_key=inline_key_777")
        except RuntimeError:
            child.exception("request error")

        output = stream.getvalue()
        assert secret not in output
        assert "dynamic_bearer_9999" not in output
        assert "sk-abcdefghijklmnop" not in output
        assert "inline_key_777" not in output
        assert "count=7" in output
        assert "RuntimeError:" in output
        assert REDACTED in output
    finally:
        root.handlers = old_handlers
        root.filters = old_filters
        root.setLevel(old_level)
