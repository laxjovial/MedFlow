# Phase 3 — WS 3.3: Workstation Credential Hardening Audit Report

**Programme:** Phase 3 — Operational Readiness  
**Workstream:** WS 3.3 (Workstation Credential Hardening)  
**Baseline Commit:** `084c054`  
**Active Branch:** `feature/security-hardening-2026-10`  
**Protected Branch:** `main` (Verified clean and untouched)  
**Date:** November 2026  
**Auditor:** Antigravity / MedFlow Architecture & Security Review Team

---

## 1. Executive Summary & Audit Verdict

Workstream 3.3 transitions MedFlow workstation token management from transient memory storage into **secure, platform-aware operating system credential storage**. Following explicit architectural guidance, all ad-hoc local encryption schemes (including machine-ID-derived AES-GCM fallbacks) were eliminated in favor of native OS keyrings:
- **Linux:** Secret Service API via `SecretStorage` / D-Bus (GNOME Keyring / KWallet).
- **Windows:** Windows Credential Manager / DPAPI (`WinVaultKeyring`).
- **macOS:** Apple Keychain Services (`OS_X.Keyring`).
- **Fail-Closed Guarantee:** When no secure platform keyring is available (e.g. headless unconfigured environments), MedFlow fails closed with an actionable operational error, strictly forbidding plaintext configuration storage or downgraded security.

### Audit Verdict: **PASS**

All 18 mandated acceptance criteria, credential storage unit tests, lifecycle integration tests, and full regression verification have been completed with zero defects and zero regressions.

---

## 2. Mandatory Repository Preflight & Branch Isolation

| Check | Expected | Observed | Status |
| :--- | :--- | :--- | :--- |
| **Active Branch** | `feature/security-hardening-2026-10` | `feature/security-hardening-2026-10` | **PASS** |
| **Protected Branch `main`** | Untouched at commit `c12df0a` | Untouched at commit `c12df0a` | **PASS** |
| **Baseline Commit** | `084c054` | `084c054` | **PASS** |
| **Dependency Management** | `keyring>=24.0` in `pyproject.toml` | Declared & verified | **PASS** |

---

## 3. Architecture & Source-Level Findings

### 3.1 CredentialStore Abstraction (`app/services/credentials.py`)
- **Interface:** `CredentialStore` defines `store(service, account, secret)`, `get(service, account)`, `delete(service, account)`, and `has(service, account)`.
- **Implementations:**
  1. `KeyringCredentialStore`: Binds to the system's active OS keyring. Inspects backend class name; explicitly rejects `PlaintextKeyring`, `NullKeyring`, or `FailKeyring` with `CredentialBackendUnavailableError`.
  2. `MemoryCredentialStore`: Injectable in-memory credential vault for deterministic unit/integration testing with controllable read/write/delete failure flags.
- **Service & Account Namespacing:**
  - `DEFAULT_SERVICE_NAME = "medflow_sync"`
  - `account = f"{facility_name}:{device_id}"` (e.g. `independent_practice:workstation-01`). This ensures device tokens cannot collide across different facility databases or test environments sharing the same workstation OS login.

### 3.2 Pairing & Token Replacement Lifecycle (`app/controller.py`)
- **Initial Pairing (`pair_with_server()`):**
  1. Validates server response and token presence.
  2. Stores token in `CredentialStore` **first**. If secure persistence fails, `pair_with_server()` aborts with an `AuthenticationError`, leaving no half-configured state.
  3. Updates non-sensitive settings (`api_base_url`, `storage_mode = STORAGE_NETWORK`) and saves `config.json`.
  4. Dynamically instantiates `HttpSyncTransport` and wakes the background worker via `trigger_sync()`.
- **Failed Pairing Preserves Existing Token:**
  - If a pairing redemption fails (e.g. invalid pairing code or server error), the previously valid stored credential in `CredentialStore` and memory is preserved and not overwritten.
- **Token Replacement (Re-pairing):**
  - Overwrites the token in `CredentialStore` atomically.
  - `_ensure_sync_transport()` detects the token change (`self.sync_transport.token != self.sync_token`) and instantiates a new transport instance for subsequent cycles.

### 3.3 Startup & User Authentication Separation
- **Device Credential vs User Session:**
  - On `AppController.__init__()`, `_load_stored_device_credential()` queries `CredentialStore` and populates `self.sync_token`.
  - **Security Invariant Verified:** Loading the workstation device credential does **NOT** log in any user. `self.user` remains `None` and `self.actor` defaults to `"system"`. Interactive clinical actions (prescriptions, encounters, diagnoses) remain strictly blocked until a healthcare worker authenticates with their own credentials.

### 3.4 Logout vs Device Revocation Semantics
- **Logout (`AppController.logout()`):**
  - Ends the interactive clinical user session (`self.user = None`), cancels queue pollers, stops the active `SyncWorker`, and closes the database connection.
  - **Preserves Workstation Identity:** The workstation device credential remains safely stored in the OS keyring so that on the next application launch, authorized background synchronization and administrative sign-in can resume seamlessly.
- **Confirmed Device Revocation (`_on_device_revoked()`):**
  - Triggered only when the central server explicitly reports device revocation (`HTTP 403` with `"revoked"` in detail).
  - Ordinary permission errors (e.g. `HTTP 403` accessing an unassigned department) do **NOT** delete the credential.
  - On confirmed revocation, `_on_device_revoked()` purges the token from `CredentialStore`, clears `self.sync_token = None`, and nullifies `self.sync_transport`. Revoked workstations cannot resume synchronization merely by restarting the app.

---

## 4. Threat Model & Security Invariants

1. **Zero Plaintext Token at Rest:**
   - Verified that `config.json` contains no `token` or `sync_token` fields.
   - Database schemas contain no workstation bearer tokens.
2. **Zero PHI or Secret Leakage:**
   - Exception messages in `CredentialStore` log only error classes (e.g. `RuntimeError`, `KeyringError`), never secret token material.
   - `SyncEvent` and `SyncWorkerStatus` models contain only operational counters and error classifications.
3. **Protection Boundaries & Limitations:**
   - OS-level credential storage protects against cold-disk extraction and unprivileged local file reading.
   - It does not protect against a root/administrator attacker who compromises the active user's unlocked desktop session.

---

## 5. Verification Test Evidence

Targeted test execution:
`.venv/bin/pytest tests/test_credentials.py tests/test_credential_lifecycle.py -v`  
**Result:** **15 passed, 0 failures** in 0.96s.

Combined sync worker and credential test execution:
`.venv/bin/pytest tests/test_sync_worker.py tests/test_sync_worker_audit.py tests/test_credentials.py tests/test_credential_lifecycle.py`  
**Result:** **32 passed, 0 failures** in 4.01s.

Full repository test suite:
`.venv/bin/pytest`  
**Result:** **601 passed, 0 failures, 7 warnings** in 115.16s.

| Test Case | Description | Result |
| :--- | :--- | :--- |
| `test_memory_credential_store_crud` | Store, retrieve, replace, and delete operations | **PASS** |
| `test_credential_store_backend_failures` | Unavailability, read, write, and delete failures | **PASS** |
| `test_empty_secret_rejected` | Rejects empty secret strings | **PASS** |
| `test_keyring_credential_store_rejects_insecure_backends` | Rejects PlaintextKeyring, NullKeyring, FailKeyring | **PASS** |
| `test_real_keyring_integration_if_available` | Live OS SecretService validation | **PASS** |
| `test_credential_exceptions_never_echo_secret` | Asserts exceptions never leak secret token material | **PASS** |
| `test_startup_retrieves_stored_device_credential_without_user_auth` | Startup loads device token without user login | **PASS** |
| `test_pairing_persists_to_store_and_activates_transport` | Initial pairing persists to store and creates transport | **PASS** |
| `test_failed_pairing_preserves_existing_stored_credential` | Failed code redemption preserves valid existing token | **PASS** |
| `test_pairing_fails_closed_if_credential_store_write_fails` | Keyring write failure aborts pairing closed | **PASS** |
| `test_re_pairing_replaces_token_and_updates_transport` | Token replacement updates subsequent sync requests | **PASS** |
| `test_logout_preserves_device_credential_and_clears_user_session` | Logout clears user session while preserving device credential | **PASS** |
| `test_device_revocation_purges_stored_credential` | Confirmed revocation purges credential from keyring | **PASS** |
| `test_ordinary_403_does_not_purge_credential` | Scope 403 errors do not delete valid credentials | **PASS** |
| `test_no_plaintext_token_in_config_json` | Asserts zero bearer token presence in `config.json` | **PASS** |
| `test_network_recovery_resumes_synchronization` | Backoff recovery wakes sync on network return | **PASS** |

---

## 6. Conclusion & Next Steps

Workstream 3.3 is complete and verified. Workstation credentials are now safeguarded by platform-native OS secure storage without plaintext fallbacks.

**Progression Recommendation:**
Proceed to **Gate 3: WS 3.4 (Disaster Recovery Validation)** to simulate database restorations, verify cursor re-alignment, and test outbox deduplication across interrupted operations.
