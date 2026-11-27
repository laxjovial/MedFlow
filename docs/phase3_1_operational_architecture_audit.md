# Phase 3.1: Operational Architecture Audit — MedFlow Desktop & Server Synchronization

**Target Branch:** `feature/security-hardening-2026-10`  
**Base Commit:** `084c054`  
**Date:** November 2026  
**Auditor:** Antigravity / MedFlow Architecture & Security Review Team

---

## Executive Summary

Phase 2.6 brought MedFlow to a robust data-consistency milestone: optimistic concurrency locks on clinical patient records, atomic server-side conflict detection and resolution, transactional scope quarantine and escalation, durable removal cursors, outbox integrity across hard patient deletions (`ON DELETE RESTRICT`), and multi-workstation convergence across real HTTP transports and separate SQLite databases.

Phase 3 transitions MedFlow from an algorithmic and transactional synchronization engine into an **operationally resilient, enterprise-ready clinical desktop and server deployment**. This document presents the **Step 3.1 Operational Architecture Audit**, evaluating the existing production code across six core operational pillars:
1. Desktop Application Lifecycle & Process Boundary
2. Background Synchronization Execution & Recovery
3. Workstation Onboarding, Device Binding & Credential Security
4. Backup, Restore, WAL Preservation & Disaster Recovery
5. Monitoring, Telemetry, Auditing & Operational Diagnostics
6. Deployment Topology, Network Resilience & High-Availability Boundaries

The audit details concrete source-level findings, confirmed architectural boundaries versus operational risks, a minimal implementation roadmap, and recommended automated acceptance test specifications.

---

## 1. Desktop Application Lifecycle & Process Boundary

### 1.1 Existing Architecture
- **Bootstrap Sequence (`app/main.py#L32-L130`):**
  1. `AppSettings.load()` loads local configuration.
  2. `configure_logging()` sets up rotating file and console handlers (`app/core/logging.py#L44-L105`).
  3. `ApplicationContainer.create()` boots the application container (`app/container.py#L36-L84`), opening the SQLite database connection via `Database(settings.database_path)` (`app/repositories/sqlite/connection.py`).
  4. Database migrations run automatically on startup via `DatabaseMigrations(database).run()` (`app/repositories/sqlite/migrations.py`).
  5. Default admin seed is executed via `SeedService.seed_if_empty()`.
  6. `MedFlowApp(container)` initializes the CustomTkinter root window shell (`app/ui/app.py#L35-L95`).
- **Shutdown Handling (`app/main.py#L125-L130`, `app/ui/app.py#L122-L130`):**
  - Tkinter `WM_DELETE_WINDOW` calls `MedFlowApp._on_close()`.
  - `_on_close()` invokes `self._container.close()`, which closes the SQLite connection (`database.close()`).
  - `app/main.py` wraps the execution loop in `try ... finally: container.close()`.

### 1.2 Threading & Connection Model
- **SQLite Concurrency Model (`app/storage/engine.py#L40-L100` vs `app/repositories/sqlite/connection.py`):**
  - The repository features two connection wrappers:
    1. `app/storage/engine.py:Database`: Uses `threading.local()` for connection caching per thread and a process-wide re-entrant write lock (`threading.RLock()`), with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, and `PRAGMA busy_timeout=5000`.
    2. `app/repositories/sqlite/connection.py:Database`: A single-connection holder designed primarily for UI single-threaded access.
  - *Finding:* A long-lived background synchronization worker running inside the desktop process cannot safely share `app/repositories/sqlite/connection.py` across threads without violating SQLite thread boundaries or blocking the CustomTkinter UI thread. The worker must use `app/storage/engine.py` (or thread-local connections) to guarantee independent cursors and lock serialization.

### 1.3 Unhandled Exceptions & Crash Containment
- In `app/main.py`, unhandled exceptions in the main thread log via `sys.excepthook` or standard Python tracebacks.
- Unhandled worker thread exceptions terminate the worker thread silently if not caught in a top-level run loop.
- **Risk:** If a background sync thread encounters a database timeout, malformed HTTP payload, or SSL validation error, unhandled thread death leaves the UI unaware, stalling synchronization indefinitely until desktop reboot.

---

## 2. Background Synchronization Execution & Recovery

### 2.1 Current State of Synchronization Execution
- In the existing codebase, `SyncEngine` (`app/services/sync.py`) and `HttpSyncTransport` (`app/services/transport.py`) are triggered manually from Settings or test suites. There is **no persistent background synchronization loop or scheduler** running in `MedFlowApp`.
- Synchronization in `app/ui/views/settings.py` and `app/ui/views/sync_conflicts.py` is invoked ad-hoc on user button clicks or tab activations.

### 2.2 Operational Requirements for Embedded Background Sync
To avoid adding external system daemons or complex IPC processes, the desktop application itself can manage the synchronization worker thread, subject to rigorous lifecycle invariants:

```mermaid
flowchart TD
    Start([Desktop App Starts]) --> InitWorker[Spawn SyncWorker Thread]
    InitWorker --> Sleep[Wait Interval / Wake Event]
    Sleep --> CheckLock{Is Sync Lock Free?}
    CheckLock -- No (In-Flight) --> Sleep
    CheckLock -- Yes --> CheckNet{Is Network Available?}
    CheckNet -- No --> Backoff[Exponential Backoff]
    Backoff --> Sleep
    CheckNet -- Yes --> PullStep[1. Pull Revisions & Scope Removals]
    PullStep --> CheckQuarantine{Scope Conflicts?}
    CheckQuarantine -- Yes --> AlertUI[Notify UI / Emit Event]
    CheckQuarantine -- No --> PushStep[2. Push Pending Outbox Changes]
    PushStep --> Ack[3. Process Acknowledgements & Cursors]
    Ack --> UpdateStatus[Update Sync Status Watermark]
    UpdateStatus --> Sleep
    AlertUI --> PushStep
```

### 2.3 Key Operational Hazards & Mitigations
1. **Overlapping Sync Invocations:**
   - *Hazard:* A periodic timer fires while a slow network push/pull is still streaming.
   - *Mitigation:* A non-blocking `threading.Lock` (`acquire(blocking=False)`) prevents overlapping cycles. If already locked, the tick drops safely.
2. **Exponential Backoff with Jitter:**
   - *Hazard:* A clinic with 20 workstations recovering from internet outage hammers the central API simultaneously (thundering herd).
   - *Mitigation:* Bounded exponential backoff ($T_{\text{base}} = 5\text{s}$, $T_{\text{max}} = 300\text{s}$) with full random jitter ($\text{delay} = \text{random}(0, \min(T_{\text{max}}, T_{\text{base}} \times 2^{\text{attempt}}))$).
3. **Graceful Cancellation on Desktop Shutdown:**
   - *Hazard:* Desktop user closes the application while a sync batch is mid-commit.
   - *Mitigation:* `SyncWorker` must listen to a `threading.Event()` shutdown flag and timeout HTTP calls gracefully. Database transactions in `SyncEngine` are already atomic per batch.
4. **Network State Awareness:**
   - *Hazard:* Infinite tight-loop logging when network interface is down.
   - *Mitigation:* Backoff dampens logs; logs transition to debug level after repeated connection timeouts (`NetworkOfflineError`).

---

## 3. Workstation Onboarding, Device Binding & Credential Security

### 3.1 Pairing Protocol Architecture
- **Web-to-Desktop Pairing (`app/server/pairing.py#L20-L96` & `app/server/app.py#L490-L580`):**
  1. Authorized clinical administrator logs into MedFlow Web and requests pairing code via `POST /api/pairing/code`.
  2. Server generates an 8-character human-friendly code (`CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"`), stored in-memory in `PairingRegistry` with a 10-minute TTL.
  3. Administrator enters code on the desktop workstation.
  4. Desktop calls `POST /api/pairing/redeem` supplying `code` and `device_id` (`app/server/app.py#L528-L580`).
  5. Server validates code, registers or updates workstation in `devices`, invalidates existing desktop sessions for that `device_id` (`SessionRegistry.revoke_device()`), and mints a cryptographically signed HMAC token bound to `device_id`.

### 3.2 Security Audit Findings
1. **Workstation Revocation & Scope Validation:**
   - Server-side synchronization endpoints (`/api/sync/push` and `/api/sync/pull` in `app/server/app.py#L1582-L1865`) strictly enforce:
     - Workstation authentication token must contain `device_id`.
     - `device_id` in token must match payload/header `device_id`.
     - `devices.revoked_at IS NULL`.
     - Workstation must have an assigned department (`unit_id IS NOT NULL`).
     - Session JTI must be active in `SessionRegistry` (`app/server/session_registry.py`).
   - *Verdict:* Strong defense-in-depth against impersonation and orphaned workstations.
2. **Workstation Credential Storage at Rest (Critical Gap):**
   - *Finding:* Currently, desktop session tokens and server endpoints are stored in memory or in plain JSON/SQLite settings (`app/config/settings.py`).
   - *Risk:* Anyone with local operating system access to the workstation filesystem can extract the bearer token.
   - *Recommendation:* Introduce OS-level secret storage (Linux SecretService/Keyring, Windows DPAPI / Credential Manager, macOS Keychain) or database-level token encryption using a local machine-bound salt.
3. **Certificate Pinning & Loopback Boundary:**
   - In `app/services/transport.py#L76-L105`, TLS certificate verification is enforced (`verify=True`).
   - Loopback HTTP bypass is strictly confined to `127.0.0.1` and `::1` for development/testing, rejecting non-loopback cleartext HTTP.
   - *Production Requirement:* When deploying over clinic LAN or WAN, custom enterprise Root CA bundles must be configurable via settings (`ca_bundle_path`).

---

## 4. Backup, Restore, WAL Preservation & Disaster Recovery

### 4.1 Backup Implementation Analysis (`app/services/backup.py` and `app/services/backup_service.py`)
MedFlow implements two backup services:
1. `app/services/backup.py`: Lightweight file-based backup using `sqlite3.connect().backup()`.
2. `app/services/backup_service.py`: Enterprise-grade backup service with:
   - Online snapshot via SQLite Backup API (non-blocking in WAL mode).
   - Atomic pre-restore safety snapshots (`label="pre-restore"`).
   - Snapshot integrity validation before deployment (`PRAGMA integrity_check`).
   - Atomic replacement via staging temporary files in the same directory (`NamedTemporaryFile` + `replace()`).
   - Automatic cleanup of stale journal files (`medflow.db-wal`, `medflow.db-shm`).

### 4.2 Disaster Recovery Hazards & Invariants

```mermaid
sequenceDiagram
    autonumber
    actor Admin as Clinical Admin
    participant BS as BackupService
    participant Disk as File System
    participant DB as SQLite DB
    participant Sync as SyncEngine

    Admin->>BS: Request Restore(backup_path)
    BS->>Disk: PRAGMA integrity_check on backup
    alt Backup Corrupt
        BS-->>Admin: Abort Restore (BackupError)
    else Backup Valid
        BS->>BS: create_backup(label="pre-restore")
        BS->>DB: Close active database connections
        BS->>Disk: Copy backup to temp file on same filesystem
        BS->>Disk: Atomic replace(destination)
        BS->>Disk: Unlink stale -wal and -shm files
        BS-->>Admin: Require Application Restart
    end
    Note over Admin,Sync: On Restart: Sync Cursor & Outbox Hazards
    Admin->>Sync: Startup Background Sync
    Sync->>DB: Query sync_state cursors & pending outbox
    Sync->>Sync: Re-pull server revisions & Deduplicate push
```

### 4.3 Detailed Disaster Recovery Hazards
1. **Rewound Sync Cursors (Restoring an Older Backup):**
   - *Hazard:* A workstation restores a 3-day-old backup. The local `sync_state` cursor reverts from revision 500 back to 350.
   - *Analysis:*
     - On the next pull, the workstation requests `since=350`.
     - The server returns revisions 351–500.
     - `SyncEngine.apply_incoming_change()` receives these revisions. If the local record has no pending outbox edits, optimistic concurrency applies the forward updates idempotently. If local edits exist, conflict detection flags them.
     - *Scope Removal Cursors:* Restoring an older removal cursor `removal_since=350` replays removals; `_apply_patient_removal` handles missing records gracefully without corruption.
2. **Restored Outbox Replay (Duplicate Pushes):**
   - *Hazard:* An old backup contains pending outbox entries that were already pushed and acknowledged on the server prior to the disaster.
   - *Mitigation:* The central server's `sync_batches` table (`app/server/app.py#L1626-L1665`) stores `(device_id, batch_id, payload_hash)`. If a restored workstation replays the same batch, the server recognizes the `batch_id`, validates `payload_hash`, and returns the cached idempotent success response without creating duplicate database mutations.
   - If the restored workstation had unacknowledged entries with new change IDs, the server's optimistic concurrency check (`rev != incoming_rev - 1`) safely detects whether the server has moved ahead, triggering ordinary conflict resolution rather than data corruption.
3. **Database Connection Stashing across Restores:**
   - *Hazard:* Attempting to restore a database while live UI or background sync connections remain open causes Windows file locking errors (`Access Denied`) or SQLite `busy` locks on POSIX.
   - *Mitigation:* `BackupService.restore_backup()` properly mandates immediate process exit or restart, closing the container and refusing in-process query execution until restarted.

---

## 5. Monitoring, Telemetry, Auditing & Operational Diagnostics

### 5.1 Audit Trail Separation
- MedFlow maintains an explicit architectural boundary between developer logs and clinical audit trails (`app/core/logging.py#L1-L12`):
  1. **Developer Logs (`app/core/logging.py`):** Rotating file logs (`medflow.log`) capturing operational exceptions, HTTP transport status codes, and engine timings. Formatted strictly without PHI.
  2. **Clinical Audit Trail (`app/domain/audit.py`, `app/services/audit_service.py`):** Durable, tamper-evident records stored in SQLite `audit_events`. Records user identity, device ID, action (CREATE, UPDATE, DELETE, REASSIGN, QUARANTINE, BACKUP, RESTORE), timestamp, and entity references.

### 5.2 Server Health & Telemetry Endpoints
- Current Server Endpoints (`app/server/app.py#L1881-L1896`):
  - `GET /api/health`: Public liveness endpoint returning `{"ok": True}` without exposing facility or patient metadata.
  - `GET /api/system/metrics`: Authenticated metrics endpoint requiring `reports.view` permission, reporting patient count and facility name.
- **Operational Telemetry Gaps:**
  - *No sync queue depth metrics:* The server does not expose device synchronization status (e.g., last sync timestamp per device, outbox lag, unresolved conflict counts across workstations).
  - *No workstation diagnostic ping:* When a clinic administrator investigates a workstation that is not syncing, there is currently no server-side or desktop status reporting whether the device is authenticated, quarantined, or failing network handshakes.

### 5.3 Diagnostic Visibility Without PHI Exposure
To maintain HIPAA and GDPR compliance, all operational diagnostic feeds must adhere to strict data-sanitization invariants:
- **Never Log or Export:** Patient names, dates of birth, National IDs / NHS numbers, phone numbers, addresses, clinical diagnosis notes, or raw JSON change payloads.
- **Permissible Telemetry:** `device_id`, workstation label, assigned `unit_id`, sync direction (`push`/`pull`), batch size (record count), latency (milliseconds), sync cursor numbers (`revision_id`), HTTP status codes, error classifications (`NetworkOffline`, `AuthExpired`, `ConcurrencyConflict`), and conflict IDs.

---

## 6. Deployment Assumptions, Network Topology & HA Boundaries

### 6.1 Supported Deployment Topologies

```
┌────────────────────────────────────────────────────────┐
│           Primary Clinic Central Server                │
│  FastAPI + SQLite (WAL Mode) + Auth & Sync Endpoints   │
└───────────────────────────┬────────────────────────────┘
                            │ HTTPS (TLS 1.3)
         ┌──────────────────┼──────────────────┐
         │                  │                  │
         ▼                  ▼                  ▼
┌─────────────────┐┌─────────────────┐┌─────────────────┐
│ Desktop WS #1   ││ Desktop WS #2   ││ Desktop WS #3   │
│ Unit: Emergency ││ Unit: Pediatrics││ Unit: General   │
│ Local SQLite    ││ Local SQLite    ││ Local SQLite    │
└─────────────────┘└─────────────────┘└─────────────────┘
```

1. **Topology A: Single Clinic Local Area Network (Primary Target)**
   - Single central server deployed on the clinic premises (or clinic private cloud).
   - Workstations communicate over encrypted HTTPS LAN.
   - Workstations operate offline seamlessly; changes queue in local `sync_outbox`.
   - On network reconnection, synchronization engine converges automatically.
2. **Topology B: Multi-Server / Clustered Deployments (Boundary & Limitation)**
   - *Critical Architecture Fact:* MedFlow uses SQLite in WAL mode with local file locks as its storage engine.
   - *Limitation:* Running multiple active central API server instances against a shared network filesystem (NFS / SMB / CIFS) is **strictly unsupported**. SQLite file locking over NFS is notorious for silent corruption and broken POSIX byte-range locks.
   - *High-Availability (HA) Boundary:* Central server failover must be **Active-Passive** (warm standby with WAL replication or disk snapshot mirroring), never Active-Active, unless MedFlow's storage layer is ported to a client-server RDBMS (e.g. PostgreSQL).

### 6.2 Network Resilience & Intermittent Connectivity
- **Graceful Degradation:** The desktop workstation is fully decoupled from central server uptime for primary clinical operations:
  - Patient lookup, triage, clinical encounter recording, and history views operate directly against the workstation's local SQLite database.
  - New records generate local outbox triggers immediately.
  - Outbox status flags (`pending`, `synced`, `quarantined`) track dispatch state without blocking the clinical clinician.
- **Server Restart Resilience:**
  - If the central server restarts mid-sync:
    - The workstation's HTTP request fails with a connection error or 502/503.
    - Transaction boundaries in `SyncEngine` rollback uncommitted batches.
    - Cursors and outbox records remain untouched until server returns valid 200 responses.
- **Application Upgrade & Migration Safety:**
  - Migrations are versioned sequentially in `app/storage/migrations.py`.
  - On desktop and server boot, migrations run before request handling starts.
  - Backward compatibility invariant: When introducing schema migrations, new columns must be nullable or have sensible defaults so workstations on revision $V$ can continue synchronizing with server on $V+1$ during staged rollout.

---

## 7. Minimal Implementation Roadmap (Phase 3 Workstreams)

To operationalize the findings of this audit without over-engineering, the following four minimal workstreams are recommended:

| Workstream | Focus Area | Minimal Deliverables | Target Milestone |
| :--- | :--- | :--- | :--- |
| **WS 3.2** | **Desktop Background Sync Worker** | Embedded background thread in `MedFlowApp` with non-blocking execution lock, exponential backoff with jitter, offline detection, and status event emitter. | Step 3.2 |
| **WS 3.3** | **Credential Storage & Pairing Hardening** | Workstation token persistence using local OS credential abstraction / secure storage; re-pairing and token refresh workflow. | Step 3.3 |
| **WS 3.4** | **Disaster Recovery & Backup Hardening** | Automated sync state validation post-restore; verification tools for cursor and outbox alignment; backup retention pruning. | Step 3.4 |
| **WS 3.5** | **Operational Diagnostics & Telemetry** | Server-side device sync status API (`/api/sync/status`); workstation telemetry without PHI; audit export tooling. | Step 3.5 |

---

## 8. Recommended Acceptance Tests

Each proposed workstream should be validated against concrete automated acceptance tests:

### 8.1 Workstream 3.2: Background Synchronization Worker
- `test_background_sync_worker_periodic_execution`: Verify that worker triggers sync at configured intervals when network is reachable.
- `test_background_sync_worker_prevents_overlap`: Simulate a slow 10-second sync batch; assert subsequent timer ticks do not spawn concurrent sync routines.
- `test_background_sync_worker_exponential_backoff`: Mock repeated HTTP 503 / connection drops; assert backoff intervals increase exponentially with jitter up to the configured cap.
- `test_background_sync_worker_graceful_shutdown`: Trigger application close during an active sync wait; assert worker joins within 1 second without orphan threads.

### 8.2 Workstream 3.3: Credential Storage & Workstation Binding
- `test_workstation_token_persistence_and_reload`: Verify workstation token survives desktop application restart and re-authenticates successfully.
- `test_revoked_workstation_clears_local_session`: When server revokes workstation, verify desktop worker catches 401/403, transitions to "Pairing Required" state, and suppresses outbox push.
- `test_device_re_pairing_preserves_unpushed_outbox`: Verify re-pairing an expired workstation retains local unpushed clinical records and resumes synchronization.

### 8.3 Workstream 3.4: Disaster Recovery & Restore Invariants
- `test_restore_older_backup_replays_cleanly`: Restore a 3-day old backup with lower cursors; verify pull resumes from restored cursor and reaches convergence without duplicate records.
- `test_restore_with_replayed_outbox_idempotence`: Verify server deduplicates re-pushed batches via `sync_batches` payload hash checks.
- `test_restore_fails_fast_on_corrupt_database`: Assert `restore_backup()` detects checksum corruption via `PRAGMA integrity_check` and leaves live database untouched.

### 8.4 Workstream 3.5: Diagnostics & PHI-Free Telemetry
- `test_sync_status_endpoint_reports_device_progress`: Verify server status endpoint reports last sync timestamp, cursor position, and pending conflicts for an authorized workstation.
- `test_telemetry_payload_contains_no_phi`: Assert log streams and status payloads contain zero patient demographic fields, national IDs, or clinical text.

---

## 9. Conclusion

MedFlow's synchronization architecture possesses sound algorithmic foundations: atomic outbox transitions, optimistic concurrency controls, quarantine isolation, and durable removal cursors. 

By implementing an **embedded desktop background sync worker** (WS 3.2) alongside **secure credential persistence** (WS 3.3) and **PHI-safe operational telemetry** (WS 3.5), MedFlow can achieve complete operational maturity without the architectural bloat of external daemon processes or complex distributed message brokers.
