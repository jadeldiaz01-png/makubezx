from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path

from repo_agent_platform.core.runtime_admission import AuditEvent


class SQLiteAuditSink:
    """A local durable, idempotent audit sink for a single-host runtime.

    The database directory must already exist, be owned by the service user,
    and be private on POSIX systems. This protects the local file boundary; it
    does not make the database tamper-proof or provide off-host durability.
    """

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        self._validate_parent()
        self._ensure_database_file()
        self._initialize()

    def _validate_parent(self) -> None:
        parent = self.database_path.parent
        try:
            info = parent.lstat()
        except OSError as error:
            raise ValueError("audit_directory_unavailable") from error
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("audit_directory_must_be_real_directory")
        if os.name == "posix":
            if info.st_uid != os.geteuid():
                raise ValueError("audit_directory_owner_mismatch")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("audit_directory_permissions_too_open")

    def _ensure_database_file(self) -> None:
        try:
            info = self.database_path.lstat()
        except FileNotFoundError:
            flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
            flags |= getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.database_path, flags, 0o600)
            except FileExistsError:
                info = self.database_path.lstat()
            else:
                os.close(descriptor)
                info = self.database_path.lstat()
        except OSError as error:
            raise ValueError("audit_database_unavailable") from error

        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("audit_database_must_be_regular_file")
        if os.name == "posix":
            if info.st_uid != os.geteuid():
                raise ValueError("audit_database_owner_mismatch")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("audit_database_permissions_too_open")

    def _connect(self) -> sqlite3.Connection:
        self._ensure_database_file()
        connection = sqlite3.connect(
            self.database_path,
            timeout=5.0,
            isolation_level=None,
        )
        try:
            connection.execute("PRAGMA busy_timeout = 5000")
            journal_mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()
            if journal_mode is None or journal_mode[0].lower() != "delete":
                raise sqlite3.OperationalError("audit_journal_mode_unavailable")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA trusted_schema = OFF")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id TEXT PRIMARY KEY,
                    event_hash TEXT NOT NULL,
                    payload TEXT NOT NULL
                ) WITHOUT ROWID
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_events_no_update
                BEFORE UPDATE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit_events_append_only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
                BEFORE DELETE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit_events_append_only');
                END
                """
            )
            result = connection.execute("PRAGMA quick_check").fetchone()
            if result is None or result[0] != "ok":
                raise sqlite3.DatabaseError("audit_database_integrity_check_failed")
        finally:
            connection.close()

    def append(self, event: AuditEvent) -> bool:
        try:
            payload = event.canonical_json()
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if digest != event.event_hash:
                return False

            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT event_hash, payload FROM audit_events WHERE event_id = ?",
                    (event.event_id,),
                ).fetchone()
                if existing is not None:
                    connection.execute("ROLLBACK")
                    return bool(existing == (digest, payload))

                connection.execute(
                    "INSERT INTO audit_events (event_id, event_hash, payload) VALUES (?, ?, ?)",
                    (event.event_id, digest, payload),
                )
                connection.execute("COMMIT")
                return True
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                return False
            finally:
                connection.close()
        except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError):
            return False
