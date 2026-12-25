"""Generic agent tools (web research & untrusted evidence sanitization)."""

from lingpaw.core.tools.web_research import (
    DEFAULT_MAGPIE_WIN32_PATH,
    DEFAULT_MAX_WEB_EVIDENCE_CHARS,
    DEFAULT_MCP_LINE_LIMIT,
    DEFAULT_MCP_TIMEOUT_S,
    MCP_PROTOCOL_VERSION,
    AnySearchHttpClient,
    MagpieMcpSearchClient,
    UntrustedWebSanitizer,
    WebResearchResult,
    WebResearchToolbox,
    resolve_magpie_search_command,
)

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
