"""Centralized SQLite connection factory.

Provides a simple function to open a well-configured SQLite connection
and a context manager that guarantees the connection is closed on exit.
"""

import sqlite3
from contextlib import contextmanager


def open_sqlite(
    db_path: str,
    wal: bool = True,
    busy_timeout_ms: int = 30000,
) -> sqlite3.Connection:
    """Open a SQLite connection with sensible defaults.

    Parameters
    ----------
    db_path:
        Path to the SQLite database file (created if it does not exist).
    wal:
        When *True* (the default), switch the database to WAL journal mode
        for better concurrent read/write performance.
    busy_timeout_ms:
        Milliseconds the driver will wait when the database is locked
        before raising ``OperationalError``.  Applied both as the
        ``timeout`` parameter on :func:`sqlite3.connect` and as the
        ``PRAGMA busy_timeout`` setting.
    """
    conn = sqlite3.connect(db_path, timeout=busy_timeout_ms / 1000)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def sqlite_conn(db_path: str, **kwargs):
    """Context manager that yields a connection and closes it on exit.

    All keyword arguments are forwarded to :func:`open_sqlite`.
    """
    conn = open_sqlite(db_path, **kwargs)
    try:
        yield conn
    finally:
        conn.close()
