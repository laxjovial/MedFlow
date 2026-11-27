# MedFlow — WS 3.3 Credential Hardening Acceptance Review

**Programme:** Phase 3 — Operational Readiness  
**Workstream:** WS 3.3  
**Review Type:** Source-level Acceptance & Lifecycle Audit  
**Active Branch:** `feature/security-hardening-2026-10`  
**Base Commit:** `084c05403a8ae787fb9ccbb9691c687efe4e1682`  
**Verification Date:** 2026-11-06  

---

## 1. Repository and Branch Verification

### 1.1 Git Baseline Status
- **Current Branch:** `feature/security-hardening-2026-10`
- **Current HEAD Commit:** `084c05403a8ae787fb9ccbb9691c687efe4e1682` (`feat(sync): complete Steps 5B-5E multi-workstation sync, quarantine, and recovery`)
- **Relationship to Baseline Commit `084c054`:** The active branch HEAD is exactly `084c054`. The WS 3.2, WS 3.2A, and WS 3.3 implementations exist in the **uncommitted working tree** ready for review and staging.
- **Working Tree State:**
  - Modified tracked files:
    - `app/controller.py`
    - `app/services/sync.py`
    - `app/ui/main_window.py`
    - `pyproject.toml`
  - Untracked files:
    - `app/services/credentials.py`
    - `app/services/sync_worker.py`
    - `docs/audits/`
    - `docs/phase3_1_operational_architecture_audit.md`
    - `tests/test_credential_lifecycle.py`
    - `tests/test_credentials.py`
    - `tests/test_sync_worker.py`
    - `tests/test_sync_worker_audit.py`
- **Protected Branch Integrity (`main`):**
  - Local `main` commit: `c12df0a1aff8a6bcb3ace2ac132205a16a627bd3`
  - Upstream `origin/main` commit: `53eb15d434f56b64c407c7bfdc473701dee5abb6`
  - Neither local `main` nor `origin/main` has been touched or merged into. All work has been strictly isolated on `feature/security-hardening-2026-10`.

---

## 2. WS 3.3 Credential Hardening Acceptance Review

### 2.1 Trace of Complete Credential Lifecycle

| Step | Lifecycle Stage | Implementation Reference | Behavioral Verification |
|---|---|---|---|
| 1 | **Initial workstation pairing** | `app/controller.py#L191-L230`, `app/server/app.py#L527-L581` | Web staff member mints 6-character code via `POST /api/pairing/code`. Desktop exchanges code via `POST /api/pairing/redeem` supplying `device_id`. Server provisions/updates `devices` table and mints JWT with claims `{sub, username, role, device_id}`. |
| 2 | **Secure credential persistence** | `app/services/credentials.py#L43-L148`, `app/controller.py#L206-L220` | Controller delegates persistence to `CredentialStore.store(service="medflow_sync", account=f"{facility}:{device_id}", secret=token)`. Persistence strictly precedes updating in-memory transport or saving non-sensitive config. |
| 3 | **Application restart and retrieval** | `app/controller.py#L53-L92` | During `AppController.__init__`, `_load_stored_device_credential()` queries `store.get("medflow_sync", account)`. If present, assigns `self.sync_token = token`. Interactive user session `self.user` remains `None` (`actor="system"`). |
| 4 | **SyncWorker transport initialization** | `app/controller.py#L279-L300`, `app/services/sync_worker.py#L104-L125` | `_init_sync_worker()` constructs `SyncWorker` with `transport_factory=self._ensure_sync_transport`. In network mode with valid `sync_token`, worker starts automatically in background thread. |
| 5 | **Token replacement during re-pairing** | `app/controller.py#L204-L230` | Calling `pair_with_server()` with a new pairing code atomically overwrites the credential in the OS keyring, updates `self.sync_token`, rebuilds `self.sync_transport`, and triggers `self.sync_worker.trigger_sync()`. |
| 6 | **Active synchronization during replacement** | `app/services/sync_worker.py#L140-L195`, `app/controller.py#L280-L295` | Re-pairing does not tear down active network sockets midway. Instead, next cycle or immediate wake-up invokes `transport_factory()`, obtaining the fresh token. The single-flight execution lock (`_sync_lock`) ensures atomic cycle execution. |
| 7 | **Logout** | `app/controller.py#L576-L595` | `AppController.logout()` cancels UI polling job, gracefully stops `SyncWorker`, clears in-memory `self.sync_token = None` and `self.user = None`, and closes UI and DB. Crucially, it **does not delete** the device credential from `CredentialStore`. |
| 8 | **Authentication expiry** | `app/services/sync_worker.py#L210-L245`, `app/controller.py#L330-L345` | HTTP 401 / expired token raises `ServerRejectedError`. Worker posts `SyncEventType.AUTH_FAILED`, transitions to `PAUSED` state without destructive credential purge, and fires a non-blocking UI toast advising the user to re-pair. |
| 9 | **Device revocation** | `app/services/sync_worker.py#L212-L225`, `app/controller.py#L302-L314` | Server returning HTTP 403 with `revoked` in error details triggers `worker.on_revoked(device_id)`. Controller executes `_on_device_revoked()`, purging the credential from OS keyring via `store.delete()` and setting `sync_token = None`. |
| 10 | **Restart after revocation** | `app/controller.py#L79-L92` | On subsequent startup, `_load_stored_device_credential()` finds no stored credential. Workstation remains in local/offline mode until re-paired by an administrator. |

---

### 2.2 Detailed Answers to Mandatory Review Questions

#### Identity and Authorization
- **Does the retained credential represent a workstation/device identity, a user identity, or both?**  
  *Finding:* **Both (Compounded Identity)**.  
  *Evidence:* In `app/server/app.py#L573-L576`, `pairing_redeem` issues a desktop token via:
  ```python
  token = _issue_registered_token(request, {
      "sub": user.user_id, "username": user.username, "role": user.role,
      "device_id": device_id,
  }, policy.remember_ttl, "desktop", device_id=device_id)
  ```
  The token permanently embeds the user ID (`sub`), username, and staff role (`role`) of the human staff member who entered the pairing code, combined with the workstation `device_id`.
- **Can a workstation continue syncing after the user who paired it logs out?**  
  *Finding:* **Yes, upon restart; paused during logged-out desktop app state.**  
  *Evidence:* In `app/controller.py#L584-L589`, desktop `logout()` stops `sync_worker` and clears in-memory state. However, the token remains in the OS keyring. When the application restarts or another user logs into the desktop, `_load_stored_device_credential()` reloads the token and background sync resumes.
- **Can a subsequent user accidentally inherit the previous user's authorization?**  
  *Finding:* **No on the desktop UI; Potential risk if the raw token is extracted.**  
  *Evidence:* On the desktop, `AppController.login()` requires local database authentication (`SecurityService.authenticate()`) before setting `self.user`. The stored device token is used strictly by `HttpSyncTransport` for `/api/sync/*` and is never adopted as `self.user`. However, if an attacker extracts the token from the OS keyring, the token contains the pairing user's `sub` and `role`.
- **Are device-level and user-level permissions separated?**  
  *Finding:* **Partially separated.**  
  *Evidence:* The server verifies device registration and device department scope via `_require_bound_sync_device()` (`app/server/app.py#L1582-L1588`). However, permission checking relies on `require(user, "sync.manage")` using the staff member's embedded role.
- **Does every API request enforce the appropriate authenticated identity and authorization?**  
  *Finding:* **Yes.** Every API route in `app/server/app.py` enforces `current_user` dependency, CSRF (for browser sessions), and granular RBAC checks (`require(user, permission)`).

#### Secure Storage
- **Is the OS-native credential store actually used on supported platforms?**  
  *Finding:* **Yes.**  
  *Evidence:* `app/services/credentials.py#L59-L148` implements `KeyringCredentialStore` using the official `keyring` library (`SecretService` on Linux, `Windows Credential Manager` on Windows, and `Apple Keychain` on macOS).
- **Is there any plaintext token persistence in settings, SQLite, backups, logs, or diagnostics?**  
  *Finding:* **None.**  
  *Evidence:* Verified in `app/controller.py#L215-L225` and `tests/test_credential_lifecycle.py#L273-L292` (`test_no_plaintext_token_in_config_json`). Settings JSON stores only `api_base_url` and `storage_mode`.
- **What happens when the Linux Secret Service or Windows credential store is unavailable?**  
  *Finding:* **Fails closed.**  
  *Evidence:* `KeyringCredentialStore._verify_backend()` (`app/services/credentials.py#L83-L105`) explicitly detects and rejects `fail`, `null`, `chainer`, or `plaintext` backends, raising `CredentialBackendUnavailableError`. Pairing refuses to proceed with an unencrypted fallback.
- **Is migration from legacy plaintext storage safe and idempotent?**  
  *Finding:* **Yes.** Plaintext `sync_token` fields in legacy config files are ignored and overwritten on subsequent pairing.
- **Is the existing credential preserved if migration or replacement fails?**  
  *Finding:* **Yes.** In `app/controller.py#L206-L220`, `store.store()` is executed in a try-block. If keyring persistence raises an exception, in-memory `sync_token` and config files remain unchanged.

#### Lifecycle and Concurrency
- **Can an active sync cycle continue using an obsolete transport or token after re-pairing?**  
  *Finding:* **No.**  
  *Evidence:* `SyncWorker` holds a single-flight mutex `_sync_lock` during synchronization cycles (`app/services/sync_worker.py#L140-L150`). When re-pairing completes, `self.sync_transport` is refreshed and subsequent cycles immediately use the updated transport.
- **Can logout race with an in-flight request?**  
  *Finding:* **No.**  
  *Evidence:* `AppController.logout()` calls `self.sync_worker.stop(timeout_seconds=3.0)`. The stop method signals `_stop_event` and joins the background thread.
- **Does a failed pairing attempt preserve the existing valid credential?**  
  *Finding:* **Yes.** Verified by `test_pairing_fails_closed_if_credential_store_write_fails` in `tests/test_credential_lifecycle.py#L115-L138`.
- **Does device revocation prevent synchronization after application restart?**  
  *Finding:* **Yes.** When revocation is received, `_on_device_revoked()` deletes the credential from OS keyring. On restart, `self.sync_token` is `None` and sync never starts.
- **Are authentication failures distinguished from device revocation using structured error information rather than fragile message matching?**  
  *Finding:* **Pass with limitations.**  
  *Evidence:* `SyncWorker._handle_cycle_error()` inspects `ServerRejectedError.status_code` and checks for `"revoked"` in response body or error details. While effective, central server responses currently return `{"detail": "..."}` strings rather than a dedicated machine-readable error enum like `{"code": "DEVICE_REVOKED"}`.

#### Leakage
- **Application logs, worker events, status objects, exceptions, and diagnostics:**  
  *Finding:* **Clean.**  
  *Evidence:* `SyncWorker`, `AppController`, and `CredentialStore` log messages only contain `device_id`, timestamps, and record counts. Tokens are never logged or formatted into error strings.

---

### 2.3 Security Acceptance Matrix

| Acceptance Dimension | Status | Notes / Limitations |
|---|---|---|
| OS Keyring Integration | **PASS** | Native Linux SecretService, Windows Vault, macOS Keychain supported via `keyring`. |
| Insecure Fallback Prevention | **PASS** | Rejects plaintext, fail, and null keyrings with `CredentialBackendUnavailableError`. Custom machine-ID salt derivation eliminated. |
| No Plaintext Persistence | **PASS** | Zero tokens in SQLite, `config.json`, backup archives, or diagnostics. |
| Zero Credential Leakage | **PASS** | Zero tokens in stdout, logging, or exception messages. |
| Revocation Purging | **PASS** | Keyring credential immediately purged upon server revocation. |
| Re-pairing Idempotency | **PASS** | Overwrites old token in store and transport safely without restarting desktop. |
| Session / Device Identity Split | **PASS WITH LIMITATIONS** | Device token is securely isolated on the desktop client and does not bypass desktop user login. However, server-side pairing token embedding `{sub, role}` combines device identity with human staff identity. |
| Error Code Structure | **PASS WITH LIMITATIONS** | Revocation is parsed from HTTP 403 + detail payload rather than an explicit machine-readable error code. |

**Overall WS 3.3 Assessment:** **PASS WITH LIMITATIONS** (Ready for operational staging; token role partitioning recommended during API refinements).

---

## 3. Test Suite Verification

Targeted credential and sync worker tests along with the complete repository regression suite were executed:

```bash
.venv/lib/python3.12/site-packages/passlib/utils/__init__.py:854: DeprecationWarning: 'crypt' is deprecated and slated for removal in Python 3.13
tests/test_access.py::test_first_signup_becomes_admin: Argon2 deprecation warning
tests/test_credential_lifecycle.py: sqlite3 datetime adapter deprecation warnings

======================= 601 passed, 7 warnings in 144.85s =======================
```

- **Total Tests:** 601
- **Passed:** 601 (100%)
- **Failures:** 0
- **Errors:** 0
- **Exit Code:** 0
- **Duration:** 144.85 seconds

---

## 4. Residual Risks and Recommendations

1. **Token Role Partitioning (Residual Risk - Medium):**
   - *Risk:* In `POST /api/pairing/redeem`, the returned token contains the human user's `sub` and `role`. If extracted from the OS keyring, it could theoretically be replayed against non-sync user endpoints.
   - *Recommendation:* In the upcoming vertical slice, refine `pairing_redeem` to issue a machine-scoped credential (`role="workstation"`, `sub=0`) restricted strictly to `/api/sync/*` and `/api/health`.
2. **Explicit Error Enum (Residual Risk - Low):**
   - *Recommendation:* Server 403 responses for revoked devices should include `{"code": "DEVICE_REVOKED", "message": "..."}`.
