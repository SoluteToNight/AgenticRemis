"""Fast release-tag aligned translation packager for Endless Sky.

Incremental translation tracks the latest upstream commit (HEAD), while this
service rapidly packages a translation tree aligned to any specific Git
release tag (e.g. v0.10.14) without modifying the Git working tree.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.app_settings import APP_DATA_DIR
from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_display_names import (
    load_project_glossary_terms,
    render_display_names_file,
)


class EndlessSkyReleasePackager:
    """Package an ES zh_cn translation tree aligned to a specific Git release tag."""

    def __init__(self, agent, storage_root: Path | None = None):
        self.agent = agent
        self.adapter = EndlessSkyAdapter()
        self.storage_root = storage_root or Path(APP_DATA_DIR) / "endless-sky-release-snapshots"

    async def package_release(
        self,
        project_id: str,
        git_repo_path: str,
        release_tag: str,
        output_dir: str,
        *,
        language: str = "zh-CN",
        create_zip: bool = True,
        create_source_zip: bool = False,
        expected_commit_sha: str | None = None,
        snapshot_id: str | None = None,
        approved: bool = False,
    ) -> dict[str, Any]:
        if not approved:
            raise EndlessSkyAgentError(
                "approval_required",
                "Packaging release translations to disk requires explicit approval.",
                status_code=409,
            )
        project = await self.agent._project(project_id)
        artifacts = BatchArtifacts(self.storage_root)
        try:
            if snapshot_id:
                frozen = artifacts.get(snapshot_id)
                if (frozen.get("schema"), frozen.get("project_id"), frozen.get("language")) != (
                    "es-release-v1", project_id, language
                ):
                    raise EndlessSkyAgentError("es_release_snapshot_mismatch",
                                               "Snapshot does not belong to this project and language.", status_code=409)
                if release_tag not in (frozen["release_tag"], frozen["commit_sha"]):
                    raise EndlessSkyAgentError("es_release_snapshot_mismatch",
                                               "Release ref differs from the frozen ref or commit.", status_code=409)
                self._require_commit(frozen["commit_sha"], expected_commit_sha)
            else:
                repo = Path(git_repo_path).resolve()
                if not (repo / ".git").exists():
                    raise EndlessSkyAgentError("es_git_repo_invalid", f"Not a Git repository: {repo}", status_code=422)
                commit_sha = self._resolve_commit(repo, release_tag)
                self._require_commit(commit_sha, expected_commit_sha)
                lookup = await self._build_translation_lookup(project, language)
                display_name_terms = load_project_glossary_terms(project_id, language=language)
                frozen = self._freeze(
                    artifacts, repo, release_tag, commit_sha, project_id, language, lookup,
                    display_name_terms=display_name_terms,
                )
                snapshot_id = artifacts.put(frozen)
            return self._materialize(artifacts, frozen, snapshot_id, Path(output_dir), create_zip, create_source_zip)
        except BatchConflict as exc:
            raise EndlessSkyAgentError(exc.code, str(exc), status_code=exc.status_code) from exc

    @staticmethod
    def _require_commit(actual: str, expected: str | None) -> None:
        if expected and expected != actual:
            raise EndlessSkyAgentError("es_release_commit_mismatch",
                                       f"Expected upstream {expected}, found {actual}.", status_code=409)

    def _freeze(
        self, artifacts, repo, release_tag, commit_sha, project_id, language, lookup,
        *, display_name_terms=None,
    ):
        tier_counts = dict.fromkeys(("current_exact", "archive_exact", "unique_source", "fallback_english"), 0)
        display_names_generated: dict[str, int] = {}
        files = {}
        with tempfile.TemporaryDirectory(prefix="es-release-tag-") as tmp:
            extract_root = Path(tmp)
            self._extract_data_tree(repo, commit_sha, extract_root)
            data_root = extract_root / "data"
            resources = {item.relative_path: item for item in self.adapter.discover(extract_root, {}).resources}
            for path in sorted(data_root.rglob("*.txt")):
                if not path.is_file():
                    continue
                rel = path.relative_to(data_root).as_posix()
                source = path.read_bytes().decode("utf-8")
                translated = self._translate_file(source, resources.get(rel), language, lookup, tier_counts)
                files[rel] = {
                    "source": artifacts.put(source),
                    "translation": artifacts.put(translated),
                }
            if display_name_terms:
                dn_text, display_names_generated = render_display_names_file(data_root, display_name_terms)
                if dn_text:
                    files["_ui/display names.txt"] = {
                        "source": artifacts.put(""),
                        "translation": artifacts.put(dn_text),
                    }
        return {
            "schema": "es-release-v1",
            "project_id": project_id,
            "release_tag": release_tag,
            "commit_sha": commit_sha,
            "language": language,
            "source_snapshot_id": artifacts.put({path: item["source"] for path, item in files.items()}),
            "translation_snapshot_id": artifacts.put({path: item["translation"] for path, item in files.items()}),
            "files": files,
            "tier_counts": tier_counts,
            "display_names_generated": display_names_generated,
        }

    def _translate_file(self, source, resource, language, lookup, tier_counts):
        if resource is None:
            return source
        doc = self.adapter.parse_text(source, resource.path, {"relative_path": resource.relative_path})
        translations = {}
        for entry in doc.entries:
            candidate, tier = self._lookup(resource.relative_path, entry.key, entry.value, *lookup)
            if candidate is not None and not self._has_blocking_error(entry.value, candidate):
                translations[entry.key] = candidate
                tier_counts[tier] += 1
            else:
                tier_counts["fallback_english"] += 1
        return next(iter(self.adapter.render(doc, translations, {"code": language}).values()))

    def _materialize(self, artifacts, frozen, snapshot_id, output_dir, create_zip, create_source_zip):
        out_root = Path(output_dir).resolve()
        if out_root.exists() and (not out_root.is_dir() or any(out_root.iterdir())):
            raise EndlessSkyAgentError("es_release_output_exists", "Choose a fresh or empty export directory.",
                                       status_code=409)
        out_root.parent.mkdir(parents=True, exist_ok=True)
        zip_path = out_root.with_suffix(out_root.suffix + ".zip") if create_zip else None
        source_zip_path = out_root.with_name(out_root.name + "-source.zip") if create_source_zip else None
        tier_counts = frozen["tier_counts"]
        total_entries = sum(tier_counts.values())
        translated = total_entries - tier_counts["fallback_english"]
        manifest = {
            **{key: frozen[key] for key in (
                "project_id", "release_tag", "commit_sha", "language", "source_snapshot_id", "translation_snapshot_id"
            )},
            "snapshot_id": snapshot_id,
            "packaged_at": time.time(),
            "output_dir": str(out_root),
            "zip_path": str(zip_path) if zip_path else None,
            "source_zip_path": str(source_zip_path) if source_zip_path else None,
            "files_packaged": len(frozen["files"]),
            "total_entries": total_entries,
            "translated_entries": translated,
            "fallback_english_entries": tier_counts["fallback_english"],
            "coverage_pct": round(translated / total_entries * 100, 2) if total_entries else 100.0,
            "tier_counts": tier_counts,
            "display_names_generated": frozen.get("display_names_generated", {}),
        }
        with tempfile.TemporaryDirectory(prefix=".es-release-", dir=out_root.parent) as tmp:
            staging = Path(tmp)
            data = staging / "data"
            data.mkdir()
            for rel, refs in frozen["files"].items():
                target = data / rel
                if not target.resolve().is_relative_to(data.resolve()):
                    raise EndlessSkyAgentError("es_release_snapshot_path", "Invalid snapshot file path.", status_code=409)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(artifacts.get(refs["translation"]), encoding="utf-8", newline="")
            if zip_path:
                self._write_zip(staging / "translation.zip",
                                ((path.relative_to(data).as_posix(), path.read_bytes())
                                 for path in sorted(data.rglob("*.txt"))))
            if source_zip_path:
                self._write_zip(staging / "source.zip",
                                ((str(PurePosixPath("data", rel)), artifacts.get(refs["source"]).encode("utf-8"))
                                 for rel, refs in sorted(frozen["files"].items())))
            (data / "release_package_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            if out_root.is_dir():
                out_root.rmdir()
            data.rename(out_root)
            if zip_path:
                os.replace(staging / "translation.zip", zip_path)
            if source_zip_path:
                os.replace(staging / "source.zip", source_zip_path)
        return manifest

    @staticmethod
    def _resolve_commit(repo: Path, release_tag: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{release_tag}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise EndlessSkyAgentError(
                "es_release_tag_not_found",
                f"Git ref/tag '{release_tag}' not found in {repo}.",
                status_code=404,
            )
        return proc.stdout.strip()

    @staticmethod
    def _extract_data_tree(repo: Path, commit_sha: str, dest: Path) -> None:
        proc = subprocess.run(
            ["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "core.eol=lf",
             "archive", "--format=tar", commit_sha, "data"],
            capture_output=True, check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise EndlessSkyAgentError(
                "es_release_archive_failed",
                f"Could not extract data/ at {commit_sha}: {proc.stderr.decode('utf-8', errors='replace')}",
                status_code=409,
            )
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
            archive.extractall(dest, filter="data")

    async def _build_translation_lookup(self, project: dict[str, Any], language: str):
        tier1: dict[tuple[str, str, str], str] = {}
        tier2: dict[tuple[str, str, str], str] = {}
        source_candidates: dict[str, set[str]] = {}

        # Tier 1: live registered translation tree paired with current source tree.
        files = await self.agent.proofreading.project_manager.get_project_files(project["project_id"])
        source_by_rel = self._parse_tree_files(files, "source")
        target_by_rel = self._parse_tree_files(files, "translation")
        for rel, target_entries in target_by_rel.items():
            src_entries = source_by_rel.get(rel, {})
            for key, zh_val in target_entries.items():
                src_val = src_entries.get(key)
                if src_val is None:
                    continue
                if zh_val != src_val or not src_val:
                    tier1[(rel, key, src_val)] = zh_val
                    if src_val and zh_val:
                        source_candidates.setdefault(src_val, set()).add(zh_val)

        # Tier 2: all historical + canonical archive versions for this project (newest first).
        archive = self.agent.proofreading.archive_manager
        mod_id = archive.get_mod_id_by_remote_id(project["project_id"])
        if mod_id is not None:
            rows = archive.connection.execute(
                "SELECT s.file_path, s.entry_key, s.source_text, t.translated_text "
                "FROM source_entries s "
                "JOIN source_versions v ON v.version_id = s.version_id "
                "JOIN translated_entries t ON t.source_entry_id = s.source_entry_id "
                "WHERE v.mod_id = ? AND t.language_code = ? AND t.translated_text IS NOT NULL "
                "ORDER BY v.version_id DESC, t.last_translated_at DESC",
                (mod_id, language),
            ).fetchall()
            for row in rows:
                rel = str(row["file_path"])
                if rel.startswith("data/"):
                    rel = rel[5:]
                key, src_val, zh_val = str(row["entry_key"]), str(row["source_text"]), str(row["translated_text"])
                triple = (rel, key, src_val)
                if triple not in tier2 and (zh_val != src_val or not src_val):
                    tier2[triple] = zh_val
                if src_val and zh_val and zh_val != src_val:
                    source_candidates.setdefault(src_val, set()).add(zh_val)

        # Tier 3: unambiguous exact-source fallback for relocated/renamed entries.
        tier3 = {src: next(iter(vals)) for src, vals in source_candidates.items() if len(vals) == 1}
        return tier1, tier2, tier3

    def _parse_tree_files(self, files: list[dict[str, Any]], file_type: str) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = {}
        for item in files:
            if item.get("file_type") != file_type:
                continue
            path = Path(item["file_path"])
            if not path.is_file():
                continue
            try:
                doc = self.adapter.parse(path)
            except (OSError, UnicodeError):
                continue
            rel = doc.metadata["relative_path"]
            result[rel] = {e.key: e.value for e in doc.entries}
        return result

    @staticmethod
    def _lookup(rel, key, src_val, tier1, tier2, tier3) -> tuple[str | None, str]:
        triple = (rel, key, src_val)
        if triple in tier1:
            return tier1[triple], "current_exact"
        if triple in tier2:
            return tier2[triple], "archive_exact"
        if src_val in tier3:
            return tier3[src_val], "unique_source"
        return None, "fallback_english"

    def _has_blocking_error(self, source: str, candidate: str) -> bool:
        return any(issue.severity == "error" for issue in self.adapter.validate(source, candidate))

    @staticmethod
    def _write_zip(zip_file: Path, entries) -> None:
        with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries:
                info = zipfile.ZipInfo(name)
                zf.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED)
