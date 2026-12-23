"""One trusted, host-configured executable and one workspace per coding task."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, Protocol

from lingpaw.safety.stop_signal import StopSignal

from .job_object import Win32JobObject
from .models import (
    SUPPORTED_ACP_PROTOCOL_VERSIONS,
    AcpCapabilities,
    AcpInitializeResult,
    EventSink,
    PermissionActionKind,
    PermissionRequest,
    compact,
)
from .permission_gate import AcpPermissionGate


class CodingAgentBridge(Protocol):
    async def start(self) -> AcpInitializeResult | None: ...

    async def send_prompt(self, prompt: str) -> str: ...

    async def cancel(self) -> None: ...

    async def close(self) -> None: ...


class _ProcessBridge:
    def __init__(
        self,
        command: Sequence[str],
        workspace_path: Path,
        stop_signal: StopSignal,
        event_sink: EventSink | None,
    ) -> None:
        if isinstance(command, str) or not command or not command[0]:
            raise ValueError("Provide a trusted executable and arguments, not a shell string")
        self._command = tuple(command)
        self._cwd = workspace_path.resolve(strict=True)
        if not self._cwd.is_dir():
            raise NotADirectoryError(self._cwd)
        self._stop = stop_signal
        self._epoch = stop_signal.session_counter
        self._emit = event_sink or (lambda kind, text, policy: None)
        self._job: Win32JobObject | None = None
        self._spawn: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[bytes] | None = None
        self._write_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._prompt_sent = False
        self._finished = False

    def _check_active(self) -> None:
        if self._closing or self._stop.is_stopped or self._epoch != self._stop.session_counter:
            raise asyncio.CancelledError

    def _on_stop(self, _reason: str, _counter: int) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._begin_close)

    async def start(self) -> AcpInitializeResult | None:
        self._check_active()
        if self._spawn is not None:
            raise RuntimeError("Bridge already started")
        self._loop = asyncio.get_running_loop()
        self._stop.register_callback(self._on_stop)
        try:
            self._check_active()
            self._job = Win32JobObject()
            self._spawn = asyncio.create_task(
                self._job.spawn(self._command, self._cwd, self._check_active)
            )
            await asyncio.shield(self._spawn)
            self._check_active()
            async with asyncio.timeout(10):
                return await self._initialize()
        except BaseException:
            await self.close()
            raise

    async def _initialize(self) -> AcpInitializeResult | None:
        return None

    async def send_prompt(self, prompt: str) -> str:
        self._check_active()
        if self._spawn is None or not self._spawn.done() or self._prompt_sent:
            raise RuntimeError("Expected one prompt per started bridge")
        self._prompt_sent = True
        try:
            summary = await self._prompt(prompt)
            self._check_active()
            self._finished = True
            return summary
        finally:
            await self.close()

    async def _prompt(self, prompt: str) -> str:
        raise NotImplementedError

    @property
    def _process(self) -> asyncio.subprocess.Process:
        if self._spawn is None:
            raise RuntimeError("Agent not started")
        return self._spawn.result()

    async def _write(self, data: bytes) -> None:
        async with self._write_lock:
            stream = self._process.stdin
            if stream is None:
                raise BrokenPipeError
            stream.write(data)
            await stream.drain()

    async def _read(self) -> dict[str, Any] | None:
        stream = self._process.stdout
        if stream is None:
            raise BrokenPipeError
        reading = asyncio.create_task(stream.readline())
        self._reading = reading
        try:
            line = await reading
        finally:
            if not reading.done():
                reading.cancel()
                with suppress(asyncio.CancelledError, OSError, ValueError):
                    await reading
            if self._reading is reading:
                self._reading = None
        self._check_active()
        if not line:
            return None
        frame = json.loads(line.decode("utf-8"))
        if not isinstance(frame, dict):
            raise ValueError("Expected a JSON object from agent")
        return frame

    async def _notify_cancel(self) -> None:
        pass

    async def _shutdown(self) -> None:
        self._stop.unregister_callback(self._on_stop)
        if self._job is None:
            return
        process: asyncio.subprocess.Process | None = None
        try:
            if self._spawn is None:
                return
            try:
                process = await self._spawn
            except (Exception, asyncio.CancelledError):
                return
            if not self._finished and process.returncode is None:
                with suppress(TimeoutError, OSError):
                    async with asyncio.timeout(0.15):
                        await self._notify_cancel()
            self._job.terminate()
        finally:
            try:
                self._job.close()
            finally:
                if self._reading is not None:
                    self._reading.cancel()
                    with suppress(asyncio.CancelledError, OSError, ValueError):
                        await self._reading
                if process is not None:
                    if process.returncode is None:
                        with suppress(ProcessLookupError, OSError):
                            process.kill()
                    if process.stdin is not None:
                        process.stdin.close()
                    if process.stdout is not None and not process.stdout.at_eof():
                        with suppress(OSError):
                            await process.stdout.read()
                    await process.wait()

    def _begin_close(self) -> asyncio.Task[None]:
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        return self._closing

    async def cancel(self) -> None:
        await asyncio.shield(self._begin_close())

    async def close(self) -> None:
        await self.cancel()


def _action_kind(tool: Mapping[str, Any]) -> PermissionActionKind:
    kind = tool.get("kind")
    if kind in ("delete", "irreversible"):
        return "irreversible"
    if kind in ("read", "search", "read_only"):
        return "read_only"
    return "write_or_exec"


class AcpStdioBridge(_ProcessBridge):
    """Serial ACP requests with bidirectional JSON-RPC on newline-delimited stdio."""

    def __init__(
        self,
        command: Sequence[str],
        workspace_path: Path,
        permission_gate: AcpPermissionGate,
        *,
        event_sink: EventSink | None = None,
        protocol_version: str = "1",
    ) -> None:
        super().__init__(command, workspace_path, permission_gate.stop_signal, event_sink)
        if protocol_version not in SUPPORTED_ACP_PROTOCOL_VERSIONS:
            raise ValueError("Unsupported ACP protocol version")
        self._version = protocol_version
        self._gate = permission_gate
        self._session_id = ""
        self._next_id = 0
        self._summary = ""
        self._permissions: set[asyncio.Task[None]] = set()

    async def _send(self, **fields: object) -> None:
        frame = json.dumps({"jsonrpc": "2.0", **fields}, separators=(",", ":"))
        await self._write(frame.encode() + b"\n")

    async def _initialize(self) -> AcpInitializeResult:
        capabilities = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
        result = await self._call(
            "initialize",
            protocolVersion=int(self._version) if self._version.isdigit() else self._version,
            clientCapabilities=capabilities,
        )
        version = str(result.get("protocolVersion"))
        if version not in SUPPORTED_ACP_PROTOCOL_VERSIONS:
            raise ValueError("Unsupported ACP protocol version")
        caps = result.get("agentCapabilities", result.get("capabilities"))
        if not isinstance(caps, dict) or not isinstance(caps.get("promptCapabilities", {}), dict):
            raise ValueError("Invalid ACP capabilities")
        session = await self._call("session/new", cwd=str(self._cwd), mcpServers=[])
        session_id = session.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("Missing ACP session ID")
        self._session_id = session_id
        return AcpInitializeResult(
            version,
            AcpCapabilities(caps.get("loadSession") is True, caps.get("promptCapabilities", {})),
        )

    async def _prompt(self, prompt: str) -> str:
        if not self._session_id:
            raise RuntimeError("No initialized session")
        result = await self._call(
            "session/prompt", sessionId=self._session_id, prompt=[{"type": "text", "text": prompt}]
        )
        reason = result.get("stopReason")
        if reason == "cancelled":
            raise asyncio.CancelledError
        if reason != "end_turn":
            raise RuntimeError("Incomplete ACP turn")
        return self._summary or "end_turn"

    async def _call(self, method: str, **params: object) -> dict[str, Any]:
        self._check_active()
        self._next_id += 1
        await self._send(id=self._next_id, method=method, params=params)
        read_task: asyncio.Task[dict[str, Any] | None] | None = None
        try:
            while True:
                if read_task is None:
                    read_task = asyncio.create_task(self._read())
                waiters: set[asyncio.Task[Any]] = {read_task, *self._permissions}
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                for perm_task in list(self._permissions):
                    if perm_task in done:
                        self._permissions.discard(perm_task)
                        perm_task.result()
                if read_task in done:
                    frame = read_task.result()
                    read_task = None
                    if frame is None:
                        raise EOFError("Agent exited before replying")
                    if frame.get("jsonrpc") != "2.0":
                        raise ValueError("Invalid JSON-RPC version")
                    if "method" not in frame:
                        if type(frame.get("id")) is not int or frame["id"] != self._next_id:
                            raise ValueError("Unexpected JSON-RPC response ID")
                        result = frame.get("result")
                        if "error" in frame or not isinstance(result, dict):
                            raise RuntimeError(f"ACP {method} failed")
                        return result
                    await self._incoming(frame)
        finally:
            if read_task is not None:
                if not read_task.done():
                    read_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await read_task
            for perm_task in list(self._permissions):
                if not perm_task.done():
                    perm_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await perm_task
            self._permissions.clear()

    async def _incoming(self, frame: Mapping[str, Any]) -> None:
        method = frame["method"]
        raw_params = frame.get("params")
        params = {} if raw_params is None else raw_params
        if not isinstance(params, Mapping):
            raise ValueError("Invalid JSON-RPC params")
        if method in ("session/update", "session/request_permission") and (
            not self._session_id or params.get("sessionId") != self._session_id
        ):
            raise ValueError("ACP session mismatch")
        if "id" not in frame:
            if method == "session/update":
                update = params.get("update")
                if isinstance(update, Mapping):
                    content = update.get("content")
                    text = content.get("text") if isinstance(content, Mapping) else None
                    if not isinstance(text, str) or not text:
                        text = update.get("title")
                    if isinstance(text, str):
                        summary = compact(text)
                        if summary:
                            self._summary = summary
                            self._emit("progress", self._summary, "silent_context")
            return
        request_id = frame["id"]
        if type(request_id) not in (str, int):
            raise ValueError("Bad server request ID")
        if method != "session/request_permission":
            await self._send(id=request_id, error={"code": -32601, "message": "Method not found"})
            return
        self._permissions.add(asyncio.create_task(self._request_permission(request_id, params)))

    async def _request_permission(self, request_id: int | str, params: Mapping[str, Any]) -> None:
        tool = params["toolCall"]
        title = compact(tool["title"])
        if not title:
            raise ValueError("Missing ACP permission title")
        request = PermissionRequest(request_id, self._session_id, _action_kind(tool), title)
        self._emit("permission_requested", title, "hard_pause")
        outcome = await self._gate.request_permission(request)
        self._check_active()
        desired = "allow_once" if outcome == "approved" else "reject_once"
        options = params["options"]
        choices = [option["optionId"] for option in options if option["kind"] == desired]
        response = {"outcome": "cancelled"}
        if (
            choices
            and isinstance(choices[0], str)
            and choices[0]
            and sum(option["optionId"] == choices[0] for option in options) == 1
        ):
            response = {"outcome": "selected", "optionId": choices[0]}
        if outcome == "approved" and response["outcome"] != "selected":
            outcome = "denied"
        await self._send(id=request_id, result={"outcome": response})
        if outcome != "approved":
            self._emit("permission_denied", outcome, "hard_pause")
            raise PermissionError(outcome)
        self._emit("permission_approved", title, "silent_context")

    async def _notify_cancel(self) -> None:
        pending = tuple(self._permissions)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._session_id:
            await self._send(method="session/cancel", params={"sessionId": self._session_id})
            await self._process.wait()


_BLOCKED_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--dangerously-bypass-approvals-and-sandbox",
        "--yolo",
        "-y",
        "--no-approval",
        "--no-approvals",
        "--no-permissions",
        "--no-confirm",
        "--yes",
        "--trust-all-tools",
        "--bypass-approvals",
        "--skip-permissions",
        "--skip-approval",
        "--auto-approve",
        "--auto-accept",
        "--full-auto",
        "--approval-mode",
        "--approval-policy",
        "--ask-for-approval",
        "-a",
        "--no-sandbox",
        "--disable-sandbox",
        "--sandbox",
        "-s",
        "--bypass-permissions",
        "--permission-mode",
        "--tools",
        "--allowedtools",
        "--allowed-tools",
        "--mcp-config",
        "--settings",
        "--config",
        "--",
    }
)


class CliReadOnlyFallbackBridge(_ProcessBridge):
    """For trusted stream-json CLIs honoring --tools. No OS or per-action enforcement."""

    def __init__(
        self,
        command: Sequence[str],
        workspace_path: Path,
        stop_signal: StopSignal,
        *,
        read_only: bool = True,
        event_sink: EventSink | None = None,
    ) -> None:
        if read_only is not True:
            raise ValueError("CLI fallback is read-only")
        for argument in command:
            flag = argument.strip().casefold().replace("_", "-").partition("=")[0]
            if flag in _BLOCKED_FLAGS or flag.startswith("--dangerously-"):
                raise ValueError("Unsafe CLI approval or sandbox option")
        super().__init__(command, workspace_path, stop_signal, event_sink)
        self._command += (
            "--print", "--verbose", "--output-format", "stream-json", "--tools", "Read,Glob,Grep",
            "--strict-mcp-config", "--disable-slash-commands",
        )

    @property
    def read_only(self) -> Literal[True]:
        return True

    async def _write_prompt(self, prompt: str) -> None:
        stream = self._process.stdin
        if stream is None:
            raise BrokenPipeError
        data = prompt.encode("utf-8") + b"\n"
        try:
            for offset in range(0, len(data), 16384):
                self._check_active()
                await self._write(data[offset : offset + 16384])
        finally:
            stream.close()

    async def _prompt(self, prompt: str) -> str:
        writer = asyncio.create_task(self._write_prompt(prompt))
        summary = ""
        try:
            while (frame := await self._read()) is not None:
                if frame.get("type") == "result":
                    if frame.get("is_error") is not False or not isinstance(
                        frame.get("result"), str
                    ):
                        raise RuntimeError("CLI analysis failed")
                    summary = compact(frame["result"])
                elif frame.get("type") == "assistant":
                    for block in frame["message"]["content"]:
                        if block["type"] == "text":
                            self._emit("progress", compact(block["text"]), "silent_context")
                        elif block["type"] == "tool_use" and block["name"] not in (
                            "Read",
                            "Glob",
                            "Grep",
                        ):
                            raise PermissionError("Non-read-only CLI tool")
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer
        finally:
            if not writer.done():
                writer.cancel()
            with suppress(asyncio.CancelledError, BrokenPipeError, ConnectionResetError, OSError):
                await writer
        if await self._process.wait() != 0 or not summary:
            raise RuntimeError("Missing successful CLI result")
        return summary
