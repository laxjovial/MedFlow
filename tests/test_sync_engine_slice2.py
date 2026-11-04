"""Acceptance tests for Step 5B Slice 2: SyncEngine integration & state machine."""

import copy
import json
import sqlite3
import pytest

from app.models import Patient
from app.services.sync import SyncEngine
from app.storage.engine import Database
from app.storage.repositories import build_repositories


def _make_engine(tmp_path, device_id="workstation-01", transport=None):
    db_file = tmp_path / f"{device_id}.db"
    db = Database(db_file)
    repos = build_repositories(db)
    engine = SyncEngine(repos, device_id=device_id, transport=transport)
    return engine, repos, db


def test_restart_with_pending_changes(tmp_path):
    """Scenario 1: Restart with pending changes -> Changes remain eligible for push."""
    db_file = tmp_path / "pending_restart.db"
    db1 = Database(db_file)
    repos1 = build_repositories(db1)

    p1 = repos1["patients"].insert(Patient(patient_number="", name="Pending Pete", age=40))
    p2 = repos1["patients"].insert(Patient(patient_number="", name="Pending Paula", age=41))
    db1.close()

    # Reopen database on restart
    db2 = Database(db_file)
    repos2 = build_repositories(db2)
    engine2 = SyncEngine(repos2, device_id="workstation-01")

    pending = engine2.pending_changes()
    assert len(pending) == 2
    assert {p.patient_number for p in pending} == {p1.patient_number, p2.patient_number}
    assert engine2.pending_count() == 2
    db2.close()


def test_restart_with_in_flight_batch(tmp_path):
    """Scenario 2: Restart with in-flight batch -> Batch recovers safely."""
    db_file = tmp_path / "inflight_restart.db"
    db1 = Database(db_file)
    repos1 = build_repositories(db1)

    p = repos1["patients"].insert(Patient(patient_number="", name="Inflight Ian", age=28))
    # Mark batch in flight
    batch = repos1["sync_outbox"].prepare_batch("batch-crash-123")
    assert len(batch) == 1
    assert batch[0]["status"] == "in_flight"
    db1.close()

    # Process restarted: SyncEngine.__init__ invokes outbox recovery
    db2 = Database(db_file)
    repos2 = build_repositories(db2)
    engine2 = SyncEngine(repos2, device_id="workstation-01")

    # In flight entry should now be recovered to pending
    pending = engine2.pending_changes()
    assert len(pending) == 1
    assert pending[0].patient_number == p.patient_number

    # Outbox status confirmed
    row = db2.execute("SELECT status FROM sync_outbox WHERE patient_number = ?", (p.patient_number,)).fetchone()
    assert row["status"] == "pending"
    db2.close()


def test_server_accepts_batch_but_response_is_lost_retry_idempotent(tmp_path):
    """Scenario 3: Server accepts batch but response is lost -> Retry remains idempotent."""
    server_records = {}

    def mock_transport(req):
        if req["op"] == "push":
            for pat in req["patients"]:
                server_records[pat["patient_number"]] = pat
            accepted = [p["patient_number"] for p in req["patients"]]
            return {
                "accepted": len(accepted),
                "accepted_patient_numbers": accepted,
                "conflicted_patient_numbers": [],
                "batch_id": req["batch_id"],
                "server_cursor": 10,
            }
        elif req["op"] == "pull":
            return {
                "reset_required": False,
                "patients": [],
                "cursor": 10,
                "has_more": False,
                "removals": [],
                "removal_cursor": 0,
                "has_more_removals": False,
            }
        raise ValueError(f"Unknown op: {req['op']}")

    engine, repos, db = _make_engine(tmp_path, transport=mock_transport)
    p = repos["patients"].insert(Patient(patient_number="", name="Idempotent Iris", age=35))

    # 1. First push succeeds
    rep1 = engine.sync_now()
    assert rep1.pushed == 1
    assert engine.pending_count() == 0

    # 2. Simulate dropped response or client crash before recording ack: recover outbox to pending
    db.execute("UPDATE sync_outbox SET status = 'pending'")
    assert engine.pending_count() == 1

    # 3. Retry push: idempotent on server, accepted again
    rep2 = engine.sync_now()
    assert rep2.pushed == 1
    assert engine.pending_count() == 0
    assert server_records[p.patient_number]["name"] == "Idempotent Iris"
    db.close()


def test_patient_edited_twice_earlier_ack_does_not_clear_newer_edit(tmp_path):
    """Scenario 4: Patient edited twice -> Earlier acknowledgement does not clear newer edit."""
    db_file = tmp_path / "twice_edited.db"
    db = Database(db_file)
    repos = build_repositories(db)
    outbox = repos["sync_outbox"]

    # Initial patient insert (version 1)
    patient = repos["patients"].insert(Patient(patient_number="", name="Twice Tim", age=50))
    pnum = patient.patient_number
    assert patient.version == 1

    # Prepare batch-01 for version 1
    batch1 = outbox.prepare_batch("batch-01")
    assert len(batch1) == 1
    assert batch1[0]["version"] == 1
    assert batch1[0]["status"] == "in_flight"

    # User locally edits Tim while batch-01 is in flight -> updates patient to version 2
    patient.age = 51
    repos["patients"].update(patient, ["age"])
    assert patient.version == 2

    # Verify outbox has two records: one in_flight (version 1), one pending (version 2)
    rows = db.execute("SELECT version, status FROM sync_outbox WHERE patient_number = ? ORDER BY version", (pnum,)).fetchall()
    assert len(rows) == 2
    assert rows[0]["version"] == 1 and rows[0]["status"] == "in_flight"
    assert rows[1]["version"] == 2 and rows[1]["status"] == "pending"

    # Server now returns acknowledgement for batch-01 (version 1)
    ack = outbox.acknowledge_batch(
        batch_id="batch-01",
        accepted_patient_numbers=[pnum],
        conflicted_patient_numbers=[],
    )
    assert ack["accepted_count"] == 1

    # CRITICAL CHECK: version 1 is 'synced', but version 2 MUST REMAIN 'pending'!
    rows_after = db.execute("SELECT version, status FROM sync_outbox WHERE patient_number = ? ORDER BY version", (pnum,)).fetchall()
    assert len(rows_after) == 2
    assert rows_after[0]["version"] == 1 and rows_after[0]["status"] == "synced"
    assert rows_after[1]["version"] == 2 and rows_after[1]["status"] == "pending"

    # Pending count is still 1 (Tim version 2 awaiting push)
    engine = SyncEngine(repos, device_id="workstation-01")
    assert engine.pending_count() == 1
    pending_pat = engine.pending_changes()[0]
    assert pending_pat.version == 2
    assert pending_pat.age == 51
    db.close()


def test_pull_page_applied_then_crash_consistency(tmp_path):
    """Scenario 5: Pull page applied, then crash -> Cursor and records remain consistent."""
    db_file = tmp_path / "pull_crash.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Server has page 1 with MF-101 (seq 5) and page 2 with MF-102 (seq 10)
    page_1 = {
        "reset_required": False,
        "patients": [{"patient_number": "MF-000101", "name": "Remote 101", "version": 1}],
        "cursor": 5,
        "has_more": True,
        "removals": [],
        "removal_cursor": 0,
        "has_more_removals": False,
    }

    call_count = 0

    def mock_transport(req):
        nonlocal call_count
        if req["op"] == "pull":
            call_count += 1
            if req["since"] == 0:
                return page_1
            elif req["since"] == 5:
                # Crash before returning page 2
                raise ConnectionResetError("Simulated network drop on page 2")
        elif req["op"] == "push":
            return {"accepted": 0, "accepted_patient_numbers": []}
        raise ValueError(req)

    engine = SyncEngine(repos, device_id="workstation-01", transport=mock_transport)

    # Run sync: page 1 applies atomically, page 2 fails
    report = engine.sync_now()
    assert report.error is not None

    # Verify page 1 state was committed atomically: MF-000101 exists, cursor is 5
    p1 = repos["patients"].get_by_number("MF-000101")
    assert p1 is not None
    assert p1.name == "Remote 101"

    state = repos["sync_state"].get_state("workstation-01")
    assert state["patient_cursor"] == 5
    db.close()


def test_removal_page_applied_then_crash_consistency(tmp_path):
    """Scenario 6: Removal page applied, then crash -> Removal cursor and deletion remain consistent."""
    db_file = tmp_path / "rem_crash.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Local patient exists (pre-synced)
    repos["patients"].insert(Patient(patient_number="MF-000999", name="DeScoped Dan", age=44))
    repos["sync_outbox"].clear_synced()
    db.execute("UPDATE sync_outbox SET status = 'synced'")

    rem_page = {
        "reset_required": False,
        "patients": [],
        "cursor": 0,
        "has_more": False,
        "removals": [{"patient_number": "MF-000999", "action": "de_scoped"}],
        "removal_cursor": 7,
        "has_more_removals": False,
    }

    def mock_transport(req):
        if req["op"] == "pull":
            return rem_page
        elif req["op"] == "push":
            return {"accepted": 0, "accepted_patient_numbers": []}
        raise ValueError(req)

    engine = SyncEngine(repos, device_id="workstation-01", transport=mock_transport)
    report = engine.sync_now()
    assert report.error is None

    # Dan should be soft deleted locally
    assert repos["patients"].get_by_number("MF-000999") is None
    # Removal cursor advanced to 7
    state = repos["sync_state"].get_state("workstation-01")
    assert state["removal_cursor"] == 7
    # Soft deletion during sync removal should NOT create an outbox change
    assert engine.pending_count() == 0
    db.close()


def test_reset_interrupted_during_purge_resumes_safely(tmp_path):
    """Scenario 7: Reset interrupted during purge -> Reset resumes safely without losing edits."""
    db_file = tmp_path / "reset_purge.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # 1. Existing local patient that belongs to old department (unprotected)
    p_old = repos["patients"].insert(Patient(patient_number="", name="Old Dept Patient", age=60))
    # Clear outbox so p_old is considered already synced
    db.execute("UPDATE sync_outbox SET status = 'synced'")

    # 2. Local pending edit that must be protected
    p_local = repos["patients"].insert(Patient(patient_number="", name="Local Offline Edit", age=30))
    assert repos["sync_outbox"].get_pending()[0]["patient_number"] == p_local.patient_number

    # Simulate crash right when state became 'PURGING' with target_scope_version=2
    repos["sync_state"].set_reset_state(
        "workstation-01", reset_state="PURGING", target_scope_version=2
    )
    db.close()

    # Reopen on restart
    db2 = Database(db_file)
    repos2 = build_repositories(db2)

    def mock_transport(req):
        if req["op"] == "pull":
            return {
                "reset_required": False,
                "patients": [{"patient_number": "MF-NEW-01", "name": "New Dept Pat", "version": 1}],
                "cursor": 1,
                "has_more": False,
                "removals": [],
                "removal_cursor": 0,
                "has_more_removals": False,
            }
        return {"accepted": 0, "accepted_patient_numbers": []}

    engine = SyncEngine(repos2, device_id="workstation-01", transport=mock_transport)

    # SyncEngine detects interrupted reset and resumes
    report = engine.sync_now()
    assert report.reset_performed is True

    # Protected pending patient survived!
    assert repos2["patients"].get_by_number(p_local.patient_number) is not None
    assert engine.pending_count() == 1

    # Unprotected old department patient purged (soft-deleted)
    assert repos2["patients"].get_by_number(p_old.patient_number) is None

    # New authorized department patient downloaded
    assert repos2["patients"].get_by_number("MF-NEW-01") is not None

    # State completed
    state = repos2["sync_state"].get_state("workstation-01")
    assert state["reset_state"] == "IDLE"
    assert state["scope_version"] == 2
    db2.close()


def test_reset_interrupted_during_baseline_resumes_without_losing_edits(tmp_path):
    """Scenario 8: Reset interrupted during baseline -> Baseline resumes without losing local edits."""
    db_file = tmp_path / "reset_baseline.db"
    db = Database(db_file)
    repos = build_repositories(db)

    p_local = repos["patients"].insert(Patient(patient_number="", name="Local Unpushed", age=22))

    # Simulate crash during BASELINE_SYNC
    repos["sync_state"].set_reset_state(
        "workstation-01", reset_state="BASELINE_SYNC", target_scope_version=3
    )
    db.close()

    # Restart
    db2 = Database(db_file)
    repos2 = build_repositories(db2)

    def mock_transport(req):
        if req["op"] == "pull":
            return {
                "reset_required": False,
                "patients": [{"patient_number": "MF-BASELINE-99", "name": "Baseline Patient", "version": 1}],
                "cursor": 99,
                "has_more": False,
                "removals": [],
                "removal_cursor": 0,
                "has_more_removals": False,
            }
        return {"accepted": 0, "accepted_patient_numbers": []}

    engine = SyncEngine(repos2, device_id="workstation-01", transport=mock_transport)
    report = engine.sync_now()
    assert report.reset_performed is True

    # Verify local edit survived
    assert repos2["patients"].get_by_number(p_local.patient_number) is not None
    assert engine.pending_count() == 1

    # Verify baseline patient arrived
    assert repos2["patients"].get_by_number("MF-BASELINE-99") is not None

    # Scope version advanced
    state = repos2["sync_state"].get_state("workstation-01")
    assert state["scope_version"] == 3
    assert state["reset_state"] == "IDLE"
    db2.close()


def test_device_pairing_changes_old_state_not_reused(tmp_path):
    """Scenario 9: Device pairing changes -> Old device state is not reused incorrectly."""
    db_file = tmp_path / "pairing_change.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Initial device 'workstation-A'
    engineA = SyncEngine(repos, device_id="workstation-A")
    repos["sync_state"].advance_cursors("workstation-A", patient_cursor=50, scope_version=2)
    db.close()

    # Workstation attempts to instantiate SyncEngine with a DIFFERENT device 'workstation-B'
    db2 = Database(db_file)
    repos2 = build_repositories(db2)

    with pytest.raises(ValueError, match="cannot reuse"):
        SyncEngine(repos2, device_id="workstation-B")

    db2.close()
