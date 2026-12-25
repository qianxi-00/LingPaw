"""Tiered capture policy, stabilized snapshots, and universal visual grounding."""

from .hot_frame_ring import (
    DirtyWindowChangeGate,
    EmbodimentLevel,
    HotFrameEntry,
    HotFrameRing,
    cadence_fps,
)
from .scene_grounding import (
    DetectedGrid,
    GridLatticeDetector,
    LocalOcrBridge,
    MarkKind,
    OcrMode,
    RawOcrBox,
    SceneGrounder,
    ScenePerceptionPacket,
    StripAndControlDetector,
    VisualMark,
    annotate_som_frame,
    compute_scene_hash,
    grid_coord_name,
    render_som_frame,
)

__all__ = [
    "DetectedGrid",
    "DirtyWindowChangeGate",
    "EmbodimentLevel",
    "GridLatticeDetector",
    "HotFrameEntry",
    "HotFrameRing",
    "LocalOcrBridge",
    "MarkKind",
    "OcrMode",
    "RawOcrBox",
    "SceneGrounder",
    "ScenePerceptionPacket",
    "StripAndControlDetector",
    "VisualMark",
    "annotate_som_frame",
    "cadence_fps",
    "compute_scene_hash",
    "grid_coord_name",
    "render_som_frame",
]
