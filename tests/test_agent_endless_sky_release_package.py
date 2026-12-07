"""Tests for fast release-tag aligned Endless Sky translation packaging."""
import subprocess
import zipfile
from pathlib import Path

from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace, FILE_NAME,
)
from tests.test_agent_endless_sky_review_workflow import review_storage, replace_fixture_files


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _create_es_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    data = repo / "data" / "human"
    data.mkdir(parents=True)
    # Commit 1 (release tag v0.10.14): missions.txt with 2 entries.
    (data / "missions.txt").write_text(
        'mission "Stable Mission"\n'
        '\tdescription "Carry <tons> tons."\n'
        'mission "Changed Later"\n'
        '\tdescription "Old release text."\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v0.10.14")
    _git(repo, "tag", "v0.10.14")

    # Commit 2 (HEAD): updates "Changed Later" and adds a new file ships.txt.
    (data / "missions.txt").write_text(
        'mission "Stable Mission"\n'
        '\tdescription "Carry <tons> tons."\n'
        'mission "Changed Later"\n'
        '\tdescription "New HEAD text."\n',
        encoding="utf-8",
    )
    (data / "ships.txt").write_text(
        'ship "New Head Ship"\n'
        '\tdescription "Only exists on HEAD."\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "latest HEAD")


def test_package_release_aligns_to_git_tag_without_touching_head(client, es_translate_project, tmp_path):
    es = es_translate_project
    repo = tmp_path / "es_git_repo"
    _create_es_git_repo(repo)

    # Project's live tree matches HEAD (so "Stable Mission" is translated, "Changed Later" has new HEAD text).
    head_src = (
        'mission "Stable Mission"\n'
        '\tdescription "Carry <tons> tons."\n'
        'mission "Changed Later"\n'
        '\tdescription "New HEAD text."\n'
    )
    head_zh = (
        'mission "Stable Mission"\n'
        '\tdescription "运载<tons>吨。"\n'
        'mission "Changed Later"\n'
        '\tdescription "最新主线译文。"\n'
    )
    replace_fixture_files(client, es, {"human/missions.txt": (head_src, head_zh)})

    out_dir = tmp_path / "packaged_v0.10.14"

    # Unapproved request is rejected.
    denied = client.post("/api/agent/endless-sky/package-release", json={
        "project_id": es.project_id,
        "git_repo_path": str(repo),
        "release_tag": "v0.10.14",
        "output_dir": str(out_dir),
        "approved": False,
    })
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "approval_required"

    # Approved packaging extracts exact v0.10.14 data/ without modifying repo HEAD!
    head_before = _git(repo, "rev-parse", "HEAD")
    resp = client.post("/api/agent/endless-sky/package-release", json={
        "project_id": es.project_id,
        "git_repo_path": str(repo),
        "release_tag": "v0.10.14",
        "output_dir": str(out_dir),
        "create_zip": True,
        "approved": True,
    })
    assert resp.status_code == 200, resp.text
    manifest = resp.json()
    assert manifest["release_tag"] == "v0.10.14"
    assert manifest["files_packaged"] == 1  # HEAD-only ships.txt is NOT included!
    assert manifest["total_entries"] == 2
    assert manifest["translated_entries"] == 1  # "Stable Mission" matched exact source
    assert manifest["fallback_english_entries"] == 1  # "Changed Later" fell back cleanly to v0.10.14 English
    assert _git(repo, "rev-parse", "HEAD") == head_before

    packaged_text = (out_dir / "human" / "missions.txt").read_text(encoding="utf-8")
    assert "运载<tons>吨。" in packaged_text
    assert "Old release text." in packaged_text
    assert "最新主线译文。" not in packaged_text
    assert not (out_dir / "human" / "ships.txt").exists()

    zip_path = Path(manifest["zip_path"])
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        assert "human/missions.txt" in zf.namelist()
