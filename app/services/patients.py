"""Patient service: registration, editing, search, deletion, chart access.

This is the layer the UI binds to. Every mutation is validated, permission
checked, versioned, audited, and reflected in the patient's clinical
timeline. The UI never writes to a repository directly.
"""

from __future__ import annotations

from datetime import date

from app.errors import (AuthorizationError, DuplicatePatientError,
                        MedFlowError, NotFoundError, ValidationError)
from app.models import (
    AuditEvent,
    Patient,
    PatientHistoryEvent,
    PatientSummary,
)
from app.models.audit import (
    EVENT_CREATED,
    EVENT_DELETED,
    EVENT_UPDATED,
    EVENT_VIEWED,
)
from app.validation import PatientValidator
from app.utils.dates import humanize, utcnow


class PatientService:
    """All patient workflows in one permission-checked place."""

    def __init__(self, repos, validator: PatientValidator | None = None,
                 actor: str = "system", device_id: str = "workstation-01",
                 temporary_user=None):
        self.repos = repos
        self.validator = validator or PatientValidator()
        self.actor = actor
        self.device_id = device_id
        self.temporary_user = temporary_user

    # ------------------------------------------------------------------ #
    # helpers

    def _audit(self, action: str, entity_type: str, entity_id, details: str = "") -> None:
        self.repos["audit"].record(AuditEvent(
            action=action, entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            details=details or None, actor=self.actor, device_id=self.device_id,
        ))

    def _history(self, patient_id: int, event_type: str, description: str) -> None:
        self.repos["audit"].add_history(PatientHistoryEvent(
            patient_id=patient_id, event_type=event_type, description=description,
            actor=self.actor,
        ))

    # ------------------------------------------------------------------ #
    # queries

    def search(self, query: str = "", limit: int = 200) -> list[PatientSummary]:
        scope = self._scope_ids()
        if scope is None:
            return self.repos["patients"].search(query, limit=limit)
        if not scope:
            return []
        return self.repos["patients"].search_scoped(scope, query, limit)

    def get(self, patient_id: int) -> Patient:
        patient = self.repos["patients"].get(patient_id)
        if not patient:
            raise NotFoundError(f"Patient #{patient_id} does not exist.")
        self._check_scope(patient_id)
        self._audit(EVENT_VIEWED, "patient", patient.patient_number)
        return patient

    def get_by_number(self, patient_number: str) -> Patient:
        patient = self.repos["patients"].get_by_number(patient_number)
        if not patient:
            raise NotFoundError(f"Patient {patient_number} does not exist.")
        self._check_scope(patient.patient_id)
        return patient

    # ------------------------------------------------------------------ #
    # scope (temporary users)

    def _scope_ids(self) -> list[int] | None:
        """None = unscoped (staff); [] or list = restricted to those ids."""
        if self.temporary_user is None:
            return None
        return self.temporary_user.scoped_patient_ids()

    def _check_scope(self, patient_id: int) -> None:
        scope = self._scope_ids()
        if scope is not None and patient_id not in scope:
            raise AuthorizationError(
                "This record is outside your granted access.")

    def count(self) -> int:
        return self.repos["patients"].count()

    def chart(self, patient_id: int) -> dict:
        """The full clinical chart for one patient, every section at once."""
        patient = self.get(patient_id)
        section_keys = ("encounters", "vitals", "diagnoses", "medications", "allergies",
                        "lab_results", "notes")
        chart = {"patient": patient}
        for key in section_keys:
            chart[key] = self.repos[key].list_for_patient(patient_id)
        chart["appointments"] = self.repos["appointments"].for_patient(patient_id)
        chart["timeline"] = self.repos["audit"].history_for_patient(patient_id)
        return chart

    # ------------------------------------------------------------------ #
    # versions & progression

    def versions(self, patient_id: int, limit: int = 200) -> list[dict]:
        """Who changed what, when — the record's own story, newest first."""
        self.get(patient_id)  # scope + existence check
        return [e.to_row() for e in
                self.repos["audit"].history_for_patient(patient_id, limit)]

    def field_changes(self, patient_id: int, field: str | None = None,
                      limit: int = 200) -> list[dict]:
        """Timeline entries about one field (e.g. 'diagnosis'), newest first."""
        self.get(patient_id)
        events = [e.to_row() for e in
                  self.repos["audit"].history_for_patient(patient_id)]
        events = [e for e in events if e.get("event_type") == "updated"]
        if field:
            needle = field.replace("_", " ").lower()
            events = [e for e in events
                      if needle in str(e.get("description", "")).lower()]
        return events[:limit]

    # ------------------------------------------------------------------ #
    # directory views

    def by_diagnosis(self, query: str = "", limit: int = 200) -> list[dict]:
        """Everyone with a matching diagnosis — the condition directory."""
        scope = self._scope_ids()
        rows = self.repos["patients"].by_diagnosis(query, limit)
        if scope is None:
            return [s.to_row() for s in rows]
        allowed = set(scope)
        return [s.to_row() for s in rows if s.patient_id in allowed]

    def by_department(self, department_id: int | None = None,
                      limit: int = 500) -> list[dict]:
        """One department's roster, or the entire facility when no id given."""
        scope = self._scope_ids()
        if scope is not None:
            rows = self.repos["patients"].by_department(department_id, limit)
            allowed = set(scope)
            return [s.to_row() for s in rows if s.patient_id in allowed]
        return [s.to_row() for s in
                self.repos["patients"].by_department(department_id, limit)]

    # ------------------------------------------------------------------ #
    # bulk import

    def import_rows(self, rows: list[dict], skip_invalid: bool = True) -> dict:
        """Register many patients from a CSV/paste payload.

        Accepts the same fields as the patient form (name required, most
        others optional, ``department`` may be a name or id). Returns a
        structured report so the caller can show exactly which rows made
        it and which need attention — no silent partial imports.
        """
        if len(rows) > 2000:
            raise ValidationError({"rows": ["Import at most 2000 rows at a time."]})
        created, failed = 0, []
        for index, row in enumerate(rows, start=1):
            payload = {k: (v or "").strip() for k, v in row.items()
                       if isinstance(v, str)}
            payload.update({k: v for k, v in row.items()
                            if k not in payload or payload[k] == ""})
            if not payload.get("name"):
                failed.append({"row": index, "name": "",
                               "error": "A name is required on every row."})
                if not skip_invalid:
                    raise ValidationError({"rows": [failed[-1]["error"]]})
                continue
            try:
                patient = self.register(payload)
                created += 1
            except MedFlowError as exc:
                message = str(getattr(exc, "errors", None) or exc)
                failed.append({"row": index,
                               "name": payload.get("name", ""),
                               "error": message})
                if not skip_invalid:
                    raise
        self._audit("imported", "patient", None,
                    f"Bulk import: {created} created, {len(failed)} failed")
        return {"created": created, "failed": failed, "total": len(rows)}

    # ------------------------------------------------------------------ #
    # mutations

    # ------------------------------------------------------------------ #
    # departments

    def _resolve_department(self, data: dict) -> int | None:
        """Resolve a requested department (id, or exact name) or None.

        The web sends ids; the desktop's dropdown sends names — both faces
        go through this one path and get the same validation.
        """
        raw = data.get("department_id") or data.get("department")
        if raw in ("", None, "none"):
            return None
        unit = None
        try:
            unit = self.repos["units"].get(int(raw))
        except (TypeError, ValueError):
            for candidate in self.repos["units"].list():
                if candidate.kind != "organization" and \
                        candidate.name.lower() == str(raw).strip().lower():
                    unit = candidate
                    break
        if not unit:
            raise ValidationError({"department_id": [
                f"Department '{raw}' does not exist."]})
        return unit.unit_id

    def register(self, data: dict) -> Patient:
        """Validate and create a patient; returns the persisted model."""
        department_id = self._resolve_department(data)
        clean = self.validator.validate(data)

        if clean.get("email"):
            dup = self.repos["patients"].search(clean["email"], limit=1)
            # soft duplicate hint only; email is not a hard unique key
            self._audit("duplicate_check", "patient", None,
                        f"email {clean['email']} matched {len(dup)} record(s)")

        patient = Patient(
            patient_number="",            # assigned by the repository
            name=clean["name"],
            age=clean.get("age"),
            sex=clean.get("sex"),
            date_of_birth=clean.get("date_of_birth"),
            phone=clean.get("phone"),
            email=clean.get("email"),
            address=clean.get("address"),
            blood_pressure=clean.get("blood_pressure"),
            heart_rate=clean.get("heart_rate"),
            weight=clean.get("weight"),
            medical_history=clean.get("medical_history"),
            diagnosis=clean.get("diagnosis"),
            notes=clean.get("notes"),
            origin_unit_id=department_id,
            created_by=self.actor,
            updated_by=self.actor,
            device_id=self.device_id,
        )
        patient = self.repos["patients"].insert(patient)

        self._history(
            patient.patient_id, EVENT_CREATED,
            f"Registered with patient number {patient.patient_number}.",
        )
        self._audit(EVENT_CREATED, "patient", patient.patient_number,
                    f"Registered {patient.name}")
        return patient

    def update(self, patient_id: int, data: dict, changed_fields=None) -> Patient:
        """Validate the payload and apply the named demographic changes."""
        patient = self.repos["patients"].get(patient_id)
        if not patient:
            raise NotFoundError(f"Patient #{patient_id} does not exist.")

        department_id = self._resolve_department(data)

        # Merge onto current values so partial forms validate completely.
        merged = {
            "name": data.get("name", patient.name),
            "age": data.get("age", patient.age),
            "sex": data.get("sex", patient.sex),
            "date_of_birth": data.get(
                "date_of_birth",
                patient.date_of_birth.isoformat() if patient.date_of_birth else None,
            ),
            "phone": data.get("phone", patient.phone),
            "email": data.get("email", patient.email),
            "address": data.get("address", patient.address),
            "blood_pressure": data.get("blood_pressure", patient.blood_pressure),
            "heart_rate": data.get("heart_rate", patient.heart_rate),
            "weight": data.get("weight", patient.weight),
            "medical_history": data.get("medical_history", patient.medical_history),
            "diagnosis": data.get("diagnosis", patient.diagnosis),
            "notes": data.get("notes", patient.notes),
        }
        clean = self.validator.validate(merged)

        if changed_fields is None:
            changed_fields = [
                field for field, value in clean.items()
                if value != getattr(patient, field, None)
            ]

        for field in ("name", "age", "sex", "date_of_birth", "phone", "email",
                      "address", "blood_pressure", "heart_rate", "weight",
                      "medical_history", "diagnosis", "notes"):
            if field in clean:
                setattr(patient, field, clean[field])
        patient.updated_by = self.actor
        patient.device_id = self.device_id

        if department_id != patient.origin_unit_id:
            patient.origin_unit_id = department_id
            if "origin_unit_id" not in changed_fields:
                changed_fields = list(changed_fields or []) + ["origin_unit_id"]

        patient = self.repos["patients"].update(patient, changed_fields)
        summary = ", ".join(changed_fields) or "no fields"

        # Version history: one human-readable line per changed field.
        from app.utils.dates import humanize
        for field in (changed_fields or []):
            if field == "origin_unit_id":
                new = self.repos["units"].get(department_id)
                detail = f"Department set to {new.name}." if new else "Department cleared."
            else:
                label = field.replace("_", " ").capitalize()
                new_val = getattr(patient, field, None)
                detail = f"{label}: {new_val if new_val not in (None, '') else 'cleared'}."
            self._history(patient_id, EVENT_UPDATED, detail)

        self._audit(EVENT_UPDATED, "patient", patient.patient_number, summary)
        return patient

    def departments_of(self, patient_id: int) -> list[int]:
        """Every department a patient belongs to (primary + extra)."""
        self._check_scope(patient_id)
        ids = list(self.repos["patient_departments"].departments_for(patient_id))
        patient = self.get(patient_id)
        if patient.origin_unit_id and patient.origin_unit_id not in ids:
            ids.insert(0, patient.origin_unit_id)
        return ids

    def set_departments(self, patient_id: int, unit_ids: list[int]) -> list[int]:
        """Replace the patient's department memberships (idempotent)."""
        patient = self.get(patient_id)
        clean: list[int] = []
        for raw in unit_ids or []:
            try:
                uid = int(raw)
            except (TypeError, ValueError):
                raise ValidationError({"unit_ids": [
                    f"'{raw}' is not a department id."]})
            unit = self.repos["units"].get(uid)
            if not unit or unit.kind == "organization":
                raise ValidationError({"unit_ids": [
                    f"Department #{raw} does not exist."]})
            clean.append(uid)
        self.repos["patient_departments"].set_departments(
            patient_id, clean, self.actor)
        names = [self.repos["units"].get(uid).name for uid in clean]
        self._history(
            patient_id, EVENT_UPDATED,
            "Departments: " + (", ".join(names) if names else "none") + ".")
        self._audit(EVENT_UPDATED, "patient", patient.patient_number,
                    "departments: " + (", ".join(names) or "none"))
        return clean

    def delete(self, patient_id: int) -> bool:
        """Soft delete: hidden by default, restorable, never reuses the ID."""
        patient = self.repos["patients"].get(patient_id)
        if not patient:
            raise NotFoundError(f"Patient #{patient_id} does not exist.")
        deleted = self.repos["patients"].soft_delete(
            patient_id, actor=self.actor, device_id=self.device_id
        )
        if deleted:
            self._history(patient_id, EVENT_DELETED,
                          f"Record deleted by {self.actor}.")
            self._audit(EVENT_DELETED, "patient", patient.patient_number,
                        f"Deleted {patient.name}")
        return deleted

    def restore(self, patient_id: int) -> bool:
        restored = self.repos["patients"].restore(patient_id)
        if restored:
            patient = self.repos["patients"].get(patient_id, include_deleted=True)
            self._audit("restored", "patient",
                        patient.patient_number if patient else patient_id)
        return restored

    def deleted_patients(self) -> list[PatientSummary]:
        """Recycle bin: only soft-deleted patients, newest activity first."""
        return self.repos["patients"].deleted_summaries()

    # ------------------------------------------------------------------ #
    # convenience used by the UI

    def age_display(self, patient: Patient) -> str:
        if patient.age is not None:
            return f"{patient.age}y"
        if patient.date_of_birth:
            derived = PatientValidator.age_from_dob(patient.date_of_birth)
            if derived is not None:
                return f"{derived}y"
        return "—"

    def updated_display(self, patient: Patient) -> str:
        return humanize(patient.updated_at.isoformat() if patient.updated_at else None)
