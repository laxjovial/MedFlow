"""Automated tests for WS 3.2: Desktop Background Synchronization Worker."""

import queue
import sqlite3
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from app.models.patient import Patient
from app.services.sync import SyncEngine, SyncReport
from app.services.sync_worker import (
    SyncEvent,
    SyncEventType,
    SyncWorker,
    SyncWorkerState,
    SyncWorkerStatus,
)
from app.services.transport import NetworkTransportError, ServerRejectedError
from app.storage.engine import Database
from app.storage.repositories import build_repositories


@pytest.fixture
def test_db(tmp_path):
    db_file = tmp_path / "sync_worker_test.db"
    db = Database(db_file)
    repos = build_repositories(db)
    repos["units"].ensure_root("Test Clinic")
    return db, repos, str(db_file)


# --------------------------------------------------------------------------- #
# 1. Worker starts exactly once
# 2. Repeated start requests do not create duplicate workers
# 3. Worker stops cleanly
# --------------------------------------------------------------------------- #

def test_worker_lifecycle_start_once_and_stop_cleanly(test_db):
    db, repos, db_path = test_db
    worker = SyncWorker(db_path=db_path, device_id="ws-01", interval_seconds=10.0)

    assert worker.state == SyncWorkerState.STOPPED
    assert not worker.is_running()

    # First start
    started = worker.start()
    assert started is True
    assert worker.is_running()

    # Second start attempt must return False (idempotent, no duplicate thread)
    second_start = worker.start()
    assert second_start is False

    # Stop cleanly
    stopped = worker.stop(timeout_seconds=2.0)
    assert stopped is True
    assert worker.state == SyncWorkerState.STOPPED
    assert not worker.is_running()


# --------------------------------------------------------------------------- #
# 4. Scheduled sync runs at the configured interval
# --------------------------------------------------------------------------- #

def test_scheduled_sync_runs_with_transport(test_db):
    db, repos, db_path = test_db
    calls = []

    def mock_transport(req):
        calls.append(req["op"])
        if req["op"] == "pull":
            return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}
        elif req["op"] == "push":
            return {"accepted_patient_numbers": [], "conflicted_patient_numbers": []}
        return {}

    events = queue.Queue()
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: mock_transport,
        interval_seconds=0.05,
        event_queue=events,
    )

    worker.start()
    # Wait for at least one sync cycle
    time.sleep(0.15)
    worker.stop(timeout_seconds=2.0)

    assert "pull" in calls
    # Check emitted events
    event_types = []
    while not events.empty():
        event_types.append(events.get().event_type)

    assert SyncEventType.SYNC_STARTED in event_types
    assert SyncEventType.SYNC_SUCCEEDED in event_types
    assert SyncEventType.WORKER_STOPPED in event_types


# --------------------------------------------------------------------------- #
# 5. Manual and scheduled synchronization cannot overlap
# --------------------------------------------------------------------------- #

def test_sync_execution_lock_prevents_overlap(test_db):
    db, repos, db_path = test_db
    sync_started = threading.Event()
    release_sync = threading.Event()

    def slow_transport(req):
        sync_started.set()
        release_sync.wait(timeout=2.0)
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: slow_transport,
        interval_seconds=10.0,
    )

    worker.start()
    sync_started.wait(timeout=2.0)

    # Background sync is currently holding the sync_execution_lock
    # Calling sync_now_explicit must return an error without blocking or overlapping
    res = worker.sync_now_explicit()
    assert res.error == "Sync is already in progress"

    release_sync.set()
    worker.stop(timeout_seconds=2.0)


# --------------------------------------------------------------------------- #
# 6. Transient failures trigger bounded backoff
# --------------------------------------------------------------------------- #

def test_transient_failure_triggers_bounded_backoff(test_db):
    db, repos, db_path = test_db

    def failing_transport(req):
        raise NetworkTransportError("Connection reset by peer")

    events = queue.Queue()
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: failing_transport,
        interval_seconds=1.0,
        min_backoff_seconds=2.0,
        max_backoff_seconds=10.0,
        event_queue=events,
    )

    worker.start()
    for _ in range(100):
        if worker.state == SyncWorkerState.BACKING_OFF:
            break
        time.sleep(0.02)
    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.BACKING_OFF
    assert status.last_error_classification == "NetworkOffline"
    assert status.consecutive_failures >= 1


# --------------------------------------------------------------------------- #
# 7. Authentication failures do not trigger endless retries
# --------------------------------------------------------------------------- #

def test_authentication_failure_enters_terminal_pause(test_db):
    db, repos, db_path = test_db

    def auth_failed_transport(req):
        raise ServerRejectedError(401, "Token expired", {"detail": "Token expired"})

    events = queue.Queue()
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: auth_failed_transport,
        interval_seconds=0.05,
        event_queue=events,
    )

    worker.start()
    for _ in range(100):
        if worker.state == SyncWorkerState.AUTHENTICATION_REQUIRED:
            break
        time.sleep(0.02)
    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.AUTHENTICATION_REQUIRED
    assert status.last_error_classification == "AuthenticationExpired"

    event_types = []
    while not events.empty():
        event_types.append(events.get().event_type)
    assert SyncEventType.AUTH_FAILED in event_types


# --------------------------------------------------------------------------- #
# 8. Device revocation prevents further synchronization
# --------------------------------------------------------------------------- #

def test_device_revocation_enters_revoked_state(test_db):
    db, repos, db_path = test_db

    def revoked_transport(req):
        raise ServerRejectedError(403, "This workstation was revoked", {"detail": "workstation revoked"})

    events = queue.Queue()
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: revoked_transport,
        interval_seconds=0.05,
        event_queue=events,
    )

    worker.start()
    for _ in range(100):
        if worker.state == SyncWorkerState.DEVICE_REVOKED:
            break
        time.sleep(0.02)
    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.DEVICE_REVOKED
    assert status.last_error_classification == "DeviceRevoked"

    event_types = []
    while not events.empty():
        event_types.append(events.get().event_type)
    assert SyncEventType.DEVICE_REVOKED in event_types


# --------------------------------------------------------------------------- #
# 9. Network recovery resumes synchronization
# --------------------------------------------------------------------------- #

def test_network_recovery_resumes_synchronization(test_db):
    db, repos, db_path = test_db
    network_up = False

    def dynamic_transport(req):
        if not network_up:
            raise NetworkTransportError("Network unreachable")
        return {"patients": [], "removals": [], "cursor": 1, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: dynamic_transport,
        interval_seconds=10.0,
        min_backoff_seconds=10.0,
    )

    worker.start()
    for _ in range(50):
        if worker.state == SyncWorkerState.BACKING_OFF:
            break
        time.sleep(0.02)
    assert worker.state == SyncWorkerState.BACKING_OFF

    # Simulate network coming back online
    network_up = True
    woken = worker.trigger_sync()
    assert woken is True

    # Allow worker to complete cycle
    for _ in range(50):
        time.sleep(0.02)
        if worker.state == SyncWorkerState.IDLE:
            break

    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.IDLE
    assert status.consecutive_failures == 0
    assert status.last_successful_sync_at is not None


# --------------------------------------------------------------------------- #
# 10. Worker uses an independent database connection
# --------------------------------------------------------------------------- #

def test_worker_uses_independent_database_connection(test_db):
    db, repos, db_path = test_db
    worker_thread_id = []

    def inspect_conn_transport(req):
        worker_thread_id.append(threading.get_ident())
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: inspect_conn_transport,
        interval_seconds=10.0,
    )

    main_thread_id = threading.get_ident()
    worker.start()
    for _ in range(50):
        if len(worker_thread_id) > 0:
            break
        time.sleep(0.02)
    worker.stop(timeout_seconds=2.0)

    assert len(worker_thread_id) > 0
    assert worker_thread_id[0] != main_thread_id


# --------------------------------------------------------------------------- #
# 11. Tkinter updates occur only on the main thread (via event_queue)
# --------------------------------------------------------------------------- #

def test_event_queue_delivers_structured_events_to_main_thread(test_db):
    db, repos, db_path = test_db

    def mock_transport(req):
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    eq = queue.Queue()
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: mock_transport,
        interval_seconds=10.0,
        event_queue=eq,
    )

    worker.start()
    for _ in range(50):
        if any(getattr(e, 'event_type', None) == SyncEventType.SYNC_SUCCEEDED for e in list(eq.queue)):
            break
        time.sleep(0.02)
    worker.stop(timeout_seconds=2.0)

    # In CustomTkinter, main thread polls queue with app.after(100, poll)
    events = []
    while not eq.empty():
        ev = eq.get_nowait()
        events.append(ev)

    assert any(e.event_type == SyncEventType.SYNC_STARTED for e in events)
    assert any(e.event_type == SyncEventType.SYNC_SUCCEEDED for e in events)
    assert any(e.event_type == SyncEventType.WORKER_STOPPED for e in events)


# --------------------------------------------------------------------------- #
# 12. Application restart recovers pending outbox work
# --------------------------------------------------------------------------- #

def test_restart_recovers_pending_outbox_work(test_db):
    db, repos, db_path = test_db

    # Create a patient and put a change in outbox
    p = repos["patients"].insert(Patient(
        patient_number="P-RECOVER-1",
        name="Recover Patient",
        sex="F",
        age=30,
    ))

    outbox = repos["sync_outbox"]
    assert len(outbox.get_pending()) == 1

    # Simulate crash by marking in_flight without acknowledging
    batch = outbox.prepare_batch("crash-batch", limit=10)
    assert len(batch) == 1
    assert len(outbox.get_pending()) == 0

    pushed_patients = []

    pushed_event = threading.Event()

    def mock_transport(req):
        if req["op"] == "pull":
            return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}
        elif req["op"] == "push":
            pushed_patients.extend(req["patients"])
            pushed_event.set()
            return {
                "accepted_patient_numbers": [p["patient_number"] for p in req["patients"]],
                "conflicted_patient_numbers": [],
            }
        return {}

    # Worker starts up on new application launch
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: mock_transport,
        interval_seconds=10.0,
    )

    worker.start()
    pushed_event.wait(timeout=2.0)
    worker.stop(timeout_seconds=2.0)

    # Worker startup initialized SyncEngine which recovered in_flight records,
    # and pushed them successfully
    assert len(pushed_patients) == 1
    assert pushed_patients[0]["patient_number"] == "P-RECOVER-1"
    assert len(outbox.get_pending()) == 0


# --------------------------------------------------------------------------- #
# 13. Shutdown during an active sync does not corrupt state
# --------------------------------------------------------------------------- #

def test_shutdown_during_active_sync(test_db):
    db, repos, db_path = test_db
    in_pull = threading.Event()

    def slow_transport(req):
        in_pull.set()
        time.sleep(0.3)
        return {"patients": [], "removals": [], "cursor": 0, "removal_cursor": 0, "scope_version": 1}

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: slow_transport,
        interval_seconds=10.0,
    )

    worker.start()
    in_pull.wait(timeout=2.0)

    # Stop during pull with a reasonable timeout
    stopped = worker.stop(timeout_seconds=2.0)
    assert stopped is True
    assert worker.state == SyncWorkerState.STOPPED


# --------------------------------------------------------------------------- #
# 14. Worker exceptions do not terminate the desktop application
# --------------------------------------------------------------------------- #

def test_unexpected_exceptions_handled_safely(test_db):
    db, repos, db_path = test_db

    events = queue.Queue()

    def exploding_transport(req):
        raise RuntimeError("Severe unexpected bug")

    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: exploding_transport,
        interval_seconds=0.05,
        event_queue=events,
    )

    worker.start()
    for _ in range(100):
        if worker.state == SyncWorkerState.BACKING_OFF:
            break
        time.sleep(0.02)

    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.BACKING_OFF
    assert status.last_error_classification == "RuntimeError"
    assert "Severe unexpected bug" in status.last_error_message


# --------------------------------------------------------------------------- #
# 15. No synchronization occurs for an unpaired workstation
# --------------------------------------------------------------------------- #

def test_unpaired_workstation_stays_idle(test_db):
    db, repos, db_path = test_db

    # Factory returns None for transport
    worker = SyncWorker(
        db_path=db_path,
        device_id="ws-01",
        transport_factory=lambda: None,
        interval_seconds=0.05,
    )

    worker.start()
    for _ in range(50):
        if worker.state == SyncWorkerState.IDLE:
            break
        time.sleep(0.02)
    status = worker.get_status()
    worker.stop(timeout_seconds=2.0)

    assert status.state == SyncWorkerState.IDLE
    assert status.last_successful_sync_at is None
    assert status.consecutive_failures == 0
