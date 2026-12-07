"""Version two additions to the existing Remis Agent batch ledger."""


def migrate_review_ledger(connection):
    statements = [
        """CREATE TABLE IF NOT EXISTS es_review_tasks (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, batch_id TEXT NOT NULL,
            unit_id TEXT NOT NULL, artifact_ref TEXT NOT NULL, status TEXT NOT NULL,
            session_id TEXT, reviewer TEXT, attempt INTEGER NOT NULL DEFAULT 0,
            lease_until REAL, result_id TEXT, UNIQUE(batch_id, unit_id))""",
        """CREATE INDEX IF NOT EXISTS ix_es_review_tasks_queue
            ON es_review_tasks(batch_id,status,id)""",
        """CREATE UNIQUE INDEX IF NOT EXISTS ix_es_review_session
            ON es_review_tasks(batch_id,session_id) WHERE status='leased'""",
        """CREATE TABLE IF NOT EXISTS es_review_results (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, task_id TEXT NOT NULL,
            attempt INTEGER NOT NULL, action TEXT NOT NULL, payload_hash TEXT NOT NULL,
            idempotency_key TEXT NOT NULL, body TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES es_review_tasks(id),
            UNIQUE(project_id,idempotency_key))""",
        "CREATE INDEX IF NOT EXISTS ix_es_review_results_task ON es_review_results(task_id)",
    ]
    for statement in statements:
        connection.execute(statement)
