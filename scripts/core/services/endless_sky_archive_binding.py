"""Bind ES archive writes to an exact frozen English source snapshot."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
from pathlib import Path
from weakref import WeakKeyDictionary

from scripts.core.archive_operation import archive_read_snapshot
from scripts.core.batch_artifacts import BatchArtifacts, fingerprint
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError


class EndlessSkyArchiveBinding:
    _snapshots = OrderedDict()
    _verified = WeakKeyDictionary()

    def __init__(self, archive, project, storage, *, readonly=False):
        self.archive, self.project = archive, project
        self.artifacts = None if readonly else BatchArtifacts(Path(storage) / "archive_sources")
        self.adapter = EndlessSkyAdapter()

    def snapshot(self):
        root = Path(self.project["source_path"])
        buffers = [(resource, resource.path.read_bytes()) for resource in self.adapter.discover(root, {}).resources]
        signature = fingerprint([(resource.relative_path, hashlib.sha256(raw).hexdigest()) for resource, raw in buffers])
        cache_key = (str(root.resolve()), signature)
        if cache_key not in self._snapshots:
            files = []
            for resource, raw in buffers:
                document = self.adapter.parse_text(raw.decode("utf-8"), resource.path,
                                                   {"relative_path": resource.relative_path})
                if any(item.get("severity") == "error" for item in document.metadata.get("diagnostics", [])):
                    raise EndlessSkyAgentError("es_archive_source_invalid", "Repair source diagnostics before archiving.", status_code=409)
                files.append({"path": resource.relative_path, "source_revision": hashlib.sha256(raw).hexdigest(),
                              "content_ref": self.artifacts.put({"text": raw.decode("utf-8")}),
                              "entries": [{"key": entry.key, "source": entry.value} for entry in document.entries]})
            self._snapshots[cache_key] = {"snapshot": {"schema": "es-archive-source-v1", "files": files}, "locations": {}}
            while len(self._snapshots) > 4:
                self._snapshots.popitem(last=False)
        cached = self._snapshots[cache_key]
        snapshot = cached["snapshot"]
        location = str(self.artifacts.root.resolve())
        if location not in cached["locations"]:
            for _, raw in buffers:
                self.artifacts.put({"text": raw.decode("utf-8")})
            cached["locations"][location] = self.artifacts.put(snapshot)
        return snapshot, cached["locations"][location]

    @staticmethod
    def _expected(snapshot):
        return {(file["path"], entry["key"]): entry["source"]
                for file in snapshot["files"] for entry in file["entries"]}

    @staticmethod
    def _marker(snapshot, reference=None):
        return "es-source-v1:" + (reference or fingerprint(snapshot))

    def _mod_id(self):
        identity = self.archive.get_mod_id_by_remote_id(self.project["project_id"])
        if identity is None:
            raise EndlessSkyAgentError("es_archive_project_missing", "Initialize the project's source archive first.", status_code=409)
        return identity

    def _verify_version(self, version, snapshot, reference=None):
        cache = self._verified.setdefault(self.archive, {})
        key = (version, reference or fingerprint(snapshot))
        if key in cache:
            return
        rows = self.archive.connection.execute(
            "SELECT file_path,entry_key,source_text FROM source_entries WHERE version_id=?", (version,)).fetchall()
        actual = {(row["file_path"], row["entry_key"]): row["source_text"] for row in rows}
        if actual != self._expected(snapshot) or len(rows) != len(actual):
            raise ValueError("Archive source paths, keys or English values do not match the snapshot.")
        cache[key] = True

    def find(self, snapshot, reference=None):
        rows = self.archive.connection.execute(
            "SELECT version_id FROM source_versions WHERE mod_id=? AND snapshot_hash=? ORDER BY version_id DESC",
            (self._mod_id(), self._marker(snapshot, reference))).fetchall()
        for row in rows:
            try:
                self._verify_version(row["version_id"], snapshot, reference)
            except ValueError:
                continue
            return row["version_id"]
        return None

    def prepare(self, file_name, source_revision, entries, language):
        snapshot, reference = self.snapshot()
        file = next((item for item in snapshot["files"] if item["path"] == file_name), None)
        if not file or file["source_revision"] != source_revision:
            raise EndlessSkyAgentError("es_archive_source_changed", "English changed while preparing its archive binding.", status_code=409)
        sources = {item["key"]: item["source"] for item in file["entries"]}
        selected = {entry["key"]: sources[entry["key"]] for entry in entries}
        version = self.find(snapshot, reference)
        binding = {"snapshot_ref": reference, "version_id": version, "sources": selected,
                   "file_name": file_name, "language": language}
        binding["before"] = self.values(binding) if version is not None else self._historical_values(binding)
        return binding

    def _historical_values(self, binding, connection=None):
        if connection is None:
            connection = self.archive.connection
            mod_id = self._mod_id()
        else:
            row = connection.execute("SELECT mod_id FROM mod_identities WHERE remote_file_id=?",
                                     (self.project["project_id"],)).fetchone()
            if row is None:
                raise EndlessSkyAgentError("es_archive_project_missing", "Initialize the project's source archive first.", 409)
            mod_id = row["mod_id"]
        values = {key: None for key in binding["sources"]}
        rows = connection.execute(
            "SELECT s.entry_key,s.source_text,t.translated_text FROM source_entries s "
            "JOIN source_versions v ON v.version_id=s.version_id "
            "JOIN translated_entries t ON t.source_entry_id=s.source_entry_id "
            "WHERE v.mod_id=? AND s.file_path=? AND t.language_code=? AND t.translated_text IS NOT NULL "
            "ORDER BY t.last_translated_at DESC,v.version_id DESC",
            (mod_id, binding["file_name"], binding["language"]))
        found = set()
        for row in rows:
            key = row["entry_key"]
            if key not in found and key in values and row["source_text"] == binding["sources"][key]:
                values[key] = row["translated_text"]
                found.add(key)
        return values

    def ensure(self, binding):
        snapshot = self.artifacts.get(binding["snapshot_ref"])
        version = self.find(snapshot, binding["snapshot_ref"])
        if version is None:
            version = self._create(snapshot, binding["snapshot_ref"])
        binding["version_id"] = version
        self._verify_version(version, snapshot, binding["snapshot_ref"])
        return version

    def _create(self, snapshot, reference=None):
        connection = self.archive.connection
        if connection.in_transaction:
            raise ValueError("Archive is already in another transaction.")
        marker, mod_id = self._marker(snapshot, reference), self._mod_id()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT version_id FROM source_versions WHERE mod_id=? AND snapshot_hash=?",
                                          (mod_id, marker)).fetchone()
            if existing:
                connection.commit()
                return existing[0]
            version = connection.execute("INSERT INTO source_versions(mod_id,snapshot_hash) VALUES(?,?)", (mod_id, marker)).lastrowid
            rows = [(version, path, key, source) for (path, key), source in self._expected(snapshot).items()]
            connection.executemany("INSERT INTO source_entries(version_id,file_path,entry_key,source_text) VALUES(?,?,?,?)", rows)
            self._seed(connection, mod_id, version)
            connection.commit()
            return version
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def _seed(connection, mod_id, version):
        connection.execute("""
            INSERT INTO translated_entries(source_entry_id,language_code,translated_text,last_translated_at)
            SELECT current.source_entry_id,history.language_code,history.translated_text,history.last_translated_at
            FROM source_entries current JOIN (
                SELECT old.file_path,old.entry_key,old.source_text,t.language_code,t.translated_text,t.last_translated_at,
                    ROW_NUMBER() OVER (PARTITION BY old.file_path,old.entry_key,old.source_text,t.language_code
                        ORDER BY t.last_translated_at DESC,v.version_id DESC) AS position
                FROM source_entries old JOIN source_versions v ON v.version_id=old.version_id
                JOIN translated_entries t ON t.source_entry_id=old.source_entry_id
                WHERE v.mod_id=? AND v.version_id<>? AND t.translated_text IS NOT NULL
            ) history ON history.file_path=current.file_path AND history.entry_key=current.entry_key
                AND history.source_text=current.source_text AND history.position=1
            WHERE current.version_id=?
        """, (mod_id, version, version))

    def read_committed_values(self, binding):
        with archive_read_snapshot(self.archive) as connection:
            return self.values(binding, connection)

    def values(self, binding, connection=None):
        if binding["version_id"] is None:
            return dict(binding["before"]) if "before" in binding else self._historical_values(binding, connection)
        if connection is None:
            connection = self.archive.connection
        actual, sources = {}, {}
        keys = list(binding["sources"])
        for offset in range(0, len(keys), 250):
            chunk = keys[offset:offset + 250]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                "SELECT s.entry_key,s.source_text,t.translated_text FROM source_entries s "
                "LEFT JOIN translated_entries t ON t.source_entry_id=s.source_entry_id AND t.language_code=? "
                "WHERE s.version_id=? AND s.file_path=? AND s.entry_key IN (" + placeholders + ")",
                (binding["language"], binding["version_id"], binding["file_name"], *chunk))
            for row in rows:
                actual[row["entry_key"]] = row["translated_text"]
                sources[row["entry_key"]] = row["source_text"]
        if sources != binding["sources"]:
            raise ValueError("Bound archive source entries changed or disappeared.")
        return actual
