"""Read-only incremental SQLite FTS5 trigram index, search, and duplicate audit for Remarvis."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import time
import unicodedata

from .extractors import SUPPORTED_EXTENSIONS, extract_document
from .private_state import (
    cache_root,
    ensure_private_file,
    exclusive_lock,
    is_linked,
    private_dir,
    require_unlinked,
    state_root,
    verify_private_file,
)

EXCLUDED_DIR_NAMES = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".cache",
    "$recycle.bin",
    "system volume information",
})

SCHEMA_VERSION = 1


def folded(text: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def index_db_path(workspace: Path) -> Path:
    return cache_root(workspace) / "index.sqlite3"


def index_lock_path(workspace: Path) -> Path:
    return state_root(workspace) / "index.lock"


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _connect(workspace: Path, *, write: bool = False) -> sqlite3.Connection:
    db_path = index_db_path(workspace)
    if write:
        private_dir(state_root(workspace), create=True)
        private_dir(cache_root(workspace), create=True)
        ensure_private_file(db_path)
    else:
        verify_private_file(db_path)

    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.exists() or is_linked(sidecar):
            verify_private_file(sidecar)

    mode = "rw" if write else "ro"
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode={mode}", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
            root_path TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            abs_path TEXT NOT NULL,
            ext TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL,
            extractor TEXT NOT NULL,
            error TEXT,
            unit_count INTEGER NOT NULL DEFAULT 0,
            indexed_at TEXT NOT NULL,
            UNIQUE(root_path, rel_path)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_sha256 ON documents(sha256)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_root ON documents(root_path)")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            doc_id UNINDEXED,
            ordinal UNINDEXED,
            locator UNINDEXED,
            text UNINDEXED,
            folded,
            tokenize='trigram case_sensitive 1'
        )
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )


def _iter_regular_files(root: Path, extensions: frozenset[str]):
    """Yield (rel_posix_path, abs_path, lstat_info) without following symlinks or junctions."""
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname.casefold() in EXCLUDED_DIR_NAMES:
                continue
            candidate = current_path / dirname
            if is_linked(candidate):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            candidate = current_path / filename
            if is_linked(candidate):
                continue
            ext = candidate.suffix.lower()
            if ext not in extensions:
                continue
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            rel = candidate.relative_to(root).as_posix()
            yield rel, candidate, info


def index_directory(
    root: Path,
    workspace: Path,
    *,
    extensions: frozenset[str] = SUPPORTED_EXTENSIONS,
) -> dict:
    """Incrementally index supported documents under root into Remarvis's private SQLite FTS5 cache."""
    started = time.perf_counter()
    resolved_root = Path(root).resolve(strict=True)
    require_unlinked(resolved_root)
    if not resolved_root.is_dir():
        raise NotADirectoryError(f"Expected a directory: {resolved_root}")
    root_key = str(resolved_root)

    counts = {
        "root": root_key,
        "db_path": str(index_db_path(workspace)),
        "scanned": 0,
        "indexed": 0,
        "unchanged": 0,
        "removed": 0,
        "empty_or_scanned": 0,
        "failed": 0,
        "chunks": 0,
    }

    with exclusive_lock(index_lock_path(workspace)):
        with closing(_connect(workspace, write=True)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _init_schema(conn)

                existing = {
                    row["rel_path"]: row
                    for row in conn.execute(
                        "SELECT doc_id, rel_path, size_bytes, mtime_ns, status FROM documents WHERE root_path = ?",
                        (root_key,),
                    )
                }
                seen: set[str] = set()
                now_iso = datetime.now(timezone.utc).isoformat()

                for rel_path, abs_path, info in _iter_regular_files(resolved_root, extensions):
                    counts["scanned"] += 1
                    seen.add(rel_path)
                    size_bytes = int(info.st_size)
                    mtime_ns = int(info.st_mtime_ns)

                    prev = existing.get(rel_path)
                    if (
                        prev is not None
                        and prev["size_bytes"] == size_bytes
                        and prev["mtime_ns"] == mtime_ns
                        and prev["status"] != "extract_failed"
                    ):
                        counts["unchanged"] += 1
                        continue

                    try:
                        sha256 = _sha256_file(abs_path)
                    except OSError as exc:
                        sha256 = ""
                        result_status = "extract_failed"
                        result_extractor = "io"
                        result_error = f"{type(exc).__name__}: {exc}"
                        result_units = ()
                    else:
                        extracted = extract_document(abs_path)
                        result_status = extracted.status
                        result_extractor = extracted.extractor
                        result_error = extracted.error
                        result_units = extracted.units

                    if prev is not None:
                        doc_id = int(prev["doc_id"])
                        conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))
                        conn.execute(
                            """
                            UPDATE documents
                            SET abs_path = ?, ext = ?, size_bytes = ?, mtime_ns = ?, sha256 = ?,
                                status = ?, extractor = ?, error = ?, unit_count = ?, indexed_at = ?
                            WHERE doc_id = ?
                            """,
                            (
                                str(abs_path),
                                abs_path.suffix.lower(),
                                size_bytes,
                                mtime_ns,
                                sha256,
                                result_status,
                                result_extractor,
                                result_error,
                                len(result_units),
                                now_iso,
                                doc_id,
                            ),
                        )
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO documents (
                                root_path, rel_path, abs_path, ext, size_bytes, mtime_ns,
                                sha256, status, extractor, error, unit_count, indexed_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                root_key,
                                rel_path,
                                str(abs_path),
                                abs_path.suffix.lower(),
                                size_bytes,
                                mtime_ns,
                                sha256,
                                result_status,
                                result_extractor,
                                result_error,
                                len(result_units),
                                now_iso,
                            ),
                        )
                        doc_id = int(cur.lastrowid)

                    if result_units:
                        conn.executemany(
                            "INSERT INTO chunks_fts(doc_id, ordinal, locator, text, folded) VALUES (?, ?, ?, ?, ?)",
                            (
                                (doc_id, u.ordinal, u.locator, u.text, folded(u.text))
                                for u in result_units
                                if u.text.strip()
                            ),
                        )

                    if result_status == "ok":
                        counts["indexed"] += 1
                    elif result_status == "empty_or_scanned":
                        counts["empty_or_scanned"] += 1
                    else:
                        counts["failed"] += 1

                stale = [row["doc_id"] for rel, row in existing.items() if rel not in seen]
                if stale:
                    conn.executemany("DELETE FROM chunks_fts WHERE doc_id = ?", ((d,) for d in stale))
                    conn.executemany("DELETE FROM documents WHERE doc_id = ?", ((d,) for d in stale))
                    counts["removed"] = len(stale)

                counts["chunks"] = int(conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0])

    counts["elapsed_seconds"] = round(time.perf_counter() - started, 4)
    return counts


def _make_snippet(text: str, needle: str, radius: int = 80) -> str:
    collapsed = " ".join(text.split())
    pos = folded(collapsed).find(needle)
    if pos < 0:
        return collapsed[: radius * 2]
    start = max(0, pos - radius)
    end = min(len(collapsed), pos + len(needle) + radius)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(collapsed) else ""
    return f"{prefix}{collapsed[start:end]}{suffix}"


def search_index(
    workspace: Path,
    query: str,
    *,
    limit: int = 20,
    ext: str | None = None,
    path_prefix: str | None = None,
) -> list[dict]:
    """Read-only full-text search with trigram FTS5 + short-query literal fallback."""
    needle = folded(query.strip())
    if not needle or len(needle) > 512 or "\0" in needle:
        raise ValueError("Query must be 1..512 non-null characters")
    if not 1 <= limit <= 200:
        raise ValueError("Limit must be between 1 and 200")

    sql = (
        "SELECT d.root_path, d.rel_path, d.abs_path, d.ext, d.size_bytes, d.sha256, "
        "c.ordinal, c.locator, c.text "
        "FROM chunks_fts c JOIN documents d ON d.doc_id = c.doc_id "
        "WHERE instr(c.folded, ?) > 0"
    )
    params: list = [needle]
    if len(needle) >= 3:
        sql += " AND c.folded MATCH ?"
        params.append('"' + needle.replace('"', '""') + '"')
    if ext:
        norm_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        sql += " AND d.ext = ?"
        params.append(norm_ext)
    if path_prefix:
        norm_prefix = path_prefix.replace("\\", "/").lstrip("/")
        sql += " AND d.rel_path LIKE ?"
        params.append(f"{norm_prefix}%")

    sql += " ORDER BY d.mtime_ns DESC, d.rel_path ASC, c.ordinal ASC LIMIT ?"
    params.append(limit)

    with closing(_connect(workspace, write=False)) as conn:
        conn.execute("PRAGMA temp_store=MEMORY")
        rows = conn.execute(sql, params).fetchall()

    return [
        {
            "root_path": row["root_path"],
            "rel_path": row["rel_path"],
            "abs_path": row["abs_path"],
            "ext": row["ext"],
            "size_bytes": row["size_bytes"],
            "sha256": row["sha256"],
            "ordinal": row["ordinal"],
            "locator": row["locator"],
            "snippet": _make_snippet(row["text"], needle),
            "text": row["text"],
        }
        for row in rows
    ]


def audit_index(workspace: Path, *, top_dirs: int = 10, max_duplicate_groups: int = 50) -> dict:
    """Read-only health check: status breakdown, extension stats, top directories, and exact SHA-256 duplicates."""
    with closing(_connect(workspace, write=False)) as conn:
        totals = conn.execute(
            "SELECT count(*) AS files, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM documents"
        ).fetchone()
        by_status = {
            row["status"]: int(row["cnt"])
            for row in conn.execute("SELECT status, count(*) AS cnt FROM documents GROUP BY status")
        }
        by_ext = [
            {"ext": row["ext"], "files": int(row["cnt"]), "bytes": int(row["bytes"])}
            for row in conn.execute(
                "SELECT ext, count(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS bytes "
                "FROM documents GROUP BY ext ORDER BY bytes DESC, cnt DESC"
            )
        ]

        dir_totals: dict[str, dict[str, int]] = {}
        for row in conn.execute("SELECT root_path, rel_path, size_bytes FROM documents"):
            rel = row["rel_path"]
            top = rel.split("/", 1)[0] if "/" in rel else "."
            key = f"{row['root_path']}::{top}"
            bucket = dir_totals.setdefault(key, {"files": 0, "bytes": 0})
            bucket["files"] += 1
            bucket["bytes"] += int(row["size_bytes"])
        top_directories = [
            {"directory": k, "files": v["files"], "bytes": v["bytes"]}
            for k, v in sorted(dir_totals.items(), key=lambda kv: (-kv[1]["bytes"], -kv[1]["files"]))[:top_dirs]
        ]

        dup_hashes = conn.execute(
            """
            SELECT sha256, size_bytes, count(*) AS cnt
            FROM documents
            WHERE sha256 != '' AND size_bytes > 0
            GROUP BY sha256, size_bytes
            HAVING count(*) > 1
            ORDER BY (size_bytes * (count(*) - 1)) DESC
            LIMIT ?
            """,
            (max_duplicate_groups,),
        ).fetchall()

        duplicate_groups = []
        total_wasted_bytes = 0
        for row in dup_hashes:
            paths = [
                r["abs_path"]
                for r in conn.execute(
                    "SELECT abs_path FROM documents WHERE sha256 = ? AND size_bytes = ? ORDER BY abs_path",
                    (row["sha256"], row["size_bytes"]),
                )
            ]
            wasted = int(row["size_bytes"]) * (int(row["cnt"]) - 1)
            total_wasted_bytes += wasted
            duplicate_groups.append(
                {
                    "sha256": row["sha256"],
                    "size_bytes": int(row["size_bytes"]),
                    "count": int(row["cnt"]),
                    "wasted_bytes": wasted,
                    "paths": paths,
                }
            )

        failures = [
            {
                "abs_path": row["abs_path"],
                "status": row["status"],
                "extractor": row["extractor"],
                "error": row["error"],
            }
            for row in conn.execute(
                "SELECT abs_path, status, extractor, error FROM documents "
                "WHERE status != 'ok' ORDER BY status, abs_path LIMIT 100"
            )
        ]

    return {
        "db_path": str(index_db_path(workspace)),
        "total_files": int(totals["files"]),
        "total_bytes": int(totals["total_bytes"]),
        "by_status": by_status,
        "by_ext": by_ext,
        "top_directories": top_directories,
        "duplicate_group_count": len(duplicate_groups),
        "duplicate_wasted_bytes": total_wasted_bytes,
        "duplicate_groups": duplicate_groups,
        "non_ok_documents": failures,
    }
