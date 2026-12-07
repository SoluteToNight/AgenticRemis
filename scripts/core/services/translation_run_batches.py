"""Worker submissions and human decisions over individual frozen batches."""
from scripts.app_settings import GAME_PROFILES_BY_ID
from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_collection import translation_issues
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.registry import get_adapter


def pending_entries(batch, payload):
    return {entry["id"]: entry for entry in payload["entries"]
            if entry["id"] not in batch["accepted"] and not batch["problems"].get(entry["id"], {}).get("review")}


def checked_rows(results, allowed):
    rows = {result.entry_id: result for result in results}
    if len(rows) != len(results) or rows.keys() - allowed.keys():
        raise BatchConflict("translation_entry_identity_conflict", "Results must use unique IDs assigned to this operation.", 400)
    for result in results:
        for value in (result.translation, result.review_note):
            if value is not None:
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    raise BatchConflict("invalid_translation_text", "Result text must be valid Unicode.", 400) from None
    return rows


class TranslationRunBatches:
    def __init__(self, repository, artifacts):
        self.repository, self.artifacts = repository, artifacts

    def read(self, run_id, batch_id, token):
        with self.repository.transaction() as db:
            batch = self.repository.batch(db, run_id, batch_id)
            self.repository.require_lease(batch, token)
        payload = self.artifacts.get(batch["payload_ref"])
        pending = pending_entries(batch, payload)
        references = [{**entry, "translation": batch["accepted"][entry["id"]]}
                      for entry in payload["entries"] if entry["id"] in batch["accepted"]]
        return {**payload, "batch_id": batch_id, "lease_expires_at": batch["lease_expires_at"],
                "entries": list(pending.values()), "reference_entries": references,
                "previous_problems": {key: issue for key, issue in batch["problems"].items() if key in pending}}

    def release(self, run_id, batch_id, token):
        with self.repository.transaction() as db:
            batch = self.repository.batch(db, run_id, batch_id)
            self.repository.require_lease(batch, token)
            self.repository.save_batch(db, batch, release=True)
        return {"batch_id": batch_id, "released": True}

    def submit(self, run, batch_id, request):
        run_id, token = run["id"], request.lease_token
        submitted = sorted(request.entries, key=lambda item: item.entry_id)
        # Check text encoding before hashing the request, including for a receipt replay.
        rows = checked_rows(submitted, {row.entry_id: row for row in submitted})
        submission_hash = fingerprint([row.model_dump() for row in submitted])
        with self.repository.transaction() as db:
            receipt = self.repository.saved_receipt(db, run_id, batch_id, token, submission_hash)
            if receipt is not None:
                return receipt
            batch = self.repository.batch(db, run_id, batch_id)
            self.repository.require_lease(batch, token)
            payload = self.artifacts.get(batch["payload_ref"])
            pending = pending_entries(batch, payload)
            if rows.keys() - pending.keys():
                raise BatchConflict("translation_entry_identity_conflict", "Results must use IDs assigned to this lease.", 400)
            decisions = self._evaluate(run, payload, pending, rows)
            self.repository.require_lease(batch, token)
            receipt = self._record(batch, decisions, run["settings"]["max_entry_attempts"])
            self.repository.save_batch(db, batch, release=True)
            self.repository.save_receipt(db, batch, token, submission_hash, receipt)
            return receipt

    def resolve(self, run, batch_id, request):
        if not request.approved:
            raise BatchConflict("approval_required", "Human review resolutions require explicit authorization.")
        with self.repository.transaction() as db:
            batch = self.repository.batch(db, run["id"], batch_id)
            payload = self.artifacts.get(batch["payload_ref"])
            review = {entry["id"]: entry for entry in payload["entries"]
                      if batch["problems"].get(entry["id"], {}).get("review")}
            rows = checked_rows(request.entries, review)
            decisions = self._evaluate(run, payload, {key: review[key] for key in rows}, rows, confirmed=True)
            if any(issue is not None for _, issue in decisions.values()):
                raise BatchConflict("translation_resolution_invalid", "Review resolutions must provide a translation that passes game validation.", 400)
            receipt = self._record(batch, decisions, run["settings"]["max_entry_attempts"])
            self.repository.save_batch(db, batch)
            return receipt

    def inspect(self, run_id, batch_id):
        with self.repository.transaction() as db:
            batch = self.repository.batch(db, run_id, batch_id)
        payload = self.artifacts.get(batch["payload_ref"])
        return {"batch_id": batch_id, "entries": [
            {**entry, "problem": batch["problems"][entry["id"]]}
            for entry in payload["entries"] if entry["id"] in batch["problems"]
        ]}

    @staticmethod
    def _evaluate(run, payload, entries, rows, *, confirmed=False):
        adapter = get_adapter(GAME_PROFILES_BY_ID[run["game_id"]])
        declared_retained = set((run.get("es_policy") or {}).get("declared_retained") or ())
        decisions = {}
        for entry_id, entry in entries.items():
            row = rows.get(entry_id)
            if row is None or row.translation is None:
                codes = ["missing_translation"]
            else:
                issues = translation_issues(adapter, run, entry, row.translation, run["settings"]["target_locale"],
                                            payload["terms"], confirmed_unchanged=confirmed,
                                            declared_retained=declared_retained)
                codes = [issue["code"] for issue in issues]
            note = (row.review_note or "").strip() if row is not None else ""
            value = row.translation if row is not None else None
            review = bool(note) or codes == ["source_fallback_review_required"]
            problem = {"codes": codes, "review": review}
            if review:
                problem.update(note=note, candidate=value)
            decisions[entry_id] = (value, problem if codes or review else None)
        return decisions

    @staticmethod
    def _record(batch, decisions, max_attempts):
        accepted, retry, review = [], [], []
        for key, (translation, problem) in decisions.items():
            if problem is None:
                batch["accepted"][key] = translation
                batch["problems"].pop(key, None)
                accepted.append(key)
            else:
                problem["attempts"] = batch["problems"].get(key, {}).get("attempts", 0) + 1
                if not problem["review"] and problem["attempts"] >= max_attempts:
                    problem.update(codes=[*problem["codes"], "retry_limit_reached"], review=True, candidate=translation)
                batch["problems"][key] = problem
                (review if problem["review"] else retry).append(key)
        return {"batch_id": batch["ordinal"], "accepted": len(accepted), "retry": len(retry), "needs_review": len(review)}
