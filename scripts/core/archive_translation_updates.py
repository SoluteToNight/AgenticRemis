import logging
from typing import Any, Dict, List

from scripts.core.archive_operation import archive_operation


@archive_operation
def update_archive_translations(
    archive_manager,
    mod_name: str,
    file_path: str,
    entries: List[Dict[str, Any]],
    language: str,
    project_id: str | None = None,
    allow_missing: bool = False,
    *, version_id=None, expected_sources=None, expected_values=None,
) -> int:
    """Atomically update proofreading entries in the active archive baseline."""
    if not entries:
        return 0
    connection = archive_manager.connection
    if not connection:
        raise RuntimeError("Translation archive database is unavailable.")
    cursor = connection.cursor()
    if expected_sources is not None and version_id is None:
        raise ValueError("Source-checked archive updates require an explicit version.")
    if version_id is not None and connection.in_transaction:
        raise RuntimeError("Archive is already in another transaction.")

    began = False
    try:
        if version_id is not None:
            connection.execute("BEGIN IMMEDIATE")
            began = True
        mod_id = archive_manager.get_mod_id_by_remote_id(project_id) if project_id else None
        if mod_id is None:
            cursor.execute("SELECT mod_id FROM mods WHERE name = ?", (mod_name.strip(),))
            mod_row = cursor.fetchone()
            mod_id = mod_row["mod_id"] if mod_row else None
        if mod_id is None:
            raise LookupError(f"Archive project not found: {mod_name}")

        version_row = cursor.execute("SELECT version_id FROM source_versions WHERE version_id=? AND mod_id=?",
                                     (version_id, mod_id)).fetchone() if version_id is not None else archive_manager._get_latest_version_row(
                                         cursor, mod_id, language=language, require_translations=True)
        if not version_row and version_id is None:
            version_row = archive_manager._get_latest_version_row(cursor, mod_id)
        if not version_row:
            raise LookupError(f"Archive baseline not found: {mod_name}")

        path_candidates = archive_manager._build_file_path_candidates(file_path)
        upserts = []
        deletes = []
        missing_keys = []
        for entry in entries:
            key = entry["key"] if version_id is not None else entry["key"].strip()
            row = cursor.execute("SELECT source_entry_id FROM source_entries WHERE version_id=? AND file_path=? AND entry_key=?",
                                 (version_id, file_path, key)).fetchone() if version_id is not None else archive_manager._find_source_entry_id(
                                     cursor, version_row["version_id"], key, path_candidates)
            if row:
                source_id = row["source_entry_id"]
                after = entry.get("translation", "")
                _check_expected(cursor, source_id, key, language, after, expected_sources, expected_values)
                if after is None and version_id is not None:
                    deletes.append((source_id, language))
                else:
                    upserts.append((source_id, language, after))
            else:
                missing_keys.append(key)

        if missing_keys and not allow_missing:
            raise LookupError(
                "Archive entries not found for proofreading keys: "
                + ", ".join(missing_keys[:5])
            )

        if missing_keys:
            logging.warning(
                "Skipping %s proofreading keys missing from the archive baseline: %s",
                len(missing_keys),
                ", ".join(missing_keys[:5]),
            )

        if upserts:
            cursor.executemany(
                """
                INSERT INTO translated_entries (source_entry_id, language_code, translated_text)
                VALUES (?, ?, ?)
                ON CONFLICT(source_entry_id, language_code) DO UPDATE SET
                    translated_text = excluded.translated_text,
                    last_translated_at = CURRENT_TIMESTAMP
                """,
                upserts,
            )
        if deletes:
            cursor.executemany("DELETE FROM translated_entries WHERE source_entry_id=? AND language_code=?", deletes)
        connection.commit()
        return len(upserts) + len(deletes)
    except BaseException:
        if version_id is None or began:
            connection.rollback()
        raise


def _check_expected(cursor, source_id, key, language, after, sources, values):
    if sources is not None:
        source = cursor.execute("SELECT source_text FROM source_entries WHERE source_entry_id=?", (source_id,)).fetchone()
        if key not in sources or source[0] != sources[key]:
            raise ValueError("Archive English source differs from the reviewed source: " + key)
    if values is not None:
        row = cursor.execute("SELECT translated_text FROM translated_entries WHERE source_entry_id=? AND language_code=?",
                             (source_id, language)).fetchone()
        current = row[0] if row else None
        if key not in values or current not in (values[key], after):
            raise ValueError("Archive translation changed after the save was prepared: " + key)
