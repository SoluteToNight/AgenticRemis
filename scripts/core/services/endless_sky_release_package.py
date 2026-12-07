"""Fast release-tag aligned translation packager for Endless Sky.

Incremental translation tracks the latest upstream commit (HEAD), while this
service rapidly packages a translation tree aligned to any specific Git
release tag (e.g. v0.10.14) without modifying the Git working tree.
"""
from __future__ import annotations

import io
import json
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError


class EndlessSkyReleasePackager:
    """Package an ES zh_cn translation tree aligned to a specific Git release tag."""

    def __init__(self, agent):
        self.agent = agent
        self.adapter = EndlessSkyAdapter()

    async def package_release(
        self,
        project_id: str,
        git_repo_path: str,
        release_tag: str,
        output_dir: str,
        *,
        language: str = "zh-CN",
        create_zip: bool = True,
        approved: bool = False,
    ) -> dict[str, Any]:
        if not approved:
            raise EndlessSkyAgentError(
                "approval_required",
                "Packaging release translations to disk requires explicit approval.",
                status_code=409,
            )
        project = await self.agent._project(project_id)
        repo = Path(git_repo_path).resolve()
        if not (repo / ".git").exists():
            raise EndlessSkyAgentError("es_git_repo_invalid", f"Not a Git repository: {repo}", status_code=422)

        commit_sha = self._resolve_commit(repo, release_tag)
        tier1, tier2, tier3 = await self._build_translation_lookup(project, language)

        out_root = Path(output_dir).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        tier_counts = {"current_exact": 0, "archive_exact": 0, "unique_source": 0, "fallback_english": 0}
        files_packaged = 0
        total_entries = 0

        with tempfile.TemporaryDirectory(prefix="es-release-tag-") as tmp:
            extract_root = Path(tmp)
            self._extract_data_tree(repo, commit_sha, extract_root)
            discovery = self.adapter.discover(extract_root, {})
            for resource in discovery.resources:
                raw_text = resource.path.read_text(encoding="utf-8")
                doc = self.adapter.parse_text(raw_text, resource.path, {"relative_path": resource.relative_path})
                rel = doc.metadata["relative_path"]
                translations: dict[str, str] = {}
                for entry in doc.entries:
                    total_entries += 1
                    candidate, tier = self._lookup(rel, entry.key, entry.value, tier1, tier2, tier3)
                    if candidate is not None and not self._has_blocking_error(entry.value, candidate):
                        translations[entry.key] = candidate
                        tier_counts[tier] += 1
                    else:
                        tier_counts["fallback_english"] += 1
                rendered = self.adapter.render(doc, translations, {"code": language})
                content = next(iter(rendered.values()))
                target = out_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="")
                files_packaged += 1

        translated = total_entries - tier_counts["fallback_english"]
        coverage_pct = round((translated / total_entries * 100.0), 2) if total_entries else 100.0
        zip_path: str | None = None
        if create_zip:
            zip_file = out_root.parent / f"{out_root.name}.zip"
            self._write_zip(out_root, zip_file)
            zip_path = str(zip_file)

        manifest = {
            "project_id": project_id,
            "release_tag": release_tag,
            "commit_sha": commit_sha,
            "language": language,
            "packaged_at": time.time(),
            "output_dir": str(out_root),
            "zip_path": zip_path,
            "files_packaged": files_packaged,
            "total_entries": total_entries,
            "translated_entries": translated,
            "fallback_english_entries": tier_counts["fallback_english"],
            "coverage_pct": coverage_pct,
            "tier_counts": tier_counts,
        }
        (out_root / "release_package_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
        )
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
            ["git", "-C", str(repo), "archive", "--format=tar", commit_sha, "data"],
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
    def _write_zip(root: Path, zip_file: Path) -> None:
        with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    zf.write(path, arcname=path.relative_to(root).as_posix())
