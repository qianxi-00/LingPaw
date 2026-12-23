"""Centralized configuration for LingPaw Brain."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT: Path = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE: Path = REPO_ROOT / ".env"
DEFAULT_QWEN_REALTIME_WSS_TEMPLATE: str = (
    "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={session_model}"
)
DEFAULT_QWEN_LIVE_WSS_TEMPLATE: str = (
    "wss://{workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model={service_model}"
)
QWEN_AUDIO_LIVE_SERVICE_MODEL: str = "qwen-audio-3.1-live"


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

    # Voice / Qwen-Audio-Live (v3)
    dashscope_api_key: SecretStr | None = None
    dashscope_workspace_id: str | None = None
    qwen_audio_wss_url: str | None = None
    qwen_audio_model: str = "qwen-audio-3.1-realtime-flash"
    voice_enabled: bool = False

    # ACP & Desktop Runtime Defaults (v3)
    acp_default_agent: str = "codex"
    desktop_default_takeover_mode: Literal["manual", "strict"] = "manual"

    @field_validator(
        "mumu_ipc_dll_path",
        "mumu_adb_path",
        "llm_api_key",
        "vision_fallback_api_key",
        "paddle_ocr_api_token",
        "lingpaw_owner_token",
        "dashscope_api_key",
        "dashscope_workspace_id",
        "qwen_audio_wss_url",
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
            self.dashscope_api_key,
        )
        raw = {
            secret.get_secret_value()
            for secret in candidates
            if secret is not None and secret.get_secret_value().strip()
        }
        return sorted(raw, key=len, reverse=True)

    def all_secrets(self) -> list[str]:
        """Return all configured raw secret strings sorted longest-first for redaction."""
        return self.secret_values()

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

    def resolved_qwen_audio_wss_url(self) -> str:
        """Resolve Qwen Audio WSS endpoint; defaults to single-key /api-ws/v1/realtime."""
        template = (self.qwen_audio_wss_url or "").strip()
        workspace_id = (self.dashscope_workspace_id or "").strip()
        if not template:
            template = (
                DEFAULT_QWEN_LIVE_WSS_TEMPLATE
                if workspace_id
                else DEFAULT_QWEN_REALTIME_WSS_TEMPLATE
            )
        if "{workspace_id}" in template and not workspace_id:
            raise ValueError("DASHSCOPE_WORKSPACE_ID is required for workspace-scoped WSS URL")
        default_model = (
            self.qwen_audio_model
            if "/realtime" in template
            else QWEN_AUDIO_LIVE_SERVICE_MODEL
        )
        return template.format(
            workspace_id=workspace_id,
            model=default_model,
            service_model=QWEN_AUDIO_LIVE_SERVICE_MODEL,
            session_model=self.qwen_audio_model,
        )


@lru_cache(maxsize=1)
def get_settings() -> LingPawSettings:
    """Return cached application settings."""
    return LingPawSettings()
