# Compatibility shim — canonical implementation lives in lingpaw.drivers.mumu_probe
import sys
from typing import TYPE_CHECKING

from lingpaw.drivers import mumu_probe as _impl

if TYPE_CHECKING:
    READONLY_SYMBOLS = _impl.READONLY_SYMBOLS
    RECOMMENDED_SCENES = _impl.RECOMMENDED_SCENES
    PeExportReport = _impl.PeExportReport
    TimingStats = _impl.TimingStats
    AdbOrientationReport = _impl.AdbOrientationReport
    BenchmarkReport = _impl.BenchmarkReport
    SampleMetadata = _impl.SampleMetadata
    discover_mumu_ipc_dll = _impl.discover_mumu_ipc_dll
    discover_adb_path = _impl.discover_adb_path
    inspect_pe_exports = _impl.inspect_pe_exports
    rgba_to_bgr_flipped = _impl.rgba_to_bgr_flipped
    is_blank_frame = _impl.is_blank_frame
    compute_timing_stats = _impl.compute_timing_stats
    compute_orientation_maes = _impl.compute_orientation_maes
    sanitize_slug = _impl.sanitize_slug
    MuMuReadOnlyClient = _impl.MuMuReadOnlyClient
    verify_orientation_with_adb = _impl.verify_orientation_with_adb
    benchmark_capture = _impl.benchmark_capture
    capture_scene_sample = _impl.capture_scene_sample
    run_sample_loop = _impl.run_sample_loop
    main = _impl.main
    __all__ = _impl.__all__

if __name__ == "__main__":
    sys.exit(_impl.main())

sys.modules[__name__] = _impl
