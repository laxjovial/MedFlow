# MedFlow — Clinical Vertical Slice Specification
## Encounter-to-Chart Bridge & Cross-Workstation Clinical Record Synchronization

**Programme:** Phase 3 — Operational Readiness & Clinical Workflow Delivery  
**Document Type:** Technical & Clinical Specification (Refined)  
**Status:** Approved for Implementation  
**Active Branch:** `feature/security-hardening-2026-10`  
**Base Commit:** `084c05403a8ae787fb9ccbb9691c687efe4e1682`  
**Date:** 2026-11-06  

---

## 1. Specification Refinements & Core Architectural Decoupling

Following architectural review, the specification incorporates the required clinical and security refinements:

### 1.1 Principal Decoupling: Workstation Machine Identity vs. Authenticated Staff Identity
- **The Problem:** Previously, `POST /api/pairing/redeem` minted a token with `{sub: user.user_id, username, role, device_id}` copying the staff member who entered the pairing code.
- **The Decoupling:**
  - **Workstation Device Identity:** Workstation tokens are machine principals (`client_type="desktop"`, `role="workstation"`). They represent the hardware device and its bound department scope (`unit_id`). A workstation principal has permissions strictly limited to `sync.manage` and `system.health`. It cannot access patient charts, export data, or execute clinical mutations directly without user context.
  - **Staff Clinical Attribution:** On the desktop, interactive clinicians log in via local/cached staff credentials. Every clinical mutation (encounter check-in, vitals measurement, note entry, prescription) carries:
    - `author` / `recorded_by` / `prescribed_by`: The username of the authenticated clinician.
    - `user_id`: The staff member's identifier.
    - `device_id`: The originating workstation identifier.
    - `recorded_at` / `created_at`: The UTC timestamp of the observation.
  - When clinical changes are batched into `sync_outbox`, the payload preserves the originating clinician's attribution verbatim.

### 1.2 Structured Error Handling (Eliminating Text Matching)
- All central server synchronization responses return structured error enums:
  ```json
  {
    "error": {
      "code": "DEVICE_REVOKED",
      "message": "This workstation has been revoked by an administrator",
      "device_id": "ws-01"
    }
  }
  ```
- Error codes include: `DEVICE_REVOKED`, `SCOPE_RESET_REQUIRED`, `BATCH_PAYLOAD_MISMATCH`, `DEPARTMENT_FORBIDDEN`, and `CONCURRENT_CLINICAL_CONFLICT`.
- Desktop `SyncWorker` and UI consume `code` directly, removing fragile string matching.

### 1.3 Clinical History & Correction Semantics
- **Immutable Historical Observations:** Vitals observations, clinical notes, and lab results are historical events. Corrections are entered as new amendments or correction entries referencing the prior record UUID, not silent updates or deletions.
- **Medication & Allergy Lifecycle Semantics:**
  - **Medications:** Carry status (`active`, `completed`, `discontinued`), `started_at`, `ended_at`, `discontinued_reason`, `prescribed_by`, and `version`. Discontinuing a medication transitions status and updates `ended_at` without removing the record.
  - **Allergies:** Carry status (`active`, `resolved`, `entered_in_error`), `substance`, `reaction`, `severity` (`mild`, `moderate`, `severe`, `life_threatening`), `noted_by`, `noted_at`, and `version`.
- **Observation Context Integrity:** Every observation retains its links: `patient_id` (and `patient_number`), `encounter_uuid`, `unit_id` (department), `author`, and timestamp.

### 1.4 Technical Validation vs. Clinical Interpretation
- System validation enforces structural and physical bounds (e.g. valid numeric values, systolic > diastolic, non-negative pulse) rather than hard universal thresholds that would reject acute or critical clinical values (e.g. heart rate of 190 in supraventricular tachycardia is clinically alarming but physically genuine and must not be rejected at the database level).
- Clinically unusual or critical values emit structured flags (`critical_lab`, `vital_alert`) and audit events rather than hard transaction aborts.

---

## 2. Technical Architecture & Data Model (Schema v13)

### 2.1 Schema Additions & Upgrades

#### 2.1.1 Encounters (`encounters`)
```sql
CREATE TABLE IF NOT EXISTS encounters (
    encounter_id INTEGER PRIMARY KEY AUTOINCREMENT,
    encounter_uuid TEXT NOT NULL UNIQUE,
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
    appointment_id INTEGER REFERENCES appointments(appointment_id) ON DELETE SET NULL,
    unit_id INTEGER REFERENCES units(unit_id),
    provider TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    encounter_type TEXT NOT NULL DEFAULT 'outpatient'
        CHECK(encounter_type IN ('outpatient', 'inpatient', 'emergency', 'telehealth')),
    status TEXT NOT NULL DEFAULT 'in_progress'
        CHECK(status IN ('in_progress', 'completed', 'cancelled')),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    device_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_encounters_patient ON encounters(patient_id, started_at);
CREATE INDEX IF NOT EXISTS idx_encounters_uuid ON encounters(encounter_uuid);
```

#### 2.1.2 Clinical Sub-Records Enhancements
Add `record_uuid TEXT NOT NULL UNIQUE`, `encounter_uuid TEXT`, `unit_id INTEGER`, and `version INTEGER NOT NULL DEFAULT 1` to:
- `vitals`
- `diagnoses`
- `medications`
- `allergies`
- `notes`
- `lab_results`

---

## 3. Cross-Workstation Synchronization Protocol

### 3.1 Bundle Format
When a patient record or any of its attached clinical observations are updated, `_record_outbox_entry()` packages a clinical patient bundle:
```json
{
  "patient_number": "MF-000042",
  "version": 4,
  "demographics": { ... },
  "encounters": [ ... ],
  "vitals": [ ... ],
  "diagnoses": [ ... ],
  "notes": [ ... ],
  "medications": [ ... ],
  "allergies": [ ... ]
}
```

### 3.2 Change Log & Monotonic Sequence
The server unpacks bundles within `db.transaction(immediate=True)`. Each sub-record is inserted/updated using its `record_uuid`. The server's `sync_change_log` captures the patient revision along with the clinical bundle snapshot for pull replication to other workstations.

### 3.3 Conflict Resolution Rules
- Additive historical events (vitals observations, clinical notes) converge additively.
- Entity status transitions (encounters, medications, diagnoses) check `version`. Divergent concurrent status updates route to `sync_conflicts` with side-by-side diffs.

---

## 4. Implementation Stages & Acceptance Criteria

- **Stage 1:** Clinical Data Foundation (Schema v13, Encounter repository, UUID/version migrations).
- **Stage 2:** API, Permissions & Clinical Audit (Encounter endpoints, RBAC, structured error enums, staff attribution).
- **Stage 3:** Durable Clinical Synchronization (Clinical outbox packaging, bundle push/pull, change log snapshots).
- **Stage 4:** Application Integration (Desktop encounter-to-chart workflow, timeline visualization).
- **Stage 5:** Multi-Workstation End-to-End Verification (10 end-to-end integration scenarios).
