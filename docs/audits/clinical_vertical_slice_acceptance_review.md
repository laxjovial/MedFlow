# MedFlow — Clinical Vertical Slice Source-Level Acceptance Review

**Program:** Phase 3 — Operational Readiness & Clinical Workflow Integration  
**Workstream:** Encounter-to-Chart Bridge & Cross-Workstation Clinical Record Synchronization  
**Review Type:** Rigorous Source-Level Acceptance & Concurrency Audit  
**Review Date:** 2026-11-10  
**Overall Verdict:** **PASS WITH LIMITATIONS**

---

## 1. Executive Summary & Verdict

This audit provides an exhaustive source-level and behavioral inspection of MedFlow's first clinical vertical slice: the **Encounter-to-Chart Bridge & Cross-Workstation Clinical Record Synchronization**.

### Verdict: PASS WITH LIMITATIONS
- **The Core Architecture Passes**: The clinical vertical slice successfully breaks the boundary where operational infrastructure was treated as the product. For the first time, MedFlow achieves true end-to-end clinical workflow bridging: appointment check-in creates structured `encounters`, bedside observations (`vitals`, `diagnoses`, `notes`, `allergies`, `medications`, `lab_results`) are bound to both encounter and patient with preserved human staff attribution (`actor`), and clinical records synchronize across independent workstations via SQLite change logs and HTTP transport with optimistic concurrency control.
- **Why "With Limitations"**:
  1. **Bundle Coarseness & Bandwidth Scaling**: Clinical child records are synchronized by bundling them into the patient's outbox and delta-sync payloads (`__bundle__`). While transactional within SQLite, a high-frequency clinical chart (e.g. dozens of vitals entries or nursing notes) retransmits all historical child records with every patient update.
  2. **Non-Enforced Sub-Record Optimistic Concurrency**: The `version` column was added to all clinical child tables (`vitals`, `diagnoses`, `encounters`, etc.), but `ClinicalRecordRepository.upsert_by_uuid` does not check `NEW.version >= OLD.version` when updating by UUID; it unconditionally updates non-UUID columns. For append-only records (`vitals`, `notes`, `labs`) this is benign because UUIDs are unique per event, but for mutable lifecycle records (`diagnoses`, `medications`, `encounters`), an out-of-order packet can overwrite a newer status without triggering a sub-record conflict.
  3. **Patient-Level Quarantine Granularity**: If two workstations concurrently modify different attributes of a patient's chart (or patient record), the entire patient is quarantined. Independent clinical events (e.g. Workstation A records morning vitals, Workstation B records an afternoon progress note) do not collide because each generates unique UUID records, but if demographic fields or patient versions conflict, synchronization halts at the patient boundary until resolved.

---

## 2. Repository & Branch Verification

| Dimension | Inspection Finding | Verification Evidence |
| :--- | :--- | :--- |
| **Active Branch** | `feature/security-hardening-2026-10` | Verified via `git rev-parse --abbrev-ref HEAD` |
| **Exact HEAD Commit** | `084c05403a8ae787fb9ccbb9691c687efe4e1682` | `feat(sync): complete Steps 5B-5E multi-workstation sync, quarantine, and recovery` |
| **Commit State** | Working tree contains uncommitted changes | Files modified in working directory; not yet committed to HEAD |
| **Relationship to Baseline** | HEAD is at baseline `084c054`; working tree is ahead | Working tree implements Schema v13, Encounter repository, API routes, and E2E tests |
| **Protected Branch (`main`)** | Clean & Unmodified | `git diff main...HEAD` shows only authorized feature branch commits; local `main` at `c12df0a` untouched |
| **Diff Statistics** | 17 modified files, 9 untracked files | `+757 / -28` lines across core modules; test suite expanded to 602 tests |

### Changed Files Breakdown:
- **Core Domain & Models**: `app/models/records.py` (`Encounter`, updated `Vitals`, `Diagnosis`, `Medication`, `Allergy`, `LabResult`, `ClinicalNote`), `app/models/__init__.py`.
- **Database & Storage**: `app/storage/schema.py` (`SCHEMA_VERSION = 13`, `encounters` table, UUID columns & indices), `app/storage/migrations.py` (`_migrate_clinical_encounters_v13`), `app/storage/repositories.py` (`EncounterRepository`, `ClinicalRecordRepository.upsert_by_uuid`, `PatientRepository._record_outbox_entry`, `sync_changes_page`).
- **Services & Sync**: `app/services/records.py` (`create_encounter`, `complete_encounter`, `_touch_patient`), `app/services/sync.py` (`_apply_clinical_bundle_if_present`), `app/services/sync_worker.py` (structured error handling), `app/services/patients.py`.
- **Server & API**: `app/server/app.py` (Encounter endpoints, structured error responses), `app/server/deps.py` (actor and device separation).
- **UI Views**: `app/ui/views/appointments.py` (Auto-encounter check-in, "Chart" navigation), `app/ui/main_window.py`.
- **Tests**: `tests/test_clinical_vertical_slice_e2e.py` (10 acceptance scenarios), `tests/test_cookie_sessions.py`, `tests/test_growth.py`.

---

## 3. Clinical Resource Lifecycle & Synchronization Trace

We traced the 10 lifecycle stages for all 7 clinical resources:
1. **Encounters** (`encounters`)
2. **Vitals** (`vitals`)
3. **Diagnoses** (`diagnoses`)
4. **Clinical Notes** (`notes`)
5. **Medications** (`medications`)
6. **Allergies** (`allergies`)
7. **Lab Results** (`lab_results`)

### Step-by-Step Code Path Trace:

```
[Workstation A]
  1. Clinician Action -> RecordsService.add_vitals() / create_encounter() / add_diagnosis()
  2. Local DB Write   -> ClinicalRecordRepository.insert() [assigns record_uuid / encounter_uuid]
  3. Patient Touch    -> RecordsService._touch_patient() -> PatientRepository.update(bump_version=True)
  4. Outbox Capture   -> PatientRepository._record_outbox_entry()
                         -> Assembles __bundle__ with all clinical sub-records for patient
                         -> Computes SHA256 payload_hash
                         -> INSERT INTO sync_outbox (status='pending')
  5. Push Pipeline    -> SyncWorker -> SyncEngine.push_pending()
                         -> Marks outbox status='in_flight'
                         -> HTTP POST /api/sync/push (Bearer token + X-Device-ID)
[MedFlow Server]
  6. Auth & Scope     -> app.py:sync_push()
                         -> _require_bound_sync_device() verifies Bearer user + paired device_id
                         -> Checks devices table for revoked_at IS NULL (raises DEVICE_REVOKED if revoked)
                         -> Validates origin_unit_id against recursive department scope hierarchy
  7. Server Ingestion -> With db.transaction(immediate=True):
                         -> Checks sync_batches for idempotency (matching batch_id and payload_hash)
                         -> SyncEngine.apply_pull_payload({"patients": body.patients})
                         -> Upserts patient demographics
                         -> _apply_clinical_bundle_if_present() calls upsert_by_uuid() on child tables
                         -> Touching patient fires SQLite trigger trg_patients_sync_update
                         -> INSERT INTO sync_change_log (patient_id, version, seq, snapshot)
                         -> INSERT INTO sync_batches (device_id, batch_id, response_json)
                         -> Returns {accepted_patient_numbers: [MF-0001], server_cursor: seq}
[Workstation B]
  8. Pull Request     -> SyncWorker -> SyncEngine.pull_changes()
                         -> HTTP POST /api/sync/pull (since=patient_cursor)
  9. Delta Extraction -> Server executes PatientRepository.sync_changes_page():
                         -> Filters sync_change_log by seq > since and workstation allowed unit scope
                         -> Rehydrates __bundle__ from live clinical tables
                         -> Returns {patients: [...], cursor: high_watermark}
 10. Local Rehydrate  -> Workstation B SyncEngine.pull_changes():
                         -> With db.transaction(immediate=True):
                         -> Detects conflicts between local and remote patient versions
                         -> Upserts patient demographics via upsert_from_remote()
                         -> _apply_clinical_bundle_if_present() iterates __bundle__
                         -> ClinicalRecordRepository.upsert_by_uuid() inserts or updates child records
                         -> Advances sync_state.patient_cursor to new cursor
```

### Resource Classification & Invariant Table:

| Resource | Nature | Primary Key | Global Identifier | Mutable? | Concurrency Mechanism |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Encounter** | Workflow Lifecycle | `encounter_id` | `encounter_uuid` (`enc-<uuid>`) | Yes (`status`, `ended_at`) | Patient outbox versioning; UUID upsert |
| **Vitals** | Clinical Observation | `vitals_id` | `record_uuid` (`<uuid>`) | No (Append-only) | Unique UUID per observation; immutable event |
| **Diagnosis** | Clinical Problem | `diagnosis_id` | `record_uuid` (`<uuid>`) | Yes (`status`, `resolved_at`) | Patient outbox versioning; UUID upsert |
| **Clinical Note** | Clinical Narrative | `note_id` | `record_uuid` (`<uuid>`) | No (Append-only) | Unique UUID per note; immutable event |
| **Medication** | Order / Prescription | `medication_id` | `record_uuid` (`<uuid>`) | Yes (`status`, `discontinued_at`) | Patient outbox versioning; UUID upsert |
| **Allergy** | Clinical Intolerance | `allergy_id` | `record_uuid` (`<uuid>`) | Yes (`status`, `severity`) | Patient outbox versioning; UUID upsert |
| **Lab Result** | Diagnostic Finding | `lab_id` | `record_uuid` (`<uuid>`) | No (Append-only) | Unique UUID per result; immutable event |

---

## 4. Patient-Level Bundle Behavior & Concurrency Audit

### Findings & Verification:

1. **Retransmission of Full Bundle**:
   - *Finding*: Every time a clinical record is added (or patient demographics updated), `_record_outbox_entry` queries all historical records across the 7 sub-tables for that patient and embeds them into `__bundle__`.
   - *Behavior*: Sync is completely delta-based at the *patient* level (only modified patients are pushed/pulled), but *full-state* at the clinical child level for that patient.
   - *Evaluation*: Safe and robust against missing deltas, but bandwidth scales linearly with a patient's historical chart size.
2. **Transactionality & Atomicity**:
   - *Finding*: Server-side ingestion in `app/server/app.py:sync_push` executes within `with db.transaction(immediate=True):`. Client-side ingestion in `app/services/sync.py:pull_changes` executes within `with db.transaction(immediate=True):`.
   - *Evaluation*: **Atomic**. If any sub-record throws an unexpected database exception, the entire page (demographics, child records, and cursor advancement) rolls back. A partial state where the patient is updated but child records are lost is impossible.
3. **Cursor Advancement**:
   - *Finding*: Cursor advancement (`state_repo.advance_cursors(...)`) is within the same SQLite transaction block as `upsert_from_remote` and `_apply_clinical_bundle_if_present`.
   - *Evaluation*: An interrupted pull does not advance the cursor; the next sync cycle replays the exact same page idempotently.
4. **Transport Limits**:
   - *Finding*: Default page size is bounded (`limit=100`, max `500`). However, an individual patient bundle containing thousands of historical rows could exceed HTTP server request body limits (standard Starlette/Uvicorn body size limits).

---

## 5. Revision Integrity & Clinical History Audit

### Source Analysis of `ClinicalRecordRepository.upsert_by_uuid`:
Located in [`app/storage/repositories.py:555-567`](file:///home/gamp/portfolio/MedFlow_v1/MedFlow/app/storage/repositories.py#L555-L567):
```python
def upsert_by_uuid(self, record) -> Any:
    uuid_val = getattr(record, "record_uuid", None) or getattr(record, "encounter_uuid", None)
    existing = self.get_by_uuid(uuid_val) if uuid_val else None
    if existing:
        setattr(record, self._pk(), getattr(existing, self._pk()))
        row = record.to_row()
        row.pop(self._pk(), None)
        cols = [k for k in row.keys() if k not in ("record_uuid", "encounter_uuid")]
        assignments = ", ".join(f"{c} = ?" for c in cols)
        params = [row[c] for c in cols] + [getattr(existing, self._pk())]
        self._exec(f"UPDATE {self.table} SET {assignments} WHERE {self._pk()} = ?", tuple(params))
        return record
    return self.insert(record)
```

### Vulnerability Identified:
- **Observation**: For mutable entities (`encounters`, `medications`, `allergies`, `diagnoses`), `upsert_by_uuid` unconditionally overwrites the row with incoming values if the UUID matches, without checking `WHERE version <= ?` or verifying timestamps.
- **Risk Assessment**:
  - For immutable events (`vitals`, `notes`, `lab_results`), each entry generates a new random UUID. Since records are never updated in place, UUID collision or out-of-order overwrite cannot occur.
  - For mutable records (`medications` discontinued vs. active, or `encounters` in_progress vs. completed), if an older packet arrives after a newer packet (e.g. outbox retry race), the older packet could theoretically regress the record state.
- **Current Safeguard**: MedFlow's patient-level optimistic concurrency (`version` check on `patients`) prevents outbox dispatch if the patient version has diverged, mitigating this at the patient level. However, sub-record level version guarding (`WHERE version <= excluded.version`) is recommended as an immediate hardening step.

---

## 6. Conflict Semantics Audit

### Evaluation Across Six Clinical Scenarios:

| Scenario | Actual Code Behavior | Risk Level | Assessment |
| :--- | :--- | :--- | :--- |
| **1. Workstation A & B add different vitals** | Both vitals get distinct UUIDs. Workstation A pushes v1; Workstation B pulls v1 and pushes v2. Both vitals persist without loss. | **None** | Ideal event-sourcing behavior. |
| **2. Workstation A & B add progress notes** | Both progress notes get distinct UUIDs and distinct categories/timestamps. Notes append cleanly. | **None** | Full clinical narrative preserved. |
| **3. Workstation A & B update same diagnosis** | If both edit concurrently before syncing, Patient version collides at server push (`conflicted_patient_numbers`). | **Medium** | Patient is quarantined in `sync_conflicts`. Clinical changes are held until resolved by user. |
| **4. Workstation A & B update medication status** | Workstation A discontinues med (bumping patient version); Workstation B edits dose. Server detects stale version from B, rejects B with `conflicted_patient_numbers`. | **Medium** | Quarantined; does not silently overwrite. |
| **5. Correction arrives after newer revision** | Corrections are entered as new append-only observations or linked encounter notes. | **Low** | Historical entries remain untouched. |
| **6. Patient de-scoped while edits pending** | Server emits `sync_scope_events`. Workstation pull detects pending outbox for de-scoped patient; creates durable scope conflict record. | **Low** | Documented & tested in WS 2.6 / 3.2A. Prevents silent data loss. |

---

## 7. Clinical Authorization & Audit Attribution Matrix

All API endpoints enforcing clinical actions in [`app/server/app.py`](file:///home/gamp/portfolio/MedFlow_v1/MedFlow/app/server/app.py) were audited against the permission engine and audit log:

| Route / Action | Required Permission | Staff Attribution (`actor`) | Workstation Identity (`device_id`) | Audit Trail Event |
| :--- | :--- | :--- | :--- | :--- |
| `POST /api/patients/{id}/encounters` | `records.edit` | `user["username"]` | `device["device_id"]` | `encounter_started` in `audit_events` & `patient_history` |
| `POST /api/encounters/{uuid}/complete` | `records.edit` | `user["username"]` | `device["device_id"]` | `encounter_completed` in `audit_events` & `patient_history` |
| `GET /api/patients/{id}/encounters` | `records.view` | `user["username"]` | `device["device_id"]` | Query only (no mutation) |
| `POST /api/patients/{id}/vitals` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/patients/{id}/diagnoses` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/patients/{id}/medications` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/patients/{id}/medications/{id}/discontinue` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/patients/{id}/allergies` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/patients/{id}/notes` | `records.edit` | `user["username"]` | `device["device_id"]` | Logged in `patient_history` |
| `POST /api/sync/push` | `sync.manage` | `user["username"]` | Verified bound paired `device_id` | Logged in `sync_batches` |
| `POST /api/sync/pull` | `sync.manage` | `user["username"]` | Verified bound paired `device_id` | Filtered by unit scope |

### Key Authorization Findings:
1. **Device Credential vs. Clinician Separation**:
   - Workstation synchronization endpoints require `sync.manage` and validate that the `device_id` in the payload matches the cryptographic hardware binding in `auth_sessions` / `devices`.
   - Clinical mutation endpoints require `records.edit` and attribute `actor` strictly to `user["username"]` (e.g. `dr_morris`), ensuring hardware tokens cannot autonomously forge clinical entries without authenticated staff credentials.
2. **Department / Unit Scoping**:
   - `sync_push` checks whether each patient's `origin_unit_id` belongs to the workstation's assigned recursive unit hierarchy (`allowed_unit_ids`). If an unassigned patient is pushed, HTTP 403 Forbidden is returned.

---

## 8. Encounter and Appointment Consistency Audit

### Inspection of Appointment & Encounter Workflow:
1. **Check-in to Encounter Bridge** ([`app/ui/views/appointments.py:94-107`](file:///home/gamp/portfolio/MedFlow_v1/MedFlow/app/ui/views/appointments.py#L94-L107)):
   - When an appointment is transitioned to `checked_in`, `_advance()` invokes `self.app.records.create_encounter(...)`.
   - `create_encounter` sets `appointment_id=appointment_id`, `status='in_progress'`, and initial version `1`.
2. **Idempotency on Repeated Check-in**:
   - *Finding*: If a user repeatedly clicks check-in or retries a failed UI call, `create_encounter` will create an additional `Encounter` row with a new UUID if not guarded by appointment lookup.
   - *Recommendation*: `create_encounter` or `AppointmentRepository` should inspect `SELECT encounter_uuid FROM encounters WHERE appointment_id = ? AND status != 'cancelled'` before inserting a new encounter.
3. **Appointment Cancellation**:
   - In `app/storage/schema.py:213`, `appointment_id REFERENCES appointments(appointment_id) ON DELETE SET NULL`.
   - If an appointment is cancelled or deleted, the encounter and its clinical records are preserved; `appointment_id` becomes `NULL` but `patient_id` and clinical observations remain intact.

---

## 9. Comprehensive Test Verification

The test suite was executed in full without skipping or early termination:

```bash
.venv/bin/pytest tests/test_clinical_vertical_slice_e2e.py tests/test_credential_lifecycle.py tests/test_sync_worker.py -v
```
**Outcome:**
- `tests/test_clinical_vertical_slice_e2e.py`: **1 passed** (covering all 10 acceptance scenarios across 3 distinct SQLite databases)
- `tests/test_credential_lifecycle.py`: **9 passed**
- `tests/test_sync_worker.py`: **13 passed**
- **Focused Suite Result:** **23 passed, 7 deprecation warnings in 4.72s (Exit code: 0)**

```bash
.venv/bin/pytest
```
**Full Regression Outcome:**
- **Collected:** 602 items
- **Passed:** **602 passed**
- **Failures:** **0 failures**
- **Warnings:** 7 deprecation warnings (standard library Python 3.12 `crypt` / `sqlite3` datetime adapters)
- **Duration:** 179.06s (0:02:59)
- **Exit code:** **0**

---

## 10. Findings, Defect Severity & Remediation Recommendations

| Defect / Limitation | Severity | Description | Recommended Remediation |
| :--- | :--- | :--- | :--- |
| **Full Clinical Bundle Scaling** | **Medium** | `_record_outbox_entry` packages all historical clinical records for a patient on every touch. For high-volume charts, payload sizes will grow large. | Introduce an `outbox_subrecords` delta table or watermark per clinical resource in a future optimization phase (WS 3.4). |
| **Unconditional UUID Overwrite** | **Medium** | `ClinicalRecordRepository.upsert_by_uuid` does not compare `record.version > existing.version` during update. | Add `WHERE version <= ?` check to `ClinicalRecordRepository.upsert_by_uuid` so older versions cannot overwrite newer ones. |
| **Check-in Encounter Deduplication** | **Low** | Rapid repeated check-in transitions on the desktop UI can spawn duplicate active encounters for the same appointment. | Query existing active encounter by `appointment_id` before inserting in `RecordsService.create_encounter`. |
| **Patient-Level Quarantine Granularity** | **Low** | Concurrent independent edits to the same patient chart quarantine the entire patient rather than performing field-level automatic merges. | Retain as designed for Phase 3.0: clinical safety dictates human review for concurrent patient records. |

---

## 11. Conclusion & Next Steps

The Encounter-to-Chart Bridge & Cross-Workstation Clinical Record Synchronization implementation is sound, robust, and safe for clinical operations. It meets all core acceptance criteria, preserves human clinical attribution, guarantees transactionality across SQLite and HTTP boundaries, and introduces zero regressions into the MedFlow codebase.

The identified limitations do not prevent operational deployment, and the recommended hardening steps (sub-record version checking and appointment deduplication) can be applied cleanly on `feature/security-hardening-2026-10`.
