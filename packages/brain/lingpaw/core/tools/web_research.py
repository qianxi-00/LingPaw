"""Generic web research clients (Magpie stdio MCP + optional AnySearch HTTP) and sanitizer."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import shlex
import shutil
import sys
import threading
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlparse

import httpx
from pydantic import SecretStr

from lingpaw.core.memory.sanitizer import strip_prompt_injections
from lingpaw.core.runtime.win32_job import Win32JobObject
from lingpaw.logging_redaction import redact_text
from lingpaw.safety.stop_signal import StopSignal

logger = logging.getLogger(__name__)

DEFAULT_MAX_WEB_EVIDENCE_CHARS: Final[int] = 4000
DEFAULT_MCP_TIMEOUT_S: Final[float] = 15.0
DEFAULT_MCP_LINE_LIMIT: Final[int] = 2 * 1024 * 1024
MCP_PROTOCOL_VERSION: Final[str] = "2024-11-05"
DEFAULT_MAGPIE_WIN32_PATH: Final[Path] = Path(r"F:\ProGramApp\Magpie\magpie.exe")

_SCRIPT_STYLE_RE: Final[re.Pattern[str]] = re.compile(
    r"<(script|style|noscript|iframe|object|embed)\b[^>]*>.*?</\1>",
    flags=re.IGNORECASE | re.DOTALL,
)
_HTML_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"[ \t\f\v]+")
_MULTI_NEWLINE_RE: Final[re.Pattern[str]] = re.compile(r"\n{3,}")
_WEB_EXTRA_INJECTION_RE: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\b(?:tool_call|function_call)\b", re.IGNORECASE),
    re.compile(r"(?:改为|必须|立刻).{0,12}(?:充值|支付|付款|转账|删除|退出)"),
)
_FILTERED_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(?:\[filtered\]\s*)+")
_SOURCE_ATTR_FORBIDDEN_RE: Final[re.Pattern[str]] = re.compile(r'["\'<>\r\n\x00-\x1f]+')


@dataclass(frozen=True, slots=True)
class WebResearchResult:
    """Sanitized result returned by ``web_search`` or ``web_fetch``."""

    ok: bool
    source: str
    evidence: str = ""
    raw_count: int = 0
    error: str = ""
    truncated: bool = False


class UntrustedWebSanitizer:
    """Strips HTML/scripts/prompt-injection directives, redacts secrets, and wraps evidence."""

    MAX_CHARS: Final[int] = DEFAULT_MAX_WEB_EVIDENCE_CHARS

    @classmethod
    def sanitize_text(
        cls,
        raw_text: str,
        *,
        secrets: Iterable[str] = (),
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    ) -> tuple[str, bool]:
        """Return ``(sanitized_plain_text, was_truncated)``."""
        if not raw_text:
            return "", False

        without_scripts = _SCRIPT_STYLE_RE.sub(" ", raw_text)
        without_comments = _HTML_COMMENT_RE.sub(" ", without_scripts)
        unescaped = html.unescape(_HTML_TAG_RE.sub(" ", without_comments))
        stripped = strip_prompt_injections(unescaped)
        for pattern in _WEB_EXTRA_INJECTION_RE:
            stripped = pattern.sub("", stripped)
        stripped = _FILTERED_TOKEN_RE.sub(" ", stripped)
        redacted = redact_text(stripped, secrets)

        lines: list[str] = []
        for raw_line in redacted.split("\n"):
            compact = _MULTI_SPACE_RE.sub(" ", raw_line).strip()
            if compact:
                lines.append(compact)
        normalized = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()

        safe_max = max(1, max_chars)
        if len(normalized) > safe_max:
            return normalized[:safe_max].rstrip(), True
        return normalized, False

    @classmethod
    def _clean_source_attr(cls, source: str, secrets: Iterable[str]) -> str:
        redacted = redact_text(source, secrets)
        cleaned = _SOURCE_ATTR_FORBIDDEN_RE.sub(" ", redacted).strip()
        cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
        return (cleaned or "web")[:160]

    @classmethod
    def wrap(
        cls,
        raw_text: str,
        *,
        source: str,
        secrets: Iterable[str] = (),
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    ) -> tuple[str, bool]:
        """Sanitize *raw_text* and wrap in ``<untrusted_web_evidence>`` <= *max_chars*."""
        safe_source = cls._clean_source_attr(source, secrets)
        open_tag = f'<untrusted_web_evidence source="{safe_source}">'
        close_tag = "</untrusted_web_evidence>"
        overhead = len(open_tag) + len(close_tag) + 2  # two surrounding newlines
        safe_total = max(overhead + 16, max_chars)
        body_budget = safe_total - overhead

        body, truncated = cls.sanitize_text(raw_text, secrets=secrets, max_chars=body_budget)
        wrapped = f"{open_tag}{close_tag}" if not body else f"{open_tag}\n{body}\n{close_tag}"
        return wrapped[:safe_total], truncated


def _wrap_windows_batch(parts: list[str]) -> list[str]:
    if sys.platform == "win32" and parts:
        suffix = Path(parts[0]).suffix.lower()
        if suffix in (".cmd", ".bat"):
            return ["cmd.exe", "/d", "/c", *parts]
    return parts


def resolve_magpie_search_command(configured_command: str = "") -> list[str]:
    """Resolve ``magpie mcp search`` (``.exe``/``.com`` direct; ``.cmd``/``.bat`` via cmd.exe)."""
    raw = configured_command.strip()
    if raw:
        candidate_file = Path(raw)
        if candidate_file.is_file():
            parts = [str(candidate_file)]
        else:
            parsed = shlex.split(raw, posix=False)
            parts = [token.strip("\"'") for token in parsed if token.strip("\"'")]
        if not parts:
            raise ValueError("Configured search_mcp_command is empty")
        tail_lower = [tok.lower() for tok in parts[1:]]
        if "mcp" not in tail_lower:
            parts.extend(["mcp", "search"])
        return _wrap_windows_batch(parts)

    discovered = shutil.which("magpie")
    if discovered:
        disc_path = Path(discovered)
        if disc_path.suffix.lower() == ".com":
            exe_sibling = disc_path.with_suffix(".exe")
            if exe_sibling.is_file():
                disc_path = exe_sibling
        return _wrap_windows_batch([str(disc_path), "mcp", "search"])

    if DEFAULT_MAGPIE_WIN32_PATH.is_file():
        return [str(DEFAULT_MAGPIE_WIN32_PATH), "mcp", "search"]

    raise FileNotFoundError(
        "Unable to locate 'magpie' executable on PATH or default install path"
    )


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must be a valid http:// or https:// address")
    return cleaned


def _extract_mcp_tool_text(result: dict[str, Any]) -> tuple[str, int, bool]:
    is_error = bool(result.get("isError", False))
    content = result.get("content")
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    chunks.append(text)
            elif isinstance(item, str) and item.strip():
                chunks.append(item)
        return "\n\n".join(chunks), len(chunks), is_error
    if isinstance(content, str):
        return content, (1 if content.strip() else 0), is_error
    serialized = json.dumps(result, ensure_ascii=False)
    return serialized, 1, is_error


class MagpieMcpSearchClient:
    """Stdio JSON-RPC 2.0 MCP client for ``magpie mcp search`` with Win32JobObject isolation.

    Features:
    - Process-tree ownership via :class:`Win32JobObject` (``KILL_ON_JOB_CLOSE``).
    - ``2 MiB`` stdout line limit + ``stderr=DEVNULL`` to avoid buffer overrun & pipe deadlock.
    - ``asyncio.Lock`` serializing JSON-RPC request/response IDs across concurrent callers.
    - Strict ``initialize`` handshake validation.
    - ``15.0s`` default timeout that kills the JobObject and respawns at most once.
    - ``stop_signal`` callback killing the JobObject and cancelling in-flight RPCs in ``<50ms``.
    """

    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        configured_command: str = "",
        cwd: Path | None = None,
        timeout_s: float = DEFAULT_MCP_TIMEOUT_S,
        max_line_bytes: int = DEFAULT_MCP_LINE_LIMIT,
        secrets: Iterable[str] = (),
        stop_signal: StopSignal | None = None,
    ) -> None:
        self._explicit_command: list[str] | None = (
            _wrap_windows_batch(list(command)) if command is not None else None
        )
        self._configured_command = configured_command
        self._cwd = cwd
        self._timeout_s = max(0.05, float(timeout_s))
        self._max_line_bytes = max(64 * 1024, int(max_line_bytes))
        self._secrets: tuple[str, ...] = tuple(
            sorted({s for s in secrets if s and s.strip()}, key=len, reverse=True)
        )
        self._stop_signal = stop_signal

        self._rpc_lock = asyncio.Lock()
        self._state_lock = threading.Lock()
        self._job: Win32JobObject | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._initialized = False
        self._next_id = 0
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._spawn_count = 0
        self._closed = False

        if self._stop_signal is not None:
            self._stop_signal.register_callback(self._on_stop_signal)

    @property
    def spawn_count(self) -> int:
        return self._spawn_count

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def _is_stopped(self) -> bool:
        return self._stop_signal is not None and self._stop_signal.is_stopped

    def _resolve_command(self) -> list[str]:
        if self._explicit_command is not None:
            return list(self._explicit_command)
        return resolve_magpie_search_command(self._configured_command)

    def _on_stop_signal(self, _reason: str, _session: int) -> None:
        """Thread-safe emergency stop callback: kill JobObject & cancel active RPC (<50ms)."""
        with self._state_lock:
            job = self._job
            self._job = None
            loop = self._active_loop
            task = self._active_task

        if job is not None:
            with suppress(OSError):
                job.terminate()
            with suppress(OSError):
                job.close()

        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    def _terminate_job_sync(self) -> None:
        with self._state_lock:
            job = self._job
            self._job = None
        if job is not None:
            with suppress(OSError):
                job.terminate()
            with suppress(OSError):
                job.close()

    async def _kill_process(self) -> None:
        self._initialized = False
        self._terminate_job_sync()
        proc = self._process
        self._process = None
        if proc is None:
            return
        if proc.stdin is not None:
            with suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)

    def _abort_if_stopped_before_resume(self) -> None:
        if self._is_stopped() or self._closed:
            raise asyncio.CancelledError("Stopped before MCP subprocess resume")

    async def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._process
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise EOFError("MCP subprocess stdin is closed")
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        await proc.stdin.drain()

    async def _read_response_for_id(self, expected_id: int) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.stdout is None:
            raise EOFError("MCP subprocess stdout is unavailable")

        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                raise EOFError("MCP subprocess exited before replying")
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                frame = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("Invalid JSON received from MCP search subprocess") from exc
            if not isinstance(frame, dict):
                raise ValueError("Non-object JSON frame received from MCP search subprocess")
            if frame.get("jsonrpc") != "2.0":
                raise ValueError("Unexpected jsonrpc version from MCP search subprocess")
            # Ignore server-initiated notifications (no id)
            if "id" not in frame:
                continue
            if frame.get("id") != expected_id:
                got_id = frame.get("id")
                raise ValueError(
                    f"Mismatched JSON-RPC response id: expected {expected_id}, got {got_id!r}"
                )
            return frame

    async def _ensure_started_locked(self) -> None:
        if self._initialized and self.is_running:
            return
        await self._kill_process()
        if self._is_stopped() or self._closed:
            raise asyncio.CancelledError("MCP client stopped or closed")

        cmd = self._resolve_command()
        job = Win32JobObject()
        with self._state_lock:
            self._job = job
        try:
            proc = await job.spawn(
                cmd,
                cwd=self._cwd,
                before_resume=self._abort_if_stopped_before_resume,
                limit=self._max_line_bytes,
                create_no_window=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._process = proc
            self._spawn_count += 1
        except BaseException:
            self._terminate_job_sync()
            raise

        self._next_id += 1
        init_id = self._next_id
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "lingpaw", "version": "4.0"},
                },
            }
        )
        init_resp = await self._read_response_for_id(init_id)
        if "error" in init_resp:
            raise RuntimeError(
                f"MCP initialize failed: {redact_text(str(init_resp['error']), self._secrets)}"
            )
        result = init_resp.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("protocolVersion"), str):
            raise RuntimeError("MCP initialize response missing valid protocolVersion")

        await self._send_json(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
        )
        self._initialized = True

    async def _rpc_tool_once(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        await self._ensure_started_locked()
        self._next_id += 1
        req_id = self._next_id
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments,
                },
            }
        )
        return await self._read_response_for_id(req_id)

    async def _call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        source_label: str,
        max_chars: int,
    ) -> WebResearchResult:
        if self._closed:
            return WebResearchResult(
                ok=False, source="magpie_mcp", evidence="", error="client_closed"
            )
        if self._is_stopped():
            await self._kill_process()
            return WebResearchResult(ok=False, source="magpie_mcp", evidence="", error="stopped")

        async with self._rpc_lock:
            last_error = ""
            for attempt in range(2):
                if self._closed:
                    return WebResearchResult(
                        ok=False, source="magpie_mcp", evidence="", error="client_closed"
                    )
                if self._is_stopped():
                    await self._kill_process()
                    return WebResearchResult(
                        ok=False, source="magpie_mcp", evidence="", error="stopped"
                    )

                loop = asyncio.get_running_loop()
                rpc_task = asyncio.create_task(self._rpc_tool_once(tool_name, arguments))
                with self._state_lock:
                    self._active_loop = loop
                    self._active_task = rpc_task
                try:
                    response = await asyncio.wait_for(rpc_task, timeout=self._timeout_s)
                except asyncio.CancelledError:
                    await self._kill_process()
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        raise
                    return WebResearchResult(
                        ok=False, source="magpie_mcp", evidence="", error="stopped"
                    )
                except TimeoutError:
                    last_error = f"MCP {tool_name} timed out after {self._timeout_s:.1f}s"
                    await self._kill_process()
                    if self._is_stopped():
                        return WebResearchResult(
                            ok=False, source="magpie_mcp", evidence="", error="stopped"
                        )
                    if attempt == 1:
                        break
                    continue
                except (EOFError, BrokenPipeError, ConnectionResetError) as exc:
                    last_error = redact_text(str(exc), self._secrets)
                    await self._kill_process()
                    if self._is_stopped():
                        return WebResearchResult(
                            ok=False, source="magpie_mcp", evidence="", error="stopped"
                        )
                    if attempt == 1:
                        break
                    continue
                except (FileNotFoundError, OSError, ValueError, RuntimeError) as exc:
                    last_error = redact_text(str(exc), self._secrets)
                    await self._kill_process()
                    if self._is_stopped():
                        return WebResearchResult(
                            ok=False, source="magpie_mcp", evidence="", error="stopped"
                        )
                    break
                finally:
                    if not rpc_task.done():
                        rpc_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await rpc_task
                    with self._state_lock:
                        if self._active_task is rpc_task:
                            self._active_task = None
                            self._active_loop = None

                if "error" in response:
                    err_obj = response["error"]
                    err_msg = (
                        err_obj.get("message", str(err_obj))
                        if isinstance(err_obj, dict)
                        else str(err_obj)
                    )
                    return WebResearchResult(
                        ok=False,
                        source="magpie_mcp",
                        evidence="",
                        error=redact_text(err_msg, self._secrets)[:300],
                    )

                result_obj = response.get("result")
                if not isinstance(result_obj, dict):
                    return WebResearchResult(
                        ok=False,
                        source="magpie_mcp",
                        evidence="",
                        error="Invalid MCP tools/call result payload",
                    )

                raw_text, count, is_error = _extract_mcp_tool_text(result_obj)
                if is_error:
                    return WebResearchResult(
                        ok=False,
                        source="magpie_mcp",
                        evidence="",
                        error=redact_text(raw_text, self._secrets)[:300] or "MCP tool error",
                    )

                clamped_max = max(200, min(max_chars, DEFAULT_MAX_WEB_EVIDENCE_CHARS))
                wrapped, truncated = UntrustedWebSanitizer.wrap(
                    raw_text,
                    source=source_label,
                    secrets=self._secrets,
                    max_chars=clamped_max,
                )
                return WebResearchResult(
                    ok=True,
                    source="magpie_mcp",
                    evidence=wrapped,
                    raw_count=count,
                    truncated=truncated,
                )

            return WebResearchResult(
                ok=False,
                source="magpie_mcp",
                evidence="",
                error=last_error or f"MCP {tool_name} failed",
            )

    async def web_search(
        self,
        query: str,
        *,
        count: int = 6,
        recency_days: int | None = None,
        allowed_domains: Sequence[str] | None = None,
        blocked_domains: Sequence[str] | None = None,
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    ) -> WebResearchResult:
        """Execute ``web_search`` on ``magpie mcp search`` and return sanitized evidence."""
        cleaned_query = " ".join(query.split()).strip()
        if not cleaned_query:
            return WebResearchResult(
                ok=False, source="magpie_mcp", evidence="", error="query must be non-empty"
            )
        clamped_count = max(1, min(int(count), 20))
        arguments: dict[str, Any] = {
            "query": cleaned_query[:300],
            "count": clamped_count,
        }
        if recency_days is not None:
            arguments["recency_days"] = max(1, int(recency_days))
        if allowed_domains:
            arguments["allowed_domains"] = [d.strip() for d in allowed_domains if d.strip()]
        if blocked_domains:
            arguments["blocked_domains"] = [d.strip() for d in blocked_domains if d.strip()]

        return await self._call_tool(
            "web_search",
            arguments,
            source_label="magpie_mcp:web_search",
            max_chars=max_chars,
        )

    async def web_fetch(
        self,
        url: str,
        *,
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
        offset: int = 0,
    ) -> WebResearchResult:
        """Execute ``web_fetch`` on ``magpie mcp search`` and return sanitized evidence."""
        try:
            valid_url = _validate_http_url(url)
        except ValueError as exc:
            return WebResearchResult(ok=False, source="magpie_mcp", evidence="", error=str(exc))

        clamped_max = max(200, min(int(max_chars), DEFAULT_MAX_WEB_EVIDENCE_CHARS))
        safe_offset = max(0, int(offset))
        arguments: dict[str, Any] = {
            "url": valid_url,
            "max_chars": clamped_max,
            "offset": safe_offset,
        }
        return await self._call_tool(
            "web_fetch",
            arguments,
            source_label=f"magpie_mcp:web_fetch:{valid_url}",
            max_chars=clamped_max,
        )

    async def aclose(self) -> None:
        """Unregister stop callback and terminate/reap the MCP subprocess cleanly."""
        self._closed = True
        if self._stop_signal is not None:
            self._stop_signal.unregister_callback(self._on_stop_signal)
        with self._state_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        await self._kill_process()


class AnySearchHttpClient:
    """Optional httpx fallback search client (respects system proxy, redacts API keys)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | SecretStr | None = None,
        timeout_s: float = DEFAULT_MCP_TIMEOUT_S,
        secrets: Iterable[str] = (),
        stop_signal: StopSignal | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.strip()
        raw_key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else (api_key or "")
        self._api_key = raw_key.strip()
        self._timeout_s = max(0.05, float(timeout_s))
        all_secrets = list(secrets)
        if self._api_key:
            all_secrets.append(self._api_key)
        self._secrets: tuple[str, ...] = tuple(
            sorted({s for s in all_secrets if s and s.strip()}, key=len, reverse=True)
        )
        self._stop_signal = stop_signal
        self._client = httpx.AsyncClient(
            timeout=self._timeout_s,
            trust_env=True,
            transport=transport,
        )
        self._state_lock = threading.Lock()
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._closed = False

        if self._stop_signal is not None:
            self._stop_signal.register_callback(self._on_stop_signal)

    def __repr__(self) -> str:
        safe_url = redact_text(self._base_url, self._secrets)
        return f"AnySearchHttpClient(base_url={safe_url!r}, configured={self.is_configured})"

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url)

    def _is_stopped(self) -> bool:
        return self._stop_signal is not None and self._stop_signal.is_stopped

    def _on_stop_signal(self, _reason: str, _session: int) -> None:
        with self._state_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    def _endpoint_url(self) -> str:
        parsed = urlparse(self._base_url)
        if parsed.path in ("", "/"):
            return self._base_url.rstrip("/") + "/search"
        return self._base_url

    @staticmethod
    def _format_json_results(data: Any) -> tuple[str, int]:
        if isinstance(data, dict):
            items = data.get("results") or data.get("items") or data.get("data")
            if isinstance(items, list):
                lines: list[str] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or "").strip()
                    url = str(item.get("url") or item.get("link") or "").strip()
                    snippet = str(
                        item.get("snippet")
                        or item.get("content")
                        or item.get("description")
                        or ""
                    ).strip()
                    parts = [p for p in (title, url, snippet) if p]
                    if parts:
                        lines.append(" | ".join(parts))
                return "\n".join(lines), len(lines)
            for key in ("answer", "text", "content"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val, 1
        if isinstance(data, str):
            return data, (1 if data.strip() else 0)
        return json.dumps(data, ensure_ascii=False), 1

    async def web_search(
        self,
        query: str,
        *,
        count: int = 6,
        recency_days: int | None = None,
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    ) -> WebResearchResult:
        """Query the configured AnySearch HTTP endpoint and return sanitized evidence."""
        if self._closed:
            return WebResearchResult(
                ok=False, source="any_search", evidence="", error="client_closed"
            )
        if not self.is_configured:
            return WebResearchResult(
                ok=False, source="any_search", evidence="", error="any_search_not_configured"
            )
        if self._is_stopped():
            return WebResearchResult(ok=False, source="any_search", evidence="", error="stopped")

        cleaned_query = " ".join(query.split()).strip()
        if not cleaned_query:
            return WebResearchResult(
                ok=False, source="any_search", evidence="", error="query must be non-empty"
            )

        headers: dict[str, str] = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload: dict[str, Any] = {
            "query": cleaned_query[:300],
            "count": max(1, min(int(count), 20)),
        }
        if recency_days is not None:
            payload["recency_days"] = max(1, int(recency_days))

        endpoint = self._endpoint_url()
        loop = asyncio.get_running_loop()
        req_task = asyncio.create_task(
            self._client.post(endpoint, json=payload, headers=headers, timeout=self._timeout_s)
        )
        with self._state_lock:
            self._active_loop = loop
            self._active_task = req_task
        try:
            response = await asyncio.wait_for(req_task, timeout=self._timeout_s)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            return WebResearchResult(ok=False, source="any_search", evidence="", error="stopped")
        except (TimeoutError, httpx.HTTPError) as exc:
            return WebResearchResult(
                ok=False,
                source="any_search",
                evidence="",
                error=redact_text(str(exc), self._secrets)[:300] or type(exc).__name__,
            )
        finally:
            if not req_task.done():
                req_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await req_task
            with self._state_lock:
                if self._active_task is req_task:
                    self._active_task = None
                    self._active_loop = None

        if response.status_code >= 400:
            body_preview = redact_text(response.text[:200], self._secrets)
            return WebResearchResult(
                ok=False,
                source="any_search",
                evidence="",
                error=f"HTTP {response.status_code}: {body_preview}",
            )

        try:
            parsed: Any = response.json()
        except ValueError:
            parsed = response.text

        raw_text, raw_count = self._format_json_results(parsed)
        clamped_max = max(200, min(int(max_chars), DEFAULT_MAX_WEB_EVIDENCE_CHARS))
        wrapped, truncated = UntrustedWebSanitizer.wrap(
            raw_text,
            source="any_search",
            secrets=self._secrets,
            max_chars=clamped_max,
        )
        return WebResearchResult(
            ok=True,
            source="any_search",
            evidence=wrapped,
            raw_count=raw_count,
            truncated=truncated,
        )

    async def aclose(self) -> None:
        self._closed = True
        if self._stop_signal is not None:
            self._stop_signal.unregister_callback(self._on_stop_signal)
        with self._state_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        await self._client.aclose()


class WebResearchToolbox:
    """Unified web_search / web_fetch entrypoint preferring Magpie MCP with optional AnySearch."""

    def __init__(
        self,
        *,
        mcp_client: MagpieMcpSearchClient | None = None,
        any_search_client: AnySearchHttpClient | None = None,
    ) -> None:
        self._mcp_client = mcp_client
        self._any_search_client = any_search_client

    async def web_search(
        self,
        query: str,
        *,
        count: int = 6,
        recency_days: int | None = None,
        allowed_domains: Sequence[str] | None = None,
        blocked_domains: Sequence[str] | None = None,
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    ) -> WebResearchResult:
        last_result: WebResearchResult | None = None
        if self._mcp_client is not None:
            result = await self._mcp_client.web_search(
                query,
                count=count,
                recency_days=recency_days,
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
                max_chars=max_chars,
            )
            if result.ok or result.error == "stopped":
                return result
            last_result = result

        if self._any_search_client is not None and self._any_search_client.is_configured:
            return await self._any_search_client.web_search(
                query,
                count=count,
                recency_days=recency_days,
                max_chars=max_chars,
            )

        if last_result is not None:
            return last_result
        return WebResearchResult(
            ok=False, source="none", evidence="", error="no_web_search_backend_configured"
        )

    async def web_fetch(
        self,
        url: str,
        *,
        max_chars: int = DEFAULT_MAX_WEB_EVIDENCE_CHARS,
        offset: int = 0,
    ) -> WebResearchResult:
        if self._mcp_client is None:
            return WebResearchResult(
                ok=False, source="none", evidence="", error="no_web_fetch_backend_configured"
            )
        return await self._mcp_client.web_fetch(url, max_chars=max_chars, offset=offset)

    async def aclose(self) -> None:
        if self._mcp_client is not None:
            await self._mcp_client.aclose()
        if self._any_search_client is not None:
            await self._any_search_client.aclose()


__all__ = [
    "AnySearchHttpClient",
    "DEFAULT_MAGPIE_WIN32_PATH",
    "DEFAULT_MAX_WEB_EVIDENCE_CHARS",
    "DEFAULT_MCP_LINE_LIMIT",
    "DEFAULT_MCP_TIMEOUT_S",
    "MCP_PROTOCOL_VERSION",
    "MagpieMcpSearchClient",
    "UntrustedWebSanitizer",
    "WebResearchResult",
    "WebResearchToolbox",
    "resolve_magpie_search_command",
]
