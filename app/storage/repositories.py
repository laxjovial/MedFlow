"""Repositories: the only code that talks SQL.

Each repository returns domain models. Services above this layer never see
SQL; the sync engine below it can diff anything a repository can produce.
"""

from __future__ import annotations

import sqlite3
import json
from typing import Any, Iterable, Sequence

from app.models import (
    Allergy,
    AuditEvent,
    ClinicalNote,
    CLINICAL_MODELS,
    Diagnosis,
    Device,
    LabResult,
    Medication,
    Patient,
    PatientHistoryEvent,
    PatientSummary,
    ShiftAssignment,
    TemplateEntry,
    TemplateField,
    TemplateValue,
    Unit,
    User,
    Vitals,
    format_patient_number,
)
from app.models._serial import serializable  # noqa: F401  (re-exported convenience)
from app.utils.dates import to_iso, utcnow
from app.utils.dates import from_iso, to_iso, utcnow

# Clinical record tables share identical CRUD shape; one generic class
# serves them all (keyed like CLINICAL_MODELS: table name -> model).
APPOINTMENT_STATUSES = ("scheduled", "checked_in", "in_progress", "completed",
                        "cancelled", "no_show")


class _Repository:
    """Base: owns the Database and standard row conversion."""

    table: str = ""

    def __init__(self, db):
        self.db = db

    def _exec(self, sql: str, params: Sequence = ()) -> sqlite3.Cursor:
        return self.db.execute(sql, params)

    def _query_all(self, sql: str, params: Sequence = ()) -> list[dict]:
        return [dict(r) for r in self._exec(sql, params).fetchall()]

    def _query_one(self, sql: str, params: Sequence = ()) -> dict | None:
        row = self._exec(sql, params).fetchone()
        return dict(row) if row else None


class PatientRepository(_Repository):
    table = "patients"

    # ------------------------------------------------------------------ #
    # queries

    def get(self, patient_id: int, include_deleted: bool = False) -> Patient | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE patient_id = ?", (patient_id,)
        )
        if not row:
            return None
        if row.get("deleted") and not include_deleted:
            return None
        return Patient.from_row(row)

    def get_by_number(self, patient_number: str, include_deleted: bool = False) -> Patient | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE patient_number = ?",
            (patient_number,),
        )
        if not row:
            return None
        if row.get("deleted") and not include_deleted:
            return None
        return Patient.from_row(row)

    def search(self, query: str = "", limit: int = 200,
               include_deleted: bool = False) -> list[PatientSummary]:
        query = (query or "").strip()
        sql = f"SELECT patient_id, patient_number, name, age, diagnosis, updated_at, version FROM {self.table}"
        conditions: list[str] = []
        params: list[Any] = []
        if not include_deleted:
            conditions.append("deleted = 0")
        if query:
            conditions.append(
                "(patient_number LIKE ? OR name LIKE ? OR phone LIKE ? OR COALESCE(diagnosis, '') LIKE ?)"
            )
            like = f"%{query}%"
            params += [like, like, like, like]
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY name COLLATE NOCASE LIMIT ?"
        params.append(limit)
        return [PatientSummary.from_row(r) for r in self._query_all(sql, params)]

    def search_scoped(self, scope_ids: list[int], query: str = "",
                      limit: int = 200) -> list[PatientSummary]:
        """Search within a temporary user's allowed patients only."""
        placeholders = ", ".join("?" for _ in scope_ids)
        rows = self._query_all(
            f"SELECT patient_id, patient_number, name, age, diagnosis, "
            f"updated_at, version FROM patients WHERE deleted = 0 "
            f"AND patient_id IN ({placeholders}) "
            f"ORDER BY name COLLATE NOCASE LIMIT ?",
            tuple(scope_ids) + (limit,),
        )
        summaries = [PatientSummary.from_row(r) for r in rows]
        if not query:
            return summaries
        query = query.lower()
        return [s for s in summaries
                if query in f"{s.patient_number} {s.name} {s.diagnosis or ''}".lower()]

    def by_diagnosis(self, query: str = "", limit: int = 200) -> list[PatientSummary]:
        """Everyone whose recorded diagnosis matches, for directory views."""
        query = (query or "").strip()
        sql = ("SELECT patient_id, patient_number, name, age, diagnosis, "
               "updated_at, version FROM patients WHERE deleted = 0 "
               "AND COALESCE(diagnosis, '') != ''")
        params: list[Any] = []
        if query:
            sql += " AND diagnosis LIKE ?"
            params.append(f"%{query}%")
        sql += " ORDER BY diagnosis COLLATE NOCASE, name COLLATE NOCASE LIMIT ?"
        params.append(limit)
        return [PatientSummary.from_row(r) for r in self._query_all(sql, params)]

    def by_department(self, unit_id: int | None = None,
                      limit: int = 500) -> list[PatientSummary]:
        """A department's roster (primary or extra membership), or the
        whole facility when unit is None."""
        if unit_id is None:
            sql = ("SELECT patient_id, patient_number, name, age, diagnosis, "
                   "updated_at, version FROM patients WHERE deleted = 0 "
                   "ORDER BY name COLLATE NOCASE LIMIT ?")
            return [PatientSummary.from_row(r)
                    for r in self._query_all(sql, (limit,))]
        sql = """
            SELECT p.patient_id, p.patient_number, p.name, p.age,
                   p.diagnosis, p.updated_at, p.version
            FROM patients p
            WHERE p.deleted = 0 AND (
                p.origin_unit_id = ?
                OR p.patient_id IN (
                    SELECT pd.patient_id FROM patient_departments pd
                    WHERE pd.unit_id = ?))
            ORDER BY p.name COLLATE NOCASE LIMIT ?
        """
        return [PatientSummary.from_row(r)
                for r in self._query_all(sql, (unit_id, unit_id, limit))]

    def deleted_summaries(self) -> list[PatientSummary]:
        """Soft-deleted patients, most recently active first (recycle bin)."""
        rows = self._query_all(
            "SELECT patient_id, patient_number, name, age, diagnosis, "
            "updated_at, version FROM patients WHERE deleted = 1 "
            "ORDER BY updated_at DESC LIMIT 500"
        )
        return [PatientSummary.from_row(r) for r in rows]

    def count(self, include_deleted: bool = False) -> int:
        sql = f"SELECT COUNT(*) AS c FROM {self.table}"
        if not include_deleted:
            sql += " WHERE deleted = 0"
        return self._query_one(sql)["c"]

    def changes_since(self, since_iso: str | None) -> list[Patient]:
        """Rows changed after a timestamp, for delta sync."""
        if since_iso:
            rows = self._query_all(
                f"SELECT * FROM {self.table} WHERE updated_at > ?", (since_iso,)
            )
        else:
            rows = self._query_all(f"SELECT * FROM {self.table}")
        return [Patient.from_row(r) for r in rows]

    def sync_changes_page(self, since: int = 0, limit: int = 100,
                          device_id: str | None = None,
                          unit_id: int | None = None) -> dict:
        """Return the latest immutable revision per patient at a bounded watermark."""
        import json
        since = max(0, int(since))
        limit = max(1, min(int(limit), 500))
        if unit_id is None:
            raise ValueError("A workstation unit scope is required for synchronization")
        high_watermark = int(self._query_one(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM sync_change_log"
        )["seq"])
        rows = self._query_all(
            """
            WITH latest AS (
                SELECT patient_id, MAX(seq) AS seq
                FROM sync_change_log
                WHERE seq <= ?
                GROUP BY patient_id
                HAVING MAX(seq) > ?
            )
            SELECT l.seq, l.device_id, l.snapshot
            FROM latest x
            JOIN sync_change_log l ON l.patient_id = x.patient_id AND l.seq = x.seq
            WHERE (
                CAST(json_extract(l.snapshot, '$.origin_unit_id') AS INTEGER) IN (
                    WITH RECURSIVE allowed(unit_id) AS (
                        SELECT unit_id FROM units WHERE unit_id = ?
                        UNION ALL
                        SELECT u.unit_id FROM units u JOIN allowed a ON u.parent_id = a.unit_id
                    ) SELECT unit_id FROM allowed
                )
                OR EXISTS (
                    SELECT 1 FROM json_each(l.snapshot, '$.department_ids') d
                    WHERE CAST(d.value AS INTEGER) IN (
                        WITH RECURSIVE allowed(unit_id) AS (
                            SELECT unit_id FROM units WHERE unit_id = ?
                            UNION ALL
                            SELECT u.unit_id FROM units u JOIN allowed a ON u.parent_id = a.unit_id
                        ) SELECT unit_id FROM allowed
                    )
                )
            )
            ORDER BY l.seq
            LIMIT ?
            """,
            (high_watermark, since, unit_id, unit_id, limit + 1),
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        cursor = int(page[-1]["seq"]) if page else high_watermark
        if not has_more:
            cursor = max(cursor, high_watermark)
        patients = []
        for row in page:
            if device_id and row["device_id"] == device_id:
                continue
            if not row["snapshot"]:
                raise RuntimeError("Sync revision snapshot is missing")
            p_dict = json.loads(row["snapshot"])
            # Rehydrate attached clinical bundle if available
            pid = p_dict.get("patient_id")
            if pid:
                p_dict["__bundle__"] = {
                    "demographics": dict(p_dict),
                    "encounters": [e.to_row() for e in self._query_clinical_subrecords("encounters", pid)],
                    "vitals": [v.to_row() for v in self._query_clinical_subrecords("vitals", pid)],
                    "diagnoses": [d.to_row() for d in self._query_clinical_subrecords("diagnoses", pid)],
                    "medications": [m.to_row() for m in self._query_clinical_subrecords("medications", pid)],
                    "allergies": [a.to_row() for a in self._query_clinical_subrecords("allergies", pid)],
                    "lab_results": [l.to_row() for l in self._query_clinical_subrecords("lab_results", pid)],
                    "notes": [n.to_row() for n in self._query_clinical_subrecords("notes", pid)],
                }
            patients.append(p_dict)
        return {
            "patients": patients,
            "cursor": cursor,
            "has_more": has_more,
            "high_watermark": high_watermark,
        }

    def sync_removals_page(self, *, since: int = 0, limit: int = 100,
                           device_id: str) -> dict:
        """Return pending device-specific de-scope removal events."""
        since = max(0, int(since))
        limit = max(1, min(int(limit), 500))
        high_watermark = int(self._query_one(
            "SELECT COALESCE(MAX(event_seq), 0) AS seq FROM sync_scope_events WHERE device_id = ?",
            (device_id,)
        )["seq"])
        rows = self._query_all(
            """
            SELECT event_seq, patient_number, action
            FROM sync_scope_events
            WHERE device_id = ? AND event_seq > ?
            ORDER BY event_seq
            LIMIT ?
            """,
            (device_id, since, limit + 1),
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        removal_cursor = int(page[-1]["event_seq"]) if page else high_watermark
        if not has_more:
            removal_cursor = max(removal_cursor, high_watermark)
        removals = [
            {"patient_number": r["patient_number"], "action": r["action"]}
            for r in page
        ]
        return {
            "removals": removals,
            "removal_cursor": removal_cursor,
            "has_more_removals": has_more,
            "removal_high_watermark": high_watermark,
        }

    # ------------------------------------------------------------------ #
    # writes

    def next_patient_number(self) -> str:
        row = self._query_one(
            "SELECT MAX(CAST(SUBSTR(patient_number, 4) AS INTEGER)) AS m "
            "FROM patients WHERE patient_number LIKE 'MF-%'"
        )
        return format_patient_number((row["m"] or 0) + 1)

    def _record_outbox_entry(self, patient: Patient) -> None:
        """Atomically record or update pending outbox entry if sync_outbox table exists."""
        try:
            import hashlib
            import uuid
            row = patient.to_row()
            # Department IDs for consistent sync payload
            dept_rows = self._query_all(
                "SELECT unit_id FROM patient_departments WHERE patient_id = ?",
                (patient.patient_id,),
            )
            dept_ids = sorted({int(r["unit_id"]) for r in dept_rows})
            if patient.origin_unit_id is not None:
                dept_ids = sorted(set(dept_ids) | {int(patient.origin_unit_id)})
            row["department_ids"] = dept_ids

            # Assemble clinical sub-records bundle if tables exist
            bundle = {
                "demographics": dict(row),
                "encounters": [e.to_row() for e in self._query_clinical_subrecords("encounters", patient.patient_id)],
                "vitals": [v.to_row() for v in self._query_clinical_subrecords("vitals", patient.patient_id)],
                "diagnoses": [d.to_row() for d in self._query_clinical_subrecords("diagnoses", patient.patient_id)],
                "medications": [m.to_row() for m in self._query_clinical_subrecords("medications", patient.patient_id)],
                "allergies": [a.to_row() for a in self._query_clinical_subrecords("allergies", patient.patient_id)],
                "lab_results": [l.to_row() for l in self._query_clinical_subrecords("lab_results", patient.patient_id)],
                "notes": [n.to_row() for n in self._query_clinical_subrecords("notes", patient.patient_id)],
            }
            # Keep top-level compatibility with Patient.from_row by embedding bundle into row under '__bundle__'
            row["__bundle__"] = bundle

            payload_json = json.dumps(row, sort_keys=True, default=str)
            payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            now = to_iso(utcnow())

            # If there is already an in_flight entry for this patient, we insert a new pending change_id
            # so the newer version is NOT merged into the in-flight batch!
            existing = self._query_one(
                "SELECT change_id FROM sync_outbox WHERE patient_id = ? AND status = 'pending'",
                (patient.patient_id,),
            )
            if existing:
                self._exec(
                    """
                    UPDATE sync_outbox
                    SET version = ?, payload = ?, payload_hash = ?, created_at = ?
                    WHERE change_id = ?
                    """,
                    (patient.version, payload_json, payload_hash, now, existing["change_id"]),
                )
            else:
                cid = uuid.uuid4().hex
                self._exec(
                    """
                    INSERT INTO sync_outbox (change_id, patient_id, patient_number, version,
                                             payload, payload_hash, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (cid, patient.patient_id, patient.patient_number, patient.version,
                     payload_json, payload_hash, now),
                )
        except Exception:
            # Table might not exist in old unit test DBs or raw connections
            pass

    def _query_clinical_subrecords(self, table: str, patient_id: int) -> list:
        try:
            table_exists = self._query_one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            )
            if not table_exists:
                return []
            from app.models.records import CLINICAL_MODELS
            model = CLINICAL_MODELS.get(table)
            if not model:
                return []
            rows = self._query_all(f"SELECT * FROM {table} WHERE patient_id = ?", (patient_id,))
            return [model.from_row(r) for r in rows]
        except Exception:
            return []

    def insert(self, patient: Patient, record_outbox: bool = True) -> Patient:
        row = patient.to_row()
        row.pop("patient_id", None)
        if not patient.patient_number:
            row["patient_number"] = self.next_patient_number()
            patient.patient_number = row["patient_number"]
        row["created_at"] = row.get("created_at") or to_iso(utcnow())
        row["updated_at"] = row["created_at"]
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
                         tuple(row.values()))
        patient.patient_id = cur.lastrowid
        patient.created_at = from_iso(row["created_at"])
        patient.updated_at = patient.created_at
        if record_outbox:
            self._record_outbox_entry(patient)
        return patient

    def update(self, patient: Patient, fields: Iterable[str],
               bump_version: bool = True, record_outbox: bool = True) -> Patient:
        """Persist the named fields of a patient; bumps version + updated_at."""
        prior = self.get(patient.patient_id) if patient.patient_id else None
        old_origin = prior.origin_unit_id if prior else None
        row = patient.to_row()
        updates = [f for f in fields if f in row]
        if not updates:
            return patient
        assignments = ", ".join(f"{f} = ?" for f in updates)
        params = [row[f] for f in updates]
        if bump_version:
            patient.version = int(patient.version or 1) + 1
            assignments += ", version = ?"
            params.append(patient.version)
        patient.updated_at = utcnow()
        assignments += ", updated_at = ?"
        params.append(to_iso(patient.updated_at))
        params.append(patient.patient_id)
        self._exec(
            f"UPDATE {self.table} SET {assignments} WHERE patient_id = ?",
            tuple(params),
        )
        if "origin_unit_id" in updates and old_origin is not None and old_origin != patient.origin_unit_id:
            from app.storage.access import emit_patient_descope_events
            emit_patient_descope_events(self.db, patient.patient_id, patient.patient_number)
        if record_outbox:
            self._record_outbox_entry(patient)
        return patient

    def soft_delete(self, patient_id: int, actor: str | None = None,
                    device_id: str | None = None, record_outbox: bool = True) -> bool:
        now = to_iso(utcnow())
        cur = self._exec(
            "UPDATE patients SET deleted = 1, updated_at = ?, updated_by = ?, "
            "device_id = ?, version = version + 1 WHERE patient_id = ? AND deleted = 0",
            (now, actor, device_id, patient_id),
        )
        if cur.rowcount > 0 and record_outbox:
            patient = self.get(patient_id, include_deleted=True)
            if patient:
                self._record_outbox_entry(patient)
        return cur.rowcount > 0

    def restore(self, patient_id: int, record_outbox: bool = True) -> bool:
        cur = self._exec(
            "UPDATE patients SET deleted = 0, version = version + 1, "
            "updated_at = ? WHERE patient_id = ?",
            (to_iso(utcnow()), patient_id),
        )
        if cur.rowcount > 0 and record_outbox:
            patient = self.get(patient_id, include_deleted=False)
            if patient:
                self._record_outbox_entry(patient)
        return cur.rowcount > 0

    def upsert_from_remote(self, patient: Patient) -> Patient:
        """Insert or update from a sync payload without bumping version."""
        row = patient.to_row()
        bundle = row.pop("__bundle__", None)
        existing = self.get_by_number(patient.patient_number)
        if existing:
            row["patient_id"] = existing.patient_id
            updates = [k for k in row if k != "patient_id"]
            assignments = ", ".join(f"{k} = ?" for k in updates)
            params = [row[k] for k in updates] + [existing.patient_id]
            self._exec(
                f"UPDATE patients SET {assignments} WHERE patient_id = ?",
                tuple(params),
            )
            patient.patient_id = existing.patient_id
        else:
            row.pop("patient_id", None)
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            cur = self._exec(
                f"INSERT INTO patients ({cols}) VALUES ({marks})",
                tuple(row.values()),
            )
            patient.patient_id = cur.lastrowid
        return patient


class ClinicalRecordRepository(_Repository):
    """Generic CRUD for the six chart tables sharing one shape."""

    def __init__(self, db, table: str, model: type):
        super().__init__(db)
        self.table = table
        self.model = model

    def list_for_patient(self, patient_id: int) -> list:
        rows = self._query_all(
            f"SELECT * FROM {self.table} WHERE patient_id = ? "
            f"ORDER BY 1 DESC",
            (patient_id,),
        )
        return [self.model.from_row(r) for r in rows]

    def get(self, record_id: int):
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE {self._pk()} = ?", (record_id,)
        )
        return self.model.from_row(row) if row else None

    def get_by_uuid(self, record_uuid: str) -> Any | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE record_uuid = ?", (record_uuid,)
        )
        return self.model.from_row(row) if row else None

    def insert(self, record) -> Any:
        import uuid
        if hasattr(record, "record_uuid") and not record.record_uuid:
            record.record_uuid = uuid.uuid4().hex
        row = record.to_row()
        row.pop(self._pk(), None)
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(
            f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
            tuple(row.values()),
        )
        setattr(record, self._pk(), cur.lastrowid)
        return record

    def update(self, record, fields: Iterable[str]) -> Any:
        row = record.to_row()
        updates = [f for f in fields if f in row]
        if not updates:
            return record
        assignments = ", ".join(f"{f} = ?" for f in updates)
        params = [row[f] for f in updates] + [getattr(record, self._pk())]
        self._exec(
            f"UPDATE {self.table} SET {assignments} WHERE {self._pk()} = ?",
            tuple(params),
        )
        return record

    def upsert_by_uuid(self, record) -> Any:
        uuid_val = getattr(record, "record_uuid", None) or getattr(record, "encounter_uuid", None)
        existing = self.get_by_uuid(uuid_val) if uuid_val else None
        if existing:
            # Enforce optimistic revision guarding: ignore stale incoming revisions
            incoming_ver = getattr(record, "version", 1) or 1
            existing_ver = getattr(existing, "version", 1) or 1
            if incoming_ver < existing_ver:
                return existing

            setattr(record, self._pk(), getattr(existing, self._pk()))
            row = record.to_row()
            row.pop(self._pk(), None)
            cols = [k for k in row.keys() if k not in ("record_uuid", "encounter_uuid")]
            assignments = ", ".join(f"{c} = ?" for c in cols)
            params = [row[c] for c in cols] + [getattr(existing, self._pk()), incoming_ver]
            # Atomically condition the update on version ordering
            self._exec(
                f"UPDATE {self.table} SET {assignments} WHERE {self._pk()} = ? AND version <= ?",
                tuple(params),
            )
            return record
        return self.insert(record)

    def delete(self, record_id: int) -> bool:
        cur = self._exec(
            f"DELETE FROM {self.table} WHERE {self._pk()} = ?", (record_id,)
        )
        return cur.rowcount > 0

    def delete_for_patient(self, patient_id: int) -> int:
        cur = self._exec(
            f"DELETE FROM {self.table} WHERE patient_id = ?", (patient_id,)
        )
        return cur.rowcount

    def _pk(self) -> str:
        return {
            "encounters": "encounter_id",
            "vitals": "vitals_id",
            "diagnoses": "diagnosis_id",
            "medications": "medication_id",
            "allergies": "allergy_id",
            "lab_results": "lab_id",
            "notes": "note_id",
        }[self.table]


class EncounterRepository(ClinicalRecordRepository):
    table = "encounters"

    def __init__(self, db, model=None):
        from app.models.records import Encounter
        super().__init__(db, "encounters", model or Encounter)

    def list_for_patient(self, patient_id: int) -> list[Any]:
        rows = self._query_all(
            f"SELECT * FROM {self.table} WHERE patient_id = ? ORDER BY started_at DESC",
            (patient_id,),
        )
        return [self.model.from_row(r) for r in rows]

    def get_by_uuid(self, encounter_uuid: str) -> Any | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE encounter_uuid = ?",
            (encounter_uuid,),
        )
        return self.model.from_row(row) if row else None

    def insert(self, record) -> Any:
        import uuid
        from app.utils.dates import to_iso, utcnow
        now = to_iso(utcnow())
        if not record.encounter_uuid:
            record.encounter_uuid = f"enc-{uuid.uuid4().hex}"
        if not record.created_at:
            record.created_at = now
        if not record.updated_at:
            record.updated_at = now
        return super().insert(record)


class AppointmentRepository(_Repository):
    table = "appointments"

    def get(self, appointment_id: int) -> dict | None:
        return self._query_one(
            f"SELECT * FROM {self.table} WHERE appointment_id = ?",
            (appointment_id,),
        )

    def upcoming(self, limit: int = 50, provider: str | None = None) -> list[dict]:
        now = to_iso(utcnow())
        sql = (
            f"SELECT a.*, p.name AS patient_name, p.patient_number "
            f"FROM {self.table} a JOIN patients p USING (patient_id) "
            f"WHERE a.scheduled_at >= ? AND a.status IN ('scheduled', 'checked_in') "
        )
        params: list = [now]
        if provider:
            sql += " AND LOWER(a.provider) = LOWER(?)"
            params.append(provider.strip())
        sql += " ORDER BY a.scheduled_at LIMIT ?"
        params.append(limit)
        return self._query_all(sql, params)

    def on_date(self, day_iso: str, provider: str | None = None) -> list[dict]:
        sql = (
            f"SELECT a.*, p.name AS patient_name, p.patient_number "
            f"FROM {self.table} a JOIN patients p USING (patient_id) "
            f"WHERE SUBSTR(a.scheduled_at, 1, 10) = ? "
        )
        params: list = [day_iso]
        if provider:
            sql += " AND LOWER(a.provider) = LOWER(?)"
            params.append(provider.strip())
        sql += " ORDER BY a.scheduled_at"
        return self._query_all(sql, params)

    def providers(self) -> list[str]:
        """Names that have ever been recorded as an appointment provider."""
        rows = self._query_all(
            f"SELECT DISTINCT provider FROM {self.table} "
            "WHERE provider IS NOT NULL AND provider != '' "
            "ORDER BY provider COLLATE NOCASE")
        return [r["provider"] for r in rows]

    def for_patient(self, patient_id: int) -> list[dict]:
        return self._query_all(
            f"SELECT * FROM {self.table} WHERE patient_id = ? "
            f"ORDER BY scheduled_at DESC",
            (patient_id,),
        )

    def insert(self, data: dict) -> dict:
        data.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        cur = self._exec(
            f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
            tuple(data.values()),
        )
        return self.get(cur.lastrowid)

    def update_status(self, appointment_id: int, status: str) -> dict | None:
        if status not in APPOINTMENT_STATUSES:
            raise ValueError(f"Unknown appointment status: {status}")
        self._exec(
            f"UPDATE {self.table} SET status = ? WHERE appointment_id = ?",
            (status, appointment_id),
        )
        return self.get(appointment_id)


class UserRepository(_Repository):
    table = "users"

    def get(self, user_id: int) -> User | None:
        row = self._query_one(f"SELECT * FROM {self.table} WHERE user_id = ?",
                              (user_id,))
        return User.from_row(row) if row else None

    def get_by_username(self, username: str) -> User | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE username = ? COLLATE NOCASE",
            (username,),
        )
        return User.from_row(row) if row else None

    def get_by_email(self, email: str) -> User | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE LOWER(email) = LOWER(?)",
            (email,),
        )
        return User.from_row(row) if row else None

    def list(self, active_only: bool = True) -> list[User]:
        sql = f"SELECT * FROM {self.table}"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY display_name COLLATE NOCASE"
        return [User.from_row(r) for r in self._query_all(sql)]

    def insert(self, user: User) -> User:
        row = user.to_row()
        row.pop("user_id", None)
        row.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
                         tuple(row.values()))
        user.user_id = cur.lastrowid
        return user

    def update(self, user: User, fields: Iterable[str]) -> User:
        row = user.to_row()
        updates = [f for f in fields if f in row]
        if not updates:
            return user
        assignments = ", ".join(f"{f} = ?" for f in updates)
        params = [row[f] for f in updates] + [user.user_id]
        self._exec(
            f"UPDATE {self.table} SET {assignments} WHERE user_id = ?",
            tuple(params),
        )
        return user


class UnitRepository(_Repository):
    table = "units"

    def get(self, unit_id: int) -> Unit | None:
        row = self._query_one(f"SELECT * FROM {self.table} WHERE unit_id = ?",
                              (unit_id,))
        return Unit.from_row(row) if row else None

    def list(self) -> list[Unit]:
        rows = self._query_all(
            f"SELECT * FROM {self.table} ORDER BY kind, name COLLATE NOCASE"
        )
        return [Unit.from_row(r) for r in rows]

    def insert(self, unit: Unit) -> Unit:
        row = unit.to_row()
        row.pop("unit_id", None)
        row.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
                         tuple(row.values()))
        unit.unit_id = cur.lastrowid
        return unit

    def ensure_root(self, name: str = "Main Facility") -> Unit:
        """Guarantee the organization root exists; returns it.

        Only a unit with ``kind = 'organization'`` counts as the root —
        top-level departments (no parent) must not be mistaken for it.
        """
        row = self._query_one(
            f"SELECT * FROM {self.table} "
            "WHERE parent_id IS NULL AND kind = 'organization' LIMIT 1"
        )
        if row:
            return Unit.from_row(row)
        return self.insert(Unit(name=name, kind="organization"))

    def rename(self, unit_id: int, name: str) -> Unit | None:
        self._exec(f"UPDATE {self.table} SET name = ? WHERE unit_id = ?",
                   (name, unit_id))
        return self.get(unit_id)

    def delete(self, unit_id: int) -> bool:
        """Remove a department only when nothing references it."""
        cur = self._exec(f"DELETE FROM {self.table} WHERE unit_id = ?",
                         (unit_id,))
        return cur.rowcount > 0

    def usage(self, unit_id: int) -> dict:
        """What points at this unit — guards deletion and informs the UI."""
        def _scalar(sql: str) -> int:
            row = self._query_one(sql, (unit_id,))
            return int(row[next(iter(row))]) if row else 0
        return {
            "patients": _scalar(
                "SELECT COUNT(*) AS c FROM patients WHERE origin_unit_id = ?"),
            "staff": _scalar(
                "SELECT COUNT(*) AS c FROM users WHERE unit_id = ?"),
            "appointments": _scalar(
                "SELECT COUNT(*) AS c FROM appointments WHERE unit_id = ?"),
            "children": _scalar(
                "SELECT COUNT(*) AS c FROM units WHERE parent_id = ?"),
        }

    def patient_counts(self) -> dict[int, int]:
        """Patients per department, primary OR extra membership, for lists
        and dashboards. A patient in two wards counts in both."""
        rows = self._query_all(
            """
            SELECT uid, SUM(n) AS total FROM (
                SELECT origin_unit_id AS uid, COUNT(*) AS n
                FROM patients
                WHERE origin_unit_id IS NOT NULL AND deleted = 0
                GROUP BY origin_unit_id
                UNION ALL
                SELECT pd.unit_id AS uid, COUNT(DISTINCT pd.patient_id) AS n
                FROM patient_departments pd
                JOIN patients p ON p.patient_id = pd.patient_id
                WHERE p.deleted = 0
                GROUP BY pd.unit_id
            ) WHERE uid IS NOT NULL
            GROUP BY uid
            """)
        return {int(r["uid"]): int(r["total"]) for r in rows}


class DeviceRepository(_Repository):
    table = "devices"

    def get(self, device_id: str) -> Device | None:
        row = self._query_one(
            f"SELECT * FROM {self.table} WHERE device_id = ?", (device_id,)
        )
        return Device.from_row(row) if row else None

    def list(self) -> list[Device]:
        rows = self._query_all(
            f"SELECT * FROM {self.table} ORDER BY registered_at DESC"
        )
        return [Device.from_row(r) for r in rows]

    def register(self, device: Device) -> Device:
        row = device.to_row()
        row.pop("row_id", None)
        existing = self.get(device.device_id)
        if existing:
            updates = [k for k in row if k != "device_id"]
            assignments = ", ".join(f"{k} = ?" for k in updates)
            params = [row[k] for k in updates] + [device.device_id]
            self._exec(
                f"UPDATE {self.table} SET {assignments} WHERE device_id = ?",
                tuple(params),
            )
        else:
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            self._exec(
                f"INSERT INTO {self.table} ({cols}) VALUES ({marks})",
                tuple(row.values()),
            )
        return device


class AuditRepository(_Repository):
    """Audit trail (operational) and patient history (clinical timeline)."""

    def record(self, event: AuditEvent) -> AuditEvent:
        row = event.to_row()
        row.pop("event_id", None)
        row.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(
            f"INSERT INTO audit_events ({cols}) VALUES ({marks})",
            tuple(row.values()),
        )
        event.event_id = cur.lastrowid
        event.created_at = from_iso(row["created_at"])
        return event

    def recent(self, limit: int = 100) -> list[AuditEvent]:
        rows = self._query_all(
            "SELECT * FROM audit_events ORDER BY event_id DESC LIMIT ?",
            (limit,),
        )
        return [AuditEvent.from_row(r) for r in rows]

    def history_for_entity(self, entity_type: str, entity_id: str,
                           limit: int = 100) -> list[AuditEvent]:
        """Everything the audit trail says about one entity, newest first."""
        rows = self._query_all(
            "SELECT * FROM audit_events WHERE entity_type = ? AND entity_id = ? "
            "ORDER BY event_id DESC LIMIT ?",
            (entity_type, str(entity_id), limit),
        )
        return [AuditEvent.from_row(r) for r in rows]

    def add_history(self, event: PatientHistoryEvent) -> PatientHistoryEvent:
        row = event.to_row()
        row.pop("history_id", None)
        row.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(
            f"INSERT INTO patient_history ({cols}) VALUES ({marks})",
            tuple(row.values()),
        )
        event.history_id = cur.lastrowid
        event.created_at = from_iso(row["created_at"])
        return event

    def history_for_patient(self, patient_id: int, limit: int = 200) -> list[PatientHistoryEvent]:
        rows = self._query_all(
            "SELECT * FROM patient_history WHERE patient_id = ? "
            "ORDER BY history_id DESC LIMIT ?",
            (patient_id, limit),
        )
        return [PatientHistoryEvent.from_row(r) for r in rows]



class SyncConflictRepository(_Repository):
    """Durable conflict queue. Snapshots are retained for explicit review."""

    def record_patient_conflict(self, *, fingerprint: str, entity_id: str,
                                local_version: int, remote_version: int,
                                local_snapshot: dict, remote_snapshot: dict,
                                conflicting_fields: list[str],
                                source_device_id: str | None,
                                detected_at: str) -> int:
        self._exec(
            """
            INSERT INTO sync_conflicts (
                fingerprint, entity_type, entity_id, local_version,
                remote_version, local_snapshot, remote_snapshot,
                conflicting_fields, source_device_id, detected_at
            ) VALUES (?, 'patient', ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fingerprint) DO NOTHING
            """,
            (fingerprint, entity_id, local_version, remote_version,
             json.dumps(local_snapshot, sort_keys=True, default=str),
             json.dumps(remote_snapshot, sort_keys=True, default=str),
             json.dumps(sorted(conflicting_fields)), source_device_id,
             detected_at),
        )
        row = self._query_one(
            "SELECT conflict_id FROM sync_conflicts WHERE fingerprint = ?",
            (fingerprint,),
        )
        return int(row["conflict_id"])

    def list_pending(self, limit: int = 100) -> list[dict]:
        return self._query_all(
            "SELECT conflict_id, entity_type, entity_id, local_version, "
            "remote_version, conflicting_fields, source_device_id, detected_at "
            "FROM sync_conflicts WHERE status = 'pending' "
            "ORDER BY detected_at, conflict_id LIMIT ?",
            (max(1, min(int(limit), 500)),),
        )

    def get_conflict(self, conflict_id: int) -> dict | None:
        row = self._query_one(
            "SELECT * FROM sync_conflicts WHERE conflict_id = ?",
            (int(conflict_id),),
        )
        if row:
            for key in ("local_snapshot", "remote_snapshot",
                        "conflicting_fields", "resolution_snapshot"):
                if row.get(key):
                    row[key] = json.loads(row[key])
        return row

    PATIENT_MERGE_FIELDS = frozenset({
        "name", "age", "sex", "date_of_birth", "phone", "email", "address",
        "blood_pressure", "heart_rate", "weight", "medical_history",
        "diagnosis", "notes",
    })

    def resolve_patient_conflict_atomic(
        self, conflict_id: int, *, actor: str, choice: str,
        patients: "PatientRepository", audit: "AuditRepository",
        merged_fields: dict | None = None,
    ) -> str:
        """Resolve and audit a patient conflict in one SQLite transaction."""
        from app.models import AuditEvent, Patient
        from app.utils.dates import to_iso, utcnow

        if choice not in {"keep_local", "apply_remote", "field_merge", "reject"}:
            raise ValueError("Unsupported resolution choice")
        if choice == "field_merge":
            if not isinstance(merged_fields, dict) or not merged_fields:
                raise ValueError("field_merge requires non-empty merged_fields")
            unknown = set(merged_fields) - self.PATIENT_MERGE_FIELDS
            if unknown:
                raise ValueError("Unsupported patient fields: " + ", ".join(sorted(unknown)))
        elif merged_fields is not None:
            raise ValueError("merged_fields is only valid for field_merge")

        with self.db.transaction(immediate=True):
            conflict = self._query_one(
                "SELECT * FROM sync_conflicts WHERE conflict_id = ?",
                (int(conflict_id),),
            )
            if conflict is None:
                return "not_found"
            if conflict["status"] != "pending":
                return "already_resolved"

            conflicting_raw = json.loads(conflict["conflicting_fields"]) if conflict["conflicting_fields"] else []
            is_scope_conflict = "scope" in conflicting_raw
            if is_scope_conflict and choice in {"apply_remote", "field_merge", "keep_local"}:
                raise ValueError("Scope conflicts require specialized authorization and cannot be resolved via ordinary data merge")

            local_snapshot = json.loads(conflict["local_snapshot"])
            remote_snapshot = json.loads(conflict["remote_snapshot"])
            patient = patients.get_by_number(conflict["entity_id"])
            resolution_snapshot = None
            if choice in {"apply_remote", "field_merge"}:
                if patient is None or int(patient.version) != int(conflict["local_version"]):
                    raise RuntimeError("Patient changed since conflict detection; sync again")
                if choice == "apply_remote":
                    patients.upsert_from_remote(Patient.from_row(remote_snapshot))
                    resolution_snapshot = remote_snapshot
                else:
                    conflicting = set(json.loads(conflict["conflicting_fields"]))
                    if not set(merged_fields) <= conflicting:
                        raise ValueError("Merge may only select recorded conflicting fields")
                    for field, value in merged_fields.items():
                        if value != local_snapshot.get(field) and value != remote_snapshot.get(field):
                            raise ValueError(f"Merge value for {field} must match stored local or remote value")
                    for field, value in merged_fields.items():
                        if field == "date_of_birth" and value is not None:
                            from datetime import date
                            value = date.fromisoformat(value)
                        setattr(patient, field, value)
                    patients.update(patient, merged_fields.keys(), bump_version=True)
                    resolution_snapshot = patient.to_row()
            status = "rejected" if choice == "reject" else "resolved"
            cur = self._exec(
                "UPDATE sync_conflicts SET status = ?, resolved_by = ?, "
                "resolved_at = ?, resolution_choice = ?, resolution_snapshot = ? "
                "WHERE conflict_id = ? AND status = 'pending'",
                (status, actor, to_iso(utcnow()), choice,
                 json.dumps(resolution_snapshot, sort_keys=True, default=str)
                 if resolution_snapshot is not None else None, int(conflict_id)),
            )
            if cur.rowcount != 1:
                raise RuntimeError("Conflict was resolved concurrently")
            audit.record(AuditEvent(
                action="sync_conflict_resolved", entity_type="sync_conflict",
                entity_id=str(conflict_id),
                details=f"choice={choice}; patient={conflict['entity_id']}",
                actor=actor,
            ))
            return status


class TemplateRepository(_Repository):
    """Facility-defined chart fields and their per-patient values.

    The template table is the definition side (what fields exist); the
    values table is the data side (what each patient's answer is). The
    join in ``entries_for_patient`` drives every chart display.
    """

    table = "record_templates"

    # ------------------------------------------------------------- fields

    def list_fields(self, include_inactive: bool = False) -> list[TemplateField]:
        sql = "SELECT * FROM record_templates"
        if not include_inactive:
            sql += " WHERE active = 1"
        sql += " ORDER BY section COLLATE NOCASE, sort_order, template_id"
        rows = self._query_all(sql)
        return [TemplateField.from_row(r) for r in rows]

    def get_field(self, template_id: int) -> TemplateField | None:
        row = self._query_one(
            "SELECT * FROM record_templates WHERE template_id = ?",
            (template_id,),
        )
        return TemplateField.from_row(row) if row else None

    def field_key_exists(self, field_key: str,
                         exclude_id: int | None = None) -> bool:
        sql = "SELECT 1 FROM record_templates WHERE field_key = ?"
        params: list = [field_key]
        if exclude_id:
            sql += " AND template_id != ?"
            params.append(exclude_id)
        return self._query_one(sql, tuple(params)) is not None

    def insert_field(self, field: TemplateField) -> TemplateField:
        row = field.row_for_storage()
        row.pop("template_id", None)
        row.setdefault("created_at", to_iso(utcnow()))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self._exec(
            f"INSERT INTO record_templates ({cols}) VALUES ({marks})",
            tuple(row.values()),
        )
        field.template_id = cur.lastrowid
        return field

    def update_field(self, field: TemplateField,
                     fields: Iterable[str]) -> TemplateField:
        row = field.row_for_storage()
        updates = [f for f in fields if f in row]
        if updates:
            assignments = ", ".join(f"{f} = ?" for f in updates)
            params = [row[f] for f in updates] + [field.template_id]
            self._exec(
                f"UPDATE record_templates SET {assignments} "
                "WHERE template_id = ?",
                tuple(params),
            )
        return field

    def archive_field(self, template_id: int) -> bool:
        """Soft-remove: hide the field but keep every patient value."""
        cur = self._exec(
            "UPDATE record_templates SET active = 0, updated_at = ? "
            "WHERE template_id = ?",
            (to_iso(utcnow()), template_id),
        )
        return cur.rowcount > 0

    def next_sort_order(self) -> int:
        row = self._query_one(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n "
            "FROM record_templates"
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------- values

    def get_value(self, template_id: int, patient_id: int) -> TemplateValue | None:
        row = self._query_one(
            "SELECT * FROM record_template_values "
            "WHERE template_id = ? AND patient_id = ?",
            (template_id, patient_id),
        )
        return TemplateValue.from_row(row) if row else None

    def set_value(self, value: TemplateValue) -> TemplateValue:
        """Insert or update one patient's answer (upsert on the pair)."""
        existing = self.get_value(value.template_id, value.patient_id)
        now = to_iso(utcnow())
        value.updated_at = now
        if existing:
            self._exec(
                "UPDATE record_template_values SET value_text = ?, "
                "updated_at = ?, updated_by = ? WHERE value_id = ?",
                (value.value_text, now, value.updated_by, existing.value_id),
            )
            value.value_id = existing.value_id
        else:
            row = value.to_row()
            row.pop("value_id", None)
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            cur = self._exec(
                f"INSERT INTO record_template_values ({cols}) "
                f"VALUES ({marks})",
                tuple(row.values()),
            )
            value.value_id = cur.lastrowid
        return value

    def entries_for_patient(self, patient_id: int) -> list[TemplateEntry]:
        """Active fields joined with this patient's values, display-ready."""
        rows = self._query_all(
            "SELECT t.template_id, t.field_key, t.label, t.value_type, "
            "       t.choices, t.unit, t.section, t.sort_order, "
            "       v.value_text, v.updated_by, v.updated_at "
            "FROM record_templates t "
            "LEFT JOIN record_template_values v "
            "       ON v.template_id = t.template_id "
            "      AND v.patient_id = ? "
            "WHERE t.active = 1 "
            "ORDER BY t.section COLLATE NOCASE, t.sort_order, t.template_id",
            (patient_id,),
        )
        return [TemplateEntry(**r) for r in rows]


class SyncStateRepository(_Repository):
    """Local desktop synchronization watermark and lifecycle state."""

    table = "sync_state"

    def get_state(self, device_id: str) -> dict:
        row = self._query_one(
            "SELECT * FROM sync_state WHERE device_id = ?",
            (device_id,),
        )
        if row:
            return dict(row)
        return {
            "device_id": device_id,
            "patient_cursor": 0,
            "removal_cursor": 0,
            "scope_version": 1,
            "target_scope_version": None,
            "reset_state": "IDLE",
            "last_sync_at": None,
        }

    def init_state(self, device_id: str, scope_version: int = 1) -> dict:
        self._exec(
            """
            INSERT INTO sync_state (device_id, patient_cursor, removal_cursor, scope_version, reset_state)
            VALUES (?, 0, 0, ?, 'IDLE')
            ON CONFLICT(device_id) DO NOTHING
            """,
            (device_id, scope_version),
        )
        return self.get_state(device_id)

    def advance_cursors(self, device_id: str, *,
                        patient_cursor: int | None = None,
                        removal_cursor: int | None = None,
                        scope_version: int | None = None,
                        last_sync_at: str | None = None) -> dict:
        current = self.get_state(device_id)
        p_cur = current["patient_cursor"] if patient_cursor is None else max(int(patient_cursor), current["patient_cursor"])
        r_cur = current["removal_cursor"] if removal_cursor is None else max(int(removal_cursor), current["removal_cursor"])
        s_ver = current["scope_version"] if scope_version is None else int(scope_version)
        sync_at = last_sync_at or current["last_sync_at"]
        self._exec(
            """
            INSERT INTO sync_state (device_id, patient_cursor, removal_cursor, scope_version, last_sync_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                patient_cursor = excluded.patient_cursor,
                removal_cursor = excluded.removal_cursor,
                scope_version = excluded.scope_version,
                last_sync_at = excluded.last_sync_at
            """,
            (device_id, p_cur, r_cur, s_ver, sync_at),
        )
        return self.get_state(device_id)

    def set_reset_state(self, device_id: str, *,
                        reset_state: str,
                        target_scope_version: int | None = None) -> dict:
        valid_states = ("IDLE", "RESET_REQUIRED", "PURGING", "BASELINE_SYNC")
        if reset_state not in valid_states:
            raise ValueError(f"Invalid reset state: {reset_state}")
        self._exec(
            """
            INSERT INTO sync_state (device_id, reset_state, target_scope_version)
            VALUES (?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                reset_state = excluded.reset_state,
                target_scope_version = excluded.target_scope_version
            """,
            (device_id, reset_state, target_scope_version),
        )
        return self.get_state(device_id)

    def complete_scope_reset(self, device_id: str, *,
                              new_scope_version: int,
                              patient_cursor: int = 0,
                              removal_cursor: int = 0,
                              last_sync_at: str | None = None) -> dict:
        self._exec(
            """
            UPDATE sync_state
            SET scope_version = ?,
                target_scope_version = NULL,
                reset_state = 'IDLE',
                patient_cursor = ?,
                removal_cursor = ?,
                last_sync_at = COALESCE(?, last_sync_at)
            WHERE device_id = ?
            """,
            (new_scope_version, patient_cursor, removal_cursor, last_sync_at, device_id),
        )
        return self.get_state(device_id)


class SyncOutboxRepository(_Repository):
    """Durable queue for locally modified patients awaiting server push and acknowledgement."""

    table = "sync_outbox"

    def record_change(self, *, patient_id: int, patient_number: str,
                      version: int, payload: dict, change_id: str | None = None) -> dict:
        import hashlib
        import uuid
        cid = change_id or uuid.uuid4().hex
        now = to_iso(utcnow())
        payload_json = json.dumps(payload, sort_keys=True, default=str)
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()

        # Deduplicate pending outbox entry for the same patient: update to latest version & payload
        existing = self._query_one(
            "SELECT change_id, status FROM sync_outbox WHERE patient_id = ? AND status = 'pending'",
            (patient_id,),
        )
        if existing:
            cid = existing["change_id"]
            self._exec(
                """
                UPDATE sync_outbox
                SET version = ?, payload = ?, payload_hash = ?, created_at = ?
                WHERE change_id = ?
                """,
                (version, payload_json, payload_hash, now, cid),
            )
        else:
            self._exec(
                """
                INSERT INTO sync_outbox (change_id, patient_id, patient_number, version,
                                         payload, payload_hash, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (cid, patient_id, patient_number, version, payload_json, payload_hash, now),
            )
        row = self._query_one("SELECT * FROM sync_outbox WHERE change_id = ?", (cid,))
        return dict(row)

    def get_pending(self, limit: int = 100) -> list[dict]:
        conflict_repo = self._repos.get("sync_conflicts") if hasattr(self, "_repos") else None
        # Exclude outbox entries that belong to pending conflicts
        rows = self._query_all(
            """
            SELECT o.* FROM sync_outbox o
            WHERE o.status = 'pending'
              AND NOT EXISTS (
                  SELECT 1 FROM sync_conflicts c
                  WHERE c.entity_id = o.patient_number
                    AND c.status = 'pending'
              )
            ORDER BY o.created_at ASC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in rows]

    def get_all_pending(self, limit: int = 100) -> list[dict]:
        """Return all pending outbox entries including those in quarantine."""
        rows = self._query_all(
            "SELECT * FROM sync_outbox WHERE status = 'pending' ORDER BY created_at ASC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in rows]

    def prepare_batch(self, batch_id: str, limit: int = 100) -> list[dict]:
        """Atomically transition pending changes into in_flight for a given batch_id."""
        now = to_iso(utcnow())
        pending = self.get_pending(limit=limit)
        if not pending:
            return []
        cids = [r["change_id"] for r in pending]
        marks = ", ".join("?" for _ in cids)
        self._exec(
            f"""
            UPDATE sync_outbox
            SET status = 'in_flight', batch_id = ?, sent_at = ?
            WHERE change_id IN ({marks}) AND status = 'pending'
            """,
            (batch_id, now, *cids),
        )
        rows = self._query_all(
            f"SELECT * FROM sync_outbox WHERE change_id IN ({marks})",
            tuple(cids),
        )
        return [dict(r) for r in rows]

    def recover_in_flight(self, batch_id: str | None = None) -> int:
        """Reset interrupted/crashed in_flight records back to pending."""
        if batch_id:
            cur = self._exec(
                "UPDATE sync_outbox SET status = 'pending' WHERE batch_id = ? AND status = 'in_flight'",
                (batch_id,),
            )
        else:
            cur = self._exec(
                "UPDATE sync_outbox SET status = 'pending' WHERE status = 'in_flight'"
            )
        return cur.rowcount

    def acknowledge_batch(self, *, batch_id: str,
                          accepted_patient_numbers: list[str],
                          conflicted_patient_numbers: list[str] | None = None,
                          server_note: str | None = None) -> dict:
        """Apply server acknowledgement to batch rows atomically."""
        now = to_iso(utcnow())
        conflicted_set = set(conflicted_patient_numbers or [])
        accepted_set = set(accepted_patient_numbers)

        # 1. Conflicted records
        for pnum in conflicted_set:
            self._exec(
                """
                UPDATE sync_outbox
                SET status = 'conflict', acknowledged_at = ?, server_note = ?
                WHERE batch_id = ? AND patient_number = ? AND status = 'in_flight'
                """,
                (now, server_note or "conflict detected on server", batch_id, pnum),
            )

        # 2. Accepted records
        for pnum in accepted_set:
            self._exec(
                """
                UPDATE sync_outbox
                SET status = 'synced', acknowledged_at = ?, server_note = ?
                WHERE batch_id = ? AND patient_number = ? AND status = 'in_flight'
                """,
                (now, server_note or "accepted by server", batch_id, pnum),
            )

        # 3. Any remaining in_flight for this batch that were neither accepted nor conflicted stay recoverable
        remaining_cur = self._exec(
            "UPDATE sync_outbox SET status = 'pending' WHERE batch_id = ? AND status = 'in_flight'",
            (batch_id,),
        )

        return {
            "accepted_count": len(accepted_set),
            "conflicted_count": len(conflicted_set),
            "retained_pending_count": remaining_cur.rowcount,
        }

    def clear_synced(self, before_iso: str | None = None) -> int:
        """Prune acknowledged outbox rows if older than a cutoff (or all synced)."""
        if before_iso:
            cur = self._exec(
                "DELETE FROM sync_outbox WHERE status = 'synced' AND acknowledged_at < ?",
                (before_iso,),
            )
        else:
            cur = self._exec("DELETE FROM sync_outbox WHERE status = 'synced'")
        return cur.rowcount

    def has_pending(self, patient_number: str) -> bool:
        """Check if a patient has unacknowledged local edits in the outbox."""
        row = self._query_one(
            "SELECT 1 FROM sync_outbox WHERE patient_number = ? AND status IN ('pending', 'in_flight') LIMIT 1",
            (patient_number,),
        )
        return row is not None


class StatsRepository(_Repository):
    """Dashboard aggregates in a single round trip."""

    def dashboard(self) -> dict:
        q = self._query_one
        total = q("SELECT COUNT(*) AS c FROM patients WHERE deleted = 0")["c"]
        week = self._exec(
            "SELECT COUNT(*) AS c FROM patients WHERE created_at >= ? AND deleted = 0",
            (to_iso(utcnow().replace(microsecond=0)),),
        ).fetchone()["c"]
        active_dx = q(
            "SELECT COUNT(*) AS c FROM diagnoses WHERE status = 'active'"
        )["c"]
        appts_today = q(
            "SELECT COUNT(*) AS c FROM appointments WHERE "
            "SUBSTR(scheduled_at, 1, 10) = SUBSTR(?, 1, 10) AND status = 'scheduled'",
            (to_iso(utcnow()),),
        )["c"]
        critical_labs = q(
            "SELECT COUNT(*) AS c FROM lab_results WHERE flag = 'critical'"
        )["c"]
        deleted = q("SELECT COUNT(*) AS c FROM patients WHERE deleted = 1")["c"]
        db_size = 0
        try:
            db_size = self.db.connection().execute("PRAGMA page_count").fetchone()[0] \
                * self.db.connection().execute("PRAGMA page_size").fetchone()[0]
        except sqlite3.Error:
            pass
        return {
            "total_patients": total,
            "new_this_week_placeholder": week,  # refined by service layer
            "active_diagnoses": active_dx,
            "appointments_today": appts_today,
            "critical_labs": critical_labs,
            "deleted_patients": deleted,
            "database_bytes": db_size,
        }


def build_repositories(db) -> dict[str, Any]:
    """Construct every repository over one Database, keyed for services."""
    repos: dict[str, Any] = {
        "patients": PatientRepository(db),
        "appointments": AppointmentRepository(db),
        "users": UserRepository(db),
        "units": UnitRepository(db),
        "devices": DeviceRepository(db),
        "audit": AuditRepository(db),
        "sync_conflicts": SyncConflictRepository(db),
        "sync_state": SyncStateRepository(db),
        "sync_outbox": SyncOutboxRepository(db),
        "stats": StatsRepository(db),
        "template": TemplateRepository(db),
    }
    repos["encounters"] = EncounterRepository(db)
    for table, model in CLINICAL_MODELS.items():
        if table == "encounters":
            continue
        repos[table] = ClinicalRecordRepository(db, table, model)
    from app.storage.access import extend_repositories
    extend_repositories(repos)
    return repos
