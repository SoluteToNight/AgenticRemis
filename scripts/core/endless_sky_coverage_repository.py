"""Current receipt indexes; full historical evidence stays in immutable artifacts."""
from scripts.core.endless_sky_review_repository import EndlessSkyReviewRepository
from scripts.core.batch_repository import BatchConflict


class EndlessSkyCoverageRepository(EndlessSkyReviewRepository):
    def has_coverage(self, project_id):
        with self.transaction() as connection:
            return connection.execute("SELECT 1 FROM es_review_coverage WHERE project_id=? LIMIT 1", (project_id,)).fetchone() is not None

    def coverage(self, project_id):
        with self.read_connection() as connection:
            rows = connection.execute("SELECT * FROM es_review_coverage WHERE project_id=?", (project_id,))
            return {row["unit_id"]: dict(row) for row in rows}

    def requirements(self, project_id):
        with self.read_connection() as connection:
            rows = connection.execute("SELECT * FROM es_review_requirements WHERE project_id=?", (project_id,))
            return {row["member_key"]: dict(row) for row in rows}

    def require(self, project_id, file_name, sources, reason="source_changed"):
        with self.transaction() as connection:
            connection.executemany("""INSERT INTO es_review_requirements VALUES(?,?,?,?,?)
                ON CONFLICT(project_id,member_key) DO UPDATE SET source_hash=excluded.source_hash,reason=excluded.reason,
                    file_name=excluded.file_name
                WHERE source_hash<>excluded.source_hash OR reason<>excluded.reason OR file_name<>excluded.file_name""",
                [(project_id, key, file_name, digest, reason) for key, digest in sources.items()])

    def finish(self, project_id, plan_id, receipts, before):
        with self.transaction() as connection:
            for receipt in receipts:
                current = connection.execute("SELECT receipt_ref,plan_id FROM es_review_coverage WHERE project_id=? AND unit_id=?",
                                             (project_id, receipt["unit_id"])).fetchone()
                expected = before.get(receipt["unit_id"])
                if current and current["plan_id"] != plan_id and (not expected or current["receipt_ref"] != expected["receipt_ref"]):
                    raise BatchConflict("review_coverage_changed", "A newer review receipt owns this unit.")
                if current is None and expected is not None:
                    raise BatchConflict("review_coverage_changed", "Previous review coverage disappeared.")
                connection.execute("""INSERT INTO es_review_coverage VALUES(?,?,?,?,?,?)
                    ON CONFLICT(project_id,unit_id) DO UPDATE SET file_id=excluded.file_id,receipt_ref=excluded.receipt_ref,
                        plan_id=excluded.plan_id,result_id=excluded.result_id""",
                    (project_id, receipt["unit_id"], receipt["file_id"], receipt["receipt_ref"], plan_id, receipt["result_id"]))
                connection.executemany("DELETE FROM es_review_requirements WHERE project_id=? AND member_key=? AND source_hash=?",
                                       [(project_id, key, digest) for key, digest in receipt["sources"].items()])
                self._examples(connection, receipt.get("examples", []))

    @staticmethod
    def _examples(connection, examples):
        connection.executemany("""INSERT INTO es_review_examples VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(project_id,member_key) DO UPDATE SET unit_id=excluded.unit_id,file_id=excluded.file_id,
                file_name=excluded.file_name,source=excluded.source,target=excluded.target,field_role=excluded.field_role,
                locale=excluded.locale,reviewed_at=excluded.reviewed_at,receipt_ref=excluded.receipt_ref""",
            [(entry["project_id"], entry["member_key"], entry["unit_id"], entry["file_id"], entry["file_name"],
              entry["source"], entry["target"], entry["field_role"], entry["locale"], entry["reviewed_at"], entry["receipt_ref"])
             for entry in examples])

    def require_rollback_owner(self, project_id, plan_id, before):
        current = self.coverage(project_id)
        for unit_id, expected in before.items():
            entry = current.get(unit_id)
            if entry and entry["plan_id"] != plan_id and entry != expected:
                raise BatchConflict("review_coverage_changed", "Roll back the newer review of this unit first.")

    def restore(self, project_id, plan_id, before, requirements, examples=None):
        with self.transaction() as connection:
            for unit_id, entry in before.items():
                connection.execute("DELETE FROM es_review_examples WHERE project_id=? AND unit_id=?", (project_id, unit_id))
                connection.execute("DELETE FROM es_review_coverage WHERE project_id=? AND unit_id=? AND plan_id=?",
                                   (project_id, unit_id, plan_id))
                if entry:
                    connection.execute("INSERT OR IGNORE INTO es_review_coverage VALUES(?,?,?,?,?,?)",
                                       (project_id, unit_id, entry["file_id"], entry["receipt_ref"], entry["plan_id"], entry["result_id"]))
            for key, requirement in requirements.items():
                connection.execute("INSERT OR IGNORE INTO es_review_requirements VALUES(?,?,?,?,?)",
                                   (project_id, key, requirement["file_name"], requirement["source_hash"], requirement["reason"]))
            self._examples(connection, examples or [])
