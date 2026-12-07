from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from scripts.core.batch_repository import BatchConflict, BatchRepository
from scripts.core.endless_sky_review_repository import EndlessSkyReviewRepository


def repository(tmp_path):
    store = EndlessSkyReviewRepository(tmp_path / "batch.sqlite")
    batch = store.create_batch("project", "batch-key", {"scope": ["file"]},
                               [{"unit_id": str(index), "artifact_ref": "artifact"} for index in range(6)])
    return store, batch


def test_concurrent_claims_and_recovery_of_expired_attempt(tmp_path):
    store, batch = repository(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as executor:
        tasks = list(executor.map(lambda index: store.claim(batch["id"], "reviewer", str(index), now=100), range(4)))
    assert len({task["id"] for task in tasks}) == 4
    assert store.claim(batch["id"], "reviewer", "0", now=101)["id"] == tasks[0]["id"]
    assert store.reclaim(batch["id"], now=1001) == 4
    task = store.claim(batch["id"], "reviewer", "new", now=1002)
    with pytest.raises(BatchConflict) as stale:
        store.heartbeat(tasks[0]["id"], "reviewer", "0", tasks[0]["attempt"], now=1003)
    assert stale.value.code == "review_lease_invalid"
    assert task["attempt"] >= 1


def test_result_is_immutable_idempotent_and_separate_from_acceptance(tmp_path):
    store, batch = repository(tmp_path)
    task = store.claim(batch["id"], "reviewer", "session", now=100)
    payload = {"action": "accept_current", "reason": "reviewed unchanged", "baseline": "frozen"}
    first = store.submit(task["id"], "reviewer", "session", task["attempt"], payload, "result-key", now=101)
    replay = store.submit(task["id"], "reviewer", "session", task["attempt"], payload, "result-key", now=2000)
    assert replay == first
    assert store.task(task["id"])["status"] == "submitted"
    store.transition(task["id"], {"submitted"}, "accepted")
    assert store.task(task["id"])["status"] == "accepted"
    assert store.result(first["id"]) == first
    with pytest.raises(BatchConflict):
        store.submit(task["id"], "reviewer", "session", task["attempt"],
                     {**payload, "reason": "different"}, "result-key", now=101)
    assert BatchRepository(tmp_path / "batch.sqlite").get(batch["id"], "es_review_batch")["id"] == batch["id"]


def test_existing_ledger_migrates_idempotently_and_future_versions_are_refused(tmp_path):
    path = tmp_path / "batch.sqlite"
    original = BatchRepository(path)
    original.put("job", {"id": "existing-job", "project_id": "project", "status": "completed"})
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE es_review_results")
        connection.execute("DROP TABLE es_review_tasks")
        connection.execute("PRAGMA user_version=1")
    migrated = EndlessSkyReviewRepository(path)
    assert migrated.get("existing-job")["status"] == "completed"
    assert BatchRepository(path).get("existing-job")["status"] == "completed"
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        connection.execute("PRAGMA user_version=4")
    with pytest.raises(BatchConflict) as error:
        EndlessSkyReviewRepository(path)
    assert error.value.code == "unsupported_batch_schema"
