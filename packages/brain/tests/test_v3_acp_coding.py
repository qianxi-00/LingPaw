"""Offline wire and process-boundary tests for Wave 2B."""

from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from uuid import UUID

import pytest

from lingpaw.cartridges.acp_coding import (
    SUPPORTED_ACP_PROTOCOL_VERSIONS,
    AcpCodingCartridge,
    AcpPermissionGate,
    AcpStdioBridge,
    CliReadOnlyFallbackBridge,
    PermissionRequest,
    Win32JobObject,
)
from lingpaw.cartridges.base import (
    CartridgeEvent,
    CartridgeManifest,
    CartridgeRegistry,
    CartridgeToolDescriptor,
    EnvironmentCartridge,
    PreDispatchVerdict,
)
from lingpaw.safety.stop_signal import StopSignal

_FAKE_ACP = r"""
import json, os, subprocess, sys, time
from pathlib import Path

version, mode = sys.argv[1:]

def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

def receive():
    frame = json.loads(sys.stdin.buffer.readline())
    assert frame["jsonrpc"] == "2.0"
    return frame

def expect(method):
    request = receive()
    assert request["method"] == method
    return request

def cancel():
    request = expect("session/cancel")
    assert "id" not in request and request["params"] == {"sessionId": "local"}
    Path("cancelled").touch()
    if mode == "tree":
        time.sleep(30)
    sys.exit(0)

init = expect("initialize")
assert init["params"]["protocolVersion"] == 1
assert not init["params"]["clientCapabilities"]["terminal"]
assert not init["params"]["clientCapabilities"]["fs"]["writeTextFile"]
assert "capabilities" not in init["params"]
caps = {"loadSession": True, "promptCapabilities": {"image": True}}
send(id=init["id"], result={"protocolVersion": json.loads(version), "agentCapabilities": caps})
new = expect("session/new")
assert Path(new["params"]["cwd"]) == Path.cwd()
assert new["params"]["mcpServers"] == []
send(id=new["id"], result={"sessionId": "local"})
prompt = expect("session/prompt")
assert prompt["params"]["sessionId"] == "local"
assert prompt["params"]["prompt"] == [{"type": "text", "text": "review"}]
if mode == "tree":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    Path("pids").write_text(f"{os.getpid()} {child.pid}")
if mode == "error":
    send(id=prompt["id"], error={"code": -32603, "message": "agent failed"})
    sys.exit(1)
update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ready"}}
send(method="session/update", params={"sessionId": "local", "update": update})
if mode in ("tree", "hang"):
    cancel()
if mode != "plain":
    options = [
        {"kind": "allow_always", "optionId": "forever", "name": "Always"},
        {"kind": "reject_once", "optionId": "no", "name": "Deny"},
    ]
    if mode != "always":
        options.append({"kind": "allow_once", "optionId": "yes", "name": "Once"})
    tool = {"toolCallId": "call", "kind": mode, "title": "Review change"}
    send(id="approval", method="session/request_permission",
         params={"sessionId": "local", "options": options, "toolCall": tool})
    response = receive()
    if response.get("method") == "session/cancel":
        assert response["params"] == {"sessionId": "local"}
        Path("cancelled").touch()
        sys.exit(0)
    assert response["id"] == "approval"
    outcome = response["result"]["outcome"]
    Path("outcome").write_text(json.dumps(outcome))
    if outcome != {"outcome": "selected", "optionId": "yes"}:
        cancel()
send(id=prompt["id"], result={"stopReason": "end_turn"})
"""

_FAKE_CLI = r"""
import json, sys
assert sys.argv[2:] == [
    "--print", "--verbose", "--output-format", "stream-json", "--tools", "Read,Glob,Grep",
    "--strict-mcp-config", "--disable-slash-commands",
]
assert sys.stdin.buffer.read() == b"review\n"
block = {"type": "text", "text": "searching"}
if sys.argv[1] == "write":
    block = {"type": "tool_use", "name": "Bash"}
print(json.dumps({"type": "assistant", "message": {"content": [block]}}))
print(json.dumps({"type": "result", "result": "analysis", "is_error": sys.argv[1] == "error"}))
"""


def _command(mode: str, version: str | int = 1) -> list[str]:
    return [sys.executable, "-c", _FAKE_ACP, json.dumps(version), mode]


def _decision(request: PermissionRequest, source: str) -> dict[str, object]:
    return {"confirm_id": request.confirm_id, "approved": True, "source": source}


async def _approve(request: PermissionRequest) -> dict[str, object]:
    return _decision(request, "ui_click")


@pytest.mark.parametrize("version", SUPPORTED_ACP_PROTOCOL_VERSIONS)
async def test_initialize_and_progress(tmp_path: Path, version: str) -> None:
    events = []
    bridge = AcpStdioBridge(
        _command("plain", version), tmp_path, AcpPermissionGate(StopSignal(), _approve),
        event_sink=lambda *event: events.append(event),
    )
    try:
        negotiated = await bridge.start()
        assert negotiated is not None and negotiated.protocol_version == version
        assert negotiated.capabilities.load_session
        assert negotiated.capabilities.prompt_capabilities == {"image": True}
        assert await bridge.send_prompt("review") == "ready"
        assert events == [("progress", "ready", "silent_context")]
    finally:
        await bridge.close()


async def test_reject_unsupported_version_and_close(tmp_path: Path) -> None:
    bridge = AcpStdioBridge(
        _command("plain", 99), tmp_path, AcpPermissionGate(StopSignal(), _approve)
    )
    with pytest.raises(ValueError, match="Unsupported ACP protocol version"):
        await bridge.start()
    await bridge.close()
    assert bridge._process.returncode is not None


@pytest.mark.parametrize(
    ("source", "mode", "selection"),
    [("ui_click", "edit", "yes"), ("physical_key", "execute", "yes"),
     ("voice", "edit", "no"), ("ui_click", "always", None)],
)
async def test_native_permission_response(
    tmp_path: Path, source: str, mode: str, selection: str | None
) -> None:
    payloads = []

    async def confirm(request: PermissionRequest) -> dict[str, object]:
        payloads.append(request.confirm_request())
        return _decision(request, source)

    bridge = AcpStdioBridge(_command(mode), tmp_path, AcpPermissionGate(StopSignal(), confirm))
    await bridge.start()
    if selection == "yes":
        assert await bridge.send_prompt("review") == "ready"
    else:
        with pytest.raises(PermissionError, match="denied"):
            await bridge.send_prompt("review")
    assert len(payloads) == 1
    payload = payloads[0]
    assert UUID(payload["confirm_id"]).version == 4
    assert payload["cartridge_id"] == "acp_coding" and payload["roi_norm_box"] is None
    assert payload["action_summary"] == "Review change"
    assert "not an OS sandbox" in payload["risk_reason"]
    assert 50_000 < payload["expires_at_mono_ms"] - time.monotonic() * 1000 <= 60_000
    outcome = json.loads((tmp_path / "outcome").read_text())
    if selection:
        assert outcome == {"outcome": "selected", "optionId": selection}
    else:
        assert outcome == {"outcome": "cancelled"}


@pytest.mark.parametrize(
    ("mode", "kind"), [("execute", "write_or_exec"), ("delete", "irreversible"),
                       ("unknown", "write_or_exec"), ("read", "read_only")],
)
async def test_timeout_denies_and_discards_late_approval(
    tmp_path: Path, mode: str, kind: str
) -> None:
    received = []
    late = asyncio.Event()

    async def confirm(request: PermissionRequest) -> dict[str, object]:
        received.append(request)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            late.set()
        return _decision(request, "ui_click")

    gate = AcpPermissionGate(
        StopSignal(), confirm, timeout_s=0.025, wait_indefinitely_for_readonly=False
    )
    bridge = AcpStdioBridge(_command(mode), tmp_path, gate)
    await bridge.start()
    with pytest.raises(PermissionError, match="timed_out_denied"):
        await asyncio.wait_for(bridge.send_prompt("review"), 3)
    assert received[0].action_kind == kind and late.is_set()
    assert await gate.request_permission(received[0]) == "denied"
    assert len(received) == 1
    assert json.loads((tmp_path / "outcome").read_text())["optionId"] == "no"
    assert (tmp_path / "cancelled").exists()


async def test_single_use_atomic_confirmation_and_id_binding() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def confirm(request: PermissionRequest) -> dict[str, object]:
        entered.set()
        await release.wait()
        return {**_decision(request, "physical_key"), "confirm_id": "unrelated"}

    gate = AcpPermissionGate(StopSignal(), confirm)
    request = PermissionRequest(7, "session", "irreversible", "remove")
    first = asyncio.create_task(gate.request_permission(request))
    await asyncio.wait_for(entered.wait(), 1)
    assert await gate.request_permission(request) == "denied"
    release.set()
    assert await first == "denied"
    assert await gate.request_permission(request) == "denied"


@pytest.mark.parametrize("stop", [True, False])
async def test_interrupt_readonly_wait_and_send_cancel(tmp_path: Path, stop: bool) -> None:
    signal = StopSignal()
    entered = asyncio.Event()
    aborted = asyncio.Event()

    async def confirm(request: PermissionRequest) -> dict[str, object]:
        assert request.expires_at_mono_ms is None
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            aborted.set()
        return _decision(request, "ui_click")

    gate = AcpPermissionGate(signal, confirm, timeout_s=0.01)
    bridge = AcpStdioBridge(_command("read"), tmp_path, gate)
    await bridge.start()
    pending = asyncio.create_task(bridge.send_prompt("review"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.sleep(0.04)
        assert not pending.done()
        if stop:
            await asyncio.to_thread(signal.trigger_stop, "physical input")
            signal.reset_for_new_session()
        else:
            await bridge.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 1)
        assert aborted.is_set() and (tmp_path / "cancelled").exists()
        assert not (tmp_path / "outcome").exists()
    finally:
        await bridge.close()


@pytest.mark.parametrize("flag", [
    "--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox", "--yolo",
    "--no-approval", "--skip-permissions", "--No-Approval=true", "--full-auto", "-y",
    "--permission-mode=bypassPermissions", "--sandbox=danger-full-access", "--no-sandbox",
    "--ask-for-approval=never", "--auto-approve", "--tools=Bash", "--approval-mode=yolo",
])
def test_cli_rejects_unsafe_configuration(tmp_path: Path, flag: str) -> None:
    with pytest.raises(ValueError, match="Unsafe CLI"):
        CliReadOnlyFallbackBridge([sys.executable, flag], tmp_path, StopSignal())


@pytest.mark.parametrize("mode", ["ok", "write", "error"])
async def test_stream_json_analysis_only(tmp_path: Path, mode: str) -> None:
    command = [sys.executable, "-c", _FAKE_CLI, mode]
    with pytest.raises(ValueError, match="read-only"):
        CliReadOnlyFallbackBridge(command, tmp_path, StopSignal(), read_only=False)
    events = []
    bridge = CliReadOnlyFallbackBridge(
        command, tmp_path, StopSignal(), event_sink=lambda *event: events.append(event)
    )
    assert bridge.read_only is True
    assert await bridge.start() is None
    if mode == "ok":
        assert await bridge.send_prompt("review") == "analysis"
        assert events == [("progress", "searching", "silent_context")]
    else:
        with pytest.raises(PermissionError if mode == "write" else RuntimeError):
            await bridge.send_prompt("review")


@contextmanager
def _assert_tree_exits(pids: list[int]) -> Iterator[None]:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handles = []
    assert len(set(pids)) == 2
    try:
        for pid in pids:
            handle = api.OpenProcess(0x00100000, False, pid)
            assert handle, ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
            assert api.WaitForSingleObject(handle, 0) == 258
        yield
        for pid, handle in zip(pids, handles, strict=True):
            assert api.WaitForSingleObject(handle, 3000) == 0, f"Process {pid} survived"
    finally:
        for handle in handles:
            api.CloseHandle(handle)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 kernel process handles")
@pytest.mark.parametrize("terminate", [True, False])
async def test_job_tree_termination_and_kill_on_close(tmp_path: Path, terminate: bool) -> None:
    agent = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
print(child.pid, flush=True)
time.sleep(30)
"""
    job = Win32JobObject()
    try:
        process = await job.spawn([sys.executable, "-c", agent], tmp_path)
        assert process.stdout is not None
        grandchild = int(await asyncio.wait_for(process.stdout.readline(), 5))
        with _assert_tree_exits([process.pid, grandchild]):
            if terminate:
                job.terminate()
            else:
                job.close()
            await asyncio.wait_for(process.wait(), 3)
    finally:
        job.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 kernel process handles")
async def test_stop_kills_agent_ignoring_session_cancel_and_grandchild(tmp_path: Path) -> None:
    signal = StopSignal()
    ready = asyncio.Event()
    bridge = AcpStdioBridge(
        _command("tree"), tmp_path, AcpPermissionGate(signal, _approve),
        event_sink=lambda *_: ready.set(),
    )
    await bridge.start()
    pending = asyncio.create_task(bridge.send_prompt("review"))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        with _assert_tree_exits([int(pid) for pid in (tmp_path / "pids").read_text().split()]):
            await asyncio.to_thread(signal.trigger_stop, "Esc")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 2)
        assert (tmp_path / "cancelled").exists()
    finally:
        await bridge.close()


async def _wait_status(cart: AcpCodingCartridge, task_id: str, expected: str) -> None:
    async with asyncio.timeout(5):
        while (await cart.get_task_status(task_id))["status"] != expected:
            await asyncio.sleep(0.01)


async def test_cartridge_contract_guard_and_receipts(tmp_path: Path) -> None:
    signal = StopSignal()
    root = tmp_path / "workspace"
    subdir = root / "subdir"
    subdir.mkdir(parents=True)
    outside = tmp_path / "workspace2"
    outside.mkdir()
    cart = AcpCodingCartridge(_command("edit"), root, signal, _approve)
    assert cart.manifest.cartridge_id == "acp_coding"
    assert cart.manifest.grant_policy == "workspace_scoped"
    assert len(cart.manifest.compact_tool_signature) <= 180
    tools = cart.get_ptc_toolbox()
    assert set(tools) == {"spawn_task", "get_task_status", "cancel_task"}
    assert tools["spawn_task"].effect_class == "side_effect_mutating"
    assert tools["get_task_status"].effect_class == "read_only"
    guard = cart.pre_dispatch_guard
    assert not guard("not_a_tool", (), {}, {}).allow
    assert guard("spawn_task", ("review", "subdir"), {}, {}).allow
    for path in (outside, "../workspace2", tmp_path, "missing"):
        assert not guard("spawn_task", ("review",), {"workspace_path": path}, {}).allow
        with pytest.raises(PermissionError):
            await cart.spawn_task("review", path)
    try:
        frame, before, events = await cart.capture_and_extract()
        assert not frame and not events and not before["os_sandbox_enforced"]
        task_id = await tools["spawn_task"].handler("review", subdir)
        await _wait_status(cart, task_id, "completed")
        status = await asyncio.to_thread(
            lambda: tools["get_task_status"].handler(task_id).result(timeout=2)
        )
        assert status["status"] == "completed" and status["summary"] == "ready"
        assert status["workspace_path"] == str(subdir.resolve())
        assert not status["os_sandbox_enforced"]
        _, after, events = await cart.capture_and_extract()
        assert {event.policy for event in events} == {
            "hard_pause", "queued_bubble", "silent_context"
        }
        assert all(event.cartridge_id == "acp_coding" for event in events)
        assert not (await cart.capture_and_extract())[2]
        receipt = await cart.verify_and_summarize(before, after, [{"message": "fake" * 500}])
        assert "completed=1" in receipt and len(receipt) <= 80
        assert "uncertain" in await cart.verify_and_summarize({}, {}, [])
        signal.trigger_stop("Esc")
        assert guard("spawn_task", ("review",), {}, {}).hard_stop
        signal.reset_for_new_session()
        with pytest.raises(PermissionError):
            await cart.spawn_task("review")
    finally:
        await cart.close()


@pytest.mark.parametrize("mode", ["stop", "cancel", "close"])
async def test_cleanup_all_active_tasks(tmp_path: Path, mode: str) -> None:
    signal = StopSignal()
    cart = AcpCodingCartridge(_command("hang"), tmp_path, signal, _approve)
    try:
        tasks = [await cart.spawn_task("review") for _ in range(2)]
        for task_id in tasks:
            await _wait_status(cart, task_id, "running")
        if mode == "stop":
            signal.trigger_stop("physical input")
        elif mode == "cancel":
            for task_id in tasks:
                status = await cart.get_ptc_toolbox()["cancel_task"].handler(task_id)
                assert status["status"] == "cancelled"
        else:
            await cart.close()
        for task_id in tasks:
            await _wait_status(cart, task_id, "cancelled")
        assert not cart._active
    finally:
        await cart.close()


@pytest.mark.parametrize(("mode", "expected"), [("error", "failed"), ("edit", "denied")])
async def test_cartridge_failure_events(tmp_path: Path, mode: str, expected: str) -> None:
    async def voice(request: PermissionRequest) -> dict[str, object]:
        return _decision(request, "voice")

    cart = AcpCodingCartridge(_command(mode), tmp_path, StopSignal(), voice)
    try:
        task_id = await cart.spawn_task("review")
        await _wait_status(cart, task_id, expected)
        _, _, events = await cart.capture_and_extract()
        assert events[-1].event_type == f"task_{expected}"
        assert events[-1].policy == ("hard_pause" if expected == "denied" else "queued_bubble")
    finally:
        await cart.close()


async def test_cli_cartridge_discloses_boundaries(tmp_path: Path) -> None:
    cart = AcpCodingCartridge(
        [sys.executable, "-c", _FAKE_CLI, "ok"], tmp_path, StopSignal(), cli_read_only=True
    )
    try:
        task_id = await cart.spawn_task("review")
        await _wait_status(cart, task_id, "completed")
        _, meta, _ = await cart.capture_and_extract()
        assert meta["read_only"] and not meta["per_action_approval"]
        assert not meta["os_sandbox_enforced"]
        assert meta["tasks"][task_id]["summary"] == "analysis"
    finally:
        await cart.close()


@pytest.mark.parametrize(("old", "new", "during_start", "error"), [
    ('"jsonrpc": "2.0", **fields', '"jsonrpc": "1.0", **fields', True, ValueError),
    ('"promptCapabilities": {"image": True}', '"promptCapabilities": []', True, ValueError),
    ('prompt = expect("session/prompt")', 'sys.exit(0)', False, EOFError),
    ('"sessionId": "local", "update": update',
     '"sessionId": "wrong", "update": update', False, ValueError),
    ('send(id=prompt["id"], result=', 'send(id=999, result=', False, ValueError),
])
async def test_invalid_wire_data_is_fail_closed(
    tmp_path: Path, old: str, new: str, during_start: bool, error: type[Exception]
) -> None:
    command = _command("plain")
    assert old in command[2]
    command[2] = command[2].replace(old, new)
    bridge = AcpStdioBridge(command, tmp_path, AcpPermissionGate(StopSignal(), _approve))
    try:
        if during_start:
            with pytest.raises(error):
                await asyncio.wait_for(bridge.start(), 3)
        else:
            await bridge.start()
            with pytest.raises(error):
                await asyncio.wait_for(bridge.send_prompt("review"), 3)
        assert bridge._process.returncode is not None
    finally:
        await bridge.close()


async def test_unsupported_server_tool_is_not_executed(tmp_path: Path) -> None:
    command = _command("plain")
    command[2] = command[2].replace('update = {"sessionUpdate"', '''
send(id=404, method="terminal/create", params={"command": "never execute"})
assert receive() == {
    "jsonrpc": "2.0", "id": 404, "error": {"code": -32601, "message": "Method not found"}
}
update = {"sessionUpdate"''')
    bridge = AcpStdioBridge(command, tmp_path, AcpPermissionGate(StopSignal(), _approve))
    await bridge.start()
    assert await bridge.send_prompt("review") == "ready"


async def test_readonly_can_wait_past_timeout_then_approve() -> None:
    release = asyncio.Event()
    entered = asyncio.Event()

    async def confirm(request: PermissionRequest) -> dict[str, object]:
        assert request.confirm_request()["expires_at_mono_ms"] == 2**53 - 1
        entered.set()
        await release.wait()
        return _decision(request, "ui_click")

    gate = AcpPermissionGate(StopSignal(), confirm, timeout_s=0.01)
    pending = asyncio.create_task(
        gate.request_permission(PermissionRequest(1, "session", "read_only", "Read file"))
    )
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.sleep(0.04)
    assert not pending.done()
    release.set()
    assert await pending == "approved"


async def test_stop_before_start_and_resume_race_do_not_run_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = StopSignal()
    signal.trigger_stop("already stopped")
    bridge = AcpStdioBridge(_command("plain"), tmp_path, AcpPermissionGate(signal, _approve))
    with pytest.raises(asyncio.CancelledError):
        await bridge.start()
    await bridge.close()
    signal.reset_for_new_session()
    marker = tmp_path / "must-not-exist"
    command = [sys.executable, "-c", "from pathlib import Path; Path('must-not-exist').touch()"]
    bridge = AcpStdioBridge(command, tmp_path, AcpPermissionGate(signal, _approve))
    original = Win32JobObject.assign

    def stop_after_assign(job: Win32JobObject, pid: int) -> None:
        original(job, pid)
        signal.trigger_stop("stopped while spawning")

    if sys.platform == "win32":
        monkeypatch.setattr(Win32JobObject, "assign", stop_after_assign)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(bridge.start(), 3)
        assert not marker.exists()
    await bridge.close()


async def test_missing_agent_cleanup_and_output_limit(tmp_path: Path) -> None:
    bridge = AcpStdioBridge(
        [str(tmp_path / "nonexistent.exe")], tmp_path, AcpPermissionGate(StopSignal(), _approve)
    )
    with pytest.raises(OSError):
        await bridge.start()
    await bridge.close()
    bridge = CliReadOnlyFallbackBridge(
        [sys.executable, "-c", "print('X' * (2 * 1024 * 1024), flush=True)"],
        tmp_path, StopSignal(),
    )
    await bridge.start()
    with pytest.raises(ValueError):
        await asyncio.wait_for(bridge.send_prompt("review"), 3)
    await bridge.close()
    assert bridge._process.returncode is not None


async def test_stop_drains_stdout_backpressure(tmp_path: Path) -> None:
    signal = StopSignal()
    bridge = CliReadOnlyFallbackBridge(
        [sys.executable, "-c", "while True: print('{\"type\": \"system\"}', flush=True)"],
        tmp_path, signal,
    )
    await bridge.start()
    prompt = asyncio.create_task(bridge.send_prompt("review"))
    await asyncio.sleep(0.1)
    signal.trigger_stop("Esc")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(prompt, 3)
    await bridge.close()
    assert bridge._process.returncode is not None


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junction")
async def test_workspace_junction_cannot_escape_grant(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    process = await asyncio.create_subprocess_exec(
        "cmd.exe", "/d", "/c", "mklink", "/J", str(root / "link"), str(outside),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    assert process.returncode == 0, stderr
    cart = AcpCodingCartridge(_command("plain"), root, StopSignal(), _approve)
    try:
        assert not cart.pre_dispatch_guard("spawn_task", ("review", "link"), {}, {}).allow
        with pytest.raises(PermissionError):
            await cart.spawn_task("review", "link")
    finally:
        await cart.close()


async def test_cartridge_registers_with_shared_registry_and_base_contracts(
    tmp_path: Path,
) -> None:
    cart = AcpCodingCartridge(_command("plain"), tmp_path, StopSignal(), _approve)
    registry = CartridgeRegistry()
    assert isinstance(cart, EnvironmentCartridge)
    assert isinstance(cart.manifest, CartridgeManifest)
    registry.register(cart)
    assert registry.switch("acp_coding") is cart
    assert registry.active is cart
    assert registry.list() == (cart.manifest,)
    verdict = cart.pre_dispatch_guard("spawn_task", ("review",), {}, {})
    assert isinstance(verdict, PreDispatchVerdict) and verdict.allow
    tools = cart.get_ptc_toolbox()
    assert all(isinstance(desc, CartridgeToolDescriptor) for desc in tools.values())
    try:
        task_id = await cart.spawn_task("review")
        await _wait_status(cart, task_id, "completed")
        _, _, events = await cart.capture_and_extract()
        assert events and all(isinstance(event, CartridgeEvent) for event in events)
    finally:
        await cart.close()


async def test_session_update_tolerates_list_and_null_content(tmp_path: Path) -> None:
    command = _command("plain")
    old = (
        'update = {"sessionUpdate": "agent_message_chunk", '
        '"content": {"type": "text", "text": "ready"}}\n'
        'send(method="session/update", params={"sessionId": "local", "update": update})'
    )
    new = '''
for upd in (
    {"sessionUpdate": "tool_call", "title": "Read file", "content": []},
    {"sessionUpdate": "tool_call_update", "content": None},
    {"sessionUpdate": "tool_call_update", "title": "After null", "content": None},
    None,
):
    send(method="session/update", params={"sessionId": "local", "update": upd})
'''.strip()
    assert old in command[2]
    command[2] = command[2].replace(old, new)
    events: list[tuple[str, str, str]] = []
    bridge = AcpStdioBridge(
        command,
        tmp_path,
        AcpPermissionGate(StopSignal(), _approve),
        event_sink=lambda *event: events.append(event),
    )
    try:
        await bridge.start()
        assert await asyncio.wait_for(bridge.send_prompt("review"), 3) == "After null"
        assert events == [
            ("progress", "Read file", "silent_context"),
            ("progress", "After null", "silent_context"),
        ]
    finally:
        await bridge.close()


async def test_acp_stdout_drains_concurrently_during_permission_wait(tmp_path: Path) -> None:
    command = _command("edit")
    target = '    response = receive()'
    injection = '''    padding = "p" * 200
    for idx in range(1200):
        send(
            method="session/update",
            params={
                "sessionId": "local",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"chunk-{idx}-{padding}"},
                },
            },
        )
    send(
        method="session/update",
        params={
            "sessionId": "local",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "drained-all"},
            },
        },
    )
    response = receive()'''
    assert target in command[2]
    command[2] = command[2].replace(target, injection, 1)
    drained = asyncio.Event()

    def on_event(kind: str, text: str, _policy: str) -> None:
        if kind == "progress" and text == "drained-all":
            drained.set()

    async def confirm_after_drain(request: PermissionRequest) -> dict[str, object]:
        await asyncio.wait_for(drained.wait(), 5)
        return _decision(request, "ui_click")

    bridge = AcpStdioBridge(
        command,
        tmp_path,
        AcpPermissionGate(StopSignal(), confirm_after_drain),
        event_sink=on_event,
    )
    try:
        await bridge.start()
        assert await asyncio.wait_for(bridge.send_prompt("review"), 10) == "drained-all"
    finally:
        await bridge.close()


async def test_cli_large_prompt_concurrent_stdin_stdout_no_deadlock(tmp_path: Path) -> None:
    large_prompt = "X" * (256 * 1024)
    script = r"""
import json, sys
pad = "y" * 200
for idx in range(1200):
    print(json.dumps({"type": "system", "seq": idx, "pad": pad}), flush=True)
data = sys.stdin.buffer.read()
assert len(data) == int(sys.argv[1]) + 1
print(json.dumps({"type": "result", "result": "large-ok", "is_error": False}), flush=True)
"""
    bridge = CliReadOnlyFallbackBridge(
        [sys.executable, "-c", script, str(len(large_prompt))],
        tmp_path,
        StopSignal(),
    )
    try:
        await bridge.start()
        assert await asyncio.wait_for(bridge.send_prompt(large_prompt), 10) == "large-ok"
    finally:
        await bridge.close()


async def test_cancel_task_allowed_after_subdir_deleted_mid_run(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    subdir = root / "ephemeral"
    subdir.mkdir(parents=True)
    command = _command("hang")
    base_py = getattr(sys, "_base_executable", None)
    if isinstance(base_py, str) and Path(base_py).exists():
        command[0] = base_py
    marker = 'send(id=new["id"], result={"sessionId": "local"})'
    assert marker in command[2]
    command[2] = command[2].replace(marker, 'os.chdir("..")\n' + marker, 1)
    cart = AcpCodingCartridge(command, root, StopSignal(), _approve)
    try:
        task_id = await cart.spawn_task("review", "ephemeral")
        await _wait_status(cart, task_id, "running")
        subdir.rmdir()
        assert not subdir.exists()
        assert cart.pre_dispatch_guard("cancel_task", (task_id,), {}, {}).allow
        status = await cart.cancel_task(task_id)
        assert status["status"] == "cancelled"
    finally:
        await cart.close()


async def test_verify_and_summarize_allows_live_progress_without_false_uncertain(
    tmp_path: Path,
) -> None:
    cart = AcpCodingCartridge(_command("hang"), tmp_path, StopSignal(), _approve)
    try:
        _, before, _ = await cart.capture_and_extract()
        task_id = await cart.spawn_task("review")
        await _wait_status(cart, task_id, "running")
        _, after, _ = await cart.capture_and_extract()
        # Simulate live progress arriving between capture and verify_and_summarize
        cart._records[task_id].record("progress", "step 2", "silent_context")
        receipt = await cart.verify_and_summarize(before, after, [])
        assert receipt == "acp: running=1"
        assert await cart.verify_and_summarize(after, after, []) == "acp: unchanged"
        # Forged terminal claim on a live task must still be flagged uncertain
        forged = {"tasks": {task_id: {**after["tasks"][task_id], "status": "completed"}}}
        assert await cart.verify_and_summarize(before, forged, []) == "acp: uncertain"
        # Transitioning from live -> cancelled after capture should also remain non-uncertain
        await cart.cancel_task(task_id)
        assert await cart.verify_and_summarize(before, after, []) == "acp: running=1"
    finally:
        await cart.close()


async def test_shutdown_cleanup_survives_terminate_oserror_and_clears_job_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = AcpStdioBridge(
        _command("hang"), tmp_path, AcpPermissionGate(StopSignal(), _approve)
    )
    await bridge.start()
    prompt_task = asyncio.create_task(bridge.send_prompt("review"))
    await asyncio.sleep(0.05)

    def boom(self: Win32JobObject) -> None:
        raise OSError("simulated terminate failure")

    monkeypatch.setattr(Win32JobObject, "terminate", boom)
    with pytest.raises(OSError, match="simulated terminate failure"):
        await asyncio.wait_for(bridge.close(), 3)
    with pytest.raises((asyncio.CancelledError, OSError)):
        await asyncio.wait_for(prompt_task, 3)
    assert bridge._reading is None
    assert bridge._process.returncode is not None

    if sys.platform == "win32":
        from lingpaw.cartridges.acp_coding import job_object as job_mod

        job = Win32JobObject()
        real_handle = job._handle
        assert real_handle is not None
        monkeypatch.setattr(job_mod._api, "CloseHandle", lambda _h: 0)
        with pytest.raises(OSError):
            job.close()
        assert job._handle is None
        monkeypatch.undo()
        job_mod._api.CloseHandle(real_handle)


async def test_permission_gate_on_stop_ignores_closed_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signal = StopSignal()
    captured: list[Callable[[str, int], None]] = []
    original_register = signal.register_callback

    def spy_register(cb: Callable[[str, int], None]) -> None:
        captured.append(cb)
        original_register(cb)

    monkeypatch.setattr(signal, "register_callback", spy_register)

    async def quick_confirm(request: PermissionRequest) -> dict[str, object]:
        return _decision(request, "ui_click")

    def run_in_temp_loop() -> None:
        loop = asyncio.new_event_loop()
        try:
            gate = AcpPermissionGate(signal, quick_confirm)
            outcome = loop.run_until_complete(
                gate.request_permission(PermissionRequest(1, "s", "read_only", "read"))
            )
            assert outcome == "approved"
        finally:
            loop.close()

    await asyncio.to_thread(run_in_temp_loop)
    assert len(captured) == 1
    # Must not raise RuntimeError even though its captured loop is already closed
    captured[0]("Esc", 1)
