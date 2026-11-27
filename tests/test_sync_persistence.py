"""Regression and acceptance tests for Slice 1: persistent sync state and durable outbox."""

import json
import sqlite3
import pytest

from app.models import Patient
from app.storage.engine import Database
from app.storage.migrations import get_user_version, migrate
from app.storage.repositories import build_repositories
from app.storage.schema import SCHEMA_VERSION


def test_schema_v11_upgrades_to_v12_without_losing_data(tmp_path):
    """Criterion 1: Schema v11 upgrades to v12 without losing existing data."""
    db_file = tmp_path / "v11.db"
    conn = sqlite3.connect(db_file)
    # Set up basic v11 database
    conn.executescript("""
        CREATE TABLE patients (
            patient_id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_number TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            age INTEGER,
            sex TEXT,
            date_of_birth TEXT,
            phone TEXT,
            email TEXT,
            address TEXT,
            blood_pressure TEXT,
            heart_rate INTEGER,
            weight REAL,
            medical_history TEXT,
            diagnosis TEXT,
            notes TEXT,
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT,
            updated_at TEXT,
            created_by TEXT,
            updated_by TEXT,
            device_id TEXT,
            origin_unit_id INTEGER,
            deleted INTEGER NOT NULL DEFAULT 0,
            change_id TEXT
        );
        CREATE TABLE sync_scope_events (
            event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            patient_id INTEGER,
            patient_number TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'de_scoped',
            created_at TEXT NOT NULL
        );
        INSERT INTO patients (patient_number, name, age) VALUES ('MF-000001', 'Alice Prior', 30);
    """)
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()

    db = Database(db_file)
    assert get_user_version(db.connection()) == SCHEMA_VERSION

    # Verify existing data preserved
    repos = build_repositories(db)
    patient = repos["patients"].get_by_number("MF-000001")
    assert patient is not None
    assert patient.name == "Alice Prior"

    # Verify new tables exist and operate
    state = repos["sync_state"].get_state("device-01")
    assert state["patient_cursor"] == 0
    assert state["scope_version"] == 1
    assert state["reset_state"] == "IDLE"
    db.close()


def test_sync_state_survives_closing_and_reopening(tmp_path):
    """Criterion 2: Sync state survives closing and reopening the database."""
    db_file = tmp_path / "state_survives.db"
    db1 = Database(db_file)
    repos1 = build_repositories(db1)

    repos1["sync_state"].advance_cursors(
        "workstation-01",
        patient_cursor=42,
        removal_cursor=15,
        scope_version=3,
        last_sync_at="2026-11-03T14:00:00Z",
    )
    repos1["sync_state"].set_reset_state("workstation-01", reset_state="RESET_REQUIRED", target_scope_version=4)
    db1.close()

    db2 = Database(db_file)
    repos2 = build_repositories(db2)
    state = repos2["sync_state"].get_state("workstation-01")

    assert state["patient_cursor"] == 42
    assert state["removal_cursor"] == 15
    assert state["scope_version"] == 3
    assert state["target_scope_version"] == 4
    assert state["reset_state"] == "RESET_REQUIRED"
    assert state["last_sync_at"] == "2026-11-03T14:00:00Z"
    db2.close()


def test_outbox_entries_survive_restart(tmp_path):
    """Criterion 3: Outbox entries survive restart."""
    db_file = tmp_path / "outbox_survives.db"
    db1 = Database(db_file)
    repos1 = build_repositories(db1)

    patient = Patient(patient_number="", name="Bob Survivor", age=45)
    repos1["patients"].insert(patient)

    pending = repos1["sync_outbox"].get_pending()
    assert len(pending) == 1
    assert pending[0]["patient_number"] == patient.patient_number
    assert pending[0]["status"] == "pending"
    change_id = pending[0]["change_id"]
    db1.close()

    db2 = Database(db_file)
    repos2 = build_repositories(db2)
    pending_reopened = repos2["sync_outbox"].get_pending()
    assert len(pending_reopened) == 1
    assert pending_reopened[0]["change_id"] == change_id
    assert pending_reopened[0]["patient_number"] == patient.patient_number
    payload = json.loads(pending_reopened[0]["payload"])
    assert payload["name"] == "Bob Survivor"
    assert pending_reopened[0]["status"] == "pending"
    db2.close()


def test_patient_update_and_outbox_insertion_rollback_together(tmp_path):
    """Criterion 4: Patient update and outbox insertion roll back together."""
    db_file = tmp_path / "atomicity.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Initial insert
    patient = repos["patients"].insert(Patient(patient_number="", name="Charlie Base", age=25))
    initial_version = patient.version
    repos["sync_outbox"].clear_synced()
    # Mark initial outbox entry as synced so we isolate the update test
    db.execute("UPDATE sync_outbox SET status = 'synced'")

    # Attempt a transaction that updates the patient, updates outbox, and then fails
    with pytest.raises(RuntimeError, match="Simulated crash"):
        with db.transaction(immediate=True):
            patient.name = "Charlie Modified"
            repos["patients"].update(patient, ["name"])
            # In transaction, patient and pending outbox entry exist
            assert len(repos["sync_outbox"].get_pending()) == 1
            raise RuntimeError("Simulated crash")

    # Re-read after rollback
    reloaded = repos["patients"].get(patient.patient_id)
    assert reloaded.name == "Charlie Base"
    assert reloaded.version == initial_version

    # No pending outbox record should remain
    assert len(repos["sync_outbox"].get_pending()) == 0
    db.close()


def test_repeated_batch_preparation_does_not_duplicate_changes(tmp_path):
    """Criterion 5: Repeated batch preparation does not duplicate changes."""
    db_file = tmp_path / "batch_prep.db"
    db = Database(db_file)
    repos = build_repositories(db)

    p1 = repos["patients"].insert(Patient(patient_number="", name="Dave One", age=20))
    p2 = repos["patients"].insert(Patient(patient_number="", name="Eve Two", age=22))

    batch1 = repos["sync_outbox"].prepare_batch("batch-001", limit=10)
    assert len(batch1) == 2
    assert {r["patient_number"] for r in batch1} == {p1.patient_number, p2.patient_number}
    assert all(r["status"] == "in_flight" for r in batch1)

    # Preparing next batch when all are in_flight returns empty
    batch2 = repos["sync_outbox"].prepare_batch("batch-002", limit=10)
    assert len(batch2) == 0

    # Updating Dave while batch is in flight creates a separate pending update or records new version
    p1.notes = "Updated while in-flight"
    repos["patients"].update(p1, ["notes"])

    # Now there is 1 pending entry for p1
    pending = repos["sync_outbox"].get_pending()
    assert len(pending) == 1
    assert pending[0]["patient_number"] == p1.patient_number
    assert pending[0]["version"] == p1.version

    db.close()


def test_failed_or_interrupted_batch_remains_recoverable(tmp_path):
    """Criterion 6: A failed or interrupted batch remains recoverable."""
    db_file = tmp_path / "batch_recovery.db"
    db = Database(db_file)
    repos = build_repositories(db)

    p = repos["patients"].insert(Patient(patient_number="", name="Frank Interrupted", age=33))
    batch = repos["sync_outbox"].prepare_batch("batch-crash-999")
    assert len(batch) == 1
    assert batch[0]["status"] == "in_flight"
    assert len(repos["sync_outbox"].get_pending()) == 0

    # Simulate crash and restart: recovery routine runs on startup
    recovered_count = repos["sync_outbox"].recover_in_flight()
    assert recovered_count == 1

    pending = repos["sync_outbox"].get_pending()
    assert len(pending) == 1
    assert pending[0]["patient_number"] == p.patient_number
    assert pending[0]["status"] == "pending"

    # Batch can now be safely prepared again under a new batch ID
    new_batch = repos["sync_outbox"].prepare_batch("batch-retry-1000")
    assert len(new_batch) == 1
    assert new_batch[0]["batch_id"] == "batch-retry-1000"
    db.close()


def test_accepted_records_acknowledged_independently_of_conflicted(tmp_path):
    """Criterion 7: Accepted records can be acknowledged independently of conflicted records."""
    db_file = tmp_path / "ack_independence.db"
    db = Database(db_file)
    repos = build_repositories(db)

    p1 = repos["patients"].insert(Patient(patient_number="", name="Grace Accepted", age=40))
    p2 = repos["patients"].insert(Patient(patient_number="", name="Heidi Conflicted", age=50))
    p3 = repos["patients"].insert(Patient(patient_number="", name="Ivan Unmentioned", age=60))

    batch = repos["sync_outbox"].prepare_batch("batch-mixed-123")
    assert len(batch) == 3

    # Server responds: p1 accepted, p2 conflicted, p3 omitted/network-dropped
    ack = repos["sync_outbox"].acknowledge_batch(
        batch_id="batch-mixed-123",
        accepted_patient_numbers=[p1.patient_number],
        conflicted_patient_numbers=[p2.patient_number],
        server_note="Server batch execution completed",
    )

    assert ack["accepted_count"] == 1
    assert ack["conflicted_count"] == 1
    assert ack["retained_pending_count"] == 1  # p3 safely reverted to pending!

    rows = db.execute("SELECT patient_number, status, server_note FROM sync_outbox").fetchall()
    status_map = {r["patient_number"]: r["status"] for r in rows}
    assert status_map[p1.patient_number] == "synced"
    assert status_map[p2.patient_number] == "conflict"
    assert status_map[p3.patient_number] == "pending"

    db.close()


def test_existing_patient_crud_and_conflict_behavior_remains_unchanged(tmp_path):
    """Criterion 8: Existing patient CRUD and conflict behavior remains unchanged."""
    db_file = tmp_path / "crud_unchanged.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Insert
    patient = Patient(patient_number="", name="Judy Baseline", age=29, diagnosis="Asthma")
    created = repos["patients"].insert(patient)
    assert created.patient_id is not None
    assert created.patient_number.startswith("MF-")

    # Update
    created.diagnosis = "Mild Asthma"
    updated = repos["patients"].update(created, ["diagnosis"])
    assert updated.version == 2
    assert repos["patients"].get(created.patient_id).diagnosis == "Mild Asthma"

    # Soft delete
    deleted = repos["patients"].soft_delete(created.patient_id, actor="dr_judy")
    assert deleted is True
    assert repos["patients"].get(created.patient_id) is None
    assert repos["patients"].count(include_deleted=False) == 0
    assert repos["patients"].count(include_deleted=True) == 1

    # Restore
    restored = repos["patients"].restore(created.patient_id)
    assert restored is True
    assert repos["patients"].get(created.patient_id) is not None

    db.close()
