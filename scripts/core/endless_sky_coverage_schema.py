"""Version three: active review receipts and independent re-review requirements."""


def migrate_coverage_ledger(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS es_review_coverage (
        project_id TEXT NOT NULL, unit_id TEXT NOT NULL, file_id TEXT NOT NULL,
        receipt_ref TEXT NOT NULL, plan_id TEXT NOT NULL, result_id TEXT NOT NULL,
        PRIMARY KEY(project_id,unit_id))""")
    connection.execute("CREATE INDEX IF NOT EXISTS ix_es_review_coverage_file ON es_review_coverage(project_id,file_id)")
    connection.execute("""CREATE TABLE IF NOT EXISTS es_review_requirements (
        project_id TEXT NOT NULL, member_key TEXT NOT NULL, file_name TEXT NOT NULL,
        source_hash TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(project_id,member_key))""")
    connection.execute("CREATE INDEX IF NOT EXISTS ix_es_review_requirements_file ON es_review_requirements(project_id,file_name)")
    connection.execute("""CREATE TABLE IF NOT EXISTS es_review_examples (
        project_id TEXT NOT NULL, member_key TEXT NOT NULL, unit_id TEXT NOT NULL, file_id TEXT NOT NULL,
        file_name TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL, field_role TEXT NOT NULL,
        locale TEXT NOT NULL, reviewed_at REAL NOT NULL, receipt_ref TEXT NOT NULL,
        PRIMARY KEY(project_id,member_key))""")
    connection.execute("CREATE INDEX IF NOT EXISTS ix_es_review_examples_lookup ON es_review_examples(project_id,source,field_role)")
