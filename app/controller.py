"""AppController: the desktop session's service wiring and callbacks.

The UI never touches repositories directly — it asks the controller, which
owns the services bound to the signed-in user, and exposes the small set of
cross-cutting helpers views need (toasts, confirms, exports, printing).
"""

from __future__ import annotations

import webbrowser
from pathlib import Path

from app.runtime_config import Config, STORAGE_LOCAL, STORAGE_NETWORK
from app.models.org import User
from app.services.automation import AutomationEngine
from app.services.backup import BackupService
from app.services.export import ExportService
from app.services.org import OrgService
from app.services.patients import PatientService
from app.services.records import RecordsService
from app.services.reports import ReportsService
from app.services.security import SecurityService, permissions_for
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.ui.theme import apply_theme
from app.utils.dates import utcnow
from app.utils.logging_utils import get_logger, setup_logging

log = get_logger("controller")


class LoginCancelled(Exception):
    """The user closed the login dialog."""


class AppController:
    """One signed-in desktop session."""

    def __init__(self, data_dir: Path, db_path: Path | None = None,
                 credential_store: Any | None = None):
        self.config = Config.load(data_dir)
        self.data_dir = Path(data_dir)
        self.db = Database(db_path or self.config.resolve_database_path(
            data_dir.parent))
        self.repos = build_repositories(self.db)
        self.repos["units"].ensure_root(self.config.facility_name)
        setup_logging(self.config.resolve_log_dir(data_dir.parent))

        self.backups = BackupService(
            self.db.db_path, self.config.resolve_backup_dir(data_dir.parent))
        self.security = SecurityService(self.repos["users"])

        # Credential store: injectable for tests, defaults to OS keyring
        if credential_store is not None:
            self.credential_store = credential_store
        else:
            try:
                from app.services.credentials import get_default_credential_store
                self.credential_store = get_default_credential_store()
            except Exception as exc:
                log.warning("Secure credential store unavailable on startup: %s", exc)
                self.credential_store = None

        self.user: User | None = None
        self._services: dict[str, object] = {}
        self._main_window = None
        self._sync_timer = None
        self.sync_token: str | None = None
        self.sync_transport = None
        self.sync_worker = None
        self._sync_poll_job = None

        # Load existing device token from credential store if available
        self._load_stored_device_credential()

    def _credential_account(self) -> str:
        """Namespaced credential account identifier bound to facility and device."""
        facility = (self.config.facility_name or "default").strip().lower().replace(" ", "_")
        return f"{facility}:{self.device_id}"

    def _load_stored_device_credential(self) -> None:
        """Retrieve persisted workstation token from secure storage at startup."""
        if self.credential_store is None:
            return
        try:
            from app.services.credentials import DEFAULT_SERVICE_NAME
            token = self.credential_store.get(DEFAULT_SERVICE_NAME, self._credential_account())
            if token:
                self.sync_token = token
                log.info("Loaded workstation device credential from secure storage for '%s'", self.device_id)
        except Exception as exc:
            log.warning("Could not load stored credential from OS keyring: %s", exc)

    # ------------------------------------------------------------------ #
    # session

    @property
    def actor(self) -> str:
        return self.user.username if self.user else "system"

    @property
    def device_id(self) -> str:
        return self.config.device_id

    @property
    def permissions(self) -> set[str]:
        return permissions_for(self.user.role) if self.user else set()

    def _build_services(self) -> None:
        self.patients = PatientService(self.repos, actor=self.actor,
                                       device_id=self.device_id)
        self.records = RecordsService(self.repos, actor=self.actor,
                                      device_id=self.device_id)
        from app.services.records import TemplateService
        self.templates = TemplateService(self.repos, actor=self.actor)
        self.reports = ReportsService(self.repos)
        self.report_service = self.reports
        self.org = OrgService(self.repos, self.security, actor=self.actor,
                              device_id=self.device_id)
        self.audit = self.repos["audit"]
        self.automation = AutomationEngine(
            self.repos, backup_service=self.backups,
            log_sink=lambda msg: log.info(msg))
        self.exporter = ExportService(self.reports)

    # ------------------------------------------------------------------ #
    # login

    def login(self) -> None:
        """Run the login window loop until valid credentials or cancellation."""
        from app.ui.login import LoginDialog
        while self.user is None:
            dialog = LoginDialog(self)
            dialog.mainloop()
            try:
                dialog.destroy()
            except Exception:
                pass
            if self.user is None:
                raise LoginCancelled()

    def authenticate(self, username: str, password: str) -> User:
        user = self.security.authenticate(username, password)
        self.user = user
        self._build_services()
        self.repos["audit"].record(_audit_event(
            action="login", entity_type="session", entity_id=user.username,
            actor=user.username, device_id=self.device_id))
        self.repos["devices"].register(_device(
            self.device_id, unit_id=user.unit_id))
        return user

    def has_users(self) -> bool:
        """True when any account exists — gates first-run bootstrap."""
        return bool(self.repos["users"].list())

    def bootstrap_admin(self, username: str, display_name: str,
                        password: str) -> User:
        """First-run self-service: the very first account is the administrator."""
        self.security.signup(username, display_name, password)
        return self.authenticate(username, password)

    def pair_with_server(self, server_url: str, code: str) -> User:
        """Sign this workstation in through a one-time code from the server.

        The code is generated by a signed-in web session (password or Google),
        so the desktop inherits an identity it could not establish itself —
        this is how Google sign-in reaches the desktop without embedding a
        browser here.
        """
        import json as _json
        from urllib.request import Request, urlopen

        from app.errors import AuthenticationError

        url = server_url.strip().rstrip("/") + "/api/pairing/redeem"
        body = _json.dumps({
            "code": code.strip().upper(),
            "device_id": self.config.device_id,
        }).encode("utf-8")
        req = Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json",
        })
        try:
            with urlopen(req, timeout=15) as resp:
                payload = _json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # urllib raises a zoo of exceptions
            detail = getattr(exc, "read", lambda: b"")()
            if isinstance(detail, bytes) and detail:
                try:
                    message = _json.loads(detail.decode()).get("detail", "")
                except Exception:
                    message = ""
                raise AuthenticationError(message or str(exc)) from exc
            raise AuthenticationError(
                f"Could not reach {server_url} — check the URL and that the "
                "server is running.") from exc

        identity = payload.get("identity") or {}
        if not identity:
            raise AuthenticationError("Pairing response was incomplete.")

        token = payload.get("token")
        if token:
            # 1. Store token in secure OS credential store first
            if self.credential_store is None:
                raise AuthenticationError(
                    "Secure OS credential storage is unavailable. Cannot store workstation pairing token securely."
                )

            from app.services.credentials import DEFAULT_SERVICE_NAME
            try:
                self.credential_store.store(DEFAULT_SERVICE_NAME, self._credential_account(), token)
            except Exception as exc:
                raise AuthenticationError(
                    f"Failed to persist pairing token to secure credential store: {type(exc).__name__}"
                ) from exc

            # 2. Update memory and non-sensitive configuration only after successful persistence
            self.sync_token = token
            self.config.api_base_url = server_url.strip().rstrip("/")
            self.config.storage_mode = STORAGE_NETWORK
            self.config.save()

            # 3. Refresh transport and wake/start worker
            self._ensure_sync_transport()
            if hasattr(self, "sync_worker") and self.sync_worker:
                self.sync_worker.trigger_sync()

        return self._adopt_paired_identity(identity)

    def _adopt_paired_identity(self, identity: dict) -> User:
        """Mirror the server-verified identity as a local account."""
        from app.models.org import ROLE_ADMIN, ROLE_VIEWER

        users = self.repos["users"]
        username = identity.get("username") or ""
        existing = users.get_by_username(username) if username else None
        if existing is not None:
            from app.utils.dates import to_iso
            if not existing.active:
                from app.errors import AuthenticationError
                raise AuthenticationError("Account is inactive.")
            if existing.is_expired(to_iso(utcnow())):
                from app.errors import AuthenticationError
                raise AuthenticationError("This temporary access has expired.")
            user = existing
        else:
            # Nothing local yet: mirror the server's account. The very first
            # account on an empty workstation becomes its administrator.
            role = identity.get("role") or ROLE_VIEWER
            if role not in (ROLE_VIEWER, ROLE_ADMIN):
                role = ROLE_VIEWER
            user = User(
                username=username or f"paired_{str(identity.get('sub'))[-4:]}",
                display_name=identity.get("display_name") or username or "Paired user",
                role=role,
                email=identity.get("email") or None,
                auth_provider=identity.get("auth_provider") or "password",
            )
            user = users.insert(user)

        self.user = user
        self._build_services()
        self.repos["audit"].record(_audit_event(
            action="login", entity_type="session", entity_id=user.username,
            actor=user.username, device_id=self.device_id))
        self.repos["devices"].register(_device(
            self.device_id, unit_id=user.unit_id))
        return user

    # ------------------------------------------------------------------ #
    # main window plumbing

    # ------------------------------------------------------------------ #
    # synchronization & background worker
    # ------------------------------------------------------------------ #

    def _ensure_sync_transport(self):
        """Create or update HttpSyncTransport if workstation has network config and token."""
        if not self.config.is_network_mode() or not self.sync_token:
            self.sync_transport = None
            return None

        from app.services.transport import HttpSyncTransport
        if (
            self.sync_transport is None
            or self.sync_transport.base_url != self.config.api_base_url
            or self.sync_transport.token != self.sync_token
        ):
            self.sync_transport = HttpSyncTransport(
                base_url=self.config.api_base_url,
                token=self.sync_token,
                device_id=self.device_id,
            )
        return self.sync_transport

    def _init_sync_worker(self) -> None:
        """Initialize and start the background sync worker owned by this controller session."""
        from app.services.sync_worker import SyncWorker

        freq_sec = max(5, self.config.sync.frequency_minutes) * 60.0
        self._ensure_sync_transport()

        self.sync_worker = SyncWorker(
            db_path=self.db.db_path,
            device_id=self.device_id,
            transport_factory=self._ensure_sync_transport,
            interval_seconds=freq_sec,
        )
        self.sync_worker.on_revoked = self._on_device_revoked

        if self.config.is_network_mode() and self.sync_token:
            self.sync_worker.start()

    def _on_device_revoked(self, device_id: str) -> None:
        """Purge stored workstation credential only on confirmed device revocation."""
        log.warning("Workstation device '%s' revoked by central server — purging stored credential", device_id)
        if self.credential_store:
            try:
                from app.services.credentials import DEFAULT_SERVICE_NAME
                self.credential_store.delete(DEFAULT_SERVICE_NAME, self._credential_account())
            except Exception as exc:
                log.warning("Could not delete revoked credential from store: %s", exc)
        self.sync_token = None
        self.sync_transport = None

    def _start_sync_event_polling(self) -> None:
        """Poll the sync worker event queue on the Tkinter main thread."""
        if not self._main_window or not self.sync_worker:
            return

        def poll_queue():
            if not self.sync_worker:
                return
            while not self.sync_worker.event_queue.empty():
                try:
                    event = self.sync_worker.event_queue.get_nowait()
                    self._handle_sync_event_on_ui(event)
                except Exception as exc:
                    log.warning("Error consuming sync event on UI thread: %s", exc)

            if self._main_window:
                try:
                    self._sync_poll_job = self._main_window.after(500, poll_queue)
                except Exception:
                    pass

        self._sync_poll_job = self._main_window.after(500, poll_queue)

    def _handle_sync_event_on_ui(self, event) -> None:
        """Process sync worker notifications strictly on the Tkinter UI thread."""
        from app.services.sync_worker import SyncEventType

        # Update header status if main window is active
        if self._main_window and hasattr(self._main_window, "update_sync_status"):
            self._main_window.update_sync_status(event)

        if event.event_type == SyncEventType.AUTH_FAILED:
            self.toast("Synchronization paused: workstation authentication expired. Please re-pair in Settings.", "warn")
        elif event.event_type == SyncEventType.DEVICE_REVOKED:
            self.toast("Synchronization stopped: this workstation has been revoked by an administrator.", "error")
        elif event.event_type == SyncEventType.SCOPE_RESET_REQUIRED:
            self.toast("Department scope updated: patient roster refreshed from central server.", "info")

    def run(self) -> None:
        apply_theme(self.config.theme)
        from app.ui.main_window import MainWindow
        self._main_window = MainWindow(self)
        self._schedule_automation()
        self._init_sync_worker()
        self._start_sync_event_polling()
        self._main_window.mainloop()

    @property
    def view_registry(self) -> dict:
        from app.ui.views import (
            ActivityView, AppointmentsView, DashboardView, PatientsView,
            ReportsView, SettingsView,
        )
        return {
            "dashboard": DashboardView,
            "patients": PatientsView,
            "appointments": AppointmentsView,
            "reports": ReportsView,
            "activity": ActivityView,
            "settings": SettingsView,
        }

    def show_view(self, key: str, **kwargs) -> None:
        if self._main_window:
            if kwargs:
                view_cls = self.view_registry[key]
                self._main_window.show(key)
                self._main_window.current_view.destroy()
                self._main_window.current_view = view_cls(
                    self._main_window.container, self, **kwargs)
                self._main_window.current_view.pack(fill="both", expand=True)
            else:
                self._main_window.show(key)

    def today_label(self) -> str:
        return utcnow().strftime("%A, %d %B %Y")

    # ------------------------------------------------------------------ #
    # helpers used by views

    def toast(self, message: str, kind: str = "info") -> None:
        from app.ui.components import toast
        if self._main_window:
            toast(self._main_window, message, kind)

    def confirm(self, title: str, message: str) -> bool:
        from tkinter import messagebox
        return bool(messagebox.askyesno(title, message, parent=self._main_window))

    def pick_open_file(self, filetypes=None) -> str | None:
        from tkinter import filedialog
        return filedialog.askopenfilename(filetypes=filetypes or [],
                                          parent=self._main_window) or None

    def pick_save_file(self, default_name: str, filetypes=None) -> str | None:
        from tkinter import filedialog
        return filedialog.asksaveasfilename(
            initialfile=default_name, filetypes=filetypes or [],
            parent=self._main_window) or None

    def age_display(self, patient) -> str:
        return self.patients.age_display(patient)

    # ------------------------------------------------------------------ #
    # settings actions

    def set_theme(self, mode: str) -> None:
        self.config.theme = mode
        self.config.save(self.data_dir)
        from app.ui.theme import apply_theme
        apply_theme(mode)
        self.toast(f"Theme set to {mode}")

    def set_storage_mode(self, local: bool, api_base_url: str | None = None) -> None:
        if local:
            self.config.storage_mode = STORAGE_LOCAL
            self.config.api_base_url = None
        else:
            self.config.storage_mode = STORAGE_NETWORK
            self.config.api_base_url = api_base_url
        self.config.save(self.data_dir)
        self.toast("Storage mode updated", "ok")

    # ------------------------------------------------------- off-site cloud

    def cloud_status(self) -> str:
        """One-line summary of the off-site copy for Settings."""
        from app.services.offsite import OffsiteBackupService, load_keys
        c = self.config.cloud_backup
        svc = OffsiteBackupService(c, load_keys(self.data_dir))
        state = ("on" if c.enabled else "off") + (
            f" — {c.provider}" if c.provider != "none" else "")
        if c.enabled and not svc.configured():
            state += " (settings incomplete)"
        if c.last_upload_status == "ok" and c.last_upload_at:
            state += f" · last upload {c.last_upload_at}"
        elif c.last_upload_status:
            state += f" · last attempt: {c.last_upload_status}"
        return state

    def save_cloud_settings(self, values: dict) -> None:
        """Store off-site backup configuration; secrets go to offsite_keys.json."""
        from app.services.offsite import load_keys, save_keys
        c = self.config.cloud_backup
        c.provider = values.get("provider") or "none"
        c.endpoint = (values.get("endpoint") or "").strip() or None
        c.bucket = (values.get("bucket") or "").strip() or None
        c.prefix = (values.get("prefix") or "").strip() or None
        c.enabled = str(values.get("enabled", "")).lower() in ("yes", "true", "on", "1")
        keys = load_keys(self.data_dir)
        if c.provider == "s3":
            if values.get("access_key_id"):
                keys["access_key_id"] = values["access_key_id"].strip()
            if values.get("secret_access_key"):
                keys["secret_access_key"] = values["secret_access_key"].strip()
        else:
            if values.get("access_key_id"):
                keys["username"] = values["access_key_id"].strip()
            if values.get("secret_access_key"):
                keys["password"] = values["secret_access_key"]
        save_keys(self.data_dir, keys)
        self.config.save()
        self.repos["audit"].record(_audit_event(
            action="updated", entity_type="cloud_backup", entity_id=c.provider,
            actor=self.actor or "system", device_id=self.device_id))

    def cloud_upload_now(self, passphrase: str) -> str:
        """Backup → encrypt with the passphrase → push off-site."""
        from app.services.offsite import (
            OffsiteBackupService,
            OffsiteError,
            load_keys,
        )
        c = self.config.cloud_backup
        svc = OffsiteBackupService(c, load_keys(self.data_dir))
        if not svc.configured():
            raise OffsiteError("Configure the provider, endpoint and keys first.")
        if len(passphrase or "") < 8:
            raise OffsiteError("Use a passphrase of at least 8 characters.")
        path = self.create_backup()
        result = svc.upload(path, passphrase)
        c.last_upload_at = result["uploaded"]
        c.last_upload_status = "ok"
        self.config.save()
        self.repos["audit"].record(_audit_event(
            action="created", entity_type="cloud_backup", entity_id=result["key"],
            details=f"Encrypted off-site copy uploaded ({result['bytes']} bytes)",
            actor=self.actor or "system", device_id=self.device_id))
        try:
            svc.prune_remote()
        except OffsiteError:
            pass
        return result["uploaded"]

    def create_backup(self) -> Path:
        return self.backups.create_backup(label="manual")

    def restore_backup(self, path: str) -> None:
        self.backups.restore_backup(path)
        self.db.close()

    # ------------------------------------------------------------------ #
    # export & print

    def export_dataset(self, name: str, fmt: str = "csv") -> None:
        path = self.pick_save_file(
            f"medflow_{name}.{fmt}",
            [("CSV", "*.csv") if fmt == "csv" else ("JSON", "*.json"),
             ("All files", "*.*")])
        if not path:
            return
        content = (self.exporter.dataset_csv(name) if fmt == "csv"
                   else self.exporter.dataset_json(name))
        saved = self.exporter.save(content, Path(path).parent, Path(path).name)
        self.toast(f"Exported: {saved}", "ok")

    def print_chart(self, patient_id: int) -> None:
        chart = self.patients.chart(patient_id)
        html = self.exporter.patient_chart_html(chart)
        out = self.config.resolve_export_dir(self.data_dir.parent)
        path = self.exporter.save(
            html, out, f"chart_{chart['patient'].patient_number}.html")
        webbrowser.open(path.as_uri())
        self.toast("Chart opened for printing", "ok")

    # ------------------------------------------------------------------ #
    # background automation

    def _schedule_automation(self) -> None:
        if not self.config.automation.enabled:
            return
        interval_ms = max(5, self.config.automation.interval_minutes) * 60_000

        def tick():
            try:
                self.automation.run_once()
            except Exception as exc:
                log.warning("automation tick failed: %s", exc)
            self._sync_timer = self._main_window.after(interval_ms, tick)

        if self.config.automation.run_on_startup:
            self._main_window.after(3_000, tick)
        else:
            self._sync_timer = self._main_window.after(interval_ms, tick)

    # ------------------------------------------------------------------ #
    # teardown

    def logout(self) -> None:
        if self._sync_poll_job and self._main_window:
            try:
                self._main_window.after_cancel(self._sync_poll_job)
            except Exception:
                pass
            self._sync_poll_job = None

        if self.sync_worker:
            self.sync_worker.stop(timeout_seconds=3.0)
            self.sync_worker = None

        self.sync_token = None
        self.sync_transport = None

        if self._main_window:
            self._main_window.destroy()
        self.user = None
        self.db.close()

    def shutdown(self) -> None:
        if self._sync_poll_job and self._main_window:
            try:
                self._main_window.after_cancel(self._sync_poll_job)
            except Exception:
                pass
            self._sync_poll_job = None

        if self._sync_timer and self._main_window:
            try:
                self._main_window.after_cancel(self._sync_timer)
            except Exception:
                pass

        if self.sync_worker:
            self.sync_worker.stop(timeout_seconds=3.0)
            self.sync_worker = None

        self.db.close()


# ---------------------------------------------------------------------------
# small model factories kept out of the controller body


def _audit_event(action, entity_type, entity_id, actor, device_id):
    from app.models import AuditEvent
    return AuditEvent(action=action, entity_type=entity_type,
                      entity_id=entity_id, actor=actor, device_id=device_id)


def _device(device_id, unit_id=None):
    from app.models import Device
    from app.utils.dates import utcnow as _now
    return Device(device_id=device_id, unit_id=unit_id,
                  registered_at=_now(), last_seen_at=_now())
