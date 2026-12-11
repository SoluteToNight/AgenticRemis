"""Generate Endless Sky display-only ``_ui/display names.txt`` at export time.

Uses the project's bound reviewed terminology glossary (e.g. ``es-slice-terms-v1``)
to emit ``tip "display name: <kind>: <en>"`` entries into ``data/_ui/display names.txt``
consumed by ``CjkDisplay::ObjectLabel(kind, name)``.

This keeps all upstream data files (``ships.txt``, ``outfits.txt``, ``map systems.txt``,
``map planets.txt``, ``governments.txt``) and Endless Sky's native ``display name``
pipeline 100% untouched — avoiding save-file pollution (``Ship::Save``), English plural
concatenation (``穿梭机s``), and disguised-government semantic conflicts.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from scripts.app_settings import REMIS_DB_PATH
from scripts.core.game_adapters.endless_sky_lexer import parse_text

TARGET_ROOTS = frozenset({"ship", "outfit", "system", "planet", "wormhole", "government"})
BILINGUAL_ROOTS = frozenset({"system", "planet"})
EXCLUDED_BY_ROOT: dict[str, frozenset[str]] = {
    "government": frozenset({"Uninhabited", "Bounty"}),
    "outfit": frozenset({"Silver"}),
    "ship": frozenset({"Pollen"}),
}

_KIND_PRIMARY_HINTS: dict[str, tuple[str, ...]] = {
    "ship": ("仅限舰船", "舰船语境"),
    "planet": ("行星名", "星球名"),
    "system": ("星系名",),
    "outfit": ("装备名", "仅限装备"),
    "government": ("政权名", "派系名"),
    "wormhole": ("虫洞名",),
}

_KIND_REMARK_HINTS: dict[str, tuple[str, ...]] = {
    "ship": ("舰船", "战舰", "主力舰", "货船", "护卫舰", "飞船", "ship"),
    "planet": ("行星", "星球", "空间站", "planet"),
    "system": ("星系", "system"),
    "outfit": ("装备", "武器", "引擎", "推进器", "炮", "outfit"),
    "government": ("政权", "派系", "阵营", "government"),
    "wormhole": ("虫洞", "wormhole"),
}


def _extract_lang_value(translations: dict[str, Any], language: str) -> str:
    if not isinstance(translations, dict):
        return ""
    for key in (language, "zh-CN", "zh_CN", "zh"):
        val = translations.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def load_project_glossary_terms(
    project_id: str,
    *,
    db_path: str | Path | None = None,
    language: str = "zh-CN",
) -> dict[str, list[tuple[str, str]]]:
    """Load ``{en_name: [(zh_name, remarks), ...]}`` from bound ES glossaries."""
    resolved_db = Path(db_path) if db_path else Path(REMIS_DB_PATH)
    if not resolved_db.is_file():
        return {}

    terms: dict[str, list[tuple[str, str]]] = {}
    conn = sqlite3.connect(str(resolved_db))
    try:
        cur = conn.cursor()
        glossary_rows = cur.execute(
            "SELECT g.glossary_id, g.raw_metadata "
            "FROM project_glossary_bindings b "
            "JOIN glossaries g ON g.glossary_id = b.glossary_id "
            "WHERE b.project_id = ? AND g.game_id = 'endless_sky' "
            "ORDER BY g.glossary_id ASC",
            (project_id,),
        ).fetchall()
        glossary_ids: list[int] = []
        for gid, meta_s in glossary_rows:
            meta = json.loads(meta_s) if meta_s else {}
            if meta.get("import_key") == "es-commodity-terms-v1":
                continue
            glossary_ids.append(int(gid))
        if not glossary_ids:
            return {}

        placeholders = ",".join("?" for _ in glossary_ids)
        rows = cur.execute(
            f"SELECT translations, raw_metadata FROM entries WHERE glossary_id IN ({placeholders})",
            glossary_ids,
        ).fetchall()
        for tr_s, meta_s in rows:
            tr = json.loads(tr_s) if tr_s else {}
            meta = json.loads(meta_s) if meta_s else {}
            en = (tr.get("en") or "").strip()
            zh = _extract_lang_value(tr, language)
            if not en or not zh:
                continue
            remarks = str(meta.get("remarks") or "")
            bucket = terms.setdefault(en, [])
            if (zh, remarks) not in bucket:
                bucket.append((zh, remarks))
    finally:
        conn.close()
    return terms


def _pick_translation(kind: str, candidates: list[tuple[str, str]]) -> str | None:
    if not candidates:
        return None
    unique_zh = {zh for zh, _ in candidates}
    if len(unique_zh) == 1:
        return candidates[0][0]
    primary_hints = _KIND_PRIMARY_HINTS.get(kind, ())
    hints = _KIND_REMARK_HINTS.get(kind, ())
    best_zh = candidates[0][0]
    best_score = -1
    for zh, remarks in candidates:
        score = sum(10 for hint in primary_hints if hint in remarks)
        score += sum(1 for hint in hints if hint in remarks)
        if score > best_score:
            best_score = score
            best_zh = zh
    return best_zh


def resolve_display_name(
    kind: str,
    true_name: str,
    terms: dict[str, list[tuple[str, str]]],
) -> str | None:
    """Resolve the formatted display-only label for an Endless Sky object."""
    if kind not in TARGET_ROOTS:
        return None
    if true_name in EXCLUDED_BY_ROOT.get(kind, ()):
        return None
    zh = _pick_translation(kind, terms.get(true_name, []))
    if not zh or zh == true_name:
        return None
    if kind in BILINGUAL_ROOTS:
        if f"({true_name})" in zh or f"（{true_name}）" in zh:
            return zh
        return f"{zh} ({true_name})"
    return zh


def _quote_es_token(value: str) -> str:
    if '"' not in value:
        return f'"{value}"'
    if "`" not in value:
        return f"`{value}`"
    return '"' + value.replace('"', "'") + '"'


def _has_display_name_child(children: list) -> bool:
    for child in children:
        toks = child.token_texts
        if not toks:
            continue
        if toks[0] == "display name":
            return True
        if len(toks) >= 2 and toks[0] == "display" and toks[1] == "name":
            return True
    return False


def collect_object_display_names(
    data_dir: Path,
    terms: dict[str, list[tuple[str, str]]],
) -> tuple[dict[tuple[str, str], str], dict[str, int]]:
    """Collect ``{(kind, en_name): display_label}`` for all objects in ``data_dir``."""
    if not terms or not data_dir.is_dir():
        return {}, {}

    mapping: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}

    for path in sorted(data_dir.rglob("*.txt")):
        if not path.is_file():
            continue
        rel = path.relative_to(data_dir).as_posix()
        if rel.startswith("_ui/"):
            continue
        text = path.read_text(encoding="utf-8")
        nodes, _issues = parse_text(text)
        children_by_parent: dict[str, list] = {}
        for n in nodes:
            if n.parent_path:
                children_by_parent.setdefault(n.parent_path, []).append(n)
        for node in nodes:
            if node.parent_path or node.indent != 0:
                continue
            toks = node.token_texts
            if len(toks) < 2:
                continue
            kind = toks[0]
            if kind not in TARGET_ROOTS:
                continue
            if kind == "ship" and len(toks) >= 3:
                continue
            children = children_by_parent.get(node.node_path, [])
            if not children:
                continue
            if _has_display_name_child(children):
                continue
            true_name = toks[1]
            if (kind, true_name) in mapping:
                continue
            display_name = resolve_display_name(kind, true_name, terms)
            if not display_name:
                continue
            mapping[(kind, true_name)] = display_name
            counts[kind] = counts.get(kind, 0) + 1
    return mapping, counts


def render_display_names_file(
    data_dir: Path,
    terms: dict[str, list[tuple[str, str]]],
) -> tuple[str, dict[str, int]]:
    """Render ``data/_ui/display names.txt`` content from ``data_dir`` and glossary."""
    mapping, counts = collect_object_display_names(data_dir, terms)
    if not mapping:
        return "", {}

    lines = [
        "# Auto-generated display-only object names from Remis glossary.",
        "# Used by CjkDisplay::ObjectLabel(kind, name); never alters data or saves.",
        "",
    ]
    for kind, en_name in sorted(mapping.keys()):
        label = mapping[(kind, en_name)]
        key = f"display name: {kind}: {en_name}"
        lines.append(f"tip {_quote_es_token(key)}")
        lines.append(f"\t{_quote_es_token(label)}")
        lines.append("")
    return "\n".join(lines), counts


def write_display_names_file(
    data_dir: Path,
    project_id: str,
    *,
    db_path: str | Path | None = None,
    language: str = "zh-CN",
) -> dict[str, int]:
    """Generate and write ``<data_dir>/_ui/display names.txt``."""
    terms = load_project_glossary_terms(project_id, db_path=db_path, language=language)
    content, counts = render_display_names_file(data_dir, terms)
    if not content:
        return {}
    ui_dir = data_dir / "_ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    (ui_dir / "display names.txt").write_text(content, encoding="utf-8", newline="\n")
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Endless Sky _ui/display names.txt from Remis glossary.")
    parser.add_argument("--data-dir", required=True, help="Target Endless Sky data/ directory")
    parser.add_argument(
        "--project-id",
        default="e7251e11-329f-4c64-9708-2f7b0fb3a0a3",
        help="Remis project_id",
    )
    parser.add_argument("--language", default="zh-CN", help="Target locale")
    parser.add_argument("--db-path", default=None, help="Optional override path to remis.sqlite")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).resolve()
    if not data_dir.is_dir():
        print(f"[display-names] ERROR: data dir not found: {data_dir}", file=sys.stderr)
        return 1
    totals = write_display_names_file(
        data_dir,
        args.project_id,
        db_path=args.db_path,
        language=args.language,
    )
    total_all = sum(totals.values())
    detail = ", ".join(f"{k}={v}" for k, v in sorted(totals.items()))
    print(f"[display-names] Wrote _ui/display names.txt with {total_all} entries ({detail})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
