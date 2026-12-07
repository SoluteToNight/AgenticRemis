"""Read-only reference store for distilled legacy translation-memory pairs.

The old es_translation pipeline kept its working state in a 14.6GiB SQLite
archive whose bulk is process history (per-scan node observations, term
evidence, work/writeback journals) that Remis replaces with its own
mechanisms.  The only part worth carrying over is the translation knowledge
itself — the ``translation_variants`` table: deduplicated
(source → target) pairs with the field role and context profile they were
produced under, all human-produced.

This store is deliberately *reference only*:

- it never feeds the save chain, the archive, or any automatic reuse path
  (align carry-over and the exact-match reference library have their own,
  stricter sources of truth);
- its intended consumer is reviewer-facing context — e.g. showing the legacy
  translation next to an align mismatch that needs human review, which keeps
  the review contract (mismatch ⇒ re-review, never silent reuse) intact;
- entries are keyed by their legacy variant id (create-only import), so the
  distillation driver can re-run idempotently.

Schema lives in its own side database (``tm_reference.sqlite`` under
``APP_DATA_DIR``), mirroring the other side databases (mods_cache /
vanilla_reference / translation_progress) so production ``remis.sqlite`` is
never touched by the import.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator, Optional

from scripts.app_settings import TM_REFERENCE_DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tm_variants (
    tm_variant_id INTEGER PRIMARY KEY,
    source_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    field_role TEXT NOT NULL DEFAULT '',
    context_profile TEXT NOT NULL DEFAULT '',
    adapter TEXT NOT NULL DEFAULT '',
    content_status TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tm_variants_source_hash
    ON tm_variants (source_hash);
CREATE INDEX IF NOT EXISTS idx_tm_variants_source
    ON tm_variants (source);
CREATE TABLE IF NOT EXISTS tm_import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at TEXT NOT NULL,
    rows_seen INTEGER NOT NULL,
    rows_inserted INTEGER NOT NULL,
    source_db TEXT NOT NULL
);
"""


class TmReferenceService:
    """Import and read access for the legacy-TM reference side database."""

    def __init__(self, db_path: Optional[str] = None):
        self._db_path = str(db_path or TM_REFERENCE_DB_PATH)

    @contextmanager
    def _connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._db_path)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            connection.commit()
            yield connection
            if write:
                connection.commit()
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Import (create-only by legacy id, so re-runs are no-ops)
    # ------------------------------------------------------------------
    def import_variants(
        self,
        rows: Iterable[dict],
        source_db: str,
        imported_at: str,
        progress_every: int = 10000,
    ) -> dict:
        """Insert legacy variants; rows whose tm_variant_id already exists are
        skipped unchanged.  ``rows`` items need the tm_variants columns minus
        imported_at (which is filled from the ``imported_at`` argument)."""
        seen = inserted = 0
        with self._connect(write=True) as connection:
            cursor = connection.cursor()
            for row in rows:
                seen += 1
                cursor.execute(
                    "SELECT 1 FROM tm_variants WHERE tm_variant_id = ?",
                    (int(row["tm_variant_id"]),),
                )
                if cursor.fetchone() is not None:
                    continue
                cursor.execute(
                    "INSERT INTO tm_variants (tm_variant_id, source_hash, source, target,"
                    " field_role, context_profile, adapter, content_status, provenance,"
                    " imported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(row["tm_variant_id"]),
                        str(row.get("source_hash") or ""),
                        str(row.get("source") or ""),
                        str(row.get("target") or ""),
                        str(row.get("field_role") or ""),
                        str(row.get("context_profile") or ""),
                        str(row.get("adapter") or ""),
                        str(row.get("content_status") or ""),
                        str(row.get("provenance") or ""),
                        imported_at,
                    ),
                )
                inserted += 1
                if progress_every and inserted % progress_every == 0:
                    print(f"[tm_reference] inserted {inserted} (seen {seen})", flush=True)
            cursor.execute(
                "INSERT INTO tm_import_runs (imported_at, rows_seen, rows_inserted,"
                " source_db) VALUES (?, ?, ?, ?)",
                (imported_at, seen, inserted, str(source_db)),
            )
        return {"rows_seen": seen, "rows_inserted": inserted, "source_db": str(source_db)}

    # ------------------------------------------------------------------
    # Read access (reference lookups only)
    # ------------------------------------------------------------------
    def context_matches(self, source: str, field_role: str = "", limit: int = 3) -> list[dict]:
        """Read active exact-source precedents without creating or changing a database."""
        path = Path(self._db_path).resolve()
        if not path.is_file():
            return []
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    "SELECT tm_variant_id, source, target, field_role, context_profile, provenance "
                    "FROM tm_variants WHERE source = ? AND content_status = 'active' "
                    "AND (field_role = ? OR field_role = '') "
                    "ORDER BY CASE WHEN field_role = ? THEN 0 ELSE 1 END, tm_variant_id LIMIT ?",
                    (source, field_role, field_role, max(1, min(limit, 10))),
                ).fetchall()
        except sqlite3.Error as exc:
            raise ValueError("Historical translation reference is unreadable.") from exc
        return [{**dict(row), "source": row["source"][:4000], "target": row["target"][:2000],
                 "context_profile": row["context_profile"][:500], "provenance": row["provenance"][:500],
                 "content_status": "active", "reference_only": True,
                 "truncated": len(row["source"]) > 4000 or len(row["target"]) > 2000}
                for row in rows]

    def lookup_by_source(self, source: str, limit: int = 10) -> list[dict]:
        """Exact source-text matches, active variants first.  Reference use."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT tm_variant_id, source_hash, source, target, field_role,"
                " context_profile, adapter, content_status, imported_at"
                " FROM tm_variants WHERE source = ?"
                " ORDER BY CASE content_status WHEN 'active' THEN 0 ELSE 1 END,"
                " tm_variant_id LIMIT ?",
                (str(source), int(limit)),
            ).fetchall()
        return [
            {
                "tm_variant_id": r[0], "source_hash": r[1], "source": r[2],
                "target": r[3], "field_role": r[4], "context_profile": r[5],
                "adapter": r[6], "content_status": r[7], "imported_at": r[8],
            }
            for r in rows
        ]

    def lookup_by_source_hash(self, source_hash: str, limit: int = 10) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT tm_variant_id, source, target, field_role, context_profile,"
                " adapter, content_status FROM tm_variants WHERE source_hash = ?"
                " ORDER BY CASE content_status WHEN 'active' THEN 0 ELSE 1 END,"
                " tm_variant_id LIMIT ?",
                (str(source_hash), int(limit)),
            ).fetchall()
        return [
            {
                "tm_variant_id": r[0], "source": r[1], "target": r[2],
                "field_role": r[3], "context_profile": r[4], "adapter": r[5],
                "content_status": r[6],
            }
            for r in rows
        ]

    def stats(self) -> dict:
        with self._connect() as connection:
            total = connection.execute("SELECT count(*) FROM tm_variants").fetchone()[0]
            by_status = connection.execute(
                "SELECT content_status, count(*) FROM tm_variants"
                " GROUP BY content_status ORDER BY 2 DESC").fetchall()
            runs = connection.execute(
                "SELECT count(*) FROM tm_import_runs").fetchone()[0]
        return {
            "db_path": self._db_path,
            "total": int(total),
            "by_status": {str(k): int(v) for k, v in by_status},
            "import_runs": int(runs),
        }


def tm_reference_db_exists(db_path: Optional[str] = None) -> bool:
    return Path(str(db_path or TM_REFERENCE_DB_PATH)).is_file()
