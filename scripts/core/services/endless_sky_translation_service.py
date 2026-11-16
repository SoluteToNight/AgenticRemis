"""M6 step ②: Endless Sky translation job over the generic provider system.

Takes the candidates of :class:`~scripts.core.services.endless_sky_scan_service`
(优先空词槽 ``es.suspected_missing_translation``，其次其余质量告警条目) and turns
them into translations through an *injected* model transport — the same
transport-injection precedent as the batch/review runners, which take a
transport callable instead of ever touching provider configuration.  This
service never reads an API key: the HTTP route builds the transport from the
existing Remis provider system (``agent_provider_catalog`` +
``agent_key_resolver`` + ``provider_runtime``) and injects it here.

Pipeline per job (governance order is fixed):

1. **扫描** through :meth:`EndlessSkyAgentService.scan` — the same rules and
   the same sidecar as every other ES capability; failed files are reported
   and contribute no candidates.
2. **候选** read from the refreshed alert set (active, review-queue items
   bound to an entry key): empty word slots first, then the remaining
   quality-warning entries, each bucket ordered by (file, line, key), cut at
   the requested limit, deduplicated per (file, key).  Candidates are
   restricted to files this job's own scan completed ok — an empty scan set
   (unresolvable/empty scope, or every file failed) yields no candidates and
   never falls back to the whole alert set.
3. **提示** per entry: the M6-A ``ENDLESS_SKY`` templates, the glossary terms
   that occur in the entry's source with their required renderings, the
   same-block sibling tokens as read-only context, and the full unmasked
   source value (JSON string literal, no masking) in a one-item numbered list.
4. **输出治理** (the core): the model reply is parsed (JSON array of exactly
   one string per the template contract, with a whole-response fallback) and
   normalized — edge whitespace stripped, one wrapper quote pair removed
   unless the source itself carries that pair — then run through
   :func:`~scripts.core.game_adapters.endless_sky_rules.validate_entry`.
   Structural findings (variable missing/added, functional reference
   modified, unencodable token …) reject the entry before any disk write;
   the rejection code and message are recorded on the job result (repair is
   a later batch).  An empty model reply for a non-empty source is likewise
   rejected (never overwrite a translation with nothing).  Quality warnings
   do not block: the entry is saved and the warnings surface in the review
   queue through the controlled save's local rescan.
5. **受控保存** per file, serially, through
   :meth:`EndlessSkyAgentService.save_revision` (frozen-revision check,
   merged-document precheck = save, archive + workflow state, automatic
   local rescan).  All translations are produced *before* the first save, so
   a transport failure cannot leave a half-written job: the job fails
   honestly and nothing is written.  A file whose save fails (revision
   conflict, remaining structural errors …) fails only that file's entries;
   other files continue.

Zero real network here: tests inject fake/stub transports.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from scripts.config.resource_game_prompts import (
    ENDLESS_SKY_FORMAT_PROMPT,
    ENDLESS_SKY_PROMPT_TEMPLATE,
)
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_STRUCTURAL,
    QUALITY_CODES,
    RULESET_VERSION,
    validate_entry,
)
from scripts.core.services.endless_sky_agent_service import (
    EndlessSkyAgentError,
    EndlessSkyAgentService,
)
from scripts.core.services.proofreading_service import (
    ProofreadingConflictError,
    ProofreadingDataError,
)
from scripts.core.translation_input_encoding import encode_source_value

# The injected model call: async ``prompt -> raw model text`` (review-batch
# transport injection precedent; implementations wrap a Remis handler or a
# test fake).
Transport = Callable[[str], Awaitable[str]]

EMPTY_SLOT_CODE = "es.suspected_missing_translation"

# Quote pairs that may wrap a model reply.  The wrapper pair is removed only
# when the source value itself does not start *and* end with the same pair —
# dialogue legitimately keeps its quotes.
_WRAPPER_QUOTES: Tuple[Tuple[str, str], ...] = (('"', '"'), ("\u201c", "\u201d"), ("`", "`"))

_FENCE_OPEN = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*\n?")
_FENCE_CLOSE = re.compile(r"\n?```[ \t]*$")


class EndlessSkyTranslationError(Exception):
    """Business error with a stable code, mapped to an HTTP detail."""

    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class _JobPreparation:
    """Resolved glossary, scan report and candidate selection for one job."""

    glossary_map: Dict[str, str]
    declared_list: List[str]
    scan_payload: Dict[str, Any]
    empty_slots: List[Dict[str, Any]]
    quality_items: List[Dict[str, Any]]
    selected: List[Dict[str, Any]]


class EndlessSkyTranslationService:
    """Translation job service: candidates → prompt → transport → precheck →
    controlled save.  Provider-free by construction (transport injected)."""

    def __init__(self, agent_service: EndlessSkyAgentService):
        self.agent = agent_service

    # ------------------------------------------------------------------
    # Job entry point.
    # ------------------------------------------------------------------
    async def run_translation_job(
        self,
        project_id: str,
        *,
        transport: Optional[Transport] = None,
        file_scope: Optional[Sequence[Any]] = None,
        limit: int = 20,
        glossary: Optional[Mapping[str, str]] = None,
        glossary_id: Optional[int] = None,
        glossary_locale: str = "zh-CN",
        declared_retained: Optional[Sequence[str]] = None,
        policy_fingerprint: str = "",
        source_lang_name: str = "English",
        target_lang_name: str = "Chinese (Simplified)",
    ) -> Dict[str, Any]:
        """Scan, translate and save one bounded batch (no write before all rows)."""
        # Contract first: without an injected transport the job cannot start
        # and reports honestly instead of failing open.
        if not callable(transport):
            raise EndlessSkyTranslationError(
                "es_translate_transport_unavailable",
                "No model transport was injected for the translation job.",
                status_code=409)
        limit = max(1, int(limit))
        preparation = await self._prepare_job(
            project_id, file_scope, glossary, glossary_id, glossary_locale,
            declared_retained, policy_fingerprint, limit)
        pending, results, file_contexts = await self._translate_selected(
            project_id, preparation, transport, source_lang_name, target_lang_name)
        saved_files = await self._save_selected(
            project_id, pending, file_contexts, preparation, policy_fingerprint)
        return self._job_report(project_id, preparation, results, saved_files, limit)

    async def _prepare_job(
        self, project_id: str, file_scope: Optional[Sequence[Any]],
        glossary: Optional[Mapping[str, str]], glossary_id: Optional[int],
        glossary_locale: str, declared_retained: Optional[Sequence[str]],
        policy_fingerprint: str, limit: int,
    ) -> "_JobPreparation":
        """Resolve the glossary, scan the scope and select this batch's candidates."""
        glossary_map = self._normalise_glossary(glossary)
        if glossary_id is not None:
            # Explicit word-list entries win over glossary-store collisions.
            glossary_map = {
                **await self._glossary_from_id(int(glossary_id), glossary_locale),
                **glossary_map,
            }
        declared_list = sorted({str(item) for item in (declared_retained or ())})

        # ① 扫描: same rules, same sidecar, honest failed-file reporting.
        scan_payload = await self.agent.scan(
            project_id,
            file_scope,
            glossary=glossary_map,
            declared_retained=declared_list,
            policy_fingerprint=policy_fingerprint,
        )
        scanned_names = {
            str(item.get("file_name") or "").replace("\\", "/").casefold()
            for item in scan_payload["scanned_files"]
        }
        scanned_ids = {str(item.get("file_id") or "")
                       for item in scan_payload["scanned_files"]
                       if item.get("file_id")}

        # ② 候选: empty word slots first, then the remaining quality entries.
        empty_slots, quality_items = await self._collect_candidates(
            project_id, scanned_names, scanned_ids)
        selected = self._select_candidates(empty_slots, quality_items, limit)
        return _JobPreparation(
            glossary_map=glossary_map, declared_list=declared_list,
            scan_payload=scan_payload, empty_slots=empty_slots,
            quality_items=quality_items, selected=selected)

    async def _translate_selected(
        self, project_id: str, preparation: "_JobPreparation", transport: Transport,
        source_lang_name: str, target_lang_name: str,
    ) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]],
             Dict[str, Any]]:
        """③④ 提示 + 调 transport + 输出治理。

        All translations are produced before any save: a transport failure
        aborts the job with no write.
        """
        selected = preparation.selected
        pending: List[Dict[str, Any]] = []
        results: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for candidate in selected:
            results[self._identity(candidate)] = self._result_row(candidate)
        by_file: Dict[str, List[Dict[str, Any]]] = {}
        for candidate in selected:
            by_file.setdefault(str(candidate["file_name"]), []).append(candidate)
        file_contexts: Dict[str, Any] = {}

        for file_name in sorted(by_file):
            candidates = sorted(by_file[file_name], key=self._candidate_order)
            context = await self._load_file_context(
                project_id, str(candidates[0]["file_id"]), file_name)
            if isinstance(context, EndlessSkyAgentError):
                for candidate in candidates:
                    results[self._identity(candidate)].update(
                        status="failed", reason=context.message, codes=[context.code])
                continue
            file_contexts[file_name] = context
            for candidate in candidates:
                row = results[self._identity(candidate)]
                outcome = await self._translate_candidate(
                    candidate, context, transport,
                    glossary=preparation.glossary_map,
                    declared_retained=preparation.declared_list,
                    source_lang_name=source_lang_name,
                    target_lang_name=target_lang_name)
                row.update(outcome)
                if outcome["status"] == "approved":
                    pending.append({"file_name": file_name, "row": row})
        return pending, results, file_contexts

    async def _save_selected(
        self, project_id: str, pending: List[Dict[str, Any]],
        file_contexts: Dict[str, Any], preparation: "_JobPreparation",
        policy_fingerprint: str,
    ) -> List[Dict[str, Any]]:
        """⑤ 受控保存: per file, serially, through the ES agent save contract.

        Saving happens against the revision the translations were produced
        against, so a concurrent edit fails the file instead of overwriting it.
        """
        saved_files: List[Dict[str, Any]] = []
        save_groups: Dict[str, List[Dict[str, Any]]] = {}
        for item in pending:
            save_groups.setdefault(item["file_name"], []).append(item["row"])
        for file_name in sorted(save_groups):
            rows = sorted(save_groups[file_name], key=lambda row: (
                int(row.get("line_number") or 0), str(row["key"])))
            outcome = await self._save_file(
                project_id, str(rows[0]["file_id"]), rows, file_contexts[file_name],
                glossary=preparation.glossary_map,
                declared_retained=preparation.declared_list,
                policy_fingerprint=policy_fingerprint)
            if isinstance(outcome, EndlessSkyAgentError):
                for row in rows:
                    row.update(status="failed", reason=outcome.message,
                               codes=[outcome.code])
                continue
            saved_files.append(outcome["file_report"])
            for row in rows:
                row.update(status="saved",
                           document_revision=outcome["document_revision"])
        return saved_files

    @staticmethod
    def _job_report(project_id: str, preparation: "_JobPreparation",
                    results: Dict[Tuple[str, str], Dict[str, Any]],
                    saved_files: List[Dict[str, Any]], limit: int) -> Dict[str, Any]:
        """Assemble the job payload from the per-entry rows and the scan report."""
        totals = {"saved": 0, "rejected": 0, "failed": 0}
        for row in results.values():
            totals[row["status"]] = totals.get(row["status"], 0) + 1
        ordered = [results[EndlessSkyTranslationService._identity(candidate)]
                   for candidate in preparation.selected]
        scan_payload = preparation.scan_payload
        return {
            "status": "completed",
            "project_id": project_id,
            "ruleset_version": RULESET_VERSION,
            "limit": limit,
            "candidate_counts": {
                "empty_slots": len(preparation.empty_slots),
                "quality": len(preparation.quality_items),
                "selected": len(preparation.selected),
            },
            "scan": {
                "sidecar_updated": scan_payload["sidecar_updated"],
                "sidecar_path": scan_payload["sidecar_path"],
                "scanned_files": scan_payload["scanned_files"],
                "failed_files": scan_payload["failed_files"],
                "counts": scan_payload["counts"],
            },
            "entries": ordered,
            "saved_files": saved_files,
            "totals": totals,
        }

    # ------------------------------------------------------------------
    # ② 候选 (from the refreshed alert set, not from raw documents).
    # ------------------------------------------------------------------
    async def _collect_candidates(
        self, project_id: str, scanned_names: set, scanned_ids: set,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Page the active review-queue issues into the two candidate buckets.

        Only issues of files this job's own scan completed ok are eligible:
        ``scanned_names``/``scanned_ids`` filter strictly, and an empty scan
        set (unresolvable scope, empty scope list, or every file failed)
        yields no candidates — stale sidecar alerts from an earlier full scan
        must never widen the job's range.  Empty word slots
        (``es.suspected_missing_translation``) come first by construction of
        the return order; everything else that is a bound quality warning
        follows.  Keyless lexer observations cannot be translated per entry
        and are skipped.
        """
        empty_slots: List[Dict[str, Any]] = []
        quality_items: List[Dict[str, Any]] = []
        offset, total = 0, None
        while total is None or offset < total:
            payload = await self.agent.list_issues(
                project_id, review_queue=True, offset=offset, limit=500)
            total = int(payload["total"])
            page = payload["issues"]
            for issue in page:
                name = str(issue.get("file_name") or "").replace("\\", "/").casefold()
                # 候选只来自本轮扫描 ok 的文件。扫描层对 file_scope=[]/全失败
                # 的语义是「零文件」，候选层不得把空过滤集合解释成「不过滤」
                # ——否则上一轮全量扫描遗留的告警会把翻译范围静默扩大到全
                # 项目（docstring 承诺：failed files contribute no candidates）。
                if name not in scanned_names:
                    continue
                file_id = str(issue.get("file_id") or "")
                if file_id and file_id not in scanned_ids:
                    continue
                key = str(issue.get("key") or "")
                if not key:
                    continue
                code = str(issue.get("error_code") or issue.get("error_type") or "")
                bucket = empty_slots if code == EMPTY_SLOT_CODE else quality_items
                if code not in QUALITY_CODES and code != EMPTY_SLOT_CODE:
                    continue
                bucket.append({
                    "file_id": file_id,
                    "file_name": str(issue.get("file_name") or ""),
                    "key": key,
                    "line_number": int(issue.get("line_number") or 0),
                    "error_code": code,
                    "source_str": str(issue.get("source_str") or ""),
                    "target_str": str(issue.get("target_str") or ""),
                })
            offset += len(page)
            if not page:
                break
        return empty_slots, quality_items

    @staticmethod
    def _candidate_order(candidate: Mapping[str, Any]) -> Tuple[str, int, str]:
        return (str(candidate.get("file_name") or "").replace("\\", "/").casefold(),
                int(candidate.get("line_number") or 0),
                str(candidate.get("key") or ""))

    @staticmethod
    def _identity(candidate: Mapping[str, Any]) -> Tuple[str, str]:
        return (str(candidate.get("file_name") or "").replace("\\", "/").casefold(),
                str(candidate.get("key") or ""))

    @staticmethod
    def _select_candidates(empty_slots: Sequence[Mapping[str, Any]],
                           quality_items: Sequence[Mapping[str, Any]],
                           limit: int) -> List[Dict[str, Any]]:
        """Bucket priority → per-bucket order → dedupe per (file, key) → cut."""
        ordered: List[Dict[str, Any]] = []
        seen: set = set()
        for bucket in (sorted(empty_slots, key=EndlessSkyTranslationService._candidate_order),
                       sorted(quality_items, key=EndlessSkyTranslationService._candidate_order)):
            for candidate in bucket:
                identity = EndlessSkyTranslationService._identity(candidate)
                if identity in seen:
                    continue  # one key can carry several quality findings
                seen.add(identity)
                ordered.append(dict(candidate))
                if len(ordered) >= limit:
                    return ordered
        return ordered

    @staticmethod
    def _result_row(candidate: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "key": str(candidate["key"]),
            "file_id": str(candidate["file_id"]),
            "file_name": str(candidate["file_name"]),
            "line_number": int(candidate.get("line_number") or 0),
            "candidate_reason": str(candidate.get("error_code") or ""),
            "source": str(candidate.get("source_str") or ""),
            "status": "failed",
            "reason": "candidate not processed",
            "codes": [],
        }

    # ------------------------------------------------------------------
    # ③④ 提示 + transport + 输出治理 (per entry).
    # ------------------------------------------------------------------
    async def _load_file_context(self, project_id: str, file_id: str,
                                 file_name: str) -> Any:
        """Parse one file pair once; returns a context object or the error.

        The per-file parse mirrors ``save_revision`` / ``entry_context``:
        registered file record, bound frozen source, target document for the
        same-block sibling context, source document for the entry rules.
        """
        try:
            project, record = await self.agent._translation_file(project_id, file_id)
        except EndlessSkyAgentError as exc:
            return exc
        target_root = self.agent._target_root(project)
        target_path = Path(str(record.get("file_path") or ""))
        try:
            identity = self.agent._file_identity(target_root, target_path)
            if identity.replace("\\", "/").casefold() != file_name.replace("\\", "/").casefold():
                raise EndlessSkyAgentError(
                    "es_file_not_found",
                    f"Candidate file {file_name} does not match registered file {identity}.",
                    status_code=409)
            target_text = target_path.read_text(encoding="utf-8")
            manifest = self.agent._manifest_for(target_root)
            source_path = self.agent.scanner._resolve_source_path(
                Path(str(project.get("source_path") or "")), manifest, identity)
            if source_path is None:
                raise EndlessSkyAgentError(
                    "es_source_not_bound",
                    f"No English source file is bound to {identity}.",
                    status_code=409)
            adapter = self.agent._adapter()
            target_doc = adapter.parse_text(
                target_text, target_path, {"relative_path": identity})
            source_doc = adapter.parse_text(
                source_path.read_text(encoding="utf-8"), source_path,
                {"relative_path": identity})
        except (OSError, UnicodeError, ValueError) as exc:
            return EndlessSkyAgentError(
                "es_translation_file_unreadable",
                f"Translation file could not be parsed: {exc}", status_code=409)
        return {
            "project": project,
            "record": record,
            "target_path": target_path,
            "base_revision": self.agent._file_hash(target_path),
            "target_doc": target_doc,
            "source_doc": source_doc,
            "target_by_key": {entry.key: entry for entry in target_doc.entries},
            "source_by_key": {entry.key: entry for entry in source_doc.entries},
        }

    async def _translate_candidate(
        self,
        candidate: Mapping[str, Any],
        context: Mapping[str, Any],
        transport: Transport,
        *,
        glossary: Mapping[str, str],
        declared_retained: Sequence[str],
        source_lang_name: str,
        target_lang_name: str,
    ) -> Dict[str, Any]:
        key = str(candidate["key"])
        source_entry = context["source_by_key"].get(key)
        if source_entry is None:
            return {"status": "failed",
                    "reason": "Candidate key does not bind to the frozen source document.",
                    "codes": ["es.binding_missing"]}
        source_text = source_entry.value
        target_entry = context["target_by_key"].get(key)
        block_context = [dict(item)
                         for item in (target_entry.metadata.get("block_context") or ())] \
            if target_entry is not None else []
        related_terms = [
            {"term": term, "rendering": rendering}
            for term, rendering in sorted(glossary.items())
            if term and rendering and term in source_text
        ]
        prompt = self._build_prompt(
            source_text, related_terms, block_context,
            source_lang_name=source_lang_name, target_lang_name=target_lang_name)

        try:
            raw = await transport(prompt)
        except Exception as exc:  # transport contract: job aborts, nothing saved
            raise EndlessSkyTranslationError(
                "es_translate_transport_failed",
                "The model transport failed during the translation job; "
                f"no translation was saved ({type(exc).__name__}).",
                status_code=502) from exc
        if not isinstance(raw, str):
            raise EndlessSkyTranslationError(
                "es_translate_transport_failed",
                "The model transport returned a non-string response; "
                "no translation was saved.",
                status_code=502)

        value, parse_code = self._parse_model_output(raw)
        if parse_code:
            return {"status": "rejected", "translation": "",
                    "reason": "Model output could not be parsed as a single translation.",
                    "codes": [parse_code], "warnings": []}
        translation = self._normalize_translation(value, source_text)

        # 输出治理核心: validate_entry precheck before any disk write.
        findings = validate_entry(source_entry, translation,
                                  glossary=glossary,
                                  declared_retained=declared_retained)
        warnings = [self._finding_dict(finding) for finding in findings
                    if self._classification(finding) != CLASSIFICATION_STRUCTURAL]
        structural = [finding for finding in findings
                      if self._classification(finding) == CLASSIFICATION_STRUCTURAL
                      or getattr(finding, "blocking", False)]
        if not source_text:
            return {"status": "rejected", "translation": translation,
                    "reason": "Empty source slot has nothing to translate.",
                    "codes": ["es.empty_source_slot"], "warnings": []}
        if not translation:
            # Never save an empty reply for a non-empty source (the M6-A
            # template rule 4 forbids it); rule-backed rejection code.
            return {"status": "rejected", "translation": "",
                    "reason": "The model returned an empty translation for a non-empty source.",
                    "codes": [EMPTY_SLOT_CODE], "warnings": []}
        if structural:
            # Rejection reason carries the concrete rule messages (repair is
            # a later batch); codes keep the stable rule identities.
            messages = list(dict.fromkeys(
                str(finding.message) for finding in structural if finding.message))
            return {"status": "rejected", "translation": translation,
                    "reason": "Candidate rejected before saving: " + "; ".join(messages),
                    "codes": sorted({self._finding_code(finding) for finding in structural}),
                    "warnings": warnings,
                    "findings": [self._finding_dict(finding) for finding in structural]}
        return {"status": "approved", "translation": translation,
                "reason": "", "codes": [], "warnings": warnings}

    @staticmethod
    def _build_prompt(source_text: str, related_terms: Sequence[Mapping[str, Any]],
                      block_context: Sequence[Mapping[str, Any]], *,
                      source_lang_name: str, target_lang_name: str) -> str:
        """M6-A ENDLESS_SKY templates + hit terms + same-block context + source."""
        header = ENDLESS_SKY_PROMPT_TEMPLATE.format(
            source_lang_name=source_lang_name, target_lang_name=target_lang_name)
        numbered = "1. " + encode_source_value(source_text)
        body = ENDLESS_SKY_FORMAT_PROMPT.format(chunk_size=1, numbered_list=numbered)
        parts = [header]
        if related_terms:
            lines = "\n".join(
                f'- "{item["term"]}" -> "{item["rendering"]}"' for item in related_terms)
            parts.append(
                "PROJECT GLOSSARY (mandatory renderings; use them exactly):\n" + lines)
        if block_context:
            lines = "\n".join(
                f'- {item.get("role")}: {item.get("text")}' for item in block_context)
            parts.append(
                "READ-ONLY CONTEXT — sibling tokens of the same block in the current "
                "file; do not translate them and do not output them:\n" + lines)
        parts.append(body)
        return "\n\n".join(parts)

    @staticmethod
    def _parse_model_output(raw: str) -> Tuple[str, str]:
        """Template contract: one JSON array with exactly one string item.

        Falls back to the whole-response-as-one-string decoding (the same
        wrapper semantics as ``decode_single_text_response``); anything else
        is a rejected model output, never a guessed translation.
        """
        text = (raw or "").strip()
        text = _FENCE_OPEN.sub("", text)
        text = _FENCE_CLOSE.sub("", text).strip()
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, list):
            if len(payload) == 1 and isinstance(payload[0], str):
                return payload[0], ""
            return "", "es_model_output_unparsable"
        if isinstance(payload, str):
            return payload, ""
        if isinstance(payload, dict):
            return "", "es_model_output_unparsable"
        if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
            try:
                decoded = json.loads(text)
            except ValueError:
                return text[1:-1], ""
            if isinstance(decoded, str):
                return decoded, ""
        return text, ""

    @staticmethod
    def _normalize_translation(value: str, source: str) -> str:
        """去包裹引号 / 首尾空白，但保留源条目有意义的首尾空白。

        ES 译文值内部的空白是内容的一部分：对话与日志行常以制表符缩进、
        部分 hail 片段以空格结尾，供引擎原样拼接显示。``strip()`` 只用于
        去掉模型回复的包裹噪声，源条目自带的边界空白必须镜像回来，否则
        ``es.whitespace_anomaly``（预检=保存的同一规则组）会逐条记录却被
        静默保存，显示上丢缩进。
        """
        text = (value or "").strip()
        for left, right in _WRAPPER_QUOTES:
            if len(text) >= 2 and text.startswith(left) and text.endswith(right):
                if not (source.startswith(left) and source.endswith(right)):
                    text = text[1:-1].strip()
                break
        if not text:
            return text
        leading = source[: len(source) - len(source.lstrip())]
        trailing = source[len(source.rstrip()):]
        return leading + text + trailing

    # ------------------------------------------------------------------
    # ⑤ 受控保存 (per file, serial; failure contained to that file).
    # ------------------------------------------------------------------
    async def _save_file(self, project_id: str, file_id: str,
                         rows: Sequence[Dict[str, Any]],
                         context: Mapping[str, Any], *,
                         glossary: Mapping[str, str],
                         declared_retained: Sequence[str],
                         policy_fingerprint: str) -> Any:
        """Save one file's approved rows through ``save_revision``.

        ``base_revision`` is the target revision the translations were
        produced against (captured at the translation-phase parse), so a
        file touched in between fails the whole file honestly instead of
        merging into a different document.  Returns
        ``{"file_report": ..., "document_revision": ...}`` or the
        :class:`EndlessSkyAgentError` that failed the whole file (the
        existing save semantics keep that file untouched on failure).
        """
        entries = [{"key": str(row["key"]), "translation": str(row["translation"])}
                   for row in rows]
        base_revision = str(context["base_revision"])
        try:
            result = await self.agent.save_revision(
                project_id, file_id, entries, base_revision,
                glossary=glossary,
                declared_retained=declared_retained,
                policy_fingerprint=policy_fingerprint)
        except ProofreadingConflictError as exc:
            return EndlessSkyAgentError(
                "proofreading_revision_conflict", str(exc), status_code=409)
        except (ProofreadingDataError, EndlessSkyAgentError) as exc:
            return EndlessSkyAgentError(
                getattr(exc, "code", "es_save_failed"),
                str(exc),
                status_code=getattr(exc, "status_code", 409))
        if not result:
            return EndlessSkyAgentError(
                "es_save_failed",
                "The proofreading save service did not confirm the write.",
                status_code=500)
        file_report = {
            "file_id": file_id,
            "file_name": str(rows[0]["file_name"]),
            "document_revision": result.get("document_revision"),
            "saved_keys": list(result.get("saved_keys") or []),
            "warnings": list(result.get("warnings") or []),
            "rescan": result.get("rescan"),
            "ruleset_version": RULESET_VERSION,
        }
        return {"file_report": file_report,
                "document_revision": result.get("document_revision")}

    # ------------------------------------------------------------------
    # Glossary store access (plain-data fallback: request `glossary` map).
    # ------------------------------------------------------------------
    @staticmethod
    def _normalise_glossary(glossary: Optional[Mapping[str, str]]) -> Dict[str, str]:
        return {str(term): str(rendering)
                for term, rendering in dict(glossary or {}).items()}

    @staticmethod
    async def _glossary_from_id(glossary_id: int, locale: str) -> Dict[str, str]:
        """Resolve a stored glossary through the existing terminology model.

        Uses the same DB reads behind ``/api/agent/glossaries/{id}/terminology``
        (eligible reviewed terms only); aliases map to the same rendering.
        No key is ever read here.
        """
        from scripts.core.glossary_terminology_service import GlossaryTerminologyService
        from scripts.shared.services import glossary_manager

        service = GlossaryTerminologyService(glossary_manager.db_manager, None)
        try:
            _, terms, _ = await service._snapshot(int(glossary_id), locale)
        except BatchConflict as exc:
            raise EndlessSkyTranslationError(
                exc.code, str(exc), status_code=int(getattr(exc, "status", 409) or 409)
            ) from exc
        mapping: Dict[str, str] = {}
        for term in terms:
            if not term.source or not term.translation:
                continue
            mapping.setdefault(term.source, term.translation)
            for alias in term.aliases or []:
                if alias:
                    mapping.setdefault(alias, term.translation)
        return mapping

    # ------------------------------------------------------------------
    # Finding projection helpers (same payload shape as the agent service).
    # ------------------------------------------------------------------
    @staticmethod
    def _classification(finding: Any) -> str:
        params = getattr(finding, "details_params", None) or {}
        return str(params.get("classification") or CLASSIFICATION_STRUCTURAL)

    @staticmethod
    def _finding_code(finding: Any) -> str:
        return str(getattr(finding, "error_code", None)
                   or getattr(finding, "code", None) or "")

    @staticmethod
    def _finding_dict(finding: Any) -> Dict[str, Any]:
        params = dict(getattr(finding, "details_params", None) or {})
        return {
            "key": getattr(finding, "key", None) or "",
            "error_code": EndlessSkyTranslationService._finding_code(finding),
            "severity": str(getattr(finding, "severity", "")
                            or getattr(getattr(finding, "level", None), "value", "")),
            "blocking": bool(getattr(finding, "blocking", False)),
            "message": str(getattr(finding, "message", "")),
            "details_params": params,
            "ruleset_version": params.get("ruleset_version") or RULESET_VERSION,
        }


__all__ = [
    "EndlessSkyTranslationError",
    "EndlessSkyTranslationService",
    "Transport",
]
