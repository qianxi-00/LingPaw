"""Centralized configuration for LingPaw Brain."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT: Path = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE: Path = REPO_ROOT / ".env"


class LingPawSettings(BaseSettings):
    """Application settings loaded from repo-root `.env` and process environment."""

    model_config = SettingsConfigDict(
        env_file=DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # MuMu Emulator 12
    mumu_install_dir: Path = Field(default=Path(r"D:\MuMu"))
    mumu_ipc_dll_path: Path | None = None
    mumu_instance_index: int = Field(default=0, ge=0)
    mumu_adb_addr: str = "127.0.0.1:16384"
    mumu_adb_path: Path | None = None

    # LLM Gateway
    llm_base_url: str = ""
    llm_api_key: SecretStr | None = None
    fast_model: str = "deepseek-v4.1-flash"
    deep_model: str = "deepseek-v4.1-flash"
    llm_timeout_seconds: float = Field(default=30.0, gt=0)

    # Optional Vision / OCR
    vision_fallback_base_url: str = ""
    vision_fallback_api_key: SecretStr | None = None
    vision_fallback_model: str = ""
    paddle_ocr_api_token: SecretStr | None = None

    # Logging / Capture / Runs
    lingpaw_log_level: str = "INFO"
    lingpaw_captures_dir: Path = Field(default=Path("captures/m0a"))
    lingpaw_runs_dir: Path = Field(default=Path("runs"))

    # Brain Loopback WebSocket Server (M1)
    brain_host: str = "127.0.0.1"
    brain_port: int = Field(default=8765, ge=1, le=65535)
    lingpaw_owner_token: SecretStr | None = None

    @field_validator(
        "mumu_ipc_dll_path",
        "mumu_adb_path",
        "llm_api_key",
        "vision_fallback_api_key",
        "paddle_ocr_api_token",
        "lingpaw_owner_token",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("lingpaw_log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        return value.strip().upper() or "INFO"

    def secret_values(self) -> list[str]:
        """Return non-empty raw secret strings sorted longest-first for redaction."""
        candidates = (
            self.llm_api_key,
            self.vision_fallback_api_key,
            self.paddle_ocr_api_token,
            self.lingpaw_owner_token,
        )
        raw = {
            secret.get_secret_value()
            for secret in candidates
            if secret is not None and secret.get_secret_value().strip()
        }
        return sorted(raw, key=len, reverse=True)

    def resolved_captures_dir(self) -> Path:
        """Resolve captures directory relative to repository root when not absolute."""
        if self.lingpaw_captures_dir.is_absolute():
            return self.lingpaw_captures_dir
        return (REPO_ROOT / self.lingpaw_captures_dir).resolve()

    def resolved_runs_dir(self) -> Path:
        """Resolve runs directory relative to repository root when not absolute."""
        if self.lingpaw_runs_dir.is_absolute():
            return self.lingpaw_runs_dir
        return (REPO_ROOT / self.lingpaw_runs_dir).resolve()


@lru_cache(maxsize=1)
def get_settings() -> LingPawSettings:
    """Return cached application settings."""
    return LingPawSettings()
