"""Centralized configuration for LingPaw Brain."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT: Path = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE: Path = REPO_ROOT / ".env"
ALLOWED_AGENT_MODELS: Final[tuple[str, ...]] = (
    "auto/kimi-k3.2-flash",
    "auto/deepseek-v4.1-flash",
)
AgentReasoningEffort = Literal["none", "low", "medium", "high"]
AgentOcrMode = Literal["roi", "full"]
DEFAULT_AGENT_REASONING_EFFORT_BY_MODEL: Final[dict[str, AgentReasoningEffort]] = {
    "auto/kimi-k3.2-flash": "low",
    "auto/deepseek-v4.1-flash": "none",
}


def default_reasoning_effort_for_model(model: str) -> AgentReasoningEffort:
    """Return data-driven default reasoning effort (deepseek -> none, kimi -> low)."""
    normalized = model.strip().lower()
    if normalized in DEFAULT_AGENT_REASONING_EFFORT_BY_MODEL:
        return DEFAULT_AGENT_REASONING_EFFORT_BY_MODEL[normalized]
    if "deepseek" in normalized:
        return "none"
    if "kimi" in normalized:
        return "low"
    return "medium"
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
        populate_by_name=True,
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

    # Unified General Agent, Layered Memory & Neuro-Symbolic Runtime (v4.1)
    agent_model: str = Field(
        default="auto/kimi-k3.2-flash",
        validation_alias=AliasChoices("AGENT_MODEL", "DESKTOP_ACTOR_MODEL"),
    )
    allow_custom_agent_model: bool = False
    agent_reasoning_effort: AgentReasoningEffort = "low"
    agent_max_tokens: int = Field(default=4096, ge=512, le=16384)
    agent_llm_timeout_s: float = Field(default=45.0, gt=0)
    agent_inner_loop_budget_s: float = Field(default=60.0, gt=0)
    agent_visual_history_frames: int = Field(default=1, ge=1, le=4)
    agent_ponder_model: str = "auto/kimi-k3.2-flash"
    agent_ponder_effort: AgentReasoningEffort = "medium"
    agent_enable_grounding: bool = True
    agent_enable_ocr: bool = True
    agent_ocr_mode: AgentOcrMode = "roi"
    agent_enable_skill_sandbox: bool = True
    agent_enable_idle_ponder: bool = False
    agent_enable_deep_turn_escalation: bool = False
    agent_memory_dir: Path = Field(
        default_factory=lambda: Path.home() / ".lingpaw" / "memory",
        validation_alias=AliasChoices("LINGPAW_MEMORY_DIR", "AGENT_MEMORY_DIR"),
    )
    search_mcp_command: str = ""
    any_search_base_url: str = ""
    any_search_api_key: SecretStr | None = None
    escape_hotkey: str = "Ctrl+F12"

    # ACP & Desktop Runtime Defaults (v3; desktop_advisor_* deprecated in v4.0)
    acp_default_agent: str = "codex"
    desktop_default_takeover_mode: Literal["manual", "strict"] = "manual"
    # Deprecated in v4.0: superseded by `agent_model` (kept for backward .env/probe compat).
    desktop_actor_model: str = "auto/kimi-k3.2-flash"
    # Deprecated in v4.0: AsyncStrategicAdvisor retired from main loop (kept for .env compat).
    desktop_advisor_model: str = "auto/kimi-k3.2-flash"
    # Deprecated in v4.0: AsyncStrategicAdvisor retired from main loop (kept for .env compat).
    desktop_advisor_effort: Literal["adaptive", "high", "medium", "off"] = "adaptive"
    desktop_canvas_size: Literal[1000, 1280] = 1280
    desktop_pad_to_square: bool = False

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
        "any_search_api_key",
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

    @model_validator(mode="after")
    def _validate_agent_settings(self) -> LingPawSettings:
        cleaned_model = self.agent_model.strip()
        if not cleaned_model:
            raise ValueError("agent_model must not be empty")
        self.agent_model = cleaned_model
        if not self.allow_custom_agent_model and cleaned_model not in ALLOWED_AGENT_MODELS:
            raise ValueError(
                f"agent_model {cleaned_model!r} is not in ALLOWED_AGENT_MODELS "
                f"{ALLOWED_AGENT_MODELS}; set ALLOW_CUSTOM_AGENT_MODEL=true to opt in"
            )
        if "agent_reasoning_effort" not in self.model_fields_set:
            self.agent_reasoning_effort = default_reasoning_effort_for_model(cleaned_model)
        cleaned_ponder_model = self.agent_ponder_model.strip()
        if not cleaned_ponder_model:
            raise ValueError("agent_ponder_model must not be empty")
        self.agent_ponder_model = cleaned_ponder_model
        if (
            not self.allow_custom_agent_model
            and cleaned_ponder_model not in ALLOWED_AGENT_MODELS
        ):
            raise ValueError(
                f"agent_ponder_model {cleaned_ponder_model!r} is not in ALLOWED_AGENT_MODELS "
                f"{ALLOWED_AGENT_MODELS}; set ALLOW_CUSTOM_AGENT_MODEL=true to opt in"
            )
        cleaned_hotkey = self.escape_hotkey.strip()
        if not cleaned_hotkey:
            raise ValueError("escape_hotkey must not be empty")
        self.escape_hotkey = cleaned_hotkey
        return self

    def secret_values(self) -> list[str]:
        """Return non-empty raw secret strings sorted longest-first for redaction."""
        candidates = (
            self.llm_api_key,
            self.vision_fallback_api_key,
            self.paddle_ocr_api_token,
            self.lingpaw_owner_token,
            self.dashscope_api_key,
            self.any_search_api_key,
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

    def resolved_agent_memory_dir(self) -> Path:
        """Return expanded absolute path for the local layered companion memory directory."""
        return self.agent_memory_dir.expanduser().resolve()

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
