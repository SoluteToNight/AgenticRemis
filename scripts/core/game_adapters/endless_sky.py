"""Endless Sky data-tree adapter (M1 of the migration review).

Implements the four adapter responsibilities from remis_migration_review.md
§3.2 over ``.txt`` indentation trees:

- ``discover`` recognizes ES data trees through the ported root registry; a
  ``.txt`` file whose first content line does not start a registered ES root
  is never treated as an ES resource, and project configuration can further
  restrict the accepted resources.
- ``parse``/``parse_text`` produce a ``Document`` whose ``Entry.key`` values
  distinguish file, physical definition (structural node path) and value
  token, and whose metadata carries the token span, field role and bounded
  read-only context needed for review workflows.
- ``render`` uses the *current target document* as the base and replaces
  exactly the selected value tokens by recorded spans, so repeated identical
  tokens on one line stay uniquely addressable (the ``shadow._token_edit``
  limitation in review §8) while every other byte (indentation, comments,
  blank lines, CRLF endings) is preserved.
- ``validate`` runs the save-relevant deterministic rules only: the variable
  multiset must be equal (``Counter(source) == Counter(target)``, order
  free) and the target must stay encodable as one ES token. An empty target
  is a legal value (empty word slot, review §6 M3): a variable mismatch
  against an empty target is reported at warning severity only, matching the
  quality-level handling in ``endless_sky_rules.validate_entry``. No opaque
  masks are introduced anywhere (Remis design ban).

Lexical knowledge is ported from the read-only references
``es_translation/translation_memory/inventory/lexer.py``,
``inventory/registry.py`` and ``inventory/adapters.py``; the ``_token_edit``
quoting rules come from ``inventory/../shadow.py``. Nothing in this module
imports from ``es_translation`` at runtime.
"""
from __future__ import annotations

import fnmatch
from collections import Counter
from pathlib import Path

from .contracts import Diagnostic, Discovery, Document, Resource
from .endless_sky_entries import _extract_entries
from .endless_sky_lexer import parse_text as lex_text
from .endless_sky_specs import (  # noqa: F401 - re-exported adapter vocabulary
    ROOT_SPECS_BY_KEY,
    FieldSpec,
    RootSpec,
    match_field,
    resolve_root,
    variable_tokens,
)

ADAPTER_FORMAT = "endless_sky_txt"

# Tree-root folder names used to recover the tree-relative path when a file is
# parsed without discovery metadata (proofreading targets re-parse their own
# tree; the zh translation tree of this project is named ``zh_cn``).
TREE_ROOT_FOLDER_NAMES = frozenset({"data", "zh_cn", "zh-cn"})


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------
class EndlessSkyAdapter:
    """Adapter for Endless Sky ``.txt`` indentation data trees."""

    id = "endless_sky"
    game_id = "endless_sky"
    # Translation trees mirror the source tree file-for-file, and an empty
    # string is a legal translation (empty word slot); the archive importer
    # therefore binds by relative path and must not skip empty values.
    binds_by_relative_path = True
    empty_translation_is_value = True

    @staticmethod
    def translation_run_policy():
        from .endless_sky_run_policy import EndlessSkyRunPolicy
        return EndlessSkyRunPolicy()

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    def discover(self, root: Path, source_lang: dict,
                 game_version: str | None = None) -> Discovery:
        root = Path(root)
        if not root.is_dir():
            return Discovery((), (Diagnostic(
                "data_root_missing", "Data root does not exist", str(root), "error"),))
        tree_root = self._select_tree_root(root, source_lang or {})
        diagnostics: list[Diagnostic] = []
        allowlist = [str(item) for item in (source_lang or {}).get("resource_allowlist", ())]

        resources: list[Resource] = []
        for path in self._walk_txt_files(tree_root):
            relative = path.relative_to(tree_root).as_posix()
            if allowlist and not any(fnmatch.fnmatch(relative, pattern) for pattern in allowlist):
                continue
            if not self._is_endless_sky_file(path):
                # Arbitrary .txt content is never claimed as an ES resource.
                continue
            resources.append(Resource(path, relative, {
                "source_root": str(tree_root), "requested_root": str(root),
                "relative_path": relative, "format": ADAPTER_FORMAT,
                "game_version": game_version,
            }))
        if not resources:
            diagnostics.append(Diagnostic(
                "no_endless_sky_data",
                f"No Endless Sky data files recognized under {tree_root}",
                str(tree_root), "warning"))
        return Discovery(tuple(resources), tuple(diagnostics), {
            "source_root": str(tree_root), "requested_root": str(root),
            "game_version": game_version, "format": ADAPTER_FORMAT,
        })

    @staticmethod
    def _select_tree_root(root: Path, source_lang: dict) -> Path:
        override = str(source_lang.get("data_folder") or "").strip("/\\")
        if override:
            candidate = root / override
            if candidate.is_dir():
                return candidate
        data = root / "data"
        if data.is_dir():
            return data
        return root

    @staticmethod
    def _walk_txt_files(tree_root: Path):
        # Resolve the root *before* the rglob: a relative tree_root would
        # otherwise yield relative child paths that cannot be made relative
        # to the resolved absolute root (ValueError → HTTP 500).  The yielded
        # paths keep the *input* root's form (root / relative) — discover and
        # the scan service make them relative to the same input root.
        resolved_root = tree_root.resolve()
        if not resolved_root.is_dir():
            return
        try:
            children = sorted(resolved_root.rglob("*.txt"))
        except OSError:
            return
        for path in children:
            if not path.is_file():
                continue
            relative = path.relative_to(resolved_root)
            if any(part.startswith(".") for part in relative.parts):
                continue
            try:
                path.resolve().relative_to(resolved_root)
            except (OSError, RuntimeError, ValueError):
                continue
            yield tree_root / relative

    def _is_endless_sky_file(self, path: Path) -> bool:
        """A file is an ES resource only if its first content line starts a
        registered root; this is what keeps arbitrary ``.txt`` files out."""
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                for raw_line in handle:
                    line = raw_line.lstrip("\ufeff\t ").rstrip("\r\n")
                    if not line or line.startswith("#"):
                        continue
                    nodes, _ = lex_text(line)
                    if not nodes or not nodes[0].tokens:
                        return False
                    return resolve_root(nodes[0]) is not None
        except (OSError, UnicodeError):
            return False
        return False

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------
    def parse(self, path: Path, metadata: dict | None = None) -> Document:
        path = Path(path)
        with path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
        return self.parse_text(text, path, metadata)

    def parse_text(self, text: str, path: Path, metadata: dict | None = None) -> Document:
        path = Path(path)
        meta = dict(metadata or {})
        relative = file_identity(path, meta)
        meta.setdefault("relative_path", relative)
        meta.setdefault("source_root", str(path.parent))
        meta["format"] = ADAPTER_FORMAT

        nodes, lexer_issues = lex_text(text)
        entries, root_summary = _extract_entries(nodes, relative)

        diagnostics = [Diagnostic(issue.code, issue.message, path.as_posix(), issue.severity)
                       for issue in lexer_issues]
        if root_summary["unsupported_roots"]:
            diagnostics.append(Diagnostic(
                "unsupported_roots",
                f"{root_summary['unsupported_roots']} root block(s) have no translatable "
                "field rules and are preserved untouched",
                path.as_posix(), "warning"))
        meta["root_summary"] = root_summary
        meta["diagnostics"] = [item.as_dict() for item in diagnostics]
        meta["relative_output_path"] = relative
        return Document(path, text, tuple(entries), meta)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def render(self, document: Document, translations: dict[str, str],
               target_lang: dict) -> dict[str, str]:
        from .endless_sky_lexer import absolute_span, line_offsets

        text = document.source_text
        offsets = line_offsets(text) if translations else ()
        edits: list[tuple[int, int, str]] = []
        for entry in document.entries:
            if entry.key not in translations:
                continue
            value = str(translations[entry.key])
            if value == entry.value:
                continue
            meta = entry.metadata
            if not meta.get("closed", True):
                raise ValueError(f"{entry.key}: source token has no closing quote")
            if "\n" in value or "\r" in value:
                raise ValueError(f"{entry.key}: an ES token cannot contain a raw newline")
            quote = meta.get("quote") or '"'
            if quote in value:
                alternate = "`" if quote == '"' else '"'
                if alternate in value:
                    raise ValueError(
                        f"{entry.key}: translation contains both ES quote characters "
                        "and cannot be encoded as one token")
                quote = alternate
            start, end = absolute_span(text, entry.line_number,
                                       meta["token_start"], meta["token_end"], offsets=offsets)
            edits.append((start, end, quote + value + quote))
        if edits:
            pieces = []
            previous_end = 0
            for start, end, replacement in sorted(edits):
                pieces.extend((text[previous_end:start], replacement))
                previous_end = end
            pieces.append(text[previous_end:])
            text = "".join(pieces)
        relative = str(document.metadata.get("relative_output_path")
                       or document.metadata.get("relative_path")
                       or file_identity(document.path, document.metadata))
        return {relative: text}

    # ------------------------------------------------------------------
    # Packaging / language
    # ------------------------------------------------------------------
    def package_metadata(self, root: Path, target_lang: dict,
                         game_version: str | None = None) -> dict[str, str]:
        """ES translation trees are pure data trees; the game loads them as a
        plugin folder, so no mod metadata file is generated."""
        return {}

    def language_folder(self, language: dict) -> str:
        """ES trees do not encode the language in a folder; the project
        convention for the translation tree is the underscored language code
        (``zh_cn``), which also lets path-based language detection work."""
        raw = (language.get("code") or language.get("key") or language.get("id") or "en")
        return str(raw).lower().replace("-", "_")

    def validate(self, source: str, target: str) -> list[Diagnostic]:
        diagnostics: list[Diagnostic] = []
        if Counter(variable_tokens(source)) != Counter(variable_tokens(target)):
            # An empty target is a legal value (empty word slot, review §6 M3):
            # the dropped variables are then the missing-translation case, a
            # quality warning like the rules layer's empty-target handling in
            # ``endless_sky_rules.validate_entry`` — not a blocking structural
            # error. Severity must agree between the precheck and the shared
            # save path, which both route through this method.
            severity = "warning" if not target else "error"
            detail = ("; empty translation is kept and only warned (missing "
                      "translation)" if not target else "")
            diagnostics.append(Diagnostic(
                "es.variable_mismatch",
                "ES variables or phrase references differ in identity or count "
                "(multiset comparison, order free)" + detail,
                severity=severity))
        if '"' in target and "`" in target:
            diagnostics.append(Diagnostic(
                "es.quote_conflict",
                "Translation contains both ES quote characters and cannot be one token",
                severity="error"))
        if "\n" in target or "\r" in target:
            diagnostics.append(Diagnostic(
                "es.newline_in_token",
                "An ES data token cannot contain a raw newline",
                severity="error"))
        return diagnostics


def file_identity(path: Path, metadata: dict | None = None) -> str:
    """Tree-relative posix path used inside entry keys.

    Discovery metadata wins. Without it (re-parsing rendered output or a
    translation file directly), the rightmost known tree-root folder segment
    is stripped so the identity matches the source tree — scanning from the
    right keeps workspace prefixes that merely contain a root-named segment
    (e.g. ``.../data/my-projects/<mod>/zh_cn/...``) out of the identity.
    Without any known segment the full path tail is used.
    """
    explicit = (metadata or {}).get("relative_path")
    if explicit:
        return str(explicit).replace("\\", "/").strip("/")
    parts = [part for part in Path(path).parts if part not in ("", "/", "\\")]
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].casefold() in TREE_ROOT_FOLDER_NAMES:
            tail = "/".join(parts[index + 1:])
            if tail:
                return tail
    return "/".join(parts) if parts else Path(path).name

__all__ = [
    "EndlessSkyAdapter", "file_identity", "variable_tokens",
    "resolve_root", "match_field", "ROOT_SPECS_BY_KEY", "ADAPTER_FORMAT",
]

