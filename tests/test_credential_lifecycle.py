"""Lifecycle and security integration tests for WS 3.3 Workstation Credential Hardening."""

import json
import queue
import time
from unittest.mock import MagicMock, patch

import pytest

from app.controller import AppController
from app.errors import AuthenticationError
from app.services.credentials import DEFAULT_SERVICE_NAME, CredentialError, MemoryCredentialStore
from app.services.sync_worker import SyncWorker, SyncWorkerState
from app.services.transport import ServerRejectedError
from app.storage.engine import Database
from app.storage.repositories import build_repositories


@pytest.fixture
def test_app(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "medflow.db"
    store = MemoryCredentialStore()
    controller = AppController(data_dir=data_dir, db_path=db_file, credential_store=store)
    return controller, store, data_dir


# --------------------------------------------------------------------------- #
# 1. Startup credential retrieval & distinction from user auth
# --------------------------------------------------------------------------- #

def test_startup_retrieves_stored_device_credential_without_user_auth(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "medflow.db"
    store = MemoryCredentialStore()

    # Pre-populate device token in store
    store.store(DEFAULT_SERVICE_NAME, "independent_practice:workstation-01", "persisted_token_xyz")

    controller = AppController(data_dir=data_dir, db_path=db_file, credential_store=store)

    # 1. Device sync token is loaded
    assert controller.sync_token == "persisted_token_xyz"

    # 2. Invariant: Stored device token does NOT grant an interactive user session
    assert controller.user is None
    assert controller.actor == "system"


# --------------------------------------------------------------------------- #
# 2. Initial pairing persists credential to store before updating transport
# --------------------------------------------------------------------------- #

def test_pairing_persists_to_store_and_activates_transport(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    mock_pairing_resp = {
        "token": "minted_device_token_456",
        "identity": {"sub": 10, "username": "nurse_jane", "role": "nurse", "display_name": "Jane Doe"},
        "user": {"id": 10, "username": "nurse_jane", "role": "nurse"},
    }

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_pairing_resp).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm

        user = controller.pair_with_server(server_url, "ABCD-EFGH")

    assert user.username == "nurse_jane"
    assert controller.sync_token == "minted_device_token_456"

    # Verify persisted in CredentialStore
    stored = store.get(DEFAULT_SERVICE_NAME, controller._credential_account())
    assert stored == "minted_device_token_456"

    # Verify active transport is instantiated with new token
    transport = controller.sync_transport
    assert transport is not None
    assert transport.token == "minted_device_token_456"
    assert transport.base_url == "https://central.clinic.org:8000"


# --------------------------------------------------------------------------- #
# 3. Failed pairing preserves previously valid stored credential
# --------------------------------------------------------------------------- #

def test_failed_pairing_preserves_existing_stored_credential(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    # Pre-store a valid token
    store.store(DEFAULT_SERVICE_NAME, controller._credential_account(), "valid_existing_token")
    controller.sync_token = "valid_existing_token"

    # Attempt pairing with invalid code (HTTP 401 from server)
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = Exception("HTTP 401 Unauthorized: Invalid pairing code")

        with pytest.raises(AuthenticationError):
            controller.pair_with_server(server_url, "INVALID-CODE")

    # Invariant: Existing credential is NOT destroyed or overwritten
    assert store.get(DEFAULT_SERVICE_NAME, controller._credential_account()) == "valid_existing_token"
    assert controller.sync_token == "valid_existing_token"


# --------------------------------------------------------------------------- #
# 4. Failed credential store write fails pairing closed
# --------------------------------------------------------------------------- #

def test_pairing_fails_closed_if_credential_store_write_fails(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    # Simulate locked or full keyring
    store.should_fail_write = True

    mock_pairing_resp = {
        "token": "minted_token_cannot_save",
        "identity": {"sub": 10, "username": "nurse_jane", "role": "nurse"},
    }

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_pairing_resp).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm

        with pytest.raises(AuthenticationError, match="Failed to persist pairing token to secure credential store"):
            controller.pair_with_server(server_url, "ABCD-EFGH")

    # Invariant: Failed secure write must NOT allow unauthenticated or half-configured mode
    assert controller.sync_token is None


# --------------------------------------------------------------------------- #
# 5. Token replacement updates subsequent sync requests
# --------------------------------------------------------------------------- #

def test_re_pairing_replaces_token_and_updates_transport(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    # Initial pairing
    mock_resp_1 = {
        "token": "token_v1",
        "identity": {"sub": 1, "username": "admin", "role": "administrator"},
    }
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_resp_1).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm
        controller.pair_with_server(server_url, "CODE-1111")

    assert controller.sync_transport.token == "token_v1"

    # Re-pairing with replacement token
    mock_resp_2 = {
        "token": "token_v2",
        "identity": {"sub": 1, "username": "admin", "role": "administrator"},
    }
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_resp_2).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm
        controller.pair_with_server(server_url, "CODE-2222")

    # Invariant: Transport updated to token_v2
    assert controller.sync_token == "token_v2"
    assert controller.sync_transport.token == "token_v2"
    assert store.get(DEFAULT_SERVICE_NAME, controller._credential_account()) == "token_v2"


# --------------------------------------------------------------------------- #
# 6. Logout preserves device credential while ending user session
# --------------------------------------------------------------------------- #

def test_logout_preserves_device_credential_and_clears_user_session(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    # Pair workstation
    mock_resp = {
        "token": "device_token_persists",
        "identity": {"sub": 1, "username": "doctor", "role": "physician"},
    }
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_resp).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm
        controller.pair_with_server(server_url, "PAIR-CODE")

    assert controller.user is not None

    # Perform logout
    controller.logout()

    # User session cleared
    assert controller.user is None

    # Invariant: Device token is safely preserved in CredentialStore for next launch
    assert store.get(DEFAULT_SERVICE_NAME, controller._credential_account()) == "device_token_persists"


# --------------------------------------------------------------------------- #
# 7. Device revocation purges workstation credential
# --------------------------------------------------------------------------- #

def test_device_revocation_purges_stored_credential(test_app):
    controller, store, data_dir = test_app

    # Store token
    store.store(DEFAULT_SERVICE_NAME, controller._credential_account(), "token_to_be_revoked")
    controller.sync_token = "token_to_be_revoked"
    controller._ensure_sync_transport()

    # Trigger confirmed revocation callback
    controller._on_device_revoked(controller.device_id)

    # Invariant: Credential purged from CredentialStore and in-memory session
    assert store.get(DEFAULT_SERVICE_NAME, controller._credential_account()) is None
    assert controller.sync_token is None
    assert controller.sync_transport is None


# --------------------------------------------------------------------------- #
# 8. Ordinary 403 authorization failures do NOT purge credential
# --------------------------------------------------------------------------- #

def test_ordinary_403_does_not_purge_credential(test_app):
    controller, store, data_dir = test_app

    store.store(DEFAULT_SERVICE_NAME, controller._credential_account(), "valid_token_scope_error")
    controller.sync_token = "valid_token_scope_error"

    events = queue.Queue()

    # Transport raises ordinary 403 Forbidden without 'revoked'
    def scope_error_transport(req):
        raise ServerRejectedError(403, "Not authorized to access patient records in unit 99", {"detail": "Unit forbidden"})

    worker = SyncWorker(
        db_path=controller.db.db_path,
        device_id=controller.device_id,
        transport_factory=lambda: scope_error_transport,
        interval_seconds=0.05,
        event_queue=events,
    )
    worker.on_revoked = controller._on_device_revoked

    worker.start()
    for _ in range(50):
        if worker.state == SyncWorkerState.BACKING_OFF:
            break
        time.sleep(0.02)
    worker.stop(timeout_seconds=2.0)

    # Invariant: Token remains intact in CredentialStore for ordinary permission failure
    assert store.get(DEFAULT_SERVICE_NAME, controller._credential_account()) == "valid_token_scope_error"


# --------------------------------------------------------------------------- #
# 9. No plaintext token in config.json or persistent files
# --------------------------------------------------------------------------- #

def test_no_plaintext_token_in_config_json(test_app):
    controller, store, data_dir = test_app
    server_url = "https://central.clinic.org:8000"

    mock_resp = {
        "token": "SECRET_BEARER_TOKEN_VALUE_NEVER_WRITE_TO_DISK",
        "identity": {"sub": 1, "username": "admin", "role": "administrator"},
    }
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_cm = MagicMock()
        mock_cm.read.return_value = json.dumps(mock_resp).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_cm
        controller.pair_with_server(server_url, "PAIR-CODE")

    # Inspect config.json
    cfg_file = data_dir / "config.json"
    assert cfg_file.exists()
    content = cfg_file.read_text(encoding="utf-8")

    # Invariant: config.json contains NO bearer token material
    assert "SECRET_BEARER_TOKEN_VALUE_NEVER_WRITE_TO_DISK" not in content
    parsed = json.loads(content)
    assert "sync_token" not in parsed
    assert "token" not in parsed
    assert "token" not in parsed.get("sync", {})
