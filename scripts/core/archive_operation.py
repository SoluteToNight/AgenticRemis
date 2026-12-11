"""Serialize complete operations on an ArchiveManager's shared connection.

Raw connection access is internal: bridges must use this boundary too. The
reentrant lock also covers nested lookups, initialization, migrations and close.
"""
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path
import sqlite3


def archive_operation(operation):
    @wraps(operation)
    def serialized(manager, *args, **kwargs):
        with manager._operation_lock:
            return operation(manager, *args, **kwargs)
    return serialized


@archive_operation
def _main_database(manager):
    return manager.connection.execute("PRAGMA database_list").fetchone()[2]


@contextmanager
def archive_read_snapshot(manager):
    """Read one committed snapshot without sharing the writer's connection."""
    database = _main_database(manager)
    if not database:
        # A private in-memory database has no second connection to open.
        with manager._operation_lock:
            yield manager.connection
        return
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        yield connection
