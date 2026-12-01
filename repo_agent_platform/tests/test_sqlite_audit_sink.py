from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from repo_agent_platform.core.runtime_admission import AuditEvent
from repo_agent_platform.core.sqlite_audit_sink import SQLiteAuditSink


def make_event(
    *,
    event_id: str = "11111111-1111-4111-8111-111111111111",
    allowed: bool = True,
    reason_codes: tuple[str, ...] = (),
) -> AuditEvent:
    event = AuditEvent(
        event_id=event_id,
        occurred_at=datetime(2026, 10, 17, 12, 0, tzinfo=UTC),
        tenant="tenant.one",
        agent_id="agent.research",
        tool_id="tool.read",
        capability="public.web.read",
        commit_sha="b" * 40,
        approval_request_id=None,
        allowed=allowed,
        reason_codes=reason_codes,
        event_hash="",
    )
    digest = hashlib.sha256(event.canonical_json().encode("utf-8")).hexdigest()
    return replace(event, event_hash=digest)


class SQLiteAuditSinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "audit.sqlite3"
        self.sink = SQLiteAuditSink(self.database_path)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_append_is_durable_and_idempotent_after_reopen(self) -> None:
        event = make_event()
        self.assertTrue(self.sink.append(event))
        reopened_sink = SQLiteAuditSink(self.database_path)
        self.assertTrue(reopened_sink.append(event))

        with sqlite3.connect(self.database_path) as connection:
            count = connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()
        self.assertEqual(count, (1,))

    def test_conflicting_event_id_reuse_is_rejected(self) -> None:
        original = make_event()
        conflicting = make_event(allowed=False, reason_codes=("policy_denied",))
        self.assertEqual(original.event_id, conflicting.event_id)
        self.assertTrue(self.sink.append(original))
        self.assertFalse(self.sink.append(conflicting))

        with sqlite3.connect(self.database_path) as connection:
            count = connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()
        self.assertEqual(count, (1,))

    def test_invalid_event_hash_is_rejected(self) -> None:
        event = make_event()
        invalid = replace(event, event_hash="0" * 64)
        self.assertFalse(self.sink.append(invalid))

    def test_database_rejects_update_and_delete(self) -> None:
        self.assertTrue(self.sink.append(make_event()))
        with sqlite3.connect(self.database_path) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE audit_events SET payload = ? WHERE event_id = ?",
                    ("{}", "11111111-1111-4111-8111-111111111111"),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "DELETE FROM audit_events WHERE event_id = ?",
                    ("11111111-1111-4111-8111-111111111111",),
                )

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits are required")
    def test_database_file_is_private(self) -> None:
        mode = stat.S_IMODE(self.database_path.stat().st_mode)
        self.assertEqual(mode & 0o077, 0)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_database_symlink_is_rejected(self) -> None:
        target = Path(self.temporary_directory.name) / "target.sqlite3"
        target.write_bytes(b"")
        link = Path(self.temporary_directory.name) / "linked.sqlite3"
        link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "audit_database_must_be_regular_file"):
            SQLiteAuditSink(link)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits are required")
    def test_world_accessible_parent_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            world_accessible_mode = (
                stat.S_IRWXU
                | stat.S_IRGRP
                | stat.S_IXGRP
                | stat.S_IROTH
                | stat.S_IXOTH
            )
            os.chmod(directory, world_accessible_mode)
            with self.assertRaisesRegex(ValueError, "audit_directory_permissions_too_open"):
                SQLiteAuditSink(Path(directory) / "audit.sqlite3")


if __name__ == "__main__":
    unittest.main()
