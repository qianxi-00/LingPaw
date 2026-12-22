"""Pytest session hooks keeping default offline tests hermetic from host mouse/keyboard input.

Production ``NativeInputGuard`` always listens to real Win32 ``WM_INPUT`` and
``GetCursorPos`` events. During automated ``pytest`` runs on an interactive
desktop, moving the host mouse or typing would otherwise deliver genuine
``WM_INPUT`` packets to ``strict``-mode guards created inside tests and trigger
false takeover stops.

By default, this fixture suppresses live OS ``WM_INPUT`` callbacks and freezes
the default Win32 ``GetCursorPos`` fallback while preserving:
- real Win32 message-pump thread creation, ``RegisterRawInputDevices``,
  ``WM_TIMER``, and ``RegisterHotKey`` / ``WM_HOTKEY`` lifecycle coverage;
- direct synthetic ``dispatch_raw_input()`` and custom ``cursor_pos_getter`` tests.

Pass ``LINGPAW_LIVE_WIN32_INPUT=1`` or mark a test with
``@pytest.mark.win32_live_input`` to opt into live host hardware events.
"""

from __future__ import annotations

import os

import pytest

from lingpaw.safety.native_input_guard import NativeInputGuard, _Win32Api


@pytest.fixture(autouse=True)
def _isolate_host_win32_input(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("LINGPAW_LIVE_WIN32_INPUT") == "1":
        return
    if request.node.get_closest_marker("win32_live_input") is not None:
        return

    monkeypatch.setattr(NativeInputGuard, "_on_wm_input", lambda _self, _lparam: None)
    monkeypatch.setattr(_Win32Api, "get_cursor_pos", lambda _self: (500, 500))
