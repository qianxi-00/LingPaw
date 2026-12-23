"""Background coding tasks with native ACP confirmation or a read-only CLI."""

from .acp_bridge import AcpStdioBridge, CliReadOnlyFallbackBridge, CodingAgentBridge
from .cartridge import AcpCodingCartridge
from .job_object import Win32JobObject
from .models import (
    SUPPORTED_ACP_PROTOCOL_VERSIONS,
    AcpCapabilities,
    AcpInitializeResult,
    AcpTaskRecord,
    AcpTaskStatus,
    PermissionActionKind,
    PermissionOutcome,
    PermissionRequest,
)
from .permission_gate import AcpPermissionGate

__all__ = [
    "SUPPORTED_ACP_PROTOCOL_VERSIONS",
    "AcpCapabilities",
    "AcpCodingCartridge",
    "AcpInitializeResult",
    "AcpPermissionGate",
    "AcpStdioBridge",
    "AcpTaskRecord",
    "AcpTaskStatus",
    "CliReadOnlyFallbackBridge",
    "CodingAgentBridge",
    "PermissionActionKind",
    "PermissionOutcome",
    "PermissionRequest",
    "Win32JobObject",
]
