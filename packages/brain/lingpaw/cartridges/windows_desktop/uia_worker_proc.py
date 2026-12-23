"""Standalone killable MTA COM UIA worker subprocess (`python -m ...uia_worker_proc`)."""

from __future__ import annotations

import contextlib
import ctypes
import importlib
import json
import os
import sys
import time
from collections import deque
from collections.abc import Mapping
from typing import Any

MAX_DEPTH = 4
MAX_CONTROLS = 40
_COINIT_MULTITHREADED = 0x0
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

_INTERACTIVE_CONTROL_TYPES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50008: "List",
    50011: "MenuItem",
    50013: "RadioButton",
    50015: "Slider",
    50016: "Spinner",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50024: "TreeItem",
    50030: "Document",
    50031: "SplitButton",
}

_PATTERN_IDS: tuple[tuple[int, str], ...] = (
    (10000, "Invoke"),
    (10002, "Value"),
    (10010, "SelectionItem"),
    (10015, "Toggle"),
    (10004, "Scroll"),
    (10005, "ExpandCollapse"),
)


def ensure_per_monitor_v2() -> bool:
    """Enable and verify Per-Monitor DPI Awareness V2 on Windows."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_int
        user32.GetThreadDpiAwarenessContext.argtypes = []
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.AreDpiAwarenessContextsEqual.restype = ctypes.c_int
        user32.SetProcessDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        current = user32.GetThreadDpiAwarenessContext()
        return bool(
            user32.AreDpiAwarenessContextsEqual(
                current, _DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            )
        )
    except Exception:
        return False


def get_client_rect_physical(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return target window ClientRect in physical screen coordinates."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    rect = wintypes.RECT()
    if not user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    tl = wintypes.POINT(rect.left, rect.top)
    br = wintypes.POINT(rect.right, rect.bottom)
    if not user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(tl)):
        return None
    if not user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(br)):
        return None
    return (int(tl.x), int(tl.y), int(br.x), int(br.y))


def normalize_box_to_client_rect(
    element_rect: tuple[int, int, int, int],
    client_rect: tuple[int, int, int, int],
) -> tuple[tuple[int, int], tuple[int, int, int, int]] | None:
    """Normalize an element's physical bounding box to 0..1000 relative to ClientRect."""
    cl, ct, cr, cb = client_rect
    width = cr - cl
    height = cb - ct
    if width <= 0 or height <= 0:
        return None
    el, et, er, eb = element_rect
    if er <= el or eb <= et:
        return None
    if er <= cl or eb <= ct or el >= cr or et >= cb:
        return None

    def _clamp(val: int) -> int:
        return max(0, min(1000, val))

    nl = _clamp(round((el - cl) * 1000 / width))
    nt = _clamp(round((et - ct) * 1000 / height))
    nr = _clamp(round((er - cl) * 1000 / width))
    nb = _clamp(round((eb - ct) * 1000 / height))
    if nr <= nl:
        if nl < 1000:
            nr = nl + 1
        else:
            nl, nr = 999, 1000
    if nb <= nt:
        if nt < 1000:
            nb = nt + 1
        else:
            nt, nb = 999, 1000
    cx = (nl + nr) // 2
    cy = (nt + nb) // 2
    return (cx, cy), (nl, nt, nr, nb)


def sanitize_control_record(
    *,
    aid: str,
    name: str,
    role: str,
    norm_xy: tuple[int, int],
    norm_box: tuple[int, int, int, int],
    patterns: tuple[str, ...] | list[str],
    is_password: bool,
) -> dict[str, Any]:
    """Build a strictly JSON-primitive control snapshot."""
    return {
        "aid": str(aid)[:128],
        "name": str(name)[:256],
        "role": str(role)[:64],
        "norm_xy": [int(norm_xy[0]), int(norm_xy[1])],
        "norm_box": [int(norm_box[0]), int(norm_box[1]), int(norm_box[2]), int(norm_box[3])],
        "patterns": [str(p)[:32] for p in patterns[:8]],
        "is_password": bool(is_password),
    }


class ComUiaEngine:
    """Lazy MTA COM UIAutomation client. Imports `comtypes` only on demand."""

    def __init__(self) -> None:
        self._automation: Any = None
        self._uia_mod: Any = None
        self._com_initialized = False

    def initialize(self) -> str:
        """Initialize MTA COM and UIAutomation; returns empty string on success or error code."""
        if self._automation is not None:
            return ""
        if sys.platform != "win32":
            return "unsupported_platform"
        try:
            ole32 = ctypes.OleDLL("ole32")
            hr = int(ole32.CoInitializeEx(None, _COINIT_MULTITHREADED))
            # S_OK (0) or S_FALSE (1) are both successful MTA init outcomes.
            if hr in (0, 1):
                self._com_initialized = True
        except Exception:
            return "com_mta_init_failed"
        try:
            comtypes_client = importlib.import_module("comtypes.client")
            uia_mod = comtypes_client.GetModule("UIAutomationCore.dll")
            automation = comtypes_client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=uia_mod.IUIAutomation,
            )
            self._uia_mod = uia_mod
            self._automation = automation
            return ""
        except ImportError:
            return "comtypes_unavailable"
        except Exception:
            return "uia_init_failed"

    def close(self) -> None:
        self._automation = None
        self._uia_mod = None
        if self._com_initialized and sys.platform == "win32":
            with contextlib.suppress(Exception):
                ctypes.OleDLL("ole32").CoUninitialize()
            self._com_initialized = False

    def _element_from_hwnd(self, hwnd: int) -> Any:
        err = self.initialize()
        if err:
            raise RuntimeError(err)
        return self._automation.ElementFromHandle(int(hwnd))

    def scan(
        self,
        hwnd: int,
        client_rect: tuple[int, int, int, int] | None,
        max_depth: int,
        max_controls: int,
    ) -> list[dict[str, Any]]:
        err = self.initialize()
        if err:
            raise RuntimeError(err)
        rect = client_rect or get_client_rect_physical(hwnd)
        if rect is None:
            raise RuntimeError("invalid_client_rect")
        depth_cap = max(0, min(int(max_depth), MAX_DEPTH))
        control_cap = max(1, min(int(max_controls), MAX_CONTROLS))

        root = self._automation.ElementFromHandle(int(hwnd))
        walker = self._automation.ControlViewWalker
        controls: list[dict[str, Any]] = []
        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        seen_ids: set[str] = set()

        while queue and len(controls) < control_cap:
            elem, depth = queue.popleft()
            if depth > 0:
                rec = self._extract_control(elem, rect, len(controls))
                if rec is not None:
                    dedup_key = f"{rec['aid']}|{rec['name']}|{rec['norm_box']}"
                    if dedup_key not in seen_ids:
                        seen_ids.add(dedup_key)
                        controls.append(rec)
                        if len(controls) >= control_cap:
                            break
            if depth < depth_cap:
                child = walker.GetFirstChildElement(elem)
                while child is not None:
                    queue.append((child, depth + 1))
                    child = walker.GetNextSiblingElement(child)
        return controls

    def _extract_control(
        self,
        elem: Any,
        client_rect: tuple[int, int, int, int],
        index: int,
    ) -> dict[str, Any] | None:
        try:
            if not elem.CurrentIsControlElement or not elem.CurrentIsEnabled:
                return None
            if elem.CurrentIsOffscreen:
                return None
            ctype = int(elem.CurrentControlType)
            role = _INTERACTIVE_CONTROL_TYPES.get(ctype)
            if role is None:
                return None
            bbox = elem.CurrentBoundingRectangle
            norm = normalize_box_to_client_rect(
                (int(bbox.left), int(bbox.top), int(bbox.right), int(bbox.bottom)),
                client_rect,
            )
            if norm is None:
                return None
            patterns: list[str] = []
            for pid, pname in _PATTERN_IDS:
                try:
                    if elem.GetCurrentPattern(pid) is not None:
                        patterns.append(pname)
                except Exception:
                    continue
            aid = str(elem.CurrentAutomationId or "").strip() or f"{role.lower()}_{index}"
            name = str(elem.CurrentName or "").strip()
            is_password = bool(elem.CurrentIsPassword)
            return sanitize_control_record(
                aid=aid,
                name=name,
                role=role,
                norm_xy=norm[0],
                norm_box=norm[1],
                patterns=patterns,
                is_password=is_password,
            )
        except Exception:
            return None

    def _find_control(self, hwnd: int, aid: str, name: str = "") -> Any:
        root = self._element_from_hwnd(hwnd)
        walker = self._automation.ControlViewWalker
        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        while queue:
            elem, depth = queue.popleft()
            if depth > 0:
                try:
                    elem_aid = str(elem.CurrentAutomationId or "").strip()
                    elem_name = str(elem.CurrentName or "").strip()
                    if (aid and elem_aid == aid) or (name and elem_name == name):
                        return elem
                except Exception:
                    pass
            if depth < MAX_DEPTH:
                child = walker.GetFirstChildElement(elem)
                while child is not None:
                    queue.append((child, depth + 1))
                    child = walker.GetNextSiblingElement(child)
        return None

    def invoke(self, hwnd: int, aid: str, name: str = "") -> tuple[bool, str]:
        elem = self._find_control(hwnd, aid, name)
        if elem is None:
            return False, "control_not_found"
        for pid, iface_name, method_name in (
            (10000, "IUIAutomationInvokePattern", "Invoke"),
            (10015, "IUIAutomationTogglePattern", "Toggle"),
            (10010, "IUIAutomationSelectionItemPattern", "Select"),
        ):
            try:
                raw = elem.GetCurrentPattern(pid)
                if raw is not None:
                    iface = getattr(self._uia_mod, iface_name)
                    getattr(raw.QueryInterface(iface), method_name)()
                    return True, ""
            except Exception:
                continue
        return False, "invoke_pattern_unavailable"

    def set_value(self, hwnd: int, aid: str, value: str, name: str = "") -> tuple[bool, str]:
        elem = self._find_control(hwnd, aid, name)
        if elem is None:
            return False, "control_not_found"
        try:
            raw = elem.GetCurrentPattern(10002)
            if raw is None:
                return False, "value_pattern_unavailable"
            raw.QueryInterface(self._uia_mod.IUIAutomationValuePattern).SetValue(str(value))
            return True, ""
        except Exception:
            return False, "set_value_failed"

    def get_text(self, hwnd: int, aid: str, name: str = "") -> tuple[bool, str, str]:
        elem = self._find_control(hwnd, aid, name)
        if elem is None:
            return False, "", "control_not_found"
        try:
            if bool(elem.CurrentIsPassword):
                return True, "", "password_redacted"
            raw = elem.GetCurrentPattern(10002)
            if raw is not None:
                val = raw.QueryInterface(self._uia_mod.IUIAutomationValuePattern).CurrentValue
                return True, str(val or "")[:1024], ""
            return True, str(elem.CurrentName or "")[:1024], ""
        except Exception:
            return False, "", "get_text_failed"


def handle_worker_request(
    request: Mapping[str, Any],
    *,
    engine: ComUiaEngine,
    per_monitor_v2: bool,
) -> dict[str, Any]:
    """Handle one JSONL request dict and return a pure-primitive JSON response dict."""
    req_id = str(request.get("req_id", ""))
    op = str(request.get("op", ""))
    started = time.monotonic()

    if op == "ping":
        return {
            "req_id": req_id,
            "ok": True,
            "pid": os.getpid(),
            "per_monitor_v2": per_monitor_v2,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    if op == "shutdown":
        return {
            "req_id": req_id,
            "ok": True,
            "shutdown": True,
            "per_monitor_v2": per_monitor_v2,
        }

    if not per_monitor_v2:
        return {
            "req_id": req_id,
            "ok": False,
            "degraded_visual_only": True,
            "controls": [],
            "per_monitor_v2": False,
            "error": "dpi_awareness_not_pmv2",
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    hwnd = int(request.get("hwnd", 0))
    if op == "scan":
        raw_rect = request.get("client_rect")
        client_rect: tuple[int, int, int, int] | None = None
        if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
            client_rect = (
                int(raw_rect[0]),
                int(raw_rect[1]),
                int(raw_rect[2]),
                int(raw_rect[3]),
            )
        max_depth = min(int(request.get("max_depth", MAX_DEPTH)), MAX_DEPTH)
        max_controls = min(int(request.get("max_controls", MAX_CONTROLS)), MAX_CONTROLS)
        try:
            controls = engine.scan(hwnd, client_rect, max_depth, max_controls)
            return {
                "req_id": req_id,
                "ok": True,
                "hwnd": hwnd,
                "controls": controls,
                "degraded_visual_only": False,
                "per_monitor_v2": True,
                "error": "",
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "req_id": req_id,
                "ok": False,
                "hwnd": hwnd,
                "controls": [],
                "degraded_visual_only": True,
                "per_monitor_v2": True,
                "error": str(exc) or "uia_scan_failed",
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
            }

    aid = str(request.get("aid", ""))
    name = str(request.get("name", ""))
    if op == "invoke":
        ok, err = engine.invoke(hwnd, aid, name)
        return {
            "req_id": req_id,
            "ok": ok,
            "action": "invoke",
            "aid": aid,
            "error": err,
            "per_monitor_v2": True,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    if op == "set_value":
        value = str(request.get("value", ""))
        ok, err = engine.set_value(hwnd, aid, value, name)
        return {
            "req_id": req_id,
            "ok": ok,
            "action": "set_value",
            "aid": aid,
            "error": err,
            "per_monitor_v2": True,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    if op == "get_text":
        ok, value, err = engine.get_text(hwnd, aid, name)
        return {
            "req_id": req_id,
            "ok": ok,
            "action": "get_text",
            "aid": aid,
            "value": value,
            "error": err,
            "per_monitor_v2": True,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    return {
        "req_id": req_id,
        "ok": False,
        "error": f"unknown_op:{op}",
        "per_monitor_v2": per_monitor_v2,
    }


def main() -> int:
    """Run the JSONL stdio worker loop."""
    pmv2 = ensure_per_monitor_v2()
    engine = ComUiaEngine()
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    raise ValueError("request must be a JSON object")
            except Exception:
                response: dict[str, Any] = {
                    "req_id": "",
                    "ok": False,
                    "error": "invalid_json",
                    "per_monitor_v2": pmv2,
                }
            else:
                response = handle_worker_request(payload, engine=engine, per_monitor_v2=pmv2)
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            if response.get("shutdown"):
                break
    finally:
        engine.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
