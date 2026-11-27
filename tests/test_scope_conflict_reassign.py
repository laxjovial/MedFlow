"""Acceptance tests for Step 5D.4: Protected Scope-Conflict Escalation and Reassignment."""

import json
import pytest

from app.models import Patient
from app.models.org import Unit
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.ui.views.sync_conflicts import SyncConflictPanel


class DummyReassignApp:
    def __init__(self, repos, permissions=None, actor="admin"):
        self.repos = repos
        self.permissions = set(permissions or ["sync.manage", "patients.edit", "patients.view"])
        self.actor = actor
        self.toasts = []
        self.sync_transport = None

    def toast(self, msg: str, kind: str = "ok"):
        self.toasts.append((msg, kind))


@pytest.fixture
def reassign_fixture(tmp_path):
    db_file = tmp_path / "reassign.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Departments: 1 = General Clinic, 2 = Cardiology, 3 = Pediatrics
    u1 = repos["units"].insert(Unit(name="Cardiology", kind="department"))
    u2 = repos["units"].insert(Unit(name="Pediatrics", kind="department"))
    return repos, db, u1, u2


def test_reassignment_authorizes_and_preserves_outbox(reassign_fixture):
    """Server reassignment adds department membership, restores patient, and preserves outbox edits."""
    repos, db, u1, u2 = reassign_fixture
    app = DummyReassignApp(repos)

    # 1. Patient created and locally modified
    patient = repos["patients"].insert(Patient(patient_number="", name="George Scope", age=55, diagnosis="CAD"))
    pnum = patient.patient_number

    # Patient soft deleted on local mirror due to de-scope pull
    repos["patients"].soft_delete(patient.patient_id, record_outbox=False)

    # Conflict recorded
    cid = repos["sync_conflicts"].record_patient_conflict(
        fingerprint="fp-reassign-001",
        entity_id=pnum,
        local_version=1,
        remote_version=1,
        local_snapshot={"name": "George Scope", "diagnosis": "CAD"},
        remote_snapshot={"status": "de_scoped"},
        conflicting_fields=["scope"],
        source_device_id="server",
        detected_at="2026-11-04T10:00:00Z",
    )

    # Pending outbox entry exists (quarantined while conflict is pending)
    assert repos["sync_outbox"].get_all_pending()[0]["patient_number"] == pnum

    panel = SyncConflictPanel(None, app)
    # Execute reassignment to Cardiology (u1)
    panel._execute_scope_reassignment(cid, pnum, u1.unit_id, expected_version=1, reason="Patient transfer approval")

    # Verification:
    # 1. Conflict marked resolved with reassigned_scope
    conflict_rec = repos["sync_conflicts"].get_conflict(cid)
    assert conflict_rec["status"] == "resolved"
    assert conflict_rec["resolution_choice"] == "reassigned_scope"

    # 2. Patient restored and department assigned
    reloaded = repos["patients"].get_by_number(pnum)
    assert reloaded is not None
    assert reloaded.deleted == 0
    depts = repos["patient_departments"].departments_for(patient.patient_id)
    assert u1.unit_id in depts

    # 3. Pending outbox change PRESERVED and ready to push!
    pending_outbox = repos["sync_outbox"].get_pending()
    assert len(pending_outbox) == 1
    assert pending_outbox[0]["patient_number"] == pnum
    assert pending_outbox[0]["status"] == "pending"

    # 4. Audit trail recorded
    events = repos["audit"].history_for_entity("patient", pnum)
    assert any(e.action == "scope_conflict_reassigned" for e in events)

    db.close()


def test_reassign_endpoint_concurrent_version_conflict(client, auth, repos, patient):
    """Server /api/sync/scope-conflicts/reassign rejects stale expected_version with 409."""
    u = repos["units"].insert(Unit(name="Orthopedics", kind="department"))

    # Attempt reassignment with wrong expected_version
    resp = client.post("/api/sync/scope-conflicts/reassign", headers=auth, json={
        "patient_number": patient.patient_number,
        "target_unit_id": u.unit_id,
        "expected_version": patient.version + 99,
        "reason": "Test concurrent check",
    })

    assert resp.status_code == 409
    assert "concurrently" in resp.json()["detail"]


def test_reassign_endpoint_validates_department_and_permission(client, auth, repos, patient):
    """Server validates department existence and permissions."""
    # 1. Missing target_unit_id
    resp1 = client.post("/api/sync/scope-conflicts/reassign", headers=auth, json={
        "patient_number": patient.patient_number,
    })
    assert resp1.status_code == 422

    # 2. Non-existent department
    resp2 = client.post("/api/sync/scope-conflicts/reassign", headers=auth, json={
        "patient_number": patient.patient_number,
        "target_unit_id": 999999,
    })
    assert resp2.status_code == 422
    assert "does not exist" in resp2.json()["detail"]


def test_reassign_endpoint_idempotency_on_retry(client, auth, repos, patient):
    """Repeated reassignment requests are idempotent."""
    u = repos["units"].insert(Unit(name="Neurology", kind="department"))

    payload = {
        "patient_number": patient.patient_number,
        "target_unit_id": u.unit_id,
        "reason": "Idempotency test",
    }

    # First request
    r1 = client.post("/api/sync/scope-conflicts/reassign", headers=auth, json=payload)
    assert r1.status_code == 200
    assert r1.json()["status"] == "reassigned"

    # Second identical request returns idempotent success
    r2 = client.post("/api/sync/scope-conflicts/reassign", headers=auth, json=payload)
    assert r2.status_code == 200
    assert r2.json()["status"] == "already_assigned"
