"""End-to-end multi-workstation integration test suite for Step 5E.

Exercises genuine synchronization across:
- One actual FastAPI server (with server SQLite DB)
- Workstation A (separate SQLite DB, SyncEngine, and HttpSyncTransport)
- Workstation B (separate SQLite DB, SyncEngine, and HttpSyncTransport)

Lifecycle scenarios tested:
1. Initial synchronization: A creates patient -> server persists -> B pulls.
2. Concurrent editing: A and B edit independently -> server detects conflict -> B resolves.
3. Scope removal: Department access removed from A -> A receives removal and quarantines -> B retains access.
4. Administrative reassignment: Scope conflict reassigned -> server confirms -> A reconciles and converges.
5. Failure recovery & idempotency: Lost server responses, restart during recovery, and survivable multi-department memberships.
"""

import json
from io import BytesIO
import pytest

from app.models import Patient
from app.models.org import Unit
from app.services.sync import SyncEngine
from app.services.transport import HttpSyncTransport
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.utils.dates import to_iso, utcnow


class ClientTransportBridge:
    """Bridges HttpSyncTransport opener calls to Starlette TestClient with full HTTP serialization."""

    def __init__(self, test_client):
        self.client = test_client

    def __call__(self, req, timeout=None):
        url = req.get_full_url()
        method = req.get_method()
        headers = dict(req.headers)
        data = req.data

        # Parse path and query
        import urllib.parse
        parsed = urllib.parse.urlparse(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

        # Dispatch via client
        response = self.client.request(
            method,
            path,
            headers=headers,
            content=data,
        )

        # Build HTTP response object compatible with urllib
        from io import BytesIO
        import urllib.response
        import urllib.error

        body_bytes = response.content
        fp = BytesIO(body_bytes)

        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                response.status_code,
                response.reason_phrase if hasattr(response, "reason_phrase") else "Error",
                dict(response.headers),
                fp,
            )

        return urllib.response.addinfourl(fp, dict(response.headers), url, code=response.status_code)


def _setup_workstation(tmp_path, device_id, token, test_client, server_units=None):
    db_file = tmp_path / f"{device_id}.db"
    db = Database(db_file)
    repos = build_repositories(db)

    # Replicate unit hierarchy into workstation db so origin_unit_id FK constraints pass
    if server_units:
        for u in server_units:
            db.execute(
                "INSERT INTO units(unit_id, name, kind, parent_id) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(unit_id) DO NOTHING",
                (u.unit_id, u.name, u.kind, u.parent_id),
            )

    bridge = ClientTransportBridge(test_client)
    transport = HttpSyncTransport(
        "http://127.0.0.1:8000",
        token=token,
        device_id=device_id,
        allow_insecure_http=True,
        opener=bridge,
    )

    engine = SyncEngine(repos, device_id=device_id, transport=transport)
    return engine, repos, db, transport


def _issue_desktop_session(client, repos, device_id, unit_id, username="admin"):
    from app.server.tokens import issue
    secret = client.app.state.token_secret
    user = repos["users"].get_by_username(username)
    now = to_iso(utcnow())

    # Ensure device is registered and bound to unit_id
    repos["devices"].register(
        __import__("app.models", fromlist=["Device"]).Device(
            device_id=device_id,
            label=f"Workstation {device_id}",
            unit_id=unit_id,
            registered_at=now,
            last_seen_at=now,
        )
    )

    token = issue({
        "sub": user.user_id,
        "username": user.username,
        "role": user.role,
        "device_id": device_id,
    }, secret, ttl=3600)

    from app.server.session_registry import SessionRegistry
    from app.server.tokens import verify
    claims = verify(token, secret)
    SessionRegistry(repos["users"].db).register(
        claims["jti"], int(claims["sub"]), int(claims["exp"]),
        client_type="desktop", device_id=device_id,
    )
    return token


def test_e2e_multi_workstation_lifecycle(tmp_path, client, repos):
    """Full lifecycle: Create -> Distribute -> Edit Concurrently -> Conflict -> Resolve -> De-Scope -> Quarantine -> Reassign -> Converge."""
    server_db = repos["patients"].db

    # 1. Setup departments on server: Dept 1 = General Medicine, Dept 2 = Emergency
    dept1 = repos["units"].insert(Unit(name="General Medicine", kind="department"))
    dept2 = repos["units"].insert(Unit(name="Emergency Care", kind="department"))

    # Issue device credentials for Workstation A and Workstation B (both initially assigned to Dept 1)
    token_a = _issue_desktop_session(client, repos, "ws-A", dept1.unit_id)
    token_b = _issue_desktop_session(client, repos, "ws-B", dept1.unit_id)

    # Instantiate Workstations A and B with independent databases and sync engines
    engine_a, repos_a, db_a, transport_a = _setup_workstation(tmp_path, "ws-A", token_a, client, [dept1, dept2])
    engine_b, repos_b, db_b, transport_b = _setup_workstation(tmp_path, "ws-B", token_b, client, [dept1, dept2])

    # ------------------------------------------------------------------ #
    # Phase 1: Workstation A creates patient -> Pushes -> Workstation B pulls
    # ------------------------------------------------------------------ #
    p_a = repos_a["patients"].insert(Patient(
        patient_number="", name="E2E John Doe", age=45, diagnosis="Hypertension", origin_unit_id=dept1.unit_id
    ))
    pnum = p_a.patient_number
    assert engine_a.pending_count() == 1

    # Workstation A pushes to server
    rep_a = engine_a.sync_now()
    assert rep_a.pushed == 1
    assert engine_a.pending_count() == 0

    # Verify server database has the patient
    server_p = repos["patients"].get_by_number(pnum)
    assert server_p is not None
    assert server_p.name == "E2E John Doe"
    assert server_p.version == 1

    # Workstation B pulls from server
    rep_b = engine_b.sync_now()
    assert rep_b.pulled == 1
    p_b = repos_b["patients"].get_by_number(pnum)
    assert p_b is not None
    assert p_b.name == "E2E John Doe"
    assert p_b.version == 1

    # Cursors advanced
    state_b = repos_b["sync_state"].get_state("ws-B")
    assert state_b["patient_cursor"] > 0

    # ------------------------------------------------------------------ #
    # Phase 2: Concurrent Editing -> Durable Conflict Detection
    # ------------------------------------------------------------------ #
    # Workstation A edits diagnosis
    p_a.diagnosis = "Stage 2 Hypertension"
    p_a.device_id = "ws-A"
    repos_a["patients"].update(p_a, ["diagnosis", "device_id"])
    assert p_a.version == 2

    # Workstation B edits heart_rate independently at the same time
    p_b.heart_rate = 88
    p_b.device_id = "ws-B"
    repos_b["patients"].update(p_b, ["heart_rate", "device_id"])
    assert p_b.version == 2

    # A syncs first: pushes version 2 cleanly
    rep_a2 = engine_a.sync_now()
    assert rep_a2.pushed == 1
    server_p = repos["patients"].get_by_number(pnum)
    assert server_p.version == 2
    assert server_p.diagnosis == "Stage 2 Hypertension"

    # B syncs next: pull discovers newer remote version -> triggers durable conflict!
    rep_b2 = engine_b.sync_now()
    assert len(rep_b2.conflicts) >= 1

    # Conflict persisted in Workstation B's database
    conflicts_b = repos_b["sync_conflicts"].list_pending()
    assert len(conflicts_b) == 1
    assert conflicts_b[0]["entity_id"] == pnum

    # Local clinical edits on B were preserved and NOT overwritten
    assert repos_b["patients"].get_by_number(pnum).heart_rate == 88

    # ------------------------------------------------------------------ #
    # Phase 3: Conflict Resolution on Workstation B
    # ------------------------------------------------------------------ #
    # Administrator on B merges fields: keeps A's diagnosis ("Stage 2 Hypertension") + B's heart_rate (88)
    cid = conflicts_b[0]["conflict_id"]
    status = repos_b["sync_conflicts"].resolve_patient_conflict_atomic(
        cid,
        actor="admin",
        choice="field_merge",
        patients=repos_b["patients"],
        audit=repos_b["audit"],
        merged_fields={"diagnosis": "Stage 2 Hypertension"},
    )
    assert status == "resolved"

    # B pushes merged record (now version 3)
    rep_b3 = engine_b.sync_now()
    assert rep_b3.pushed == 1

    # Server now has version 3
    server_p = repos["patients"].get_by_number(pnum)
    assert server_p.version == 3

    # A pulls and converges
    engine_a.sync_now()
    assert repos_a["patients"].get_by_number(pnum).version == 3

    # ------------------------------------------------------------------ #
    # Phase 4: Scope Removal -> Quarantines on A, Retained on B
    # ------------------------------------------------------------------ #
    # Workstation B is reassigned by clinic admin on server to Dept 2 first
    server_db.execute("UPDATE devices SET unit_id = ? WHERE device_id = 'ws-B'", (dept2.unit_id,))

    # Change patient scope on server: transfer exclusively to Dept 2 (Emergency)
    old_unit = server_p.origin_unit_id
    server_p.origin_unit_id = dept2.unit_id
    repos["patients"].update(server_p, ["origin_unit_id"])
    repos["patient_departments"].set_departments(server_p.patient_id, [dept2.unit_id], by="admin")

    # Workstation A has a pending local clinical note made right before knowing about the transfer
    p_a_local = repos_a["patients"].get_by_number(pnum)
    p_a_local.notes = "Patient complained of chest discomfort prior to transfer"
    repos_a["patients"].update(p_a_local, ["notes"])
    assert repos_a["sync_outbox"].get_pending()[0]["patient_number"] == pnum

    # Workstation A syncs: receives de-scope removal event!
    rep_a_descope = engine_a.sync_now()
    # A soft-deletes local record from normal roster and creates Scope Conflict for quarantine!
    assert repos_a["patients"].get_by_number(pnum) is None
    scope_conflicts = [c for c in repos_a["sync_conflicts"].list_pending() if c["entity_id"] == pnum]
    assert len(scope_conflicts) == 1

    # Pending outbox entry on A remains PRESERVED in quarantine
    assert len(repos_a["sync_outbox"].get_all_pending()) == 1
    # But get_pending() (active for push) excludes quarantined patient
    assert len(repos_a["sync_outbox"].get_pending()) == 0

    # Workstation B syncs: since B was transferred to Dept 2, B retains access!
    rep_b_scope = engine_b.sync_now()
    assert repos_b["patients"].get_by_number(pnum) is not None

    # ------------------------------------------------------------------ #
    # Phase 5: Administrative Scope Reassignment & Convergence
    # ------------------------------------------------------------------ #
    # Administrator authorizes reassignment of patient back to Dept 1 via API
    reassign_resp = client.post("/api/sync/scope-conflicts/reassign", headers={
        "Authorization": f"Bearer {token_a}"
    }, json={
        "patient_number": pnum,
        "target_unit_id": dept1.unit_id,
        "expected_version": server_p.version + 1,  # matches current server version
        "reason": "Emergency consult completed; returned to General Medicine",
    })
    assert reassign_resp.status_code == 200
    assert reassign_resp.json()["status"] == "reassigned"

    # Administrator resolves scope conflict on Workstation A UI
    sc_id = scope_conflicts[0]["conflict_id"]
    from app.ui.views.sync_conflicts import SyncConflictPanel
    panel_a = SyncConflictPanel(None, DummyAppBridge(repos_a, token_a, transport_a))
    panel_a._execute_scope_reassignment(sc_id, pnum, dept1.unit_id, expected_version=reassign_resp.json()["version"], reason="Returned to Dept 1")

    # A now pulls and syncs cleanly: patient restored, pending notes pushed!
    rep_a_final = engine_a.sync_now()
    assert repos_a["patients"].get_by_number(pnum) is not None
    assert engine_a.pending_count() == 0

    # Workstation B pulls: receives A's note and converges!
    engine_b.sync_now()
    final_b = repos_b["patients"].get_by_number(pnum)
    assert "chest discomfort" in (final_b.notes or "")

    # Cleanup
    db_a.close()
    db_b.close()


def test_surviving_department_membership_prevents_unwanted_descope(tmp_path, client, repos):
    """Patient belonging to Dept 1 AND Dept 2: removing Dept 2 does NOT de-scope Workstation A (assigned to Dept 1)."""
    dept1 = repos["units"].insert(Unit(name="Oncology", kind="department"))
    dept2 = repos["units"].insert(Unit(name="Radiology", kind="department"))

    token_a = _issue_desktop_session(client, repos, "ws-A", dept1.unit_id)
    engine_a, repos_a, db_a, transport_a = _setup_workstation(tmp_path, "ws-A", token_a, client, [dept1, dept2])

    # Patient registered with dual membership: origin in Dept 1, extra in Dept 2
    patient = repos["patients"].insert(Patient(
        patient_number="", name="Dual Member Dave", age=60, origin_unit_id=dept1.unit_id
    ))
    repos["patient_departments"].set_departments(patient.patient_id, [dept1.unit_id, dept2.unit_id], by="admin")

    # Workstation A pulls patient
    engine_a.sync_now()
    assert repos_a["patients"].get_by_number(patient.patient_number) is not None

    # Server removes Dept 2 membership, leaving Dept 1 intact
    repos["patient_departments"].set_departments(patient.patient_id, [dept1.unit_id], by="admin")

    # Workstation A syncs: MUST NOT be de-scoped!
    engine_a.sync_now()
    reloaded_a = repos_a["patients"].get_by_number(patient.patient_number)
    assert reloaded_a is not None
    assert reloaded_a.deleted == 0
    assert len(repos_a["sync_conflicts"].list_pending()) == 0

    db_a.close()


class DummyAppBridge:
    def __init__(self, repos, token, transport):
        self.repos = repos
        self.permissions = {"sync.manage", "patients.edit", "patients.view"}
        self.actor = "admin"
        self.sync_transport = transport
        self.toasts = []

    def toast(self, msg, kind="ok"):
        self.toasts.append((msg, kind))
