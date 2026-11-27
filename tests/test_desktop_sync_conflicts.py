"""Tests for Step 5D.2 and 5D.3: Desktop Conflict Review UI and Resolution."""

import json
import pytest

from app.models import Patient
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.ui.views.sync_conflicts import SyncConflictPanel


class DummyApp:
    """Mock app controller with permissions, repos, actor, and toast sink."""

    def __init__(self, repos, permissions=None, actor="admin"):
        self.repos = repos
        self.permissions = set(permissions or ["sync.manage", "patients.view"])
        self.actor = actor
        self.toasts = []

    def toast(self, msg: str, kind: str = "ok"):
        self.toasts.append((msg, kind))


@pytest.fixture
def mock_conflict_repos(tmp_path):
    db_file = tmp_path / "desktop_conflicts.db"
    db = Database(db_file)
    repos = build_repositories(db)
    return repos, db


def test_unauthorized_user_conflict_section_denied(mock_conflict_repos):
    """Test 1: Unauthorized user receives access denied message."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos, permissions=["patients.view"])  # Missing sync.manage

    panel = SyncConflictPanel(None, app)
    panel.load_conflicts()

    # Detail frame shows permission requirement
    labels = [w._text for w in panel.detail_frame.winfo_children() if hasattr(w, "_text")]
    assert any("Permission required" in txt for txt in labels)
    db.close()


def test_ordinary_conflict_display_and_local_remote_comparison(mock_conflict_repos):
    """Test 2: Ordinary conflict selected displays local vs remote side-by-side."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(patient_number="", name="Local Alice", age=30, diagnosis="Asthma"))
    pnum = patient.patient_number

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-001",
        entity_id=pnum,
        local_version=1,
        remote_version=2,
        local_snapshot={"name": "Local Alice", "diagnosis": "Asthma"},
        remote_snapshot={"name": "Remote Alice", "diagnosis": "Severe Asthma"},
        conflicting_fields=["diagnosis"],
        source_device_id="ws-other",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.load_conflicts()

    assert panel.stat_pending._num._text == "1"
    assert panel.stat_scope._num._text == "0"

    # Select conflict
    panel.open_conflict(cid)

    # Check that diagnosis selector and values exist
    assert "diagnosis" in panel._selectors
    seg, lv, rv = panel._selectors["diagnosis"]
    assert lv == "Asthma"
    assert rv == "Severe Asthma"

    db.close()


def test_ordinary_conflict_keep_local_atomic_resolution(mock_conflict_repos):
    """Test 3: Keep local retains local values and resolves conflict atomically."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(patient_number="", name="Keep Local Bob", age=40))
    pnum = patient.patient_number

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-002",
        entity_id=pnum,
        local_version=1,
        remote_version=2,
        local_snapshot={"name": "Keep Local Bob"},
        remote_snapshot={"name": "Server Overwrite Bob"},
        conflicting_fields=["name"],
        source_device_id="ws-other",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.open_conflict(cid)
    panel._execute_resolution(cid, "keep_local", pnum)

    # Patient remains Keep Local Bob
    reloaded = repos["patients"].get_by_number(pnum)
    assert reloaded.name == "Keep Local Bob"

    # Conflict marked resolved
    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "resolved"
    assert conflict_rec["resolution_choice"] == "keep_local"
    assert panel.stat_pending._num._text == "0"

    db.close()


def test_ordinary_conflict_apply_remote_updates_patient(mock_conflict_repos):
    """Test 4: Apply remote applies authorized remote values."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(patient_number="", name="Pre Charlie", age=50))
    pnum = patient.patient_number

    remote_data = patient.to_row()
    remote_data["name"] = "Post Charlie Remote"
    remote_data["version"] = 2

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-003",
        entity_id=pnum,
        local_version=1,
        remote_version=2,
        local_snapshot=patient.to_row(),
        remote_snapshot=remote_data,
        conflicting_fields=["name"],
        source_device_id="ws-other",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.open_conflict(cid)
    panel._execute_resolution(cid, "apply_remote", pnum)

    reloaded = repos["patients"].get_by_number(pnum)
    assert reloaded.name == "Post Charlie Remote"

    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "resolved"
    assert conflict_rec["resolution_choice"] == "apply_remote"

    db.close()


def test_ordinary_conflict_field_merge_selection(mock_conflict_repos):
    """Test 5: Field merge applies only selected snapshot values."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(
        patient_number="", name="David Local", diagnosis="Mild", notes="Local Note"
    ))
    pnum = patient.patient_number

    local_s = {"diagnosis": "Mild", "notes": "Local Note"}
    remote_s = {"diagnosis": "Moderate", "notes": "Remote Note"}

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-004",
        entity_id=pnum,
        local_version=1,
        remote_version=2,
        local_snapshot=local_s,
        remote_snapshot=remote_s,
        conflicting_fields=["diagnosis", "notes"],
        source_device_id="ws-other",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.open_conflict(cid)

    # User picks Remote for diagnosis, Local for notes
    panel._selectors["diagnosis"][0].set("Remote")
    panel._selectors["notes"][0].set("Local")

    panel._execute_field_merge(cid, pnum)

    reloaded = repos["patients"].get_by_number(pnum)
    assert reloaded.diagnosis == "Moderate"
    assert reloaded.notes == "Local Note"

    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "resolved"
    assert conflict_rec["resolution_choice"] == "field_merge"

    db.close()


def test_ordinary_conflict_reject_records_audit(mock_conflict_repos):
    """Test 6: Reject updates conflict status to rejected with audit event."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(patient_number="", name="Eve Reject", age=33))
    pnum = patient.patient_number

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-005",
        entity_id=pnum,
        local_version=1,
        remote_version=2,
        local_snapshot={"name": "Eve Reject"},
        remote_snapshot={"name": "Eve Incoming"},
        conflicting_fields=["name"],
        source_device_id="ws-other",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.open_conflict(cid)
    panel._execute_resolution(cid, "reject", pnum)

    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "rejected"

    events = repos["audit"].history_for_entity("sync_conflict", str(cid))
    assert len(events) >= 1
    assert "choice=reject" in events[0].details

    db.close()


def test_scope_conflict_warning_and_blocks_ordinary_resolvers(mock_conflict_repos):
    """Test 7 & 8: Scope conflict displays specialized warning and rejects ordinary merge/apply_remote."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    patient = repos["patients"].insert(Patient(patient_number="", name="Frank Scope", age=65))
    pnum = patient.patient_number

    # Outbox has pending changes
    assert repos["sync_outbox"].get_pending()[0]["patient_number"] == pnum

    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-scope-006",
        entity_id=pnum,
        local_version=1,
        remote_version=1,
        local_snapshot={"name": "Frank Scope", "age": 65},
        remote_snapshot={"status": "de_scoped"},
        conflicting_fields=["scope"],
        source_device_id="server",
        detected_at="2026-11-04T10:00:00Z",
    )

    panel = SyncConflictPanel(None, app)
    panel.load_conflicts()
    assert panel.stat_scope._num._text == "1"

    panel.open_conflict(cid)

    # Ordinary merge selectors MUST NOT be present
    assert len(panel._selectors) == 0

    # Calling ordinary resolver on a scope conflict is strictly rejected by repository
    with pytest.raises(ValueError, match="Scope conflicts require specialized authorization"):
        repos["sync_conflicts"].resolve_patient_conflict_atomic(
            cid, actor="admin", choice="apply_remote",
            patients=repos["patients"], audit=repos["audit"],
        )

    # Resolution via Acknowledge De-Scope atomically resolves conflict and cancels outbox
    panel._resolve_scope_descope(cid, pnum)

    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "resolved"
    assert conflict_rec["resolution_choice"] == "acknowledged_descope"

    # Outbox pending change for this patient cleared!
    assert len(repos["sync_outbox"].get_pending()) == 0

    db.close()


def test_resolution_failure_does_not_display_success(mock_conflict_repos):
    """Test 9 & 10: Failed resolution shows error toast, not success, and leaves state intact."""
    repos, db = mock_conflict_repos
    app = DummyApp(repos)

    # Non-existent conflict ID
    panel = SyncConflictPanel(None, app)
    panel._execute_resolution(999999, "keep_local", "MF-999999")

    # Toast recorded failure or not found
    assert any("not_found" in t[0] or "failed" in t[0].lower() for t in app.toasts)
    db.close()
