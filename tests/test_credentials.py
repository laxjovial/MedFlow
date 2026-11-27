"""Unit and integration tests for WS 3.3: Workstation Credential Hardening."""

import os
import queue
import time
from unittest.mock import MagicMock, patch

import pytest

from app.controller import AppController
from app.services.credentials import (
    DEFAULT_SERVICE_NAME,
    CredentialBackendUnavailableError,
    CredentialError,
    CredentialStore,
    KeyringCredentialStore,
    MemoryCredentialStore,
)
from app.services.sync_worker import SyncWorker, SyncWorkerState
from app.services.transport import ServerRejectedError
from app.storage.engine import Database
from app.storage.repositories import build_repositories


# --------------------------------------------------------------------------- #
# 1. Credential storage and retrieval
# 2. Missing credentials
# 3. Credential replacement
# 4. Credential deletion
# --------------------------------------------------------------------------- #

def test_memory_credential_store_crud():
    store = MemoryCredentialStore()
    service = "test_service"
    account = "clinic_01:ws-01"

    # Initially missing
    assert store.get(service, account) is None
    assert store.has(service, account) is False
    assert store.delete(service, account) is False

    # Store
    store.store(service, account, "secret_token_123")
    assert store.get(service, account) == "secret_token_123"
    assert store.has(service, account) is True

    # Replace safely
    store.store(service, account, "secret_token_456")
    assert store.get(service, account) == "secret_token_456"

    # Delete
    deleted = store.delete(service, account)
    assert deleted is True
    assert store.get(service, account) is None
    assert store.has(service, account) is False


# --------------------------------------------------------------------------- #
# 5. Backend unavailable
# 6. Backend locked / write failure
# 7. Backend read failure
# 8. Backend delete failure
# --------------------------------------------------------------------------- #

def test_credential_store_backend_failures():
    # Unavailable
    unavailable_store = MemoryCredentialStore(available=False)
    with pytest.raises(CredentialBackendUnavailableError):
        unavailable_store.get("svc", "acc")
    with pytest.raises(CredentialBackendUnavailableError):
        unavailable_store.store("svc", "acc", "tok")
    with pytest.raises(CredentialBackendUnavailableError):
        unavailable_store.delete("svc", "acc")

    # Read failure
    store = MemoryCredentialStore()
    store.store("svc", "acc", "tok")
    store.should_fail_read = True
    with pytest.raises(CredentialError, match="Simulated read failure"):
        store.get("svc", "acc")

    # Write failure
    store.should_fail_read = False
    store.should_fail_write = True
    with pytest.raises(CredentialError, match="Simulated write failure"):
        store.store("svc", "acc", "tok2")

    # Delete failure
    store.should_fail_write = False
    store.should_fail_delete = True
    with pytest.raises(CredentialError, match="Simulated delete failure"):
        store.delete("svc", "acc")


def test_empty_secret_rejected():
    store = MemoryCredentialStore()
    with pytest.raises(CredentialError, match="Cannot store an empty credential secret"):
        store.store("svc", "acc", "")


# --------------------------------------------------------------------------- #
# 9. Keyring backend validation (reject plaintext / insecure backends)
# --------------------------------------------------------------------------- #

def test_keyring_credential_store_rejects_insecure_backends():
    # Mock a plaintext keyring backend
    mock_keyring = MagicMock()
    plaintext_backend = type("PlaintextKeyring", (), {})()
    mock_keyring.get_keyring.return_value = plaintext_backend

    with pytest.raises(CredentialBackendUnavailableError, match="Plaintext keyring backend rejected"):
        KeyringCredentialStore(keyring_module=mock_keyring)

    # Mock a null or fail backend
    fail_backend = type("FailKeyring", (), {})()
    mock_keyring.get_keyring.return_value = fail_backend
    with pytest.raises(CredentialBackendUnavailableError, match="No usable OS keyring found"):
        KeyringCredentialStore(keyring_module=mock_keyring)


# --------------------------------------------------------------------------- #
# 10. Actual OS keyring integration (real environment test)
# --------------------------------------------------------------------------- #

def test_real_keyring_integration_if_available():
    """Integration test exercising the real platform keyring if SecretService is unlocked."""
    try:
        store = KeyringCredentialStore()
    except CredentialBackendUnavailableError:
        pytest.skip("No supported native keyring available in this environment")

    service = "medflow_test_harness"
    account = "test_device_acc"
    token = "test_vault_token_value_abc"

    try:
        store.store(service, account, token)
        retrieved = store.get(service, account)
        assert retrieved == token
        assert store.has(service, account) is True
    finally:
        store.delete(service, account)
        assert store.get(service, account) is None


# --------------------------------------------------------------------------- #
# 11. Security: Exception messages do NOT echo secret token material
# --------------------------------------------------------------------------- #

def test_credential_exceptions_never_echo_secret():
    secret_value = "SUPER_SECRET_TOKEN_DO_NOT_LEAK"

    mock_keyring = MagicMock()
    mock_backend = type("SecretServiceKeyring", (), {})()
    mock_keyring.get_keyring.return_value = mock_backend
    mock_keyring.set_password.side_effect = RuntimeError("Disk full / DBus timeout")

    store = KeyringCredentialStore(keyring_module=mock_keyring)
    try:
        store.store("svc", "acc", secret_value)
    except CredentialError as exc:
        msg = str(exc)
        assert secret_value not in msg
        assert "RuntimeError" in msg
