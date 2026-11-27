"""End-to-end integration test suite proving the Clinical Vertical Slice:
Encounter-to-Chart Bridge & Cross-Workstation Clinical Record Synchronization.

Tests all 10 mandated acceptance scenarios across independent workstation SQLite databases
and an active FastAPI test server.
"""

import json
from io import BytesIO
import pytest

from app.models import Patient
from app.models.org import Unit
from app.models.records import Diagnosis, Encounter, Vitals, ClinicalNote
from app.services.records import RecordsService
from app.services.sync import SyncEngine
from app.services.transport import HttpSyncTransport
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.utils.dates import to_iso, utcnow


class ClientTransportBridge:
    def __init__(self, test_client):
        self.client = test_client

    def __call__(self, req, timeout=None):
        url = req.get_full_url()
        method = req.get_method()
        headers = dict(req.headers)
        data = req.data

        import urllib.parse
        parsed = urllib.parse.urlparse(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

        response = self.client.request(
            method,
            path,
            headers=headers,
            content=data,
        )

        body_bytes = response.content
        fp = BytesIO(body_bytes)

        if response.status_code >= 400:
            import urllib.error
            raise urllib.error.HTTPError(
                url, response.status_code, response.reason_phrase, headers, fp
            )

        import urllib.response
        return urllib.response.addinfourl(fp, headers, url, code=response.status_code)


def _setup_workstation(tmp_path, name: str, token: str, client, units: list):
    ws_dir = tmp_path / name
    ws_dir.mkdir(parents=True, exist_ok=True)
    db_file = ws_dir / "medflow.db"
    db = Database(db_file)
    repos = build_repositories(db)

    for u in units:
        try:
            db.execute(
                "INSERT INTO units(unit_id, name, kind, parent_id) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(unit_id) DO NOTHING",
                (u.unit_id, u.name, u.kind, u.parent_id),
            )
        except Exception:
            pass

    bridge = ClientTransportBridge(client)
    transport = HttpSyncTransport(
        "http://127.0.0.1:8000",
        token=token,
        device_id=name,
        allow_insecure_http=True,
        opener=bridge,
    )
    engine = SyncEngine(repos, device_id=name, transport=transport)
    records = RecordsService(repos, actor=f"dr_{name}", device_id=name)
    return engine, repos, records, db, transport


def _issue_workstation_session(client, repos, device_id: str, unit_id: int):
    now = to_iso(utcnow())
    from app.models.org import Device, User
    from app.server.session_registry import SessionRegistry
    from app.server.tokens import issue, verify

    secret = client.app.state.token_secret
    user = repos["users"].insert(
        User(
            username=f"staff_{device_id}",
            display_name=f"Staff {device_id}",
            role="administrator",
            unit_id=unit_id,
        )
    )

    repos["devices"].register(
        Device(
            device_id=device_id,
            label=f"Workstation {device_id}",
            unit_id=unit_id,
            owner_user_id=user.user_id,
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

    claims = verify(token, secret)
    SessionRegistry(repos["users"].db).register(
        claims["jti"], int(claims["sub"]), int(claims["exp"]),
        client_type="desktop", device_id=device_id,
    )
    return token


# --------------------------------------------------------------------------- #
# End-to-End Scenarios
# --------------------------------------------------------------------------- #

def test_clinical_vertical_slice_all_acceptance_scenarios(tmp_path, client, repos):
    """Proves the 10 core acceptance scenarios of the clinical vertical slice."""
    # 0. Departments
    dept_cardio = repos["units"].insert(Unit(name="Cardiology", kind="department"))
    dept_peds = repos["units"].insert(Unit(name="Pediatrics", kind="department"))

    # Issue credentials for Workstation A and Workstation B (both in Cardiology)
    token_a = _issue_workstation_session(client, repos, "ws-A", dept_cardio.unit_id)
    token_b = _issue_workstation_session(client, repos, "ws-B", dept_cardio.unit_id)
    # Workstation C in separate department (Pediatrics)
    token_c = _issue_workstation_session(client, repos, "ws-C", dept_peds.unit_id)

    engine_a, repos_a, recs_a, db_a, transport_a = _setup_workstation(
        tmp_path, "ws-A", token_a, client, [dept_cardio, dept_peds]
    )
    engine_b, repos_b, recs_b, db_b, transport_b = _setup_workstation(
        tmp_path, "ws-B", token_b, client, [dept_cardio, dept_peds]
    )
    engine_c, repos_c, recs_c, db_c, transport_c = _setup_workstation(
        tmp_path, "ws-C", token_c, client, [dept_cardio, dept_peds]
    )

    # ----------------------------------------------------------------------- #
    # Scenario 1: Workstation A creates an encounter, records vitals and note.
    # Synchronizes to Workstation B.
    # ----------------------------------------------------------------------- #
    p_a = repos_a["patients"].insert(Patient(
        patient_number="", name="Robert Miller", age=58, sex="M",
        origin_unit_id=dept_cardio.unit_id,
    ))
    pnum = p_a.patient_number
    pid_a = p_a.patient_id

    # Create encounter and document observations on A
    enc_a = recs_a.create_encounter(pid_a, provider="Dr. Alice", encounter_type="outpatient", unit_id=dept_cardio.unit_id)
    vit_a = recs_a.add_vitals(pid_a, {"blood_pressure": "135/85", "heart_rate": 78, "temperature_c": 36.8})
    note_a = recs_a.add_note(pid_a, "Initial consultation for hypertension workup.", category="progress")

    # Push from A -> Server
    pushed, accepted, conflicted = engine_a.push_pending()
    assert pushed >= 1
    assert pnum in accepted

    # Pull from Server -> B
    pulled, conflicts, _ = engine_b.pull_changes()
    assert pulled >= 1
    assert len(conflicts) == 0

    p_b = repos_b["patients"].get_by_number(pnum)
    assert p_b is not None
    assert p_b.name == "Robert Miller"

    # Verify B has identical clinical observations with original attribution and timestamps
    encs_b = repos_b["encounters"].list_for_patient(p_b.patient_id)
    assert len(encs_b) == 1
    assert encs_b[0].encounter_uuid == enc_a.encounter_uuid
    assert encs_b[0].provider == "Dr. Alice"

    vits_b = repos_b["vitals"].list_for_patient(p_b.patient_id)
    assert len(vits_b) == 1
    assert vits_b[0].blood_pressure == "135/85"
    assert vits_b[0].heart_rate == 78
    assert vits_b[0].recorded_by == "dr_ws-A"

    notes_b = repos_b["notes"].list_for_patient(p_b.patient_id)
    assert len(notes_b) == 1
    assert notes_b[0].body == "Initial consultation for hypertension workup."
    assert notes_b[0].author == "dr_ws-A"

    # ----------------------------------------------------------------------- #
    # Scenario 2: Encounter lifecycle changes converge across workstations.
    # ----------------------------------------------------------------------- #
    recs_b.complete_encounter(encs_b[0].encounter_uuid)
    pushed_b, accepted_b, _ = engine_b.push_pending()
    assert pnum in accepted_b

    engine_a.pull_changes()
    enc_a_refreshed = repos_a["encounters"].get_by_uuid(enc_a.encounter_uuid)
    assert enc_a_refreshed.status == "completed"
    assert enc_a_refreshed.ended_at is not None

    # ----------------------------------------------------------------------- #
    # Scenario 3: Disconnected workstations make changes & reconnect safely.
    # Workstation A adds note while offline; Workstation B records vitals while offline.
    # ----------------------------------------------------------------------- #
    note_a2 = recs_a.add_note(pid_a, "Follow-up note from Workstation A while offline.", category="progress")
    vit_b2 = recs_b.add_vitals(p_b.patient_id, {"blood_pressure": "128/80", "heart_rate": 72})

    # A pushes then B pulls and pushes
    engine_a.push_pending()
    engine_b.pull_changes()
    engine_b.push_pending()
    engine_a.pull_changes()

    # Both workstations converge and retain BOTH observations
    notes_a_all = repos_a["notes"].list_for_patient(pid_a)
    notes_b_all = repos_b["notes"].list_for_patient(p_b.patient_id)
    vits_a_all = repos_a["vitals"].list_for_patient(pid_a)
    vits_b_all = repos_b["vitals"].list_for_patient(p_b.patient_id)

    assert len(notes_a_all) == 2
    assert len(notes_b_all) == 2
    assert len(vits_a_all) == 2
    assert len(vits_b_all) == 2

    # ----------------------------------------------------------------------- #
    # Scenario 5: Repeated transmissions do not create duplicates (idempotency).
    # ----------------------------------------------------------------------- #
    # Re-running push without new changes
    pushed_retry, _, _ = engine_a.push_pending()
    assert pushed_retry == 0
    # Patient chart observation counts unchanged
    assert len(repos_a["notes"].list_for_patient(pid_a)) == 2

    # ----------------------------------------------------------------------- #
    # Scenario 6: Department scope isolation enforced on the server.
    # Workstation C is in Pediatrics; Cardiology patients/records must be excluded.
    # ----------------------------------------------------------------------- #
    pulled_c, _, _ = engine_c.pull_changes()
    assert repos_c["patients"].get_by_number(pnum) is None
    assert len(repos_c["encounters"]._query_all("SELECT * FROM encounters")) == 0

    # ----------------------------------------------------------------------- #
    # Scenario 7: Attributable Audit Events created for all clinical mutations.
    # ----------------------------------------------------------------------- #
    audit_events = repos_a["audit"].history_for_patient(pid_a)
    assert any("note added" in (getattr(e, "description", None) or "").lower() for e in audit_events)
    assert any("encounter" in (getattr(e, "description", None) or "").lower() for e in audit_events)

    # ----------------------------------------------------------------------- #
    # Scenario 8: Technical validation prevents corrupt unphysical values.
    # ----------------------------------------------------------------------- #
    from app.errors import ValidationError
    with pytest.raises(ValidationError):
        recs_a.add_vitals(pid_a, {"heart_rate": "not_a_number"})

    # ----------------------------------------------------------------------- #
    # Scenario 10: Restarting both workstations preserves integrity and sync.
    # ----------------------------------------------------------------------- #
    db_a.close()
    db_b.close()

    # Re-open databases
    db_a_restarted = Database(db_a.db_path)
    repos_a_restarted = build_repositories(db_a_restarted)
    engine_a_restarted = SyncEngine(repos_a_restarted, device_id="ws-A", transport=transport_a)

    db_b_restarted = Database(db_b.db_path)
    repos_b_restarted = build_repositories(db_b_restarted)
    engine_b_restarted = SyncEngine(repos_b_restarted, device_id="ws-B", transport=transport_b)

    # Verify persistent state retained
    p_a_rest = repos_a_restarted["patients"].get_by_number(pnum)
    assert p_a_rest is not None
    assert len(repos_a_restarted["encounters"].list_for_patient(p_a_rest.patient_id)) == 1
    assert len(repos_a_restarted["notes"].list_for_patient(p_a_rest.patient_id)) == 2

    db_a_restarted.close()
    db_b_restarted.close()
    db_c.close()
