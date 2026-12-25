"""SQLite FTS5 trigram derived index with WAL, write lock, safe escaping, and auto-rebuild."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Final

from lingpaw.core.memory.backend import MemoryScope, MemorySearchHit
from lingpaw.core.memory.sanitizer import (
    LOG_DATE_PATTERN,
    MEMORY_FILENAME,
    SLUG_PATTERN,
    SOUL_FILENAME,
    USER_FILENAME,
    is_symlink_or_junction,
    is_windows_reserved_name,
)

logger = logging.getLogger(__name__)

INDEX_FILENAME: Final[str] = "index.sqlite"
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]+")
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^\s*#{1,3}\s+(.+?)\s*$")
_SNIPPET_WINDOW: Final[int] = 160

_SCHEMA_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS docs_meta (
    id INTEGER PRIMARY KEY,
    doc_path TEXT UNIQUE NOT NULL,
    layer TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    title,
    body,
    content='docs_meta',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS docs_meta_ai AFTER INSERT ON docs_meta BEGIN
    INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

CREATE TRIGGER IF NOT EXISTS docs_meta_ad AFTER DELETE ON docs_meta BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, body)
    VALUES('delete', old.id, old.title, old.body);
END;

CREATE TRIGGER IF NOT EXISTS docs_meta_au AFTER UPDATE ON docs_meta BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, body)
    VALUES('delete', old.id, old.title, old.body);
    INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
"""


def extract_markdown_title(doc_path: str, body: str) -> str:
    """Extract first Markdown heading or fall back to canonical document path."""
    for line in body.splitlines()[:12]:
        match = _HEADING_RE.match(line)
        if match:
            return match.group(1)[:120]
    return doc_path


def escape_fts5_phrase_query(query: str) -> tuple[str | None, tuple[str, ...]]:
    """Build a safe double-quoted FTS5 phrase query, or return None if trigram cannot match."""
    cleaned = _CONTROL_RE.sub(" ", query).strip()
    if not cleaned:
        return None, ()
    tokens = tuple(tok for tok in cleaned.split() if tok)
    if not tokens:
        return None, ()
    # SQLite FTS5 trigram requires >= 3 characters per matched phrase token
    if any(len(tok) < 3 for tok in tokens):
        return None, tokens
    quoted = " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
    return quoted, tokens


def _escape_like_term(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _make_snippet(body: str, title: str, tokens: tuple[str, ...]) -> str:
    source = body.strip() or title.strip()
    if not source:
        return ""
    lowered = source.lower()
    pos = -1
    for token in tokens:
        idx = lowered.find(token.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        compact = " ".join(source.split())
        return compact[:_SNIPPET_WINDOW]
    start = max(0, pos - 40)
    end = min(len(source), start + _SNIPPET_WINDOW)
    excerpt = " ".join(source[start:end].split())
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(source) else ""
    return f"{prefix}{excerpt}{suffix}"


def _scope_sql_clause(scope: MemoryScope) -> tuple[str, tuple[str, ...]]:
    if scope == "logs":
        return "doc_path LIKE ?", ("logs/%",)
    if scope == "wiki":
        return "doc_path LIKE ?", ("wiki/%",)
    if scope == "skills":
        return "doc_path LIKE ?", ("skills/%",)
    return "1=1", ()


def iter_indexable_memory_files(root_dir: Path) -> Iterator[tuple[str, str, Path]]:
    """Yield ``(rel_path, layer, abs_path)`` for all allowlisted non-symlink Markdown files."""
    if not root_dir.exists() or is_symlink_or_junction(root_dir):
        return

    for name, layer in (
        (SOUL_FILENAME, "L3"),
        (USER_FILENAME, "L3"),
        (MEMORY_FILENAME, "L2"),
    ):
        path = root_dir / name
        if not is_symlink_or_junction(path) and path.is_file():
            yield name, layer, path

    wiki_dir = root_dir / "wiki"
    if wiki_dir.is_dir() and not is_symlink_or_junction(wiki_dir):
        for entry in sorted(wiki_dir.iterdir(), key=lambda p: p.name):
            if is_symlink_or_junction(entry) or not entry.is_file():
                continue
            if not entry.name.endswith(".md"):
                continue
            slug = entry.name[:-3]
            if SLUG_PATTERN.fullmatch(slug) and not is_windows_reserved_name(slug):
                yield f"wiki/{entry.name}", "L2", entry

    skills_dir = root_dir / "skills"
    if skills_dir.is_dir() and not is_symlink_or_junction(skills_dir):
        for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
            if is_symlink_or_junction(entry) or not entry.is_dir():
                continue
            slug = entry.name
            if not (SLUG_PATTERN.fullmatch(slug) and not is_windows_reserved_name(slug)):
                continue
            skill_file = entry / "SKILL.md"
            if not is_symlink_or_junction(skill_file) and skill_file.is_file():
                yield f"skills/{slug}/SKILL.md", "L2", skill_file

    logs_dir = root_dir / "logs"
    if logs_dir.is_dir() and not is_symlink_or_junction(logs_dir):
        for entry in sorted(logs_dir.iterdir(), key=lambda p: p.name):
            if is_symlink_or_junction(entry) or not entry.is_file():
                continue
            if LOG_DATE_PATTERN.fullmatch(entry.name):
                yield f"logs/{entry.name}", "L1", entry


class MemorySqliteIndex:
    """Thread-safe SQLite WAL + FTS5 trigram index derived from local Markdown files."""

    def __init__(self, root_dir: Path) -> None:
        self._root_dir = root_dir
        self._db_path = root_dir / INDEX_FILENAME
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._ensure_ready()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _open_connection(self) -> sqlite3.Connection:
        self._root_dir.mkdir(parents=True, exist_ok=True)
        if is_symlink_or_junction(self._db_path):
            raise sqlite3.DatabaseError("Refusing to open symlinked index.sqlite")
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except BaseException:
            with suppress(Exception):
                conn.close()
            raise

    def _close_conn_unlocked(self) -> None:
        if self._conn is not None:
            with suppress(Exception):
                self._conn.close()
            self._conn = None

    def _purge_db_files_unlocked(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self._db_path}{suffix}")
            if not is_symlink_or_junction(target):
                with suppress(OSError):
                    target.unlink()

    def _ensure_ready(self) -> None:
        with self._lock:
            conn: sqlite3.Connection | None = None
            try:
                conn = self._open_connection()
                check_row = conn.execute("PRAGMA quick_check(1);").fetchone()
                if check_row is None or str(check_row[0]).lower() != "ok":
                    raise sqlite3.DatabaseError("SQLite quick_check failed")
                conn.executescript(_SCHEMA_SQL)
                # Smoke-check FTS5 shadow integrity
                conn.execute("SELECT COUNT(*) FROM docs_meta").fetchone()
                conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()
                self._conn = conn
            except sqlite3.DatabaseError as exc:
                logger.warning(
                    "Corrupt or unusable memory index at %s (%s); rebuilding from Markdown.",
                    self._db_path,
                    exc,
                )
                if conn is not None:
                    with suppress(Exception):
                        conn.close()
                self._close_conn_unlocked()
                self._purge_db_files_unlocked()
                fresh = self._open_connection()
                fresh.executescript(_SCHEMA_SQL)
                self._conn = fresh
                self._sync_from_disk_unlocked()

    def _get_conn_unlocked(self) -> sqlite3.Connection:
        if self._conn is None:
            self._ensure_ready()
        assert self._conn is not None
        return self._conn

    def _rebuild_unlocked(self) -> int:
        self._close_conn_unlocked()
        self._purge_db_files_unlocked()
        conn = self._open_connection()
        conn.executescript(_SCHEMA_SQL)
        self._conn = conn
        return self._sync_from_disk_unlocked()

    def rebuild(self) -> int:
        """Drop and recreate ``index.sqlite`` losslessly from disk Markdown files."""
        with self._lock:
            return self._rebuild_unlocked()

    def sync_from_disk(self) -> int:
        """Incrementally sync added, modified, and deleted Markdown files into SQLite."""
        with self._lock:
            try:
                return self._sync_from_disk_unlocked()
            except sqlite3.DatabaseError as exc:
                logger.warning("Memory index sync error (%s); rebuilding.", exc)
                return self._rebuild_unlocked()

    def _sync_from_disk_unlocked(self) -> int:
        conn = self._get_conn_unlocked()
        existing: dict[str, tuple[int, int]] = {}
        for row in conn.execute("SELECT doc_path, mtime_ns, size_bytes FROM docs_meta"):
            existing[str(row["doc_path"])] = (int(row["mtime_ns"]), int(row["size_bytes"]))

        seen_paths: set[str] = set()
        with conn:
            for rel_path, layer, abs_path in iter_indexable_memory_files(self._root_dir):
                seen_paths.add(rel_path)
                try:
                    stat = abs_path.stat()
                except OSError:
                    continue
                prev = existing.get(rel_path)
                if prev == (stat.st_mtime_ns, stat.st_size):
                    continue
                try:
                    body = abs_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                title = extract_markdown_title(rel_path, body)
                conn.execute(
                    """
                    INSERT INTO docs_meta(doc_path, layer, mtime_ns, size_bytes, title, body)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(doc_path) DO UPDATE SET
                        layer = excluded.layer,
                        mtime_ns = excluded.mtime_ns,
                        size_bytes = excluded.size_bytes,
                        title = excluded.title,
                        body = excluded.body
                    """,
                    (rel_path, layer, stat.st_mtime_ns, stat.st_size, title, body),
                )

            stale_paths = [p for p in existing if p not in seen_paths]
            for stale in stale_paths:
                conn.execute("DELETE FROM docs_meta WHERE doc_path = ?", (stale,))

        row_count = conn.execute("SELECT COUNT(*) FROM docs_meta").fetchone()
        return int(row_count[0]) if row_count is not None else 0

    def upsert_document(
        self,
        doc_path: str,
        layer: str,
        body: str,
        *,
        mtime_ns: int,
        size_bytes: int,
    ) -> None:
        """Insert or update a single document row (trigger updates FTS5 in O(1))."""
        title = extract_markdown_title(doc_path, body)
        with self._lock:
            try:
                conn = self._get_conn_unlocked()
                with conn:
                    conn.execute(
                        """
                        INSERT INTO docs_meta(doc_path, layer, mtime_ns, size_bytes, title, body)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(doc_path) DO UPDATE SET
                            layer = excluded.layer,
                            mtime_ns = excluded.mtime_ns,
                            size_bytes = excluded.size_bytes,
                            title = excluded.title,
                            body = excluded.body
                        """,
                        (doc_path, layer, mtime_ns, size_bytes, title, body),
                    )
            except sqlite3.DatabaseError as exc:
                logger.warning("Memory index upsert failed (%s); rebuilding.", exc)
                self._rebuild_unlocked()

    def search(
        self,
        query: str,
        *,
        scope: MemoryScope = "all",
        limit: int = 6,
    ) -> list[MemorySearchHit]:
        """Search memory via FTS5 trigram phrase matching with parameterized LIKE fallback."""
        safe_limit = max(1, min(limit, 50))
        fts_query, tokens = escape_fts5_phrase_query(query)
        if not tokens:
            return []

        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._get_conn_unlocked()
                    if fts_query is not None:
                        try:
                            return self._search_fts_unlocked(
                                conn, fts_query, tokens, scope, safe_limit
                            )
                        except sqlite3.OperationalError:
                            return self._search_like_unlocked(conn, tokens, scope, safe_limit)
                    return self._search_like_unlocked(conn, tokens, scope, safe_limit)
                except sqlite3.DatabaseError as exc:
                    if attempt == 0:
                        logger.warning("Memory index search error (%s); rebuilding.", exc)
                        self._rebuild_unlocked()
                        continue
                    logger.error("Memory index search failed after rebuild: %s", exc)
                    return []
        return []

    def _search_fts_unlocked(
        self,
        conn: sqlite3.Connection,
        fts_query: str,
        tokens: tuple[str, ...],
        scope: MemoryScope,
        limit: int,
    ) -> list[MemorySearchHit]:
        scope_clause, scope_params = _scope_sql_clause(scope)
        sql = f"""
            SELECT
                m.doc_path,
                m.layer,
                m.title,
                m.body,
                snippet(docs_fts, 1, '[', ']', '...', 18) AS snip,
                bm25(docs_fts) AS rank_score
            FROM docs_fts
            JOIN docs_meta AS m ON m.id = docs_fts.rowid
            WHERE docs_fts MATCH ? AND {scope_clause}
            ORDER BY rank_score ASC, m.mtime_ns DESC
            LIMIT ?
        """
        rows = conn.execute(sql, (fts_query, *scope_params, limit)).fetchall()
        hits: list[MemorySearchHit] = []
        for row in rows:
            raw_snip = str(row["snip"] or "").strip()
            snippet = raw_snip or _make_snippet(str(row["body"]), str(row["title"]), tokens)
            rank_val = float(row["rank_score"])
            # Convert negative BM25 rank (more negative = better) to positive relevance score
            score = round(1.0 / (1.0 + max(0.0, rank_val + 10.0)), 4) if rank_val >= 0 else round(
                -rank_val, 4
            )
            hits.append(
                MemorySearchHit(
                    doc_path=str(row["doc_path"]),
                    layer=str(row["layer"]),
                    title=str(row["title"]),
                    snippet=snippet[:240],
                    score=score,
                )
            )
        return hits

    def _search_like_unlocked(
        self,
        conn: sqlite3.Connection,
        tokens: tuple[str, ...],
        scope: MemoryScope,
        limit: int,
    ) -> list[MemorySearchHit]:
        scope_clause, scope_params = _scope_sql_clause(scope)
        token_clauses: list[str] = []
        params: list[object] = list(scope_params)
        for token in tokens:
            pattern = f"%{_escape_like_term(token.lower())}%"
            token_clauses.append(
                "(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(body) LIKE ? ESCAPE '\\')"
            )
            params.extend((pattern, pattern))

        where_sql = " AND ".join([scope_clause, *token_clauses])
        sql = f"""
            SELECT doc_path, layer, title, body, mtime_ns
            FROM docs_meta
            WHERE {where_sql}
            ORDER BY mtime_ns DESC
            LIMIT ?
        """
        params.append(limit)
        rows = conn.execute(sql, tuple(params)).fetchall()
        hits: list[MemorySearchHit] = []
        for row in rows:
            body = str(row["body"])
            title = str(row["title"])
            hits.append(
                MemorySearchHit(
                    doc_path=str(row["doc_path"]),
                    layer=str(row["layer"]),
                    title=title,
                    snippet=_make_snippet(body, title, tokens)[:240],
                    score=1.0,
                )
            )
        return hits

    def close(self) -> None:
        """Close the underlying SQLite connection cleanly."""
        with self._lock:
            self._close_conn_unlocked()


__all__ = [
    "INDEX_FILENAME",
    "MemorySqliteIndex",
    "escape_fts5_phrase_query",
    "extract_markdown_title",
    "iter_indexable_memory_files",
]
