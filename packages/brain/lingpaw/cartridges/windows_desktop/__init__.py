"""Windows Desktop cartridge package."""

from .capture import (
    CaptureBackend,
    DesktopWindowCapturer,
    GdiSurfaceOps,
    PrintWindowOutcome,
    Win32CaptureBackend,
    Win32GdiSurfaceOps,
    capture_print_window_gdi,
    capture_screen_crop_gdi,
    compute_roi_mae,
    norm_to_physical_xy,
)
from .cartridge import WindowsDesktopCartridge
from .models import (
    CaptureFrame,
    CapturePath,
    ClientRect,
    DesktopActionOutcome,
    NormBox,
    NormPoint,
    UiaActionResult,
    UiaControl,
    UiaQueryResult,
    WindowGeometry,
)
from .pointer_fallback import (
    DualTierEffectExecutor,
    PhysicalInputDriver,
    Win32SendInputDriver,
    run_with_physical_lease,
)
from .safety_rules import SENSITIVE_LABEL_PATTERN, DesktopSafetyGuard
from .uia_subprocess import (
    ManagedWorkerProcess,
    UiaSubprocessClient,
    spawn_job_bound_worker,
)

__all__ = [
    "CaptureBackend",
    "CaptureFrame",
    "CapturePath",
    "ClientRect",
    "DesktopActionOutcome",
    "DesktopSafetyGuard",
    "DesktopWindowCapturer",
    "DualTierEffectExecutor",
    "GdiSurfaceOps",
    "ManagedWorkerProcess",
    "NormBox",
    "NormPoint",
    "PhysicalInputDriver",
    "PrintWindowOutcome",
    "SENSITIVE_LABEL_PATTERN",
    "UiaActionResult",
    "UiaControl",
    "UiaQueryResult",
    "UiaSubprocessClient",
    "Win32CaptureBackend",
    "Win32GdiSurfaceOps",
    "Win32SendInputDriver",
    "WindowGeometry",
    "WindowsDesktopCartridge",
    "capture_print_window_gdi",
    "capture_screen_crop_gdi",
    "compute_roi_mae",
    "norm_to_physical_xy",
    "run_with_physical_lease",
    "spawn_job_bound_worker",
]
