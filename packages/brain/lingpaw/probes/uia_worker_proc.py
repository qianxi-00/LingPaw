"""Standalone MTA COM UIA worker subprocess (plan §4.3, §5 Wave 0.5A, R-V3-03).

Run as ``python -m lingpaw.probes.uia_worker_proc``. The host process
(:mod:`lingpaw.probes.uia_probe`) owns lifecycle, Job Object binding and
timeouts; this process only walks the ``ControlView`` tree of a target window
and returns JSON-primitive control descriptors normalized to ``0..1000`` against
the window's physical ``ClientRect``.

Wire protocol (newline-delimited JSON, ASCII-safe):

* startup: ``{"ready": true, "pid": ..., "com": "MTA", "dpi": ..., "uia": ...}``
* request: ``{"req_id": int, "hwnd": int, "max_depth": 4, "max_controls": 40,
  "simulate_hang_ms": 0}``
* response: ``{"req_id": ..., "ok": true, "controls": [...], "client_rect": [...],
  "max_depth": ..., "max_controls": ..., "elapsed_ms": ...}`` or
  ``{"req_id": ..., "ok": false, "error": "...", ...}``

``simulate_hang_ms`` is a deterministic test hook: the worker sleeps before
servicing the request so offline tests can exercise the host's 250 ms soft
timeout and 600 ms hard-kill/respawn paths without a hung UIA provider.
"""

from __future__ import annotations

import ctypes
import importlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from ctypes import wintypes
from functools import lru_cache
from typing import Any, Protocol

MAX_DEPTH_LIMIT = 4
MAX_CONTROLS_LIMIT = 40
DEFAULT_MAX_DEPTH = 4
DEFAULT_MAX_CONTROLS = 40
MAX_VISITED_NODES = 500

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
ERROR_ACCESS_DENIED = 5

# UIA property IDs (UIAutomationClient.h)
UIA_BOUNDING_RECTANGLE_PROPERTY_ID = 30001
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_AUTOMATION_ID_PROPERTY_ID = 30011
UIA_IS_PASSWORD_PROPERTY_ID = 30019
UIA_IS_OFFSCREEN_PROPERTY_ID = 30022

# Pattern availability property IDs -> short pattern names.
PATTERN_PROPERTY_IDS: tuple[tuple[int, str], ...] = (
    (30031, "Invoke"),
    (30043, "Value"),
    (30041, "Toggle"),
    (30028, "ExpandCollapse"),
    (30036, "SelectionItem"),
    (30033, "RangeValue"),
    (30034, "Scroll"),
    (30035, "ScrollItem"),
    (30037, "Selection"),
    (30040, "Text"),
    (30042, "Transform"),
)

CACHE_PROPERTY_IDS: tuple[int, ...] = (
    UIA_CONTROL_TYPE_PROPERTY_ID,
    UIA_NAME_PROPERTY_ID,
    UIA_AUTOMATION_ID_PROPERTY_ID,
    UIA_BOUNDING_RECTANGLE_PROPERTY_ID,
    UIA_IS_OFFSCREEN_PROPERTY_ID,
    UIA_IS_PASSWORD_PROPERTY_ID,
    *(property_id for property_id, _ in PATTERN_PROPERTY_IDS),
)

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

INTERACTIVE_CONTROL_TYPES: frozenset[int] = frozenset(
    {
        50000,  # Button
        50002,  # CheckBox
        50003,  # ComboBox
        50004,  # Edit
        50005,  # Hyperlink
        50007,  # ListItem
        50011,  # MenuItem
        50013,  # RadioButton
        50014,  # ScrollBar
        50015,  # Slider
        50016,  # Spinner
        50019,  # TabItem
        50024,  # TreeItem
        50027,  # Thumb
        50029,  # DataItem
        50031,  # SplitButton
        50035,  # HeaderItem
    }
)


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def clamp_limits(max_depth: Any, max_controls: Any) -> tuple[int, int]:
    """Clamp UIA traversal limits to the plan's hard caps (depth <= 4, controls <= 40)."""
    depth = _coerce_int(max_depth, DEFAULT_MAX_DEPTH)
    controls = _coerce_int(max_controls, DEFAULT_MAX_CONTROLS)
    return max(0, min(depth, MAX_DEPTH_LIMIT)), max(1, min(controls, MAX_CONTROLS_LIMIT))


def _clamp_norm(value: float) -> int:
    return max(0, min(1000, int(round(value))))


def normalize_box(
    box: tuple[int, int, int, int],
    client_rect: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    """Normalize a screen-space ``(left, top, right, bottom)`` box to 0..1000.

    Returns ``None`` for zero-area boxes or boxes that do not intersect the
    target window's physical client rect.
    """
    client_left, client_top, client_right, client_bottom = client_rect
    client_width = client_right - client_left
    client_height = client_bottom - client_top
    if client_width <= 0 or client_height <= 0:
        return None
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return None
    if right <= client_left or left >= client_right:
        return None
    if bottom <= client_top or top >= client_bottom:
        return None
    return (
        _clamp_norm((left - client_left) / client_width * 1000.0),
        _clamp_norm((top - client_top) / client_height * 1000.0),
        _clamp_norm((right - client_left) / client_width * 1000.0),
        _clamp_norm((bottom - client_top) / client_height * 1000.0),
    )


def normalize_point(
    box: tuple[int, int, int, int],
    client_rect: tuple[int, int, int, int],
) -> tuple[int, int] | None:
    """Normalize the center of a screen-space box to 0..1000 against the client rect."""
    client_left, client_top, client_right, client_bottom = client_rect
    client_width = client_right - client_left
    client_height = client_bottom - client_top
    if client_width <= 0 or client_height <= 0:
        return None
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return None
    center_x = (left + right) / 2.0
    center_y = (top + bottom) / 2.0
    return (
        _clamp_norm((center_x - client_left) / client_width * 1000.0),
        _clamp_norm((center_y - client_top) / client_height * 1000.0),
    )


def build_control_dict(
    *,
    aid: str,
    name: str,
    control_type: int,
    box: tuple[int, int, int, int],
    patterns: Sequence[str],
    is_password: bool,
    client_rect: tuple[int, int, int, int],
) -> dict[str, Any] | None:
    """Build the JSON-primitive control descriptor required by the plan (§4.3)."""
    norm_box = normalize_box(box, client_rect)
    norm_xy = normalize_point(box, client_rect)
    if norm_box is None or norm_xy is None:
        return None
    return {
        "aid": str(aid),
        "name": str(name),
        "role": CONTROL_TYPE_NAMES.get(control_type, f"ControlType_{control_type}"),
        "norm_xy": [norm_xy[0], norm_xy[1]],
        "norm_box": [norm_box[0], norm_box[1], norm_box[2], norm_box[3]],
        "patterns": list(patterns),
        "is_password": bool(is_password),
    }


class ElementAdapter(Protocol):
    """Decouples the ControlView traversal from comtypes so it is unit-testable."""

    def children(self, element: Any) -> list[Any]: ...

    def control_type(self, element: Any) -> int: ...

    def name(self, element: Any) -> str: ...

    def automation_id(self, element: Any) -> str: ...

    def bounding_rect(self, element: Any) -> tuple[int, int, int, int]: ...

    def is_offscreen(self, element: Any) -> bool: ...

    def is_password(self, element: Any) -> bool: ...

    def patterns(self, element: Any) -> list[str]: ...


def collect_controls(
    root: Any,
    adapter: ElementAdapter,
    client_rect: tuple[int, int, int, int],
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_controls: int = DEFAULT_MAX_CONTROLS,
) -> list[dict[str, Any]]:
    """DFS pre-order walk of interactive, visible, non-zero-size ControlView nodes."""
    depth_limit, controls_limit = clamp_limits(max_depth, max_controls)
    controls: list[dict[str, Any]] = []
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack and len(controls) < controls_limit and visited < MAX_VISITED_NODES:
        element, depth = stack.pop()
        visited += 1
        if depth > 0:
            try:
                if adapter.is_offscreen(element):
                    continue
                control_type = adapter.control_type(element)
            except Exception:
                continue
            if control_type in INTERACTIVE_CONTROL_TYPES:
                try:
                    box = adapter.bounding_rect(element)
                    if box[2] > box[0] and box[3] > box[1]:
                        item = build_control_dict(
                            aid=adapter.automation_id(element),
                            name=adapter.name(element),
                            control_type=control_type,
                            box=box,
                            patterns=adapter.patterns(element),
                            is_password=adapter.is_password(element),
                            client_rect=client_rect,
                        )
                        if item is not None:
                            controls.append(item)
                except Exception:
                    pass
        if depth < depth_limit:
            try:
                kids = adapter.children(element)
            except Exception:
                kids = []
            for kid in reversed(kids):
                stack.append((kid, depth + 1))
    return controls


@lru_cache(maxsize=1)
def _user32() -> Any:
    if sys.platform != "win32":
        return None
    dll: Any = ctypes.WinDLL("user32", use_last_error=True)
    dll.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    dll.GetClientRect.restype = wintypes.BOOL
    dll.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    dll.ClientToScreen.restype = wintypes.BOOL
    return dll


def get_client_rect_screen(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return the target window's client area as physical screen coordinates."""
    if hwnd <= 0:
        return None
    user32 = _user32()
    if user32 is None:
        return None
    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    origin = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return None
    left = int(origin.x)
    top = int(origin.y)
    return (left, top, left + int(rect.right), top + int(rect.bottom))


def get_effective_dpi_awareness(user32: Any) -> dict[str, Any]:
    info: dict[str, Any] = {
        "context": "unknown",
        "awareness": "unknown",
        "awareness_code": None,
        "per_monitor_v2": False,
    }
    try:
        user32.GetThreadDpiAwarenessContext.argtypes = []
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        user32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.AreDpiAwarenessContextsEqual.restype = wintypes.BOOL
        context = user32.GetThreadDpiAwarenessContext()
        if not context:
            raise OSError("GetThreadDpiAwarenessContext returned NULL")
        awareness_code = int(user32.GetAwarenessFromDpiAwarenessContext(context))
        awareness_name = {0: "unaware", 1: "system_aware", 2: "per_monitor_aware"}.get(
            awareness_code, f"unknown_{awareness_code}"
        )
        per_monitor_v2 = bool(
            user32.AreDpiAwarenessContextsEqual(
                context, ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
            )
        )
        info["awareness"] = awareness_name
        info["awareness_code"] = awareness_code
        info["per_monitor_v2"] = per_monitor_v2
        info["context"] = "per_monitor_aware_v2" if per_monitor_v2 else awareness_name
    except (AttributeError, OSError) as exc:
        info["error"] = str(exc)
    return info


def enable_dpi_awareness(user32: Any = None) -> dict[str, Any]:
    """Request per-monitor V2 and independently verify the calling thread's context."""
    if user32 is None:
        user32 = _user32()
    info: dict[str, Any] = {
        "requested": "per_monitor_aware_v2",
        "status": "unknown",
        "set_ok": False,
        "winerror": None,
    }
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        ok = user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        )
        if ok:
            info["set_ok"] = True
            info["status"] = "set_per_monitor_v2"
        else:
            error = int(ctypes.get_last_error())
            info["winerror"] = error
            info["status"] = "already_set" if error == ERROR_ACCESS_DENIED else "failed"
    except (AttributeError, OSError) as exc:
        info["status"] = "failed"
        info["error"] = str(exc)
    info["current"] = get_effective_dpi_awareness(user32)
    info["per_monitor_v2"] = info["current"]["per_monitor_v2"]
    if not info["per_monitor_v2"]:
        info["warning"] = "Effective thread DPI context is not per_monitor_aware_v2"
    return info


class _ComtypesAdapter:
    """ElementAdapter backed by an ``IUIAutomationTreeWalker`` + cache request."""

    def __init__(self, walker: Any, cache: Any) -> None:
        self._walker = walker
        self._cache = cache

    def children(self, element: Any) -> list[Any]:
        out: list[Any] = []
        try:
            child = self._walker.GetFirstChildElementBuildCache(element, self._cache)
        except Exception:
            return out
        while child:
            out.append(child)
            try:
                child = self._walker.GetNextSiblingElementBuildCache(child, self._cache)
            except Exception:
                break
        return out

    def control_type(self, element: Any) -> int:
        return int(element.CurrentControlType)

    def name(self, element: Any) -> str:
        value = element.CurrentName
        return str(value) if value is not None else ""

    def automation_id(self, element: Any) -> str:
        value = element.CurrentAutomationId
        return str(value) if value is not None else ""

    def bounding_rect(self, element: Any) -> tuple[int, int, int, int]:
        rect = element.CurrentBoundingRectangle
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def is_offscreen(self, element: Any) -> bool:
        return bool(element.CurrentIsOffscreen)

    def is_password(self, element: Any) -> bool:
        return bool(element.CurrentIsPassword)

    def patterns(self, element: Any) -> list[str]:
        found: list[str] = []
        for property_id, pattern_name in PATTERN_PROPERTY_IDS:
            try:
                if element.GetCachedPropertyValue(property_id):
                    found.append(pattern_name)
            except Exception:
                continue
        return found


@lru_cache(maxsize=1)
def _ole32() -> Any:
    if sys.platform != "win32":
        return None
    dll: Any = ctypes.WinDLL("ole32", use_last_error=True)
    dll.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    dll.CoInitializeEx.restype = ctypes.c_long
    dll.CoUninitialize.argtypes = []
    dll.CoUninitialize.restype = None
    dll.CoGetApartmentType.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    dll.CoGetApartmentType.restype = ctypes.c_long
    return dll


def co_initialize_mta() -> None:
    """Explicitly enter the multithreaded COM apartment (``CoInitializeEx(None, 0x0)``)."""
    ole32 = _ole32()
    if ole32 is None:
        return
    result = int(ole32.CoInitializeEx(None, 0))
    if result not in (0, 1):  # S_OK / S_FALSE (already initialized)
        raise OSError(f"CoInitializeEx(None, 0x0) failed: 0x{result & 0xFFFFFFFF:08X}")


def co_uninitialize() -> None:
    ole32 = _ole32()
    if ole32 is not None:
        ole32.CoUninitialize()


def current_apartment_type() -> str:
    """Report the COM apartment actually entered by the calling thread."""
    ole32 = _ole32()
    if ole32 is None:
        return "non_windows"
    apartment = ctypes.c_int(-1)
    qualifier = ctypes.c_int(-1)
    try:
        result = int(ole32.CoGetApartmentType(ctypes.byref(apartment), ctypes.byref(qualifier)))
    except (AttributeError, OSError) as exc:
        return f"unknown:{exc}"
    if result != 0:
        return f"error:0x{result & 0xFFFFFFFF:08X}"
    return {0: "STA", 1: "MTA", 2: "NA", 3: "MA"}.get(apartment.value, f"unknown_{apartment.value}")


def _create_uia() -> tuple[Any, Any]:
    """Initialize MTA COM and return ``(comtypes_module, IUIAutomation)``."""
    sys.coinit_flags = 0  # type: ignore[attr-defined]  # force comtypes auto-init to MTA
    co_initialize_mta()
    import comtypes
    import comtypes.client

    try:
        uia_module: Any = importlib.import_module("comtypes.gen.UIAutomationClient")
    except ImportError:
        uia_module = comtypes.client.GetModule("UIAutomationCore.dll")
    uia: Any = comtypes.client.CreateObject(
        uia_module.CUIAutomation,
        interface=uia_module.IUIAutomation,
    )
    return comtypes, uia


def _build_cache_request(uia: Any) -> Any:
    cache = uia.CreateCacheRequest()
    cache.TreeScope = 1  # TreeScope_Element
    cache.AutomationElementMode = 1  # AutomationElementMode_Full (needed for traversal)
    for property_id in CACHE_PROPERTY_IDS:
        cache.AddProperty(property_id)
    return cache


def _write_json(stream: Any, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    stream.flush()


def handle_request(
    request: Any,
    adapter: ElementAdapter,
    element_from_handle: Callable[[int], Any],
    *,
    client_rect_fn: Callable[[int], tuple[int, int, int, int] | None] = get_client_rect_screen,
    startup_pmv2: bool = True,
) -> dict[str, Any]:
    """Process one decoded worker request and return the response payload."""
    if not isinstance(request, dict):
        return {
            "req_id": None,
            "ok": False,
            "error": "request must be a JSON object",
            "max_depth": DEFAULT_MAX_DEPTH,
            "max_controls": DEFAULT_MAX_CONTROLS,
            "client_rect": None,
            "elapsed_ms": 0.0,
        }
    req_id = request.get("req_id")
    max_depth, max_controls = clamp_limits(request.get("max_depth"), request.get("max_controls"))
    base: dict[str, Any] = {
        "req_id": req_id,
        "max_depth": max_depth,
        "max_controls": max_controls,
    }
    if not startup_pmv2 or not get_effective_dpi_awareness(_user32()).get("per_monitor_v2"):
        return {
            **base,
            "ok": False,
            "degraded_visual_only": True,
            "error": "dpi_awareness_not_pmv2",
            "controls": [],
            "client_rect": None,
            "elapsed_ms": 0.0,
        }
    simulate_hang_ms = _coerce_int(request.get("simulate_hang_ms"), 0)
    if simulate_hang_ms > 0:
        time.sleep(simulate_hang_ms / 1000.0)
    started = time.perf_counter()

    def _elapsed_ms() -> float:
        return round((time.perf_counter() - started) * 1000.0, 3)

    hwnd = _coerce_int(request.get("hwnd"), 0)
    if hwnd <= 0:
        return {
            **base,
            "ok": False,
            "error": "invalid_hwnd",
            "client_rect": None,
            "elapsed_ms": _elapsed_ms(),
        }
    client_rect = client_rect_fn(hwnd)
    if client_rect is None or client_rect[2] <= client_rect[0] or client_rect[3] <= client_rect[1]:
        return {
            **base,
            "ok": False,
            "error": "invalid_client_rect",
            "client_rect": None,
            "elapsed_ms": _elapsed_ms(),
        }
    try:
        root = element_from_handle(hwnd)
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "error": f"uia_error: {exc}",
            "client_rect": list(client_rect),
            "elapsed_ms": _elapsed_ms(),
        }
    if not root:
        return {
            **base,
            "ok": False,
            "error": "uia_element_unavailable",
            "client_rect": list(client_rect),
            "elapsed_ms": _elapsed_ms(),
        }
    controls = collect_controls(
        root,
        adapter,
        client_rect,
        max_depth=max_depth,
        max_controls=max_controls,
    )
    return {
        **base,
        "ok": True,
        "controls": controls,
        "client_rect": list(client_rect),
        "elapsed_ms": _elapsed_ms(),
    }


def run_worker(
    in_stream: Iterable[str] | None = None,
    out_stream: Any = None,
) -> int:
    """Worker main loop: MTA COM init, ready line, then serve requests until EOF."""
    stdin = in_stream if in_stream is not None else sys.stdin
    stdout = out_stream if out_stream is not None else sys.stdout
    dpi_status = enable_dpi_awareness()
    comtypes_module: Any = None
    try:
        comtypes_module, uia = _create_uia()
        walker = uia.ControlViewWalker
        cache = _build_cache_request(uia)
        adapter = _ComtypesAdapter(walker, cache)
        _write_json(
            stdout,
            {
                "ready": True,
                "pid": os.getpid(),
                "com": current_apartment_type(),
                "dpi": dpi_status,
                "uia": "CUIAutomation",
            },
        )
        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_json(stdout, {"req_id": None, "ok": False, "error": f"invalid_json: {exc}"})
                continue
            response = handle_request(
                request,
                adapter,
                lambda hwnd: uia.ElementFromHandleBuildCache(hwnd, cache),
                startup_pmv2=dpi_status.get("per_monitor_v2") is True,
            )
            _write_json(stdout, response)
    finally:
        if comtypes_module is not None:
            co_uninitialize()
    return 0


def main() -> int:
    sys.coinit_flags = 0  # type: ignore[attr-defined]
    return run_worker()


if __name__ == "__main__":
    raise SystemExit(main())
