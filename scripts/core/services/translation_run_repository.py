"""SQLite ledger for frozen worker batches, lease ownership and submission receipts."""
import json
import time
from contextlib import closing
import sqlite3
import uuid

from scripts.core.batch_repository import BatchConflict, BatchRepository, encode


class TranslationRunRepository(BatchRepository):
    """Use a separate database and share the existing apply journal contract."""

    def __init__(self, path):
        super().__init__(path)
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS translation_run_batches (
                    run_id TEXT NOT NULL REFERENCES batch_records(id),
                    ordinal INTEGER NOT NULL,
                    payload_ref TEXT NOT NULL,
                    entry_count INTEGER NOT NULL,
                    accepted_count INTEGER NOT NULL DEFAULT 0,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    accepted TEXT NOT NULL DEFAULT '{}',
                    problems TEXT NOT NULL DEFAULT '{}',
                    claims INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_expires_at REAL,
                    PRIMARY KEY(run_id, ordinal)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS translation_run_receipts (
                    run_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    lease_token TEXT NOT NULL,
                    submission_hash TEXT NOT NULL,
                    receipt TEXT NOT NULL,
                    PRIMARY KEY(run_id, ordinal, lease_token),
                    FOREIGN KEY(run_id, ordinal) REFERENCES translation_run_batches(run_id, ordinal)
                )
            """)

    def create(self, job, batches):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM batch_records WHERE id=?", (job["id"],)).fetchone():
                return
            self._put(db, "job", job)
            db.executemany("""
                INSERT INTO translation_run_batches(run_id, ordinal, payload_ref, entry_count)
                VALUES (?, ?, ?, ?)
            """, ((job["id"], ordinal, ref, count) for ordinal, (ref, count) in enumerate(batches, 1)))

    def put(self, kind, body):
        if kind != "apply":
            return super().put(kind, body)
        # An apply preview is immutable even if two clients plan it concurrently.
        with self.transaction() as db:
            existing = db.execute("SELECT body FROM batch_records WHERE id=? AND kind='apply'", (body["id"],)).fetchone()
            if existing:
                return json.loads(existing[0])
            self._put(db, kind, body)
        return body

    def claim(self, run_id, duration):
        with self.transaction() as db:
            now = time.time()
            batch = db.execute("""
                SELECT ordinal, entry_count - accepted_count - review_count AS pending
                FROM translation_run_batches
                WHERE run_id=? AND entry_count > accepted_count + review_count
                  AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                ORDER BY claims, ordinal LIMIT 1
            """, (run_id, now)).fetchone()
            if batch is None:
                return None
            token = uuid.uuid4().hex
            expires = now + duration
            db.execute("""
                UPDATE translation_run_batches SET lease_token=?, lease_expires_at=?, claims=claims+1
                WHERE run_id=? AND ordinal=?
            """, (token, expires, run_id, batch["ordinal"]))
            return {"batch_id": batch["ordinal"], "lease_token": token,
                    "lease_expires_at": expires, "entry_count": batch["pending"]}

    @staticmethod
    def batch(db, run_id, batch_id):
        row = db.execute("SELECT * FROM translation_run_batches WHERE run_id=? AND ordinal=?", (run_id, batch_id)).fetchone()
        if not row:
            raise BatchConflict("translation_batch_not_found", "Translation batch not found.", 404)
        return {**dict(row), "accepted": json.loads(row["accepted"]), "problems": json.loads(row["problems"])}

    @staticmethod
    def require_lease(batch, token):
        if batch["lease_token"] != token or batch["lease_expires_at"] <= time.time():
            raise BatchConflict("translation_lease_inactive", "The batch lease has expired or changed.")

    @staticmethod
    def saved_receipt(db, run_id, batch_id, token, submission_hash):
        row = db.execute("""
            SELECT submission_hash, receipt FROM translation_run_receipts WHERE run_id=? AND ordinal=? AND lease_token=?
        """, (run_id, batch_id, token)).fetchone()
        if not row:
            return None
        if row["submission_hash"] != submission_hash:
            raise BatchConflict("translation_submission_conflict", "This lease already submitted different results.")
        return json.loads(row["receipt"])

    @staticmethod
    def save_batch(db, batch, *, release=False):
        accepted, problems = batch["accepted"], batch["problems"]
        review_count = sum(item["review"] for item in problems.values())
        db.execute("""
            UPDATE translation_run_batches SET accepted=?, accepted_count=?, problems=?, review_count=?,
                retry_count=?, lease_token=?, lease_expires_at=? WHERE run_id=? AND ordinal=?
        """, (encode(accepted), len(accepted), encode(problems), review_count, len(problems) - review_count,
              None if release else batch["lease_token"], None if release else batch["lease_expires_at"],
              batch["run_id"], batch["ordinal"]))

    @staticmethod
    def save_receipt(db, batch, token, submission_hash, receipt):
        db.execute("INSERT INTO translation_run_receipts VALUES (?, ?, ?, ?, ?)",
                   (batch["run_id"], batch["ordinal"], token, submission_hash, encode(receipt)))

    def progress(self, run_id):
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT count(*) AS batches, coalesce(sum(entry_count), 0) AS entries,
                    coalesce(sum(accepted_count), 0) AS accepted,
                    coalesce(sum(review_count), 0) AS needs_review,
                    coalesce(sum(retry_count), 0) AS retry_entries,
                    coalesce(sum(entry_count - accepted_count - review_count), 0) AS pending,
                    coalesce(sum(accepted_count = entry_count), 0) AS complete_batches,
                    coalesce(sum(lease_expires_at > ?), 0) AS leased_batches,
                    coalesce(sum(entry_count > accepted_count + review_count
                        AND (lease_expires_at IS NULL OR lease_expires_at <= ?)), 0) AS claimable_batches,
                    coalesce(sum(problems != '{}'), 0) AS problem_batches,
                    min(CASE WHEN lease_expires_at > ? THEN lease_expires_at END) AS next_lease_expiration
                FROM translation_run_batches WHERE run_id=?
            """, (now, now, now, run_id)).fetchone()
        return dict(row)

    def problem_batches(self, run_id, limit, offset):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT ordinal, problems FROM translation_run_batches WHERE run_id=? AND problems != '{}'
                ORDER BY ordinal LIMIT ? OFFSET ?
            """, (run_id, limit, offset)).fetchall()
        return [(ordinal, json.loads(problems)) for ordinal, problems in rows]

    def translations(self, run_id):
        accepted = {}
        with closing(sqlite3.connect(self.path)) as db:
            for (body,) in db.execute("SELECT accepted FROM translation_run_batches WHERE run_id=?", (run_id,)):
                accepted.update(json.loads(body))
        return accepted
