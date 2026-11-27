"""Desktop CustomTkinter conflict review and resolution panel.

Provides side-by-side comparison, field-level merge controls, and atomic
resolution for ordinary data conflicts, while strictly walling off scope
conflicts behind protected custody warnings and administrative workflows.
"""

from __future__ import annotations

import json
import customtkinter as ctk

from app.ui.components import Section, StatCard
from app.ui.theme import (
    ACCENT, ACCENT_SOFT, DANGER, F_BODY, F_BOLD, F_H2, F_H3, F_SMALL,
    INK, LINE, MUTED, OK,
)


class SyncConflictPanel(Section):
    """Conflict review workspace embedded within Settings."""

    def __init__(self, master, app):
        super().__init__(master, "Synchronization conflicts")
        self.app = app
        self._selected_conflict_id: int | None = None
        self._selectors: dict[str, ctk.CTkSegmentedButton] = {}

        # Content container inside the Section
        self.content = ctk.CTkFrame(self, fg_color="transparent")
        self.content.grid(row=1, column=0, sticky="nsew", padx=12, pady=(2, 12))
        self.content.grid_columnconfigure(0, weight=1)

        self._build_ui()

    def _build_ui(self) -> None:
        # Top summary stats
        stat_bar = ctk.CTkFrame(self.content, fg_color="transparent")
        stat_bar.pack(fill="x", pady=(0, 10))

        self.stat_pending = StatCard(stat_bar, "Pending review", "0")
        self.stat_pending.pack(side="left", padx=(0, 8))

        self.stat_scope = StatCard(stat_bar, "Scope conflicts", "0", alert=True)
        self.stat_scope.pack(side="left", padx=(0, 8))

        btn_refresh = ctk.CTkButton(
            stat_bar, text="Refresh conflicts", font=F_SMALL, height=32,
            fg_color="transparent", border_width=1, border_color=LINE,
            text_color=INK, command=self.load_conflicts,
        )
        btn_refresh.pack(side="right", pady=8)

        # Split pane: Conflict List (Left/Top) + Conflict Detail / Resolver (Right/Bottom)
        self.split_frame = ctk.CTkFrame(self.content, fg_color="transparent")
        self.split_frame.pack(fill="both", expand=True)
        self.split_frame.grid_columnconfigure(0, weight=4)
        self.split_frame.grid_columnconfigure(1, weight=6)

        # Left pane: List of conflicts
        self.list_frame = ctk.CTkFrame(
            self.split_frame, corner_radius=8, border_width=1, border_color=LINE
        )
        self.list_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=4)
        self.list_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.list_frame, text="PENDING CONFLICTS", font=F_H3, text_color=MUTED, anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 6))

        self.items_container = ctk.CTkScrollableFrame(self.list_frame, fg_color="transparent", height=280)
        self.items_container.pack(fill="both", expand=True, padx=4, pady=4)

        # Right pane: Comparison & resolution actions
        self.detail_frame = ctk.CTkFrame(
            self.split_frame, corner_radius=8, border_width=1, border_color=LINE
        )
        self.detail_frame.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=4)
        self.detail_frame.grid_columnconfigure(0, weight=1)

        self._show_detail_placeholder("Select a conflict from the list to review and resolve.")

    def _show_detail_placeholder(self, message: str) -> None:
        for w in self.detail_frame.winfo_children():
            w.destroy()
        lbl = ctk.CTkLabel(self.detail_frame, text=message, font=F_SMALL, text_color=MUTED, anchor="center")
        lbl.pack(fill="both", expand=True, padx=20, pady=40)

    # ------------------------------------------------------------------ #
    # Data loading
    # ------------------------------------------------------------------ #

    def load_conflicts(self) -> None:
        """Fetch pending conflicts from repository and populate list."""
        if "sync.manage" not in self.app.permissions or "patients.view" not in self.app.permissions:
            self._show_detail_placeholder("Permission required: sync.manage and patients.view")
            return

        for w in self.items_container.winfo_children():
            w.destroy()

        try:
            repo = self.app.repos["sync_conflicts"]
            rows = repo.list_pending(limit=200)
        except Exception as exc:
            self._show_detail_placeholder(f"Failed to load conflicts: {exc}")
            return

        pending_count = len(rows)
        scope_count = 0

        for r in rows:
            conf_fields = r.get("conflicting_fields") or ""
            if isinstance(conf_fields, str) and "scope" in conf_fields:
                scope_count += 1
            elif isinstance(conf_fields, list) and "scope" in conf_fields:
                scope_count += 1

        self.stat_pending.set(str(pending_count))
        self.stat_scope.set(str(scope_count), alert=scope_count > 0)

        if not rows:
            ctk.CTkLabel(
                self.items_container, text="No pending synchronization conflicts.",
                font=F_SMALL, text_color=MUTED, anchor="w"
            ).pack(fill="x", padx=12, pady=12)
            self._show_detail_placeholder("All synchronization conflicts are resolved.")
            return

        for item in rows:
            cid = item["conflict_id"]
            pnum = item["entity_id"]
            c_fields = item.get("conflicting_fields") or []
            if isinstance(c_fields, str):
                try:
                    c_fields = json.loads(c_fields)
                except Exception:
                    c_fields = [c_fields]

            is_scope = "scope" in c_fields

            card = ctk.CTkFrame(self.items_container, corner_radius=6, border_width=1, border_color=LINE)
            card.pack(fill="x", pady=2, padx=4)

            top_row = ctk.CTkFrame(card, fg_color="transparent")
            top_row.pack(fill="x", padx=8, pady=(6, 2))

            ctk.CTkLabel(top_row, text=pnum, font=F_BOLD, anchor="w").pack(side="left")

            badge_text = "SCOPE CONFLICT" if is_scope else f"v{item.get('local_version', 1)} ⇋ v{item.get('remote_version', 1)}"
            badge_color = "#FDECEA" if is_scope else ACCENT_SOFT
            badge_txt_color = DANGER if is_scope else ACCENT
            lbl_badge = ctk.CTkLabel(
                top_row, text=badge_text, font=F_SMALL, fg_color=badge_color,
                text_color=badge_txt_color, corner_radius=4, padx=6, pady=1
            )
            lbl_badge.pack(side="right")

            bot_row = ctk.CTkFrame(card, fg_color="transparent")
            bot_row.pack(fill="x", padx=8, pady=(2, 6))

            desc_text = "Patient de-scoped with local pending edits" if is_scope else f"Fields: {', '.join(c_fields)}"
            ctk.CTkLabel(bot_row, text=desc_text, font=F_SMALL, text_color=MUTED, anchor="w").pack(side="left")

            btn_rev = ctk.CTkButton(
                bot_row, text="Review", font=F_SMALL, height=26, width=64,
                command=lambda conflict_id=cid: self.open_conflict(conflict_id)
            )
            btn_rev.pack(side="right")

    # ------------------------------------------------------------------ #
    # Detail & Comparison
    # ------------------------------------------------------------------ #

    def open_conflict(self, conflict_id: int) -> None:
        """Display local vs remote comparison and appropriate resolution controls."""
        self._selected_conflict_id = conflict_id
        for w in self.detail_frame.winfo_children():
            w.destroy()

        try:
            repo = self.app.repos["sync_conflicts"]
            item = repo.get_conflict(conflict_id)
        except Exception as exc:
            self._show_detail_placeholder(f"Could not load conflict detail: {exc}")
            return

        if not item or item.get("status") != "pending":
            self._show_detail_placeholder("This conflict is no longer pending.")
            self.load_conflicts()
            return

        pnum = item["entity_id"]
        local_snap = item.get("local_snapshot") or {}
        remote_snap = item.get("remote_snapshot") or {}
        fields = item.get("conflicting_fields") or []

        is_scope = "scope" in fields

        # Header
        head = ctk.CTkFrame(self.detail_frame, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(12, 6))

        title_txt = f"Patient {pnum} — " + ("Scope Conflict Review" if is_scope else "Compare Versions")
        ctk.CTkLabel(head, text=title_txt, font=F_H2, anchor="w").pack(side="left")

        # Scrollable content area for fields
        scroll_content = ctk.CTkScrollableFrame(self.detail_frame, fg_color="transparent", height=240)
        scroll_content.pack(fill="both", expand=True, padx=12, pady=6)

        if is_scope:
            # SCOPE CONFLICT VIEW: Warning banner + Protected Actions
            warn_card = ctk.CTkFrame(scroll_content, fg_color="#FDECEA", corner_radius=8)
            warn_card.pack(fill="x", pady=(0, 10), padx=4)

            ctk.CTkLabel(
                warn_card, text="⚠️ AUTHORIZATION & DATA CUSTODY CONFLICT",
                font=F_BOLD, text_color=DANGER, anchor="w"
            ).pack(fill="x", padx=12, pady=(10, 4))

            msg = (
                "The server indicates this patient was transferred or de-scoped from this facility.\n"
                "However, this workstation holds pending offline clinical edits at version "
                f"{item.get('local_version', 1)}.\n\n"
                "To maintain clinical data integrity, the record is quarantined and excluded from ordinary rosters."
            )
            ctk.CTkLabel(warn_card, text=msg, font=F_SMALL, text_color="#7A1D1D", justify="left", anchor="w").pack(
                fill="x", padx=12, pady=(0, 10)
            )

            # Show local clinical edits that were pending
            ctk.CTkLabel(scroll_content, text="Pending Local Clinical State", font=F_BOLD, anchor="w").pack(fill="x", pady=(8, 2))
            for f in ("name", "age", "diagnosis", "notes"):
                if f in local_snap and local_snap[f] is not None:
                    row_f = ctk.CTkFrame(scroll_content, fg_color="transparent")
                    row_f.pack(fill="x", pady=1)
                    ctk.CTkLabel(row_f, text=f.capitalize(), font=F_SMALL, text_color=MUTED, width=90, anchor="w").pack(side="left")
                    ctk.CTkLabel(row_f, text=str(local_snap[f]), font=F_BODY, anchor="w").pack(side="left")

            # Scope Conflict Action Controls (No ordinary field merge permitted!)
            actions = ctk.CTkFrame(self.detail_frame, fg_color="transparent")
            actions.pack(fill="x", padx=16, pady=12)

            btn_quarantine = ctk.CTkButton(
                actions, text="Keep Quarantined", font=F_SMALL, height=32,
                fg_color="transparent", border_width=1, border_color=LINE, text_color=INK,
                command=lambda: self.app.toast("Record remains safely quarantined.", "ok")
            )
            btn_quarantine.pack(side="left", padx=(0, 8))

            btn_ack_descope = ctk.CTkButton(
                actions, text="Acknowledge De-Scope & Discard Local Edit", font=F_SMALL, height=32,
                fg_color="#FDECEA", hover_color="#F8D7D4", text_color=DANGER,
                command=lambda: self._resolve_scope_descope(conflict_id, pnum)
            )
            btn_ack_descope.pack(side="left", padx=(0, 8))

            # Reassign Scope button (Available only if user has patients.edit and departments exist)
            if "patients.edit" in self.app.permissions:
                btn_reassign = ctk.CTkButton(
                    actions, text="Reassign Scope…", font=F_SMALL, height=32,
                    fg_color=ACCENT, hover_color="#0F5A47", text_color="#FFFFFF",
                    command=lambda: self._prompt_reassign_scope(conflict_id, pnum, item.get("local_version", 1))
                )
                btn_reassign.pack(side="left")

        else:
            # ORDINARY CONFLICT VIEW: Side-by-side comparison + merge controls
            table_header = ctk.CTkFrame(scroll_content, fg_color="#F0F4F8", corner_radius=6)
            table_header.pack(fill="x", pady=(0, 4))
            ctk.CTkLabel(table_header, text="FIELD", font=F_SMALL, text_color=MUTED, width=120, anchor="w").pack(side="left", padx=8)
            ctk.CTkLabel(table_header, text="LOCAL (WORKSTATION)", font=F_SMALL, text_color=MUTED, width=150, anchor="w").pack(side="left", padx=4)
            ctk.CTkLabel(table_header, text="REMOTE (SERVER)", font=F_SMALL, text_color=MUTED, anchor="w").pack(side="left", padx=4)

            self._selectors = {}
            for field in fields:
                lv = local_snap.get(field)
                rv = remote_snap.get(field)

                row_box = ctk.CTkFrame(scroll_content, fg_color="transparent")
                row_box.pack(fill="x", pady=4)

                ctk.CTkLabel(row_box, text=field.capitalize(), font=F_BOLD, width=120, anchor="w").pack(side="left", padx=8)

                val_frame = ctk.CTkFrame(row_box, fg_color="transparent")
                val_frame.pack(side="left", fill="x", expand=True)

                lv_str = "—" if lv is None else str(lv)
                rv_str = "—" if rv is None else str(rv)

                ctk.CTkLabel(val_frame, text=lv_str, font=F_BODY, width=150, anchor="w").pack(side="left", padx=4)
                ctk.CTkLabel(val_frame, text=rv_str, font=F_BODY, anchor="w").pack(side="left", padx=4)

                # Segmented merge selector for this field
                seg = ctk.CTkSegmentedButton(row_box, values=["Local", "Remote"], height=28, width=130)
                seg.set("Local")
                seg.pack(side="right", padx=8)
                self._selectors[field] = (seg, lv, rv)

            # Ordinary Conflict Action Controls
            actions = ctk.CTkFrame(self.detail_frame, fg_color="transparent")
            actions.pack(fill="x", padx=16, pady=12)

            btn_local = ctk.CTkButton(
                actions, text="Keep Local", font=F_SMALL, height=32,
                command=lambda: self._execute_resolution(conflict_id, "keep_local", pnum)
            )
            btn_local.pack(side="left", padx=(0, 6))

            btn_remote = ctk.CTkButton(
                actions, text="Apply Remote", font=F_SMALL, height=32,
                command=lambda: self._execute_resolution(conflict_id, "apply_remote", pnum)
            )
            btn_remote.pack(side="left", padx=(0, 6))

            if fields:
                btn_merge = ctk.CTkButton(
                    actions, text="Save Field Merge", font=F_SMALL, height=32,
                    command=lambda: self._execute_field_merge(conflict_id, pnum)
                )
                btn_merge.pack(side="left", padx=(0, 6))

            btn_reject = ctk.CTkButton(
                actions, text="Reject", font=F_SMALL, height=32,
                fg_color="transparent", border_width=1, border_color=LINE, text_color=DANGER,
                command=lambda: self._execute_resolution(conflict_id, "reject", pnum)
            )
            btn_reject.pack(side="left")

    # ------------------------------------------------------------------ #
    # Resolution Execution
    # ------------------------------------------------------------------ #

    def _execute_resolution(self, conflict_id: int, choice: str, patient_number: str) -> None:
        """Call atomic resolution on repository and refresh UI."""
        if "sync.manage" not in self.app.permissions:
            self.app.toast("Permission denied: sync.manage required", "danger")
            return

        try:
            repo = self.app.repos["sync_conflicts"]
            patients_repo = self.app.repos["patients"]
            audit_repo = self.app.repos["audit"]

            status = repo.resolve_patient_conflict_atomic(
                conflict_id, actor=self.app.actor, choice=choice,
                patients=patients_repo, audit=audit_repo,
            )
            self.app.toast(f"Conflict for {patient_number} {status}.", "ok")
            self._show_detail_placeholder(f"Conflict for {patient_number} was successfully {status}.")
            self.load_conflicts()
        except Exception as exc:
            self.app.toast(f"Resolution failed: {exc}", "danger")

    def _execute_field_merge(self, conflict_id: int, patient_number: str) -> None:
        """Build merged dictionary from UI selectors and execute atomic merge."""
        if "sync.manage" not in self.app.permissions:
            self.app.toast("Permission denied: sync.manage required", "danger")
            return

        merged_fields = {}
        for field, (seg, lv, rv) in self._selectors.items():
            choice = seg.get()
            merged_fields[field] = lv if choice == "Local" else rv

        try:
            repo = self.app.repos["sync_conflicts"]
            patients_repo = self.app.repos["patients"]
            audit_repo = self.app.repos["audit"]

            status = repo.resolve_patient_conflict_atomic(
                conflict_id, actor=self.app.actor, choice="field_merge",
                patients=patients_repo, audit=audit_repo, merged_fields=merged_fields,
            )
            self.app.toast(f"Field merge for {patient_number} {status}.", "ok")
            self._show_detail_placeholder(f"Field merge for {patient_number} was successfully {status}.")
            self.load_conflicts()
        except Exception as exc:
            self.app.toast(f"Merge failed: {exc}", "danger")

    def _resolve_scope_descope(self, conflict_id: int, patient_number: str) -> None:
        """Atomically resolve scope conflict by acknowledging server de-scope and clearing local outbox."""
        if "sync.manage" not in self.app.permissions:
            self.app.toast("Permission denied: sync.manage required", "danger")
            return

        try:
            db = self.app.repos["patients"].db
            with db.transaction(immediate=True):
                # 1. Update conflict to resolved
                repo = self.app.repos["sync_conflicts"]
                db.execute(
                    """
                    UPDATE sync_conflicts
                    SET status = 'resolved', resolved_by = ?, resolved_at = datetime('now'),
                        resolution_choice = 'acknowledged_descope'
                    WHERE conflict_id = ? AND status = 'pending'
                    """,
                    (self.app.actor, conflict_id),
                )
                # 2. Cancel pending outbox changes for this patient (durable cancelled status, not physical deletion)
                db.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'cancelled', server_note = 'Scope conflict resolved via de-scope acknowledgement'
                    WHERE patient_number = ? AND status IN ('pending', 'in_flight')
                    """,
                    (patient_number,),
                )
                # 3. Record audit event
                self.app.repos["audit"].record(
                    __import__("app.models", fromlist=["AuditEvent"]).AuditEvent(
                        action="scope_conflict_acknowledged",
                        entity_type="patient",
                        entity_id=patient_number,
                        details="Administrator acknowledged server de-scope; pending local changes discarded.",
                        actor=self.app.actor,
                    )
                )
            self.app.toast(f"De-scope for {patient_number} acknowledged and resolved.", "ok")
            self._show_detail_placeholder(f"De-scope for {patient_number} was acknowledged.")
            self.load_conflicts()
        except Exception as exc:
            self.app.toast(f"Scope resolution failed: {exc}", "danger")

    def _prompt_reassign_scope(self, conflict_id: int, patient_number: str, expected_version: int) -> None:
        """Prompt administrator for destination department and execute server-authoritative reassignment."""
        if "sync.manage" not in self.app.permissions or "patients.edit" not in self.app.permissions:
            self.app.toast("Permission denied: sync.manage and patients.edit required", "danger")
            return

        try:
            units = [u for u in self.app.repos["units"].list() if u.kind != "organization"]
        except Exception as exc:
            self.app.toast(f"Could not load departments: {exc}", "danger")
            return

        if not units:
            self.app.toast("No active departments available for reassignment.", "danger")
            return

        from app.ui.components import FormDialog, FormField

        dept_choices = [f"{u.unit_id}: {u.name}" for u in units]
        fields = [
            FormField("department", "Destination Department", kind="option", options=tuple(dept_choices), required=True),
            FormField("reason", "Reason for Reassignment", required=True),
        ]

        def on_submit(values: dict) -> None:
            raw_dept = values.get("department") or ""
            reason = values.get("reason") or "Scope conflict administrative reassignment"
            try:
                target_unit_id = int(raw_dept.split(":")[0])
            except (ValueError, IndexError):
                self.app.toast("Invalid department selected", "danger")
                return

            self._execute_scope_reassignment(conflict_id, patient_number, target_unit_id, expected_version, reason)

        FormDialog(self, f"Reassign Scope: {patient_number}", fields, on_submit, submit_text="Authorize Reassignment")

    def _execute_scope_reassignment(
        self, conflict_id: int, patient_number: str, target_unit_id: int,
        expected_version: int, reason: str
    ) -> None:
        """Execute server reassignment, resolve conflict atomically, and preserve pending outbox changes."""
        transport = getattr(self.app, "sync_transport", None)
        # If transport is an HttpSyncTransport or has a callable, we dispatch or handle local server
        db = self.app.repos["patients"].db
        try:
            # 1. Dispatch reassignment via transport if network mode or direct local repo/server
            if transport is not None and hasattr(transport, "base_url"):
                # Remote HTTPS call
                import urllib.request
                req_url = f"{transport.base_url}/api/sync/scope-conflicts/reassign"
                body_bytes = json.dumps({
                    "patient_number": patient_number,
                    "target_unit_id": target_unit_id,
                    "expected_version": expected_version,
                    "reason": reason,
                }).encode("utf-8")
                req = urllib.request.Request(
                    req_url, data=body_bytes, method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Authorization": f"Bearer {transport.token}",
                    }
                )
                with transport.opener(req, timeout=transport.timeout_seconds) as resp:
                    resp_dict = json.loads(resp.read().decode("utf-8"))
            else:
                # Direct local transactional execution (when running locally or in tests)
                with db.transaction(immediate=True):
                    patient = self.app.repos["patients"].get_by_number(patient_number, include_deleted=True)
                    if not patient:
                        raise ValueError(f"Patient {patient_number} not found")
                    current_depts = set(self.app.repos["patient_departments"].departments_for(patient.patient_id))
                    if patient.origin_unit_id:
                        current_depts.add(patient.origin_unit_id)
                    self.app.repos["patient_departments"].set_departments(
                        patient.patient_id, sorted(current_depts | {target_unit_id}), by=self.app.actor
                    )
                    if patient.deleted:
                        self.app.repos["patients"].restore(patient.patient_id)
                    resp_dict = {"ok": True, "reassigned": True}

            # 2. Server confirmed: atomically mark conflict resolved, restore local mirror, and preserve pending outbox entries!
            with db.transaction(immediate=True):
                local_p = self.app.repos["patients"].get_by_number(patient_number, include_deleted=True)
                if local_p and local_p.deleted:
                    self.app.repos["patients"].restore(local_p.patient_id)

                # Advance local patient version and pending outbox version to expected_version + 1 so it sorts forward
                if expected_version:
                    new_local_ver = int(expected_version) + 1
                    db.execute(
                        "UPDATE patients SET version = ? WHERE patient_number = ?",
                        (new_local_ver, patient_number),
                    )
                    # Refresh outbox payload with new version
                    refreshed_p = self.app.repos["patients"].get_by_number(patient_number)
                    if refreshed_p:
                        refreshed_payload = json.dumps(refreshed_p.to_row(), sort_keys=True, default=str)
                        db.execute(
                            "UPDATE sync_outbox SET version = ?, payload = ? WHERE patient_number = ? AND status IN ('pending', 'conflict')",
                            (new_local_ver, refreshed_payload, patient_number),
                        )

                db.execute(
                    """
                    UPDATE sync_conflicts
                    SET status = 'resolved', resolved_by = ?, resolved_at = datetime('now'),
                        resolution_choice = 'reassigned_scope'
                    WHERE conflict_id = ? AND status = 'pending'
                    """,
                    (self.app.actor, conflict_id),
                )
                # Pending changes in outbox remain 'pending' so they will sync to the new department scope
                db.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'pending', server_note = 'Scope reassigned; ready for push'
                    WHERE patient_number = ? AND status IN ('pending', 'conflict')
                    """,
                    (patient_number,),
                )
                self.app.repos["audit"].record(
                    __import__("app.models", fromlist=["AuditEvent"]).AuditEvent(
                        action="scope_conflict_reassigned",
                        entity_type="patient",
                        entity_id=patient_number,
                        details=f"Reassigned to unit {target_unit_id}: {reason}",
                        actor=self.app.actor,
                    )
                )

            self.app.toast(f"Scope reassigned for {patient_number}. Pending edits preserved.", "ok")
            self._show_detail_placeholder(f"Patient {patient_number} reassigned to department #{target_unit_id}.")
            self.load_conflicts()
        except Exception as exc:
            self.app.toast(f"Reassignment failed: {exc}", "danger")
