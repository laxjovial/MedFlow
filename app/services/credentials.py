"""Workstation credential storage abstraction and OS-backed keyring integration.

Provides a unified interface for storing, retrieving, replacing, and deleting
desktop synchronization tokens. Uses native OS-level secure credential storage:
- Linux: SecretService / GNOME Keyring via SecretStorage / D-Bus
- Windows: Windows Credential Manager / DPAPI
- macOS: Apple Keychain Services

Fails closed with explicit actionable operational errors if no secure backend is
available. Plaintext token storage, local encrypted vaults with machine-ID salts,
and insecure fallbacks are strictly prohibited.
"""

from __future__ import annotations

import abc
import os
import sys
from typing import Any

from app.utils.logging_utils import get_logger

log = get_logger("services.credentials")

DEFAULT_SERVICE_NAME = "medflow_sync"


class CredentialError(Exception):
    """Raised for any credential store failure (unavailable, locked, I/O error).
    
    Security rule: Exception messages must NEVER echo secret token material.
    """


class CredentialBackendUnavailableError(CredentialError):
    """Raised when the OS credential store or keyring daemon is unavailable."""


class CredentialStore(abc.ABC):
    """Abstract contract for workstation credential persistence."""

    @abc.abstractmethod
    def store(self, service: str, account: str, secret: str) -> None:
        """Securely persist a credential. Overwrites any existing value atomically."""

    @abc.abstractmethod
    def get(self, service: str, account: str) -> str | None:
        """Retrieve a stored credential, or return None if not present."""

    @abc.abstractmethod
    def delete(self, service: str, account: str) -> bool:
        """Delete a credential. Returns True if deleted, False if not present."""

    @abc.abstractmethod
    def has(self, service: str, account: str) -> bool:
        """Check if a credential exists."""


class KeyringCredentialStore(CredentialStore):
    """Platform-native credential storage backed by the Python `keyring` library.
    
    Supported backends:
    - Linux: `keyring.backends.SecretService.Keyring`
    - Windows: `keyring.backends.Windows.WinVaultKeyring`
    - macOS: `keyring.backends.OS_X.Keyring`
    
    Insecure backends (such as PlaintextKeyring or null backends) are rejected.
    """

    def __init__(self, keyring_module: Any | None = None):
        self._keyring = keyring_module
        if self._keyring is None:
            try:
                import keyring
                self._keyring = keyring
            except ImportError as exc:
                raise CredentialBackendUnavailableError(
                    "The 'keyring' package is not installed. Secure OS credential storage is unavailable."
                ) from exc

        self._verify_backend()

    def _verify_backend(self) -> None:
        """Verify that an active secure platform backend is present."""
        try:
            backend = self._keyring.get_keyring()
        except Exception as exc:
            raise CredentialBackendUnavailableError(
                f"Failed to query OS keyring backend: {exc}"
            ) from exc

        backend_name = backend.__class__.__name__

        # Reject null, fail, or plaintext backends
        if "fail" in backend_name.lower() or "null" in backend_name.lower() or "chainer" in backend_name.lower():
            raise CredentialBackendUnavailableError(
                f"No usable OS keyring found (active backend: {backend_name}). "
                "MedFlow requires a secure OS credential store (Secret Service, Windows Credential Manager, or macOS Keychain)."
            )

        if "plaintext" in backend_name.lower():
            raise CredentialBackendUnavailableError(
                "Plaintext keyring backend rejected. MedFlow strictly prohibits unencrypted credential storage."
            )

        log.debug("KeyringCredentialStore initialized with backend: %s", backend_name)

    def store(self, service: str, account: str, secret: str) -> None:
        if not secret:
            raise CredentialError("Cannot store an empty credential secret.")
        try:
            self._keyring.set_password(service, account, secret)
        except Exception as exc:
            log.warning("Keyring write failed for service=%s account=%s", service, account)
            raise CredentialError(
                f"Failed to store credential in OS keyring: {type(exc).__name__}"
            ) from exc

    def get(self, service: str, account: str) -> str | None:
        try:
            val = self._keyring.get_password(service, account)
            return val if val else None
        except Exception as exc:
            log.warning("Keyring read failed for service=%s account=%s", service, account)
            raise CredentialError(
                f"Failed to retrieve credential from OS keyring: {type(exc).__name__}"
            ) from exc

    def delete(self, service: str, account: str) -> bool:
        try:
            existing = self._keyring.get_password(service, account)
            if existing is None:
                return False
            self._keyring.delete_password(service, account)
            return True
        except Exception as exc:
            # If backend raises PasswordDeleteError because key not found, treat as False
            exc_name = type(exc).__name__.lower()
            if "notfound" in exc_name or "nodelete" in exc_name:
                return False
            log.warning("Keyring delete failed for service=%s account=%s", service, account)
            raise CredentialError(
                f"Failed to delete credential from OS keyring: {type(exc).__name__}"
            ) from exc

    def has(self, service: str, account: str) -> bool:
        return self.get(service, account) is not None


class MemoryCredentialStore(CredentialStore):
    """In-memory credential store for fast, deterministic unit and integration tests.
    
    Can simulate backend failures, lockouts, or unavailability.
    """

    def __init__(self, initial: dict[tuple[str, str], str] | None = None, *, available: bool = True):
        self._store: dict[tuple[str, str], str] = dict(initial or {})
        self.available = available
        self.should_fail_write = False
        self.should_fail_read = False
        self.should_fail_delete = False

    def _check_available(self) -> None:
        if not self.available:
            raise CredentialBackendUnavailableError("MemoryCredentialStore is marked unavailable.")

    def store(self, service: str, account: str, secret: str) -> None:
        self._check_available()
        if self.should_fail_write:
            raise CredentialError("Simulated write failure to credential store.")
        if not secret:
            raise CredentialError("Cannot store an empty credential secret.")
        self._store[(service, account)] = secret

    def get(self, service: str, account: str) -> str | None:
        self._check_available()
        if self.should_fail_read:
            raise CredentialError("Simulated read failure from credential store.")
        return self._store.get((service, account))

    def delete(self, service: str, account: str) -> bool:
        self._check_available()
        if self.should_fail_delete:
            raise CredentialError("Simulated delete failure in credential store.")
        key = (service, account)
        if key in self._store:
            del self._store[key]
            return True
        return False

    def has(self, service: str, account: str) -> bool:
        return self.get(service, account) is not None


def get_default_credential_store() -> CredentialStore:
    """Factory to obtain the default OS-backed credential store.
    
    Fails closed if keyring or native backend is unavailable.
    """
    return KeyringCredentialStore()
