# MedFlow — Product Integration & Clinical Workflow Audit

**Programme:** Transition from Operational Readiness to Product Integration  
**Repository:** `laxjovial/MedFlow`  
**Working Directory:** `/home/gamp/portfolio/MedFlow_v1/MedFlow`  
**Active Branch:** `feature/security-hardening-2026-10`  
**Protected Branch:** `main` (Verified clean and untouched at `c12df0a`)  
**Baseline Commit:** `084c054`  
**Date:** November 2026  
**Auditor:** Antigravity / MedFlow Architecture & Healthcare Systems Review Team  

---

## Executive Summary

Over Phases 2 through 3.3, MedFlow achieved foundational milestones: atomic optimistic concurrency on clinical records, durable removal cursors, crash-recoverable outboxes, authenticated HTTPS synchronization with retry and backoff, embedded desktop background synchronization (`SyncWorker`), and OS-backed credential storage (`KeyringCredentialStore`).

This audit halts infrastructure expansion to answer the defining product question:  
**Can MedFlow actually support the day-to-day clinical and administrative workflows expected of an operational healthcare clinic?**

### Key Audit Findings:
1. **Core Clinical Foundation is Mature:** The single-workstation core (patient registration, demographics, vital signs, diagnoses, active medications, allergies, lab results, clinical progress notes, and appointments) has working CustomTkinter UI views, FastAPI endpoints, validation, audit trails, and SQLite storage.
2. **The Synchronization Divide (Critical Gap):** The synchronization engine (`SyncEngine`, `sync_outbox`, `sync_change_log`) currently **only synchronizes the `patients` demographic table**. Clinical sub-records (`vitals`, `diagnoses`, `medications`, `allergies`, `lab_results`, `notes`, `appointments`, and `record_template_values`) are persisted locally on the workstation and in the server's local DB, but **are never queued into `sync_outbox` and never pushed/pulled across workstations**.
3. **WS 3.3 Security Invariant Verification (Resolved):**
   - The token issued by `POST /api/pairing/redeem` contains `{sub, username, role, device_id}`.
   - **Finding:** The server's synchronization endpoints (`/api/sync/push`, `/api/sync/pull`) enforce `_require_bound_sync_device()` and require `sync.manage`. However, because the token carries the user's role and user ID, if a nurse pairs a workstation and later logs out, the workstation's background synchronization continues using the nurse's token. 
   - **Remediation Requirement:** Server-issued pairing credentials must be partitioned into dedicated **device-role machine tokens** (`role="device"`) restricted strictly to synchronization endpoints, rather than dual-purpose user-session tokens.
4. **Missing Vertical Healthcare Modules:**
   - **Billing & Invoicing:** MISSING entirely (no tables, no services, no views).
   - **Pharmacy Dispensing & Inventory:** MISSING (medications are recorded on the patient chart, but there is no stock management or dispensing state machine).
   - **Specimen / Laboratory Orders:** PARTIAL (lab results can be recorded directly onto a chart, but there is no order entry, specimen accessioning, or release workflow).
   - **Consultation / Encounter State Machine:** PARTIAL (notes and vitals exist, but encounters have no explicit billing/clinical check-in/check-out lifecycle).

---

## 1. Architecture Map & Runtime Relationships

```mermaid
flowchart TD
    subgraph ClientLayer ["Client & Interface Layer"]
        CLI["app/cli.py (Admin CLI)"]
        DeskUI["app/ui/main_window.py (CustomTkinter UI)"]
        WebUI["app/server/web/ (HTML/JS Web Workspace)"]
    end

    subgraph ControllerLayer ["Application Coordination & State"]
        Ctrl["app/controller.py (AppController)"]
        Worker["app/services/sync_worker.py (SyncWorker Thread)"]
        Creds["app/services/credentials.py (KeyringCredentialStore)"]
    end

    subgraph ServiceLayer ["Domain Services & Business Logic"]
        PatientSvc["app/services/patients.py (PatientService)"]
        RecordsSvc["app/services/records.py (RecordsService)"]
        TemplateSvc["app/services/records.py (TemplateService)"]
        AuditSvc["app/services/audit_service.py (AuditService)"]
        OrgSvc["app/services/org.py (OrgService)"]
        SyncEng["app/services/sync.py (SyncEngine)"]
        Transport["app/services/transport.py (HttpSyncTransport)"]
    end

    subgraph ServerLayer ["Central Server API (FastAPI)"]
        APIServer["app/server/app.py (FastAPI Routes)"]
        SessionReg["app/server/session_registry.py (SessionRegistry)"]
        PairingReg["app/server/pairing.py (PairingRegistry)"]
    end

    subgraph StorageLayer ["Persistence Layer (SQLite WAL)"]
        Repo["app/storage/repositories.py (Repositories)"]
        DBEngine["app/storage/engine.py (Database Lock & Thread Local)"]
        SQLiteDB[(SQLite Database medflow.db)]
    end

    DeskUI --> Ctrl
    Ctrl --> PatientSvc
    Ctrl --> RecordsSvc
    Ctrl --> Worker
    Ctrl --> Creds
    Worker --> SyncEng
    SyncEng --> Transport
    Transport -->|HTTPS| APIServer
    APIServer --> SessionReg
    APIServer --> PairingReg
    APIServer --> Repo
    PatientSvc --> Repo
    RecordsSvc --> Repo
    Repo --> DBEngine --> SQLiteDB
```

---

## 2. Clinical & Administrative Feature Inventory

| Feature / Domain | Classification | UI View | API Endpoint | Persistence / Tables | Status & Evidence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Patient Registration & Identity** | **WORKING** | `PatientsView` (`app/ui/views/patients.py#L36`) | `POST /api/patients` | `patients` (`app/storage/schema.py#L103`) | Auto-generates patient IDs (`MF-000001`), validates phone/email, records audit events, full CRUD. |
| **Patient Clinical Chart** | **WORKING** | `PatientsView` (`_show_chart`, `L150-L240`) | `GET /api/patients/{id}/chart` | `vitals`, `diagnoses`, `medications`, `allergies`, `lab_results`, `notes` | Full multi-tab sub-record chart viewing and addition. Exportable to HTML/JSON. |
| **Custom Chart Fields** | **WORKING** | `PatientsView` (`L190-L250`) | `GET/PUT /api/patients/{id}/template` | `record_templates`, `record_template_values` | Dynamic facility-defined fields (text, number, choice) with validation and audit. |
| **Appointments & Scheduling** | **WORKING** | `AppointmentsView` (`app/ui/views/appointments.py#L12`) | `GET/POST /api/appointments` | `appointments` (`app/storage/schema.py#L294`) | Status transitions: `scheduled` $\rightarrow$ `checked_in` $\rightarrow$ `in_progress` $\rightarrow$ `completed` / `no_show`. Filter by Today/Upcoming. |
| **Staff & Department Scoping** | **WORKING** | `SettingsView` (`app/ui/views/settings.py#L68`) | `GET/POST /api/org/units`, `/api/org/users` | `units`, `users`, `patient_departments` | Multi-department hierarchical tree, role-based access control, departmental scoping for temporary staff. |
| **Audit Trails & Activity** | **WORKING** | `ActivityView` (`app/ui/views/activity.py#L12`) | Internal / direct query | `audit_events`, `patient_history` | Append-only clinical timeline and system audit logging (`AuditEvent`). |
| **Patient Demographic Sync** | **WORKING** | `SyncConflictPanel` (`app/ui/views/sync_conflicts.py#L20`) | `POST /api/sync/push`, `GET /api/sync/pull` | `sync_outbox`, `sync_state`, `sync_change_log`, `sync_conflicts` | Multi-workstation optimistic locking, outbox recovery, scope quarantine, reassignment. |
| **Clinical Chart Sync (Vitals, Notes, Rx)** | **DISCONNECTED** | None (Local only) | None | `vitals`, `diagnoses`, `medications`, `notes` (no sync triggers) | **Critical Gap:** `_record_outbox_entry` is only triggered on `patients` table changes. Clinical notes, vitals, and diagnoses entered on Workstation A never sync to Workstation B. |
| **Encounter & Consultation Lifecycle** | **PARTIAL** | Represented via Notes category | None | Embedded in `notes` (`category="progress"`) | No formal consultation object binding doctor, appointment, diagnosis, and billing charges together. |
| **Laboratory Order & Specimen Workflow** | **PARTIAL** | Chart Result Entry (`PatientsView#L178`) | `POST /api/patients/{id}/lab-results` | `lab_results` | Direct manual result entry works; however, order creation, specimen accessioning, and lab technician authorization queues are missing. |
| **Pharmacy Dispensing & Inventory** | **MISSING** | Medication Chart Entry (`PatientsView#L164`) | `POST /api/patients/{id}/medications` | `medications` | Records prescribed drug name/dose, but pharmacy dispensing, batch numbers, stock decrement, and inventory tracking do not exist. |
| **Billing, Invoicing & Payments** | **MISSING** | None | None | None | No fee schedules, invoices, payments, copays, or receipts exist anywhere in schema or UI. |

---

## 3. User Journey Audit: Traceability from Interface to SQLite

### Journey 1: Patient Registration and Intake (Complete & Working)
1. **User Action:** Staff opens Patients view, clicks `＋ New patient`, enters demographics (Name, Sex, Age, DOB, Phone, Origin Department).
2. **UI Handler:** `PatientsView._submit_new()` (`app/ui/views/patients.py#L380`).
3. **Controller / Service:** `app.patients.create()` (`app/services/patients.py#L60-L80`).
4. **Database Operation:** `SqlitePatientRepository.insert()` allocates sequential patient number (`MF-000042`), inserts row into `patients`, inserts department membership into `patient_departments`, and emits `sync_outbox` pending record.
5. **Audit Trail:** `AuditService.record()` writes `AuditEvent(action="create", entity_type="patient")`.
6. **Result:** Form closes, patient appears in master list, demographic update queues for background sync.

### Journey 2: Clinical Consultation Recording (Partial & Local Only)
1. **User Action:** Clinician selects patient, enters Vitals (BP 120/80, HR 72), adds a Diagnosis ("Essential Hypertension", ICD I10), adds a Medication ("Amlodipine 5mg daily"), and records a Progress Note.
2. **UI Handler:** `PatientsView._chart_section` `＋` button launches `FormDialog` (`app/ui/views/patients.py#L320-L360`).
3. **Controller / Service:** Invokes `app.records.add_vitals()`, `add_diagnosis()`, `add_medication()`, and `add_note()` (`app/services/records.py#L75-L245`).
4. **Database Operation:** Inserts into `vitals`, `diagnoses`, `medications`, and `notes`. Updates `patients.updated_at`.
5. **Synchronization Breakpoint:** **No outbox trigger fires for clinical sub-records.** The changes are written to the workstation's local SQLite database, but Workstation B receives none of these clinical details during sync.

### Journey 3: Appointment Booking & Triage (Complete on Local Desktop)
1. **User Action:** Receptionist navigates to Appointments view, clicks `＋ Schedule`, selects patient number, appointment date/time, provider, and reason.
2. **UI Handler:** `AppointmentsView._submit()` (`app/ui/views/appointments.py#L112-L119`).
3. **Controller / Service:** `app.records.schedule_appointment()` (`app/services/records.py#L254-L285`).
4. **Database Operation:** Inserts into `appointments` with `status="scheduled"`.
5. **State Progression:** Clinician clicks `→ checked_in` $\rightarrow$ `→ in_progress` $\rightarrow$ `→ completed`.
6. **Persistence:** Appointments persist cleanly across restarts; audit timeline records status transitions.

---

## 4. UI/UX Assessment (CustomTkinter Desktop Interface)

1. **Information Hierarchy & Visual Density:**
   - **Strengths:** Clean CustomTkinter palette, consistent modern typography, clear left sidebar navigation with badge counts.
   - **Weakness:** The patient chart view in `app/ui/views/patients.py` displays sub-sections (Allergies, Diagnoses, Medications, Vitals, Labs, Notes) stacked in a single vertical scroll frame. On workstations with 1080p monitors, this requires extensive scrolling.
   - **Recommendation:** Implement tabbed or segmented sub-navigation within the patient chart (`Overview | Clinical Notes | Medications & Allergies | Vitals & Labs | History`).
2. **Patient Search & Context Continuity:**
   - Currently, selecting an appointment in `AppointmentsView` does not provide a direct one-click link to open that patient's clinical chart in `PatientsView`. The user must copy the patient number, navigate to Patients, and paste it into the search box.
   - **Recommendation:** Add a `View Chart` button on appointment cards that calls `self.app.show_view("patients", patient_number=...)`.
3. **Form Validation Feedback:**
   - Forms in `app/ui/components.py:FormDialog` show error text in red beneath the form. However, keyboard navigation (Tab/Shift-Tab) across fields is inconsistent in CustomTkinter on Linux.

---

## 5. Multi-Workstation & Synchronization Assessment

### 5.1 The Single-Entity Synchronization Bottleneck
While `SyncEngine` has comprehensive conflict resolution, quarantine isolation, and optimistic concurrency, **its schema only synchronizes the `patients` table**:
- `sync_outbox` has foreign key: `patient_id REFERENCES patients(patient_id)`.
- `sync_change_log` tracks `patient_id`.
- `sync_scope_events` tracks patient removals.

If Clinic Workstation 1 records vital signs or a diagnosis for Patient `MF-000010`, and Clinic Workstation 2 is in another room:
- Patient demographics (name, phone, address, baseline BP/HR) will sync.
- The vital signs row, medication row, diagnosis row, and clinical notes row **remain stranded on Workstation 1**.

### 5.2 Specific WS 3.3 Security Verification Findings
You raised an essential question regarding the workstation token issued by `POST /api/pairing/redeem`:
> *"The issued bearer token contains `{sub: user.user_id, username, role, device_id}`. Does the server treat this token as a device-only synchronization credential or continue to authorize requests using the original user's identity and role?"*

**Source-Level Audit Findings (`app/server/app.py` & `app/server/deps.py`):**
1. In `app/server/app.py#L573-L576`, `pairing_redeem` mints the desktop token embedding the pairing user's `sub`, `username`, and `role`.
2. In `app/server/deps.py#L23-L84` (`current_user`), the server inspects the token. Because `sub` is the user ID of the staff member who paired the device (e.g. an Administrator), any API request that passes this bearer token (including patient updates, user administration, or unit management) will resolve to that Administrator's account if passed outside sync!
3. On the sync endpoints (`/api/sync/push` and `/api/sync/pull`), `_require_bound_sync_device()` enforces `user.get("client_type") == "desktop"` and checks `devices.revoked_at IS NULL`.
4. **Security Risk:** If the stored workstation credential is ever leaked from the desktop, it acts as a permanent bearer token for the administrator who paired it, rather than being restricted strictly to workstation synchronization operations.
5. **Confirmed Revocation Detection:** `SyncWorker` currently inspects `HTTP 403` and matches `"revoked"` in `exc.detail.lower()`. This is brittle. The server should return a structured machine-readable error payload: `{"error_code": "DEVICE_REVOKED", "detail": "..."}`.

---

## 6. Recommended First Implementation Milestone

To escape the "endless half-distance infrastructure trap" and deliver a complete, usable, end-to-end clinical workflow, we recommend:

### Milestone: **The Clinical Encounter & Multi-Workstation Chart Synchronizer**

Instead of building billing or pharmacy from scratch before existing clinical notes can even synchronize across clinic rooms, complete the **Patient Registration $\rightarrow$ Appointment Check-In $\rightarrow$ Clinical Encounter $\rightarrow$ Synchronized Chart** vertical slice.

#### 1. Scope & Capabilities Delivered:
- **Cross-Workstation Clinical Chart Synchronization:**
  - Extend the synchronization payload to package the patient's clinical chart (`vitals`, `diagnoses`, `medications`, `allergies`, `notes`) alongside the patient demographic record in `sync_outbox`.
  - When Workstation 1 enters vital signs and a clinical note, Workstation 2 pulls and displays them on the patient's chart.
- **Formal Clinical Encounter Workflow:**
  - Connect `appointments` to an `encounter` lifecycle (`Waiting` $\rightarrow$ `In Consultation` $\rightarrow$ `Signed & Completed`).
  - One-click navigation from appointment card to open the patient's chart.
  - Progress notes automatically associate with the active encounter and signed provider.
- **Device-Scoped Machine Token Security:**
  - Update `POST /api/pairing/redeem` to issue a dedicated workstation token with `role="workstation"` and `sub=0`, restricted strictly to `/api/sync/*` and status endpoints.
  - Return structured error code `DEVICE_REVOKED` on revocation.

---

## 7. Next Steps & Action Plan

1. **Review and approve this Product Integration Audit.**
2. **Authorize the "Clinical Encounter & Multi-Workstation Chart Synchronizer" vertical milestone** as the next implementation step.
3. Keep the branch strictly on `feature/security-hardening-2026-10`. Do not modify `main`.
