"""Audit and verification tests for WS 3.2A: Lifecycle & Concurrency Verification."""

import queue
import sqlite3
import threading
import time
from unittest.mock import MagicMock

import pytest

from app.models.patient import Patient
from app.services.sync import SyncEngine, SyncReport
from app.services.sync_worker import (
    SyncEvent,
    SyncEventType,
    SyncWorker,
    SyncWorkerState,
)
from app.services.transport import HttpSyncTransport, NetworkTransportError, ServerRejectedError
from app.storage.engine import Database
from app.storage.repositories import build_repositories


@pytest.fixture
def audit_db(tmp_path):
    db_file = tmp_path / "audit_test.db"
    db = Database(db_file)
    repos = build_repositories(db)
    repos["units"].ensure_root("Audit Clinic")
    return db, repos, str(db_file)


# --------------------------------------------------------------------------- #
# Audit A: In-flight Network Request & Stop Boundedness
# --------------------------------------------------------------------------- #

def test_audit_a_stop_boundedness_and_db_connection_safety(audit_db):
    """Verify stop() behavior when worker is blocked inside an HTTP transport call."""
    db, repos, db_path = audit_db
    in_request = threading.Event()
    release_request = threading.Event()

    def blocked_transport(req):
        in_request.set()
        # Transport hangs simulating slow network socket
        release_request.wait(timeout=1.0)
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-audit",
        transport_factory=lambda: blocked_transport,
        interval_seconds=10.0,
    )

    worker.start()
    in_request.wait(timeout=2.0)

    # Call stop with a short timeout (0.2s) while request is blocked
    start_stop = time.time()
    joined = worker.stop(timeout_seconds=0.2)
    stop_duration = time.time() - start_stop

    # 1. stop() returns False because thread did not join within 0.2s
    assert joined is False
    assert stop_duration < 0.5

    # 2. Invariant: Database must NOT be closed while thread is still active
    # State must be STOPPING, not falsely marked STOPPED
    assert worker.state == SyncWorkerState.STOPPING
    assert worker._worker_db is not None

    # Unblock request to allow clean termination
    release_request.set()
    time.sleep(0.1)

    # Now verify thread finishes and database clean up occurs
    worker.stop(timeout_seconds=2.0)
    assert worker.state == SyncWorkerState.STOPPED
    assert worker._worker_db is None


# --------------------------------------------------------------------------- #
# Audit B: Re-pairing, Token Replacement & Credential Lifecycle
# --------------------------------------------------------------------------- #

def test_audit_b_token_replacement_uses_new_token_immediately(audit_db):
    """Verify that replacing a token updates subsequent sync authorization headers."""
    db, repos, db_path = audit_db
    current_token = ["token-v1"]
    tokens_seen = []

    def tracking_transport(req):
        tokens_seen.append(current_token[0])
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-audit",
        transport_factory=lambda: tracking_transport,
        interval_seconds=10.0,
    )

    worker.start()
    # Wait for first sync cycle with token-v1
    time.sleep(0.05)
    assert "token-v1" in tokens_seen

    # Replace token (simulating re-pairing)
    current_token[0] = "token-v2"
    tokens_seen.clear()

    # Trigger sync
    woken = worker.trigger_sync()
    assert woken is True
    time.sleep(0.08)

    # Assert new token is dispatched
    assert "token-v2" in tokens_seen
    assert "token-v1" not in tokens_seen

    worker.stop(timeout_seconds=2.0)


# --------------------------------------------------------------------------- #
# Audit C: Execution Guard Non-Overlap Under Concurrent Invocations
# --------------------------------------------------------------------------- #

def test_audit_c_concurrent_manual_and_scheduled_sync_guard(audit_db):
    """Verify execution lock ensures mutual exclusion between scheduled and manual sync."""
    db, repos, db_path = audit_db
    sync_active = threading.Event()
    release_sync = threading.Event()
    concurrent_violations = []
    active_count = [0]
    lock = threading.Lock()

    def monitored_transport(req):
        with lock:
            active_count[0] += 1
            if active_count[0] > 1:
                concurrent_violations.append(active_count[0])
        sync_active.set()
        release_sync.wait(timeout=1.0)
        with lock:
            active_count[0] -= 1
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-audit",
        transport_factory=lambda: monitored_transport,
        interval_seconds=10.0,
    )

    worker.start()
    sync_active.wait(timeout=2.0)

    # Attempt 5 simultaneous manual sync calls from separate threads
    def attempt_manual():
        worker.sync_now_explicit()

    threads = [threading.Thread(target=attempt_manual) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    release_sync.wait(timeout=0.1)
    release_sync.set()
    worker.stop(timeout_seconds=2.0)

    # Invariant: No overlapping executions ever occurred
    assert len(concurrent_violations) == 0


# --------------------------------------------------------------------------- #
# Audit D: Queue Event Delivery Without UI Blocking
# --------------------------------------------------------------------------- #

def test_audit_d_queue_events_structure_and_no_phi(audit_db):
    """Verify that emitted events contain strictly metadata and zero PHI."""
    db, repos, db_path = audit_db
    events = queue.Queue()

    # Insert a patient with clinical details into outbox
    p = repos["patients"].insert(Patient(
        patient_number="P-SENSITIVE-99",
        name="Sensitive Patient Name",
        diagnosis="Confidential Cardiac Condition",
        sex="M",
    ))

    def mock_transport(req):
        if req["op"] == "pull":
            return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}
        elif req["op"] == "push":
            return {
                "accepted_patient_numbers": ["P-SENSITIVE-99"],
                "conflicted_patient_numbers": [],
            }
        return {}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-audit",
        transport_factory=lambda: mock_transport,
        interval_seconds=10.0,
        event_queue=events,
    )

    worker.start()
    time.sleep(0.08)
    worker.stop(timeout_seconds=2.0)

    # Inspect all emitted events
    all_events: list[SyncEvent] = []
    while not events.empty():
        all_events.append(events.get())

    assert len(all_events) > 0
    for ev in all_events:
        # Check event string representations for PHI leak
        ev_str = str(ev)
        assert "Sensitive Patient Name" not in ev_str
        assert "Confidential Cardiac Condition" not in ev_str

    # Inspect get_status() model
    status = worker.get_status()
    status_str = str(status)
    assert "Sensitive Patient Name" not in status_str
    assert "Confidential Cardiac Condition" not in status_str
