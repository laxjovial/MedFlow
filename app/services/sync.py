"""Sync engine: local-first change tracking with push/pull to a MedFlow server.

The desktop app stays fully usable offline. Every patient row carries
``version``, ``updated_at``, ``device_id``, and ``change_id``.
Local edits are recorded in a durable outbox; push sends in-flight batches;
pull merges remote rows; conflicts (same version, both changed) are reported,
never silently overwritten. Cursors and applied pages commit atomically.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.models import AuditEvent, Patient
from app.models.audit import EVENT_SYNCED
from app.utils.dates import to_iso, utcnow
from app.utils.logging_utils import get_logger

log = get_logger("services.sync")


@dataclass
class SyncConflict:
    """A row changed on both sides since the last sync."""

    patient_number: str
    field: str
    local_value: object
    remote_value: object

    def describe(self) -> str:
        return (f"{self.patient_number}.{self.field}: "
                f"local={self.local_value!r} remote={self.remote_value!r}")


@dataclass
class SyncReport:
    """What one sync run did — shown verbatim in the UI."""

    pushed: int = 0
    pulled: int = 0
    conflicts: list[SyncConflict] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: to_iso(utcnow()))
    finished_at: str | None = None
    mode: str = "manual"
    error: str | None = None
    reset_performed: bool = False

    def summary(self) -> str:
        if self.error:
            return f"Sync failed: {self.error}"
        text = f"Pushed {self.pushed}, pulled {self.pulled}"
        if self.conflicts:
            text += f", {len(self.conflicts)} conflict(s) to review"
        if self.reset_performed:
            text += " (scope reset completed)"
        return text


class SyncEngine:
    """Durable change tracking and merge logic; transport is injected.

    Transport interface:
    - push: transport({"op": "push", "device_id": str, "batch_id": str, "patients": list[dict]}) -> dict
        Response: {"accepted": int, "accepted_patient_numbers": list[str],
                   "conflicted_patient_numbers": list[str], "server_cursor": int, ...}
    - pull: transport({"op": "pull", "device_id": str, "since": int, "removal_since": int,
                       "limit": int, "scope_version": int}) -> dict
        Response: {"reset_required": bool, "scope_version": int, "patients": list[dict],
                   "cursor": int, "has_more": bool, "removals": list[dict],
                   "removal_cursor": int, "has_more_removals": bool, ...}
    """

    def __init__(self, repos, device_id: str = "workstation-01", transport=None):
        self.repos = repos
        self.device_id = device_id
        self.transport = transport          # callable(payload) -> response
        self.auto_mode: str = "manual"      # manual | automatic | auto_plus_manual

        # Initialize persistent sync state and recover stranded in-flight outbox records
        self._init_persistence()

    def _init_persistence(self) -> None:
        state_repo = self.repos.get("sync_state")
        outbox_repo = self.repos.get("sync_outbox")

        if state_repo is not None:
            # Check existing device identity in sync_state
            existing = state_repo._query_one(
                "SELECT device_id FROM sync_state LIMIT 1"
            )
            if existing and existing["device_id"] != self.device_id:
                raise ValueError(
                    f"Sync state is already bound to device '{existing['device_id']}', "
                    f"cannot reuse with '{self.device_id}'"
                )
            state_repo.init_state(self.device_id)

        if outbox_repo is not None:
            # Recover any stranded in_flight batches from previous crashed runs
            outbox_repo.recover_in_flight()

    @property
    def sync_state(self) -> dict:
        state_repo = self.repos.get("sync_state")
        if state_repo is not None:
            return state_repo.get_state(self.device_id)
        return {
            "device_id": self.device_id,
            "patient_cursor": 0,
            "removal_cursor": 0,
            "scope_version": 1,
            "target_scope_version": None,
            "reset_state": "IDLE",
            "last_sync_at": None,
        }

    @property
    def last_sync_at(self) -> str | None:
        return self.sync_state.get("last_sync_at")

    @last_sync_at.setter
    def last_sync_at(self, value: str | None) -> None:
        state_repo = self.repos.get("sync_state")
        if state_repo is not None:
            state_repo.advance_cursors(self.device_id, last_sync_at=value)

    # ------------------------------------------------------------------ #
    # change tracking
    # ------------------------------------------------------------------ #

    def pending_changes(self, since: str | None = None) -> list[Patient]:
        """Patients changed locally awaiting synchronization."""
        outbox_repo = self.repos.get("sync_outbox")
        if outbox_repo is not None:
            pending = outbox_repo.get_pending(limit=500)
            return [Patient.from_row(json.loads(r["payload"])) for r in pending]
        return self.repos["patients"].changes_since(since or self.last_sync_at)

    def pending_count(self) -> int:
        outbox_repo = self.repos.get("sync_outbox")
        if outbox_repo is not None:
            return len(outbox_repo.get_pending(limit=500))
        return len(self.pending_changes())

    # ------------------------------------------------------------------ #
    # push pipeline
    # ------------------------------------------------------------------ #

    def push_pending(self, batch_id: str | None = None) -> tuple[int, list[str], list[str]]:
        """Prepare pending outbox entries, submit to transport, and process acknowledgements."""
        outbox_repo = self.repos.get("sync_outbox")
        if outbox_repo is None or self.transport is None:
            return 0, [], []

        bid = batch_id or uuid.uuid4().hex
        db = self.repos["patients"].db

        # 1 & 2: Select and mark in_flight atomically
        with db.transaction(immediate=True):
            in_flight = outbox_repo.prepare_batch(bid, limit=100)

        if not in_flight:
            return 0, [], []

        # 3. Submit exact stored payloads
        patients_payload = [json.loads(r["payload"]) for r in in_flight]
        push_request = {
            "op": "push",
            "device_id": self.device_id,
            "batch_id": bid,
            "patients": patients_payload,
        }

        try:
            response = self.transport(push_request)
        except Exception:
            # Recover batch to pending on transport failure
            with db.transaction(immediate=True):
                outbox_repo.recover_in_flight(bid)
            raise

        accepted_pnums = response.get("accepted_patient_numbers", [])
        conflicted_pnums = response.get("conflicted_patient_numbers", [])

        # 4, 5, 6, 7: Process server response atomically
        with db.transaction(immediate=True):
            outbox_repo.acknowledge_batch(
                batch_id=bid,
                accepted_patient_numbers=accepted_pnums,
                conflicted_patient_numbers=conflicted_pnums,
                server_note=response.get("server_note"),
            )

        return len(accepted_pnums), accepted_pnums, conflicted_pnums

    def build_push_payload(self) -> dict:
        changes = self.pending_changes()
        return {
            "device_id": self.device_id,
            "batch_id": uuid.uuid4().hex,
            "change_id": uuid.uuid4().hex,
            "sent_at": to_iso(utcnow()),
            "patients": [p.to_row() for p in changes],
        }

    # ------------------------------------------------------------------ #
    # pull pipeline
    # ------------------------------------------------------------------ #

    def pull_changes(self, limit: int = 100) -> tuple[int, list[SyncConflict], bool]:
        """Pull server changes and removals, applying them in atomic per-page transactions."""
        state_repo = self.repos.get("sync_state")
        db = self.repos["patients"].db
        total_pulled = 0
        all_conflicts: list[SyncConflict] = []

        has_more_changes = True
        has_more_removals = True

        while has_more_changes or has_more_removals:
            state = self.sync_state
            pull_req = {
                "op": "pull",
                "device_id": self.device_id,
                "since": state["patient_cursor"],
                "removal_since": state["removal_cursor"],
                "limit": limit,
                "scope_version": state["scope_version"],
            }
            resp = self.transport(pull_req)

            # Check if scope reset is required
            if resp.get("reset_required"):
                self._handle_scope_reset(resp)
                return total_pulled, all_conflicts, True

            patients = resp.get("patients", [])
            removals = resp.get("removals", [])
            new_cursor = resp.get("cursor", state["patient_cursor"])
            new_rem_cursor = resp.get("removal_cursor", state["removal_cursor"])

            # Apply page & advance cursors atomically in SQLite
            with db.transaction(immediate=True):
                # 1. Apply removals
                outbox_repo = self.repos.get("sync_outbox")
                pending_pnums = set()
                if outbox_repo is not None:
                    pending_rows = outbox_repo._query_all(
                        "SELECT patient_number FROM sync_outbox WHERE status IN ('pending', 'in_flight')"
                    )
                    pending_pnums = {r["patient_number"] for r in pending_rows}

                for rem in removals:
                    pnum = rem["patient_number"]
                    local_p = self.repos["patients"].get_by_number(pnum)
                    if local_p:
                        # Soft delete locally without creating an outbox mutation for push
                        self.repos["patients"].soft_delete(
                            local_p.patient_id, actor="sync", device_id=self.device_id, record_outbox=False
                        )
                        # If patient had pending local edits, record conflict so it is surfaced
                        # for clinical review rather than being silently discarded or causing desync
                        if pnum in pending_pnums:
                            conflict_desc = [
                                SyncConflict(pnum, "scope", "local_pending_edits", "de_scoped_by_server")
                            ]
                            all_conflicts.extend(conflict_desc)
                            conflict_repo = self.repos.get("sync_conflicts")
                            if conflict_repo is not None:
                                local_row = local_p.to_row()
                                conflict_repo.record_patient_conflict(
                                    fingerprint=hashlib.sha256(
                                        f"scope_conflict:{pnum}:{local_p.version}".encode("utf-8")
                                    ).hexdigest(),
                                    entity_id=pnum,
                                    local_version=local_p.version,
                                    remote_version=rem.get("version", local_p.version),
                                    local_snapshot=local_row,
                                    remote_snapshot={"status": "de_scoped", "event_seq": rem.get("event_seq")},
                                    conflicting_fields=["scope"],
                                    source_device_id="server",
                                    detected_at=to_iso(utcnow()),
                                )

                # 2. Apply patient changes
                for row in patients:
                    remote = Patient.from_row(row)
                    local = self.repos["patients"].get_by_number(remote.patient_number)

                    if local is None:
                        self.repos["patients"].upsert_from_remote(remote)
                        self._apply_clinical_bundle_if_present(row, remote)
                        total_pulled += 1
                        continue

                    # Check for conflict if row changed on both sides:
                    # either remote is newer, or versions match but fields differ while local has pending unsynced edits
                    conflicts = self._detect_conflicts(local, remote)
                    has_pending_outbox = False
                    if outbox_repo is not None:
                        has_pending_outbox = bool(outbox_repo.has_pending(local.patient_number))
                    has_local_edit = (local.device_id == self.device_id) or has_pending_outbox

                    if remote.version > local.version:
                        if conflicts and has_pending_outbox:
                            all_conflicts.extend(conflicts)
                            self._record_conflict(local, remote, conflicts)
                            continue
                        self.repos["patients"].upsert_from_remote(remote)
                        self._apply_clinical_bundle_if_present(row, remote)
                        total_pulled += 1
                    elif remote.version == local.version:
                        if conflicts and (has_local_edit or has_pending_outbox):
                            all_conflicts.extend(conflicts)
                            self._record_conflict(local, remote, conflicts)
                            continue
                        self._apply_clinical_bundle_if_present(row, remote)
                    else:
                        # Even if local version is numerically higher (e.g. from local notes/vitals edits),
                        # unpack any incoming remote clinical sub-records additively
                        self._apply_clinical_bundle_if_present(row, remote)

                # 3. Advance cursors atomically
                if state_repo is not None:
                    state_repo.advance_cursors(
                        self.device_id,
                        patient_cursor=new_cursor,
                        removal_cursor=new_rem_cursor,
                    )

            has_more_changes = bool(resp.get("has_more", False))
            has_more_removals = bool(resp.get("has_more_removals", False))

        return total_pulled, all_conflicts, False

    def _record_conflict(self, local: Patient, remote: Patient, conflicts: list[SyncConflict]) -> None:
        conflict_repo = self.repos.get("sync_conflicts")
        if conflict_repo is None:
            return
        local_row = local.to_row()
        remote_row = remote.to_row()
        fields = sorted({c.field for c in conflicts})
        fingerprint_payload = {
            "entity_type": "patient",
            "entity_id": local.patient_number,
            "local_version": local.version,
            "remote_version": remote.version,
            "local_snapshot": local_row,
            "remote_snapshot": remote_row,
            "fields": fields,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        conflict_repo.record_patient_conflict(
            fingerprint=fingerprint,
            entity_id=local.patient_number,
            local_version=local.version,
            remote_version=remote.version,
            local_snapshot=local_row,
            remote_snapshot=remote_row,
            conflicting_fields=fields,
            source_device_id=remote.device_id,
            detected_at=to_iso(utcnow()),
        )

    def apply_pull_payload(self, payload: dict) -> SyncReport:
        """Compatibility method for local tests and legacy callers."""
        report = SyncReport(mode="pull")
        for row in payload.get("patients", []):
            remote = Patient.from_row(row)
            local = self.repos["patients"].get_by_number(remote.patient_number)
            if local is None:
                self.repos["patients"].upsert_from_remote(remote)
                self._apply_clinical_bundle_if_present(row, remote)
                report.pulled += 1
                continue
            conflicts = self._detect_conflicts(local, remote)
            has_local_edit = (local.device_id == self.device_id)

            if (remote.updated_at or "") > (local.updated_at or ""):
                if conflicts and has_local_edit:
                    report.conflicts.extend(conflicts)
                    self._record_conflict(local, remote, conflicts)
                    continue
                self.repos["patients"].upsert_from_remote(remote)
                self._apply_clinical_bundle_if_present(row, remote)
                report.pulled += 1
            elif (remote.updated_at or "") == (local.updated_at or ""):
                if conflicts and has_local_edit:
                    report.conflicts.extend(conflicts)
                    self._record_conflict(local, remote, conflicts)
                    continue
                if remote.version > local.version:
                    self.repos["patients"].upsert_from_remote(remote)
                    self._apply_clinical_bundle_if_present(row, remote)
                    report.pulled += 1
                else:
                    self._apply_clinical_bundle_if_present(row, remote)
            else:
                # Even if timestamps differ or local version is higher/equal, apply clinical sub-records bundle
                self._apply_clinical_bundle_if_present(row, remote)
        self.repos["patients"].db.commit()
        report.finished_at = to_iso(utcnow())
        return report

    def _apply_clinical_bundle_if_present(self, row: dict, remote: Patient) -> None:
        """Unpack attached clinical sub-records bundle and apply idempotently by UUID."""
        bundle = row.get("__bundle__")
        if not bundle or not isinstance(bundle, dict):
            return

        # Fetch local patient to ensure we have local patient_id
        local_p = self.repos["patients"].get_by_number(remote.patient_number)
        if not local_p:
            return
        pid = local_p.patient_id

        applied_any = False
        from app.models.records import CLINICAL_MODELS
        for section, records in bundle.items():
            if section == "demographics" or not isinstance(records, list):
                continue
            repo = self.repos.get(section)
            model_cls = CLINICAL_MODELS.get(section)
            if not repo or not model_cls:
                continue

            for rec_dict in records:
                try:
                    rec_dict["patient_id"] = pid
                    model_obj = model_cls.from_row(rec_dict)
                    if hasattr(repo, "upsert_by_uuid"):
                        repo.upsert_by_uuid(model_obj)
                        applied_any = True
                    elif hasattr(repo, "insert"):
                        repo.insert(model_obj)
                        applied_any = True
                except Exception as exc:
                    log.warning("Failed applying clinical sub-record %s: %s", section, exc)

        # If sub-records were applied and local patient was not updated in this cycle, touch updated_at
        # so SQLite trigger fires an entry into sync_change_log with new high watermark
        if applied_any:
            self.repos["patients"]._exec(
                "UPDATE patients SET updated_at = ?, device_id = ? WHERE patient_id = ?",
                (to_iso(utcnow()), self.device_id, pid),
            )

    def _detect_conflicts(self, local: Patient, remote: Patient) -> list[SyncConflict]:
        fields = ("name", "age", "sex", "phone", "email", "address",
                  "blood_pressure", "heart_rate", "weight",
                  "medical_history", "diagnosis", "notes")
        out = []
        for f in fields:
            lv, rv = getattr(local, f, None), getattr(remote, f, None)
            if lv != rv:
                out.append(SyncConflict(local.patient_number, f, lv, rv))
        return out

    # ------------------------------------------------------------------ #
    # scope reset state machine
    # ------------------------------------------------------------------ #

    def _handle_scope_reset(self, reset_resp: dict) -> None:
        """Durable 4-state recovery: IDLE -> RESET_REQUIRED -> PURGING -> BASELINE_SYNC -> IDLE."""
        target_version = int(reset_resp.get("scope_version", 1))
        state_repo = self.repos["sync_state"]
        outbox_repo = self.repos["sync_outbox"]
        conflict_repo = self.repos.get("sync_conflicts")
        db = self.repos["patients"].db

        # 1. RESET_REQUIRED: mark target scope version
        state_repo.set_reset_state(
            self.device_id, reset_state="RESET_REQUIRED", target_scope_version=target_version
        )

        # 2. PURGING: Transition state and purge local mirror while preserving outbox & conflicts
        state_repo.set_reset_state(
            self.device_id, reset_state="PURGING", target_scope_version=target_version
        )

        with db.transaction(immediate=True):
            # Collect protected patient numbers
            pending_outbox = outbox_repo._query_all(
                "SELECT DISTINCT patient_number FROM sync_outbox WHERE status IN ('pending', 'in_flight')"
            )
            protected_pnums = {r["patient_number"] for r in pending_outbox}

            if conflict_repo is not None:
                pending_conflicts = conflict_repo.list_pending()
                for c in pending_conflicts:
                    protected_pnums.add(c["entity_id"])

            # Delete local patients that are NOT protected
            all_patients = self.repos["patients"]._query_all("SELECT patient_id, patient_number FROM patients")
            for p in all_patients:
                if p["patient_number"] not in protected_pnums:
                    # Soft delete local mirror
                    db.execute(
                        "UPDATE patients SET deleted = 1, updated_at = ? WHERE patient_id = ?",
                        (to_iso(utcnow()), p["patient_id"]),
                    )

        # 3. BASELINE_SYNC: reset cursors to 0 and stream all authorized records and removals
        state_repo.set_reset_state(
            self.device_id, reset_state="BASELINE_SYNC", target_scope_version=target_version
        )
        state_repo.advance_cursors(self.device_id, patient_cursor=0, removal_cursor=0)

        # Perform baseline pull until both patient updates and removals are caught up
        has_more_patients = True
        has_more_removals = True
        while has_more_patients or has_more_removals:
            state = self.sync_state
            resp = self.transport({
                "op": "pull",
                "device_id": self.device_id,
                "since": state["patient_cursor"],
                "removal_since": state["removal_cursor"],
                "limit": 100,
                "scope_version": target_version,
            })
            patients = resp.get("patients", [])
            removals = resp.get("removals", [])
            new_cursor = resp.get("cursor", state["patient_cursor"])
            new_rem_cursor = resp.get("removal_cursor", state["removal_cursor"])

            with db.transaction(immediate=True):
                for rem in removals:
                    pnum = rem["patient_number"]
                    local_p = self.repos["patients"].get_by_number(pnum)
                    if local_p:
                        self.repos["patients"].soft_delete(
                            local_p.patient_id, actor="sync", device_id=self.device_id, record_outbox=False
                        )
                for row in patients:
                    remote = Patient.from_row(row)
                    self.repos["patients"].upsert_from_remote(remote)
                state_repo.advance_cursors(
                    self.device_id,
                    patient_cursor=new_cursor,
                    removal_cursor=new_rem_cursor,
                )
            has_more_patients = bool(resp.get("has_more", False))
            has_more_removals = bool(resp.get("has_more_removals", False))

        # 4. IDLE: Complete reset and advance scope_version
        state_repo.complete_scope_reset(
            self.device_id,
            new_scope_version=target_version,
            patient_cursor=self.sync_state["patient_cursor"],
            removal_cursor=self.sync_state["removal_cursor"],
            last_sync_at=to_iso(utcnow()),
        )

    def resume_interrupted_reset_if_needed(self) -> bool:
        """Inspect reset_state and resume an interrupted scope reset."""
        state = self.sync_state
        r_state = state.get("reset_state", "IDLE")
        if r_state == "IDLE":
            return False

        target_version = state.get("target_scope_version") or state.get("scope_version", 1)
        self._handle_scope_reset({"scope_version": target_version})
        return True

    # ------------------------------------------------------------------ #
    # full sync cycle
    # ------------------------------------------------------------------ #

    def sync_now(self, mode: str = "manual") -> SyncReport:
        """Pull remote changes (catching removals/de-scopes), then push local changes."""
        report = SyncReport(mode=mode)

        if self.transport is None:
            payload = self.build_push_payload()
            report.pushed = len(payload["patients"])
            report.finished_at = to_iso(utcnow())
            return report

        try:
            # Check for interrupted scope reset first
            was_reset = self.resume_interrupted_reset_if_needed()
            if was_reset:
                report.reset_performed = True

            # Step 1: Pull remote changes to catch up, detect conflicts, and apply de-scopes
            pulled_count, conflicts, reset_happened = self.pull_changes()
            report.pulled = pulled_count
            report.conflicts = conflicts
            if reset_happened:
                report.reset_performed = True

            # Step 2: Push local pending changes (excluding any quarantined/soft-deleted)
            pushed_count, _, _ = self.push_pending()
            report.pushed = pushed_count

        except Exception as exc:
            report.error = f"{type(exc).__name__}: {exc}"
        finally:
            report.finished_at = to_iso(utcnow())
            if report.error is None:
                self.last_sync_at = report.finished_at
                self.record_sync_event(report)

        return report

    # ------------------------------------------------------------------ #
    # history
    # ------------------------------------------------------------------ #

    def record_sync_event(self, report: SyncReport) -> None:
        self.repos["audit"].record(
            AuditEvent(
                action=EVENT_SYNCED, entity_type="database",
                entity_id=self.device_id, details=report.summary(),
                actor=self.device_id,
            )
        )
