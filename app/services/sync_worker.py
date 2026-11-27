"""Desktop Background Synchronization Worker.

Runs in a dedicated background thread owned by the desktop application session.
Orchestrates periodic synchronization without freezing the CustomTkinter UI,
handles transient network errors with bounded exponential backoff and jitter,
respects authentication failure and device revocation, and operates safely
across application lifecycle events (view navigation, window closing, logout).
"""

from __future__ import annotations

import enum
import queue
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from app.services.sync import SyncEngine, SyncReport
from app.services.transport import (
    HttpSyncTransport,
    NetworkTransportError,
    ServerRejectedError,
)
from app.storage.engine import Database
from app.storage.repositories import build_repositories
from app.utils.dates import to_iso, utcnow
from app.utils.logging_utils import get_logger

log = get_logger("services.sync_worker")


class SyncWorkerState(str, enum.Enum):
    """Operational states of the background synchronization worker."""
    STOPPED = "stopped"
    STARTING = "starting"
    IDLE = "idle"
    SYNCING = "syncing"
    BACKING_OFF = "backing_off"
    AUTHENTICATION_REQUIRED = "authentication_required"
    DEVICE_REVOKED = "device_revoked"
    STOPPING = "stopping"
    FAILED = "failed"


class SyncEventType(str, enum.Enum):
    """Events emitted from the worker to the UI thread."""
    SYNC_STARTED = "sync_started"
    SYNC_SUCCEEDED = "sync_succeeded"
    SYNC_FAILED = "sync_failed"
    STATUS_CHANGED = "status_changed"
    AUTH_FAILED = "auth_failed"
    DEVICE_REVOKED = "device_revoked"
    SCOPE_RESET_REQUIRED = "scope_reset_required"
    WORKER_STOPPED = "worker_stopped"


@dataclass
class SyncEvent:
    """Thread-safe notification delivered to the main UI thread."""
    event_type: SyncEventType
    timestamp: str
    state: SyncWorkerState
    pending_count: int = 0
    conflict_count: int = 0
    report: SyncReport | None = None
    error: str | None = None
    next_attempt_in_seconds: float | None = None


@dataclass
class SyncWorkerStatus:
    """Read-only operational status model for diagnostics and UI display.
    
    Contains NO patient demographics or clinical data.
    """
    state: SyncWorkerState
    last_successful_sync_at: str | None = None
    last_error_classification: str | None = None
    last_error_message: str | None = None
    next_scheduled_attempt_at: str | None = None
    consecutive_failures: int = 0
    pending_changes_count: int = 0
    unresolved_conflicts_count: int = 0
    device_id: str = ""
    is_running: bool = False


class SyncWorker:
    """Dedicated background synchronization worker owned by the desktop lifecycle."""

    def __init__(
        self,
        db_path: str,
        device_id: str,
        transport_factory: Callable[[], Any] | None = None,
        *,
        interval_seconds: float = 300.0,  # 5 minutes default
        min_backoff_seconds: float = 5.0,
        max_backoff_seconds: float = 300.0,
        event_queue: queue.Queue | None = None,
        time_func: Callable[[], float] = time.time,
        sleep_func: Callable[[float], None] = time.sleep,
    ):
        self.db_path = str(db_path)
        self.device_id = str(device_id)
        self.transport_factory = transport_factory
        self.on_revoked: Callable[[str], None] | None = None
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.min_backoff_seconds = max(0.5, float(min_backoff_seconds))
        self.max_backoff_seconds = max(self.min_backoff_seconds, float(max_backoff_seconds))
        self.event_queue = event_queue if event_queue is not None else queue.Queue()

        self._time_func = time_func
        self._sleep_func = sleep_func

        self._lock = threading.RLock()
        self._sync_execution_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        self._thread: threading.Thread | None = None
        self._state = SyncWorkerState.STOPPED
        self._consecutive_failures = 0
        self._last_successful_sync_at: str | None = None
        self._last_error_classification: str | None = None
        self._last_error_message: str | None = None
        self._next_scheduled_attempt_at: str | None = None

        # Dedicated database connection holder owned strictly by worker thread
        self._worker_db: Database | None = None
        self._worker_repos: dict[str, Any] | None = None
        self._sync_engine: SyncEngine | None = None

    @property
    def state(self) -> SyncWorkerState:
        with self._lock:
            return self._state

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def get_status(self) -> SyncWorkerStatus:
        """Return a clean diagnostic snapshot of the worker state (PHI-free)."""
        with self._lock:
            pending = 0
            conflicts = 0
            if self._worker_repos:
                try:
                    outbox = self._worker_repos.get("sync_outbox")
                    if outbox:
                        pending = len(outbox.get_pending(limit=500))
                    cf_repo = self._worker_repos.get("sync_conflicts")
                    if cf_repo:
                        conflicts = len(cf_repo.list_pending())
                except Exception:
                    pass

            return SyncWorkerStatus(
                state=self._state,
                last_successful_sync_at=self._last_successful_sync_at,
                last_error_classification=self._last_error_classification,
                last_error_message=self._last_error_message,
                next_scheduled_attempt_at=self._next_scheduled_attempt_at,
                consecutive_failures=self._consecutive_failures,
                pending_changes_count=pending,
                unresolved_conflicts_count=conflicts,
                device_id=self.device_id,
                is_running=self.is_running(),
            )

    def _set_state(self, new_state: SyncWorkerState) -> None:
        with self._lock:
            if self._state == new_state:
                return
            self._state = new_state

        self._emit(
            SyncEventType.STATUS_CHANGED,
            state=new_state,
            error=self._last_error_message,
        )

    def _emit(
        self,
        event_type: SyncEventType,
        *,
        state: SyncWorkerState | None = None,
        report: SyncReport | None = None,
        error: str | None = None,
        next_attempt_in: float | None = None,
    ) -> None:
        """Post a thread-safe message into the event queue for UI consumption."""
        st = state or self.state
        pending = 0
        conflicts = 0
        if self._worker_repos:
            try:
                outbox = self._worker_repos.get("sync_outbox")
                if outbox:
                    pending = len(outbox.get_pending(limit=500))
                cf_repo = self._worker_repos.get("sync_conflicts")
                if cf_repo:
                    conflicts = len(cf_repo.list_pending())
            except Exception:
                pass

        event = SyncEvent(
            event_type=event_type,
            timestamp=to_iso(utcnow()),
            state=st,
            pending_count=pending,
            conflict_count=conflicts,
            report=report,
            error=error,
            next_attempt_in_seconds=next_attempt_in,
        )
        self.event_queue.put(event)

    # ------------------------------------------------------------------ #
    # Lifecycle Controls
    # ------------------------------------------------------------------ #

    def start(self) -> bool:
        """Start the background synchronization thread.
        
        Returns True if newly started, False if already running.
        """
        with self._lock:
            if self.is_running():
                log.debug("SyncWorker start requested but already running")
                return False

            self._stop_event.clear()
            self._wake_event.clear()
            self._set_state(SyncWorkerState.STARTING)

            self._thread = threading.Thread(
                target=self._run_loop,
                name=f"MedFlow-SyncWorker-{self.device_id}",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout_seconds: float = 5.0) -> bool:
        """Signal the worker to terminate and wait up to timeout_seconds for it to exit."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._cleanup_worker_db()
                self._state = SyncWorkerState.STOPPED
                return True

            self._state = SyncWorkerState.STOPPING
            self._stop_event.set()
            self._wake_event.set()

        self._thread.join(timeout=max(0.1, float(timeout_seconds)))
        joined = not self._thread.is_alive()

        with self._lock:
            if joined:
                self._thread = None
                self._cleanup_worker_db()
                self._state = SyncWorkerState.STOPPED
                self._emit(SyncEventType.WORKER_STOPPED, state=SyncWorkerState.STOPPED)
            else:
                log.warning("SyncWorker thread did not terminate within %s seconds", timeout_seconds)

        return joined

    def trigger_sync(self) -> bool:
        """Request immediate synchronization (e.g. on manual click or network return).
        
        Wakes the worker thread if sleeping or backing off.
        """
        with self._lock:
            if not self.is_running():
                return False
            # Only wake if in an idle or backing off state
            if self._state in (SyncWorkerState.IDLE, SyncWorkerState.BACKING_OFF):
                self._wake_event.set()
                return True
            return False

    def sync_now_explicit(self) -> SyncReport:
        """Explicitly run a sync cycle on the caller's thread while respecting the execution lock.
        
        Guarantees that manual and background sync operations NEVER overlap.
        """
        locked = self._sync_execution_lock.acquire(blocking=False)
        if not locked:
            report = SyncReport(mode="manual")
            report.error = "Sync is already in progress"
            report.finished_at = to_iso(utcnow())
            return report

        try:
            return self._perform_sync_cycle(mode="manual")
        finally:
            self._sync_execution_lock.release()

    # ------------------------------------------------------------------ #
    # Worker Thread Main Loop
    # ------------------------------------------------------------------ #

    def _init_worker_db(self) -> None:
        """Open a dedicated thread-local SQLite connection and assemble repositories."""
        if self._worker_db is None:
            self._worker_db = Database(self.db_path)
            self._worker_repos = build_repositories(self._worker_db)
            transport = self.transport_factory() if self.transport_factory else None
            self._sync_engine = SyncEngine(
                self._worker_repos,
                device_id=self.device_id,
                transport=transport,
            )

    def _cleanup_worker_db(self) -> None:
        """Close worker connection and release database resources."""
        if self._worker_db is not None:
            try:
                self._worker_db.close()
            except Exception as exc:
                log.warning("Error closing worker database: %s", exc)
            finally:
                self._worker_db = None
                self._worker_repos = None
                self._sync_engine = None

    def _run_loop(self) -> None:
        """Top-level run loop executed strictly on the background worker thread."""
        try:
            self._init_worker_db()
        except Exception as exc:
            log.exception("SyncWorker failed to initialize worker database: %s", exc)
            self._last_error_classification = "DatabaseInitializationError"
            self._last_error_message = str(exc)
            self._set_state(SyncWorkerState.FAILED)
            return

        self._set_state(SyncWorkerState.IDLE)
        log.info("SyncWorker started for device '%s'", self.device_id)

        # Immediate sync on startup if transport available
        delay = 0.0

        while not self._stop_event.is_set():
            if delay > 0:
                self._calculate_next_attempt_at(delay)
                woken = self._wait_or_stopped(delay)
                self._wake_event.clear()
                if self._stop_event.is_set():
                    break

            # Attempt to acquire the sync execution lock (preventing overlap with manual sync)
            if not self._sync_execution_lock.acquire(blocking=False):
                log.debug("Sync cycle skipped: another sync execution is active")
                delay = self.min_backoff_seconds
                continue

            try:
                delay = self._execute_worker_cycle()
            except Exception as exc:
                # Catch-all: unexpected exceptions must NEVER kill the worker unhandled
                log.exception("Unexpected exception in SyncWorker execution: %s", exc)
                self._consecutive_failures += 1
                self._last_error_classification = "UnexpectedError"
                self._last_error_message = str(exc)
                delay = self._compute_backoff_delay(self._consecutive_failures)
                self._set_state(SyncWorkerState.BACKING_OFF)
            finally:
                self._sync_execution_lock.release()

        self._cleanup_worker_db()
        log.info("SyncWorker thread terminating cleanly for device '%s'", self.device_id)

    def _wait_or_stopped(self, timeout: float) -> bool:
        """Sleep for timeout or return early if wake or stop event is set."""
        return self._wake_event.wait(timeout=max(0.01, timeout))

    def _calculate_next_attempt_at(self, seconds: float) -> None:
        with self._lock:
            now_ts = self._time_func()
            target_ts = now_ts + seconds
            import datetime
            dt = datetime.datetime.fromtimestamp(target_ts, datetime.timezone.utc)
            self._next_scheduled_attempt_at = dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _compute_backoff_delay(self, failure_count: int) -> float:
        """Compute bounded exponential backoff with full random jitter."""
        factor = min(6, failure_count)
        base = self.min_backoff_seconds * (2 ** (factor - 1))
        capped = min(self.max_backoff_seconds, base)
        # Jitter: uniform between 0.8 and 1.2 of capped
        jitter = random.uniform(0.8, 1.2)
        return round(capped * jitter, 2)

    # ------------------------------------------------------------------ #
    # Sync Execution & Error Classification
    # ------------------------------------------------------------------ #

    def _execute_worker_cycle(self) -> float:
        """Perform one sync cycle, returning the delay in seconds before the next run."""
        # 1. Update transport if transport factory provided
        if self.transport_factory:
            transport = self.transport_factory()
            if self._sync_engine:
                self._sync_engine.transport = transport

        # 2. Check if transport is configured (if not, workstation is offline/unpaired)
        if self._sync_engine is None or self._sync_engine.transport is None:
            self._set_state(SyncWorkerState.IDLE)
            return self.interval_seconds

        self._set_state(SyncWorkerState.SYNCING)
        self._emit(SyncEventType.SYNC_STARTED, state=SyncWorkerState.SYNCING)

        try:
            report = self._perform_sync_cycle(mode="automatic")
        except Exception as exc:
            return self._handle_cycle_failure(exc)

        if report.error:
            # Engine returned report with error string
            return self._handle_cycle_error_string(report.error, report)

        # Successful sync cycle
        self._consecutive_failures = 0
        self._last_error_classification = None
        self._last_error_message = None
        self._last_successful_sync_at = report.finished_at

        self._set_state(SyncWorkerState.IDLE)
        self._emit(
            SyncEventType.SYNC_SUCCEEDED,
            state=SyncWorkerState.IDLE,
            report=report,
        )

        if report.reset_performed:
            self._emit(SyncEventType.SCOPE_RESET_REQUIRED, state=SyncWorkerState.IDLE)

        return self.interval_seconds

    def _perform_sync_cycle(self, mode: str) -> SyncReport:
        """Run the SyncEngine sync_now cycle."""
        if self._sync_engine is None:
            self._init_worker_db()
        return self._sync_engine.sync_now(mode=mode)

    def _handle_cycle_failure(self, exc: Exception) -> float:
        """Classify exceptions and determine backoff or terminal pause."""
        self._consecutive_failures += 1
        msg = str(exc)

        if isinstance(exc, ServerRejectedError):
            status = exc.status_code
            if status in (401,):
                # Authentication expired or invalid
                self._last_error_classification = "AuthenticationExpired"
                self._last_error_message = f"Authentication rejected (HTTP {status}): {msg}"
                self._set_state(SyncWorkerState.AUTHENTICATION_REQUIRED)
                self._emit(SyncEventType.AUTH_FAILED, state=SyncWorkerState.AUTHENTICATION_REQUIRED, error=msg)
                # Terminal wait: pause until re-authenticated or woken
                return 86400.0
            elif status in (403,):
                # Workstation revoked, scope unauthorized, or missing pairing
                detail = exc.detail
                err_code = ""
                err_text = ""
                if isinstance(detail, dict):
                    err_code = str(detail.get("code") or "")
                    err_text = str(detail.get("message") or "")
                elif isinstance(detail, str):
                    err_text = detail

                if err_code == "DEVICE_REVOKED" or "revoked" in err_text.lower():
                    self._last_error_classification = "DeviceRevoked"
                    self._last_error_message = f"Workstation revoked (HTTP {status}): {msg}"
                    self._set_state(SyncWorkerState.DEVICE_REVOKED)
                    self._emit(SyncEventType.DEVICE_REVOKED, state=SyncWorkerState.DEVICE_REVOKED, error=msg)
                    if self.on_revoked:
                        try:
                            self.on_revoked(self.device_id)
                        except Exception as cb_exc:
                            log.warning("on_revoked callback failed: %s", cb_exc)
                    return 86400.0
                elif err_code in ("DEVICE_NOT_BOUND", "DEPARTMENT_REQUIRED") or "paired desktop session is required" in err_text.lower() or "scope" in err_text.lower():
                    self._last_error_classification = "ScopeUnauthorized"
                    self._last_error_message = f"Authorization failed (HTTP {status}): {msg}"
                    self._set_state(SyncWorkerState.AUTHENTICATION_REQUIRED)
                    self._emit(SyncEventType.AUTH_FAILED, state=SyncWorkerState.AUTHENTICATION_REQUIRED, error=msg)
                    return 86400.0
                else:
                    self._last_error_classification = "Forbidden"
                    self._last_error_message = msg
                    delay = self._compute_backoff_delay(self._consecutive_failures)
                    self._set_state(SyncWorkerState.BACKING_OFF)
                    self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, error=msg, next_attempt_in=delay)
                    return delay
            else:
                self._last_error_classification = f"ServerRejected_{status}"
                self._last_error_message = msg
                delay = self._compute_backoff_delay(self._consecutive_failures)
                self._set_state(SyncWorkerState.BACKING_OFF)
                self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, error=msg, next_attempt_in=delay)
                return delay

        elif isinstance(exc, (NetworkTransportError, ConnectionError, TimeoutError, OSError)):
            self._last_error_classification = "NetworkOffline"
            self._last_error_message = f"Network unavailable: {msg}"
            delay = self._compute_backoff_delay(self._consecutive_failures)
            self._set_state(SyncWorkerState.BACKING_OFF)
            self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, error=msg, next_attempt_in=delay)
            return delay

        else:
            self._last_error_classification = type(exc).__name__
            self._last_error_message = msg
            delay = self._compute_backoff_delay(self._consecutive_failures)
            self._set_state(SyncWorkerState.BACKING_OFF)
            self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, error=msg, next_attempt_in=delay)
            return delay

    def _handle_cycle_error_string(self, error_str: str, report: SyncReport) -> float:
        """Handle errors captured within SyncReport."""
        self._consecutive_failures += 1
        lowered = error_str.lower()
        if "401" in lowered or "unauthorized" in lowered:
            self._last_error_classification = "AuthenticationExpired"
            self._last_error_message = error_str
            self._set_state(SyncWorkerState.AUTHENTICATION_REQUIRED)
            self._emit(SyncEventType.AUTH_FAILED, state=SyncWorkerState.AUTHENTICATION_REQUIRED, error=error_str)
            return 86400.0
        elif "revoked" in lowered:
            self._last_error_classification = "DeviceRevoked"
            self._last_error_message = error_str
            self._set_state(SyncWorkerState.DEVICE_REVOKED)
            self._emit(SyncEventType.DEVICE_REVOKED, state=SyncWorkerState.DEVICE_REVOKED, error=error_str)
            if self.on_revoked:
                try:
                    self.on_revoked(self.device_id)
                except Exception as cb_exc:
                    log.warning("on_revoked callback failed: %s", cb_exc)
            return 86400.0
        elif (
            "network" in lowered
            or "connection" in lowered
            or "timeout" in lowered
            or "reset by peer" in lowered
            or "refused" in lowered
            or "unreachable" in lowered
        ):
            self._last_error_classification = "NetworkOffline"
            self._last_error_message = error_str
            delay = self._compute_backoff_delay(self._consecutive_failures)
            self._set_state(SyncWorkerState.BACKING_OFF)
            self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, report=report, error=error_str, next_attempt_in=delay)
            return delay
        else:
            # Check if exception class name was captured in string or default to classification
            classification = "SyncError"
            for candidate in ("RuntimeError", "ValueError", "TypeError", "OSError", "KeyError"):
                if candidate in error_str:
                    classification = candidate
                    break
            self._last_error_classification = classification
            self._last_error_message = error_str
            delay = self._compute_backoff_delay(self._consecutive_failures)
            self._set_state(SyncWorkerState.BACKING_OFF)
            self._emit(SyncEventType.SYNC_FAILED, state=SyncWorkerState.BACKING_OFF, report=report, error=error_str, next_attempt_in=delay)
            return delay
