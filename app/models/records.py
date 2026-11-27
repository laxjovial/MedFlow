"""Clinical record models — the sections of a patient chart.

Each model maps 1:1 to a table and serializes through ``to_row``/``from_row``
so repositories stay dumb and the sync engine can diff any record type.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.models._serial import serializable


@serializable("recorded_at")
@dataclass
class Vitals:
    """One vitals observation. Heart rate/blood pressure snapshots live here."""

    patient_id: int
    blood_pressure: str | None = None
    heart_rate: int | None = None
    temperature_c: float | None = None
    respiratory_rate: int | None = None
    oxygen_saturation: float | None = None
    recorded_at: datetime | None = None
    recorded_by: str | None = None
    vitals_id: int | None = None
    device_id: str | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    unit_id: int | None = None
    version: int = 1


@serializable("diagnosed_at", "resolved_at")
@dataclass
class Diagnosis:
    patient_id: int
    code: str | None = None
    description: str = ""
    status: str = "active"          # active | resolved | chronic | suspected
    diagnosed_at: datetime | None = None
    resolved_at: datetime | None = None
    diagnosed_by: str | None = None
    diagnosis_id: int | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    unit_id: int | None = None
    version: int = 1


@serializable("started_at", "ended_at")
@dataclass
class Medication:
    patient_id: int
    name: str
    dose: str | None = None
    route: str | None = None
    frequency: str | None = None
    status: str = "active"          # active | completed | discontinued
    started_at: datetime | None = None
    ended_at: datetime | None = None
    prescribed_by: str | None = None
    medication_id: int | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    unit_id: int | None = None
    discontinued_reason: str | None = None
    version: int = 1


@serializable("noted_at")
@dataclass
class Allergy:
    patient_id: int
    substance: str
    reaction: str | None = None
    severity: str = "unknown"       # mild | moderate | severe | life_threatening | unknown
    status: str = "active"          # active | resolved | entered_in_error
    noted_by: str | None = None
    noted_at: datetime | None = None
    allergy_id: int | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    unit_id: int | None = None
    version: int = 1


@serializable("collected_at")
@dataclass
class LabResult:
    patient_id: int
    panel: str                      # e.g. "CBC", "LFT"
    analyte: str                    # e.g. "Hemoglobin"
    value: str | None = None
    unit: str | None = None
    reference_range: str | None = None
    flag: str = "normal"            # normal | abnormal | critical
    collected_at: datetime | None = None
    resulted_by: str | None = None
    lab_id: int | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    unit_id: int | None = None
    version: int = 1


@serializable("created_at")
@dataclass
class ClinicalNote:
    patient_id: int
    author: str | None = None
    unit_id: int | None = None
    category: str = "progress"      # progress | radiology | pharmacy | discharge
    body: str = ""
    created_at: datetime | None = None
    note_id: int | None = None
    record_uuid: str | None = None
    encounter_uuid: str | None = None
    version: int = 1


@serializable("started_at", "ended_at", "created_at", "updated_at")
@dataclass
class Encounter:
    """A structured patient care episode (outpatient consultation, ED visit, etc.)."""

    patient_id: int
    provider: str
    started_at: datetime | None = None
    ended_at: datetime | None = None
    encounter_uuid: str | None = None
    appointment_id: int | None = None
    unit_id: int | None = None
    encounter_type: str = "outpatient"  # outpatient | inpatient | emergency | telehealth
    status: str = "in_progress"        # in_progress | completed | cancelled
    version: int = 1
    device_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    encounter_id: int | None = None


CLINICAL_MODELS = {
    "encounters": Encounter,
    "vitals": Vitals,
    "diagnoses": Diagnosis,
    "medications": Medication,
    "allergies": Allergy,
    "lab_results": LabResult,
    "notes": ClinicalNote,
}
