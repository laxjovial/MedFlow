"""SQLite schema: one place defines every table.

The schema is versioned and migrated by :mod:`app.storage.migrations`.
Local mode and the FastAPI server share it byte-for-byte, so a database
file can move between a desktop install and a hosted server without
translation.
"""

SCHEMA_VERSION = 13

TABLES: tuple[str, ...] = (
    # --- identity / organization ---
    """
    CREATE TABLE IF NOT EXISTS units (
        unit_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'department',
        parent_id INTEGER REFERENCES units(unit_id),
        created_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'viewer',
        unit_id INTEGER REFERENCES units(unit_id),
        password_hash TEXT,
        email TEXT,
        auth_provider TEXT NOT NULL DEFAULT 'password',
        expires_at TEXT,
        scope_patient_ids TEXT,
        job_title TEXT,
        phone TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        label TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        last_seen_at TEXT,
        registered_at TEXT,
        owner_user_id INTEGER REFERENCES users(user_id),
        revoked_at TEXT,
        scope_version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shift_assignments (
        shift_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(user_id),
        unit_id INTEGER REFERENCES units(unit_id),
        starts_at TEXT,
        ends_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_sessions (
        jti TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        client_type TEXT NOT NULL DEFAULT 'api',
        issued_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER,
        device_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_active
    ON auth_sessions(user_id, revoked_at, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_conflicts (
        conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
        fingerprint TEXT NOT NULL UNIQUE,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        local_version INTEGER NOT NULL,
        remote_version INTEGER NOT NULL,
        local_snapshot TEXT NOT NULL,
        remote_snapshot TEXT NOT NULL,
        conflicting_fields TEXT NOT NULL,
        source_device_id TEXT,
        detected_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'resolved', 'rejected')),
        resolved_by TEXT,
        resolved_at TEXT,
        resolution_choice TEXT,
        resolution_snapshot TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_conflicts_status_detected
    ON sync_conflicts(status, detected_at)
    """,
    # --- patients ---
    """
    CREATE TABLE IF NOT EXISTS patients (
        patient_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_number TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        age INTEGER,
        sex TEXT,
        date_of_birth TEXT,
        phone TEXT,
        email TEXT,
        address TEXT,
        blood_pressure TEXT,
        heart_rate INTEGER,
        weight REAL,
        medical_history TEXT,
        diagnosis TEXT,
        notes TEXT,
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT,
        updated_at TEXT,
        created_by TEXT,
        updated_by TEXT,
        device_id TEXT,
        origin_unit_id INTEGER REFERENCES units(unit_id),
        deleted INTEGER NOT NULL DEFAULT 0,
        change_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_patients_number ON patients(patient_number)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_patients_name ON patients(name)
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_change_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        device_id TEXT,
        changed_at TEXT,
        snapshot TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_change_log_patient
    ON sync_change_log(patient_id, seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_batches (
        device_id TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        response_json TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(device_id, batch_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_patients_sync_insert
    AFTER INSERT ON patients
    BEGIN
        INSERT INTO sync_change_log(patient_id, version, device_id, changed_at, snapshot)
        VALUES (NEW.patient_id, NEW.version, NEW.device_id, NEW.updated_at,
            json_object(
                'patient_id', NEW.patient_id, 'patient_number', NEW.patient_number,
                'name', NEW.name, 'age', NEW.age, 'sex', NEW.sex,
                'date_of_birth', NEW.date_of_birth, 'phone', NEW.phone,
                'email', NEW.email, 'address', NEW.address,
                'blood_pressure', NEW.blood_pressure, 'heart_rate', NEW.heart_rate,
                'weight', NEW.weight, 'medical_history', NEW.medical_history,
                'diagnosis', NEW.diagnosis, 'notes', NEW.notes,
                'version', NEW.version, 'created_at', NEW.created_at,
                'updated_at', NEW.updated_at, 'created_by', NEW.created_by,
                'updated_by', NEW.updated_by, 'device_id', NEW.device_id,
                'origin_unit_id', NEW.origin_unit_id, 'deleted', NEW.deleted,
                'department_ids', json(COALESCE((SELECT json_group_array(unit_id) FROM patient_departments WHERE patient_id = NEW.patient_id), '[]')),
                'change_id', NEW.change_id
            ));
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_patients_sync_update
    AFTER UPDATE ON patients
    BEGIN
        INSERT INTO sync_change_log(patient_id, version, device_id, changed_at, snapshot)
        VALUES (NEW.patient_id, NEW.version, NEW.device_id, NEW.updated_at,
            json_object(
                'patient_id', NEW.patient_id, 'patient_number', NEW.patient_number,
                'name', NEW.name, 'age', NEW.age, 'sex', NEW.sex,
                'date_of_birth', NEW.date_of_birth, 'phone', NEW.phone,
                'email', NEW.email, 'address', NEW.address,
                'blood_pressure', NEW.blood_pressure, 'heart_rate', NEW.heart_rate,
                'weight', NEW.weight, 'medical_history', NEW.medical_history,
                'diagnosis', NEW.diagnosis, 'notes', NEW.notes,
                'version', NEW.version, 'created_at', NEW.created_at,
                'updated_at', NEW.updated_at, 'created_by', NEW.created_by,
                'updated_by', NEW.updated_by, 'device_id', NEW.device_id,
                'origin_unit_id', NEW.origin_unit_id, 'deleted', NEW.deleted,
                'department_ids', json(COALESCE((SELECT json_group_array(unit_id) FROM patient_departments WHERE patient_id = NEW.patient_id), '[]')),
                'change_id', NEW.change_id
            ));
    END
    """,
    # --- clinical chart & encounters ---
    """
    CREATE TABLE IF NOT EXISTS encounters (
        encounter_id INTEGER PRIMARY KEY AUTOINCREMENT,
        encounter_uuid TEXT NOT NULL UNIQUE,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        appointment_id INTEGER REFERENCES appointments(appointment_id) ON DELETE SET NULL,
        unit_id INTEGER REFERENCES units(unit_id),
        provider TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        encounter_type TEXT NOT NULL DEFAULT 'outpatient'
            CHECK(encounter_type IN ('outpatient', 'inpatient', 'emergency', 'telehealth')),
        status TEXT NOT NULL DEFAULT 'in_progress'
            CHECK(status IN ('in_progress', 'completed', 'cancelled')),
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        device_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vitals (
        vitals_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        blood_pressure TEXT,
        heart_rate INTEGER,
        temperature_c REAL,
        respiratory_rate INTEGER,
        oxygen_saturation REAL,
        recorded_at TEXT,
        recorded_by TEXT,
        device_id TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS diagnoses (
        diagnosis_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        code TEXT,
        description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        diagnosed_at TEXT,
        resolved_at TEXT,
        diagnosed_by TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS medications (
        medication_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        dose TEXT,
        route TEXT,
        frequency TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        started_at TEXT,
        ended_at TEXT,
        prescribed_by TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        discontinued_reason TEXT,
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS allergies (
        allergy_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        substance TEXT NOT NULL,
        reaction TEXT,
        severity TEXT NOT NULL DEFAULT 'unknown',
        status TEXT NOT NULL DEFAULT 'active',
        noted_by TEXT,
        noted_at TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lab_results (
        lab_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        panel TEXT NOT NULL,
        analyte TEXT NOT NULL,
        value TEXT,
        unit TEXT,
        reference_range TEXT,
        flag TEXT NOT NULL DEFAULT 'normal',
        collected_at TEXT,
        resulted_by TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notes (
        note_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        author TEXT,
        unit_id INTEGER REFERENCES units(unit_id),
        category TEXT NOT NULL DEFAULT 'progress',
        body TEXT NOT NULL DEFAULT '',
        created_at TEXT,
        record_uuid TEXT UNIQUE,
        encounter_uuid TEXT,
        version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_encounters_patient ON encounters(patient_id, started_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_encounters_uuid ON encounters(encounter_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_vitals_patient ON vitals(patient_id, recorded_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_vitals_uuid ON vitals(record_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_diagnoses_patient ON diagnoses(patient_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_diagnoses_uuid ON diagnoses(record_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_medications_patient ON medications(patient_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_medications_uuid ON medications(record_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_allergies_uuid ON allergies(record_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_notes_uuid ON notes(record_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_lab_results_uuid ON lab_results(record_uuid)
    """,
    # --- appointments / schedule ---
    """
    CREATE TABLE IF NOT EXISTS appointments (
        appointment_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        unit_id INTEGER REFERENCES units(unit_id),
        scheduled_at TEXT NOT NULL,
        duration_minutes INTEGER NOT NULL DEFAULT 30,
        provider TEXT,
        reason TEXT,
        status TEXT NOT NULL DEFAULT 'scheduled',
        created_at TEXT,
        created_by TEXT,
        device_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_appointments_when ON appointments(scheduled_at)
    """,
    # --- audit / history ---
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT,
        details TEXT,
        actor TEXT,
        device_id TEXT,
        unit_id INTEGER,
        created_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS patient_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        event_type TEXT NOT NULL,
        description TEXT NOT NULL,
        actor TEXT,
        unit_id INTEGER,
        created_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS record_templates (
        template_id INTEGER PRIMARY KEY AUTOINCREMENT,
        field_key TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL,
        value_type TEXT NOT NULL DEFAULT 'text',
        choices TEXT,
        unit TEXT,
        section TEXT NOT NULL DEFAULT 'General',
        sort_order INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT,
        created_by TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS record_template_values (
        value_id INTEGER PRIMARY KEY AUTOINCREMENT,
        template_id INTEGER NOT NULL REFERENCES record_templates(template_id) ON DELETE CASCADE,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        value_text TEXT,
        updated_at TEXT,
        updated_by TEXT,
        UNIQUE(template_id, patient_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rtv_patient ON record_template_values(patient_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS patient_departments (
        row_id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
        unit_id INTEGER NOT NULL REFERENCES units(unit_id) ON DELETE CASCADE,
        assigned_at TEXT,
        assigned_by TEXT,
        UNIQUE(patient_id, unit_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pdept_unit ON patient_departments(unit_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_patient_department_sync_insert
    AFTER INSERT ON patient_departments
    BEGIN
        UPDATE patients SET version = version + 1, updated_at = datetime('now')
        WHERE patient_id = NEW.patient_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_patient_department_sync_delete
    AFTER DELETE ON patient_departments
    BEGIN
        UPDATE patients SET version = version + 1, updated_at = datetime('now')
        WHERE patient_id = OLD.patient_id;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(user_id) ON DELETE CASCADE,
        kind TEXT NOT NULL DEFAULT 'general',
        title TEXT NOT NULL,
        body TEXT,
        link TEXT,
        read INTEGER NOT NULL DEFAULT 0,
        read_at TEXT,
        created_at TEXT,
        created_by TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read)
    """,
    """
    CREATE TABLE IF NOT EXISTS invites (
        invite_id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL DEFAULT 'viewer',
        unit_id INTEGER REFERENCES units(unit_id),
        label TEXT,
        created_by TEXT,
        created_at TEXT,
        expires_at TEXT NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 1,
        used_count INTEGER NOT NULL DEFAULT 0,
        revoked INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_scope_events (
        event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id TEXT NOT NULL,
        patient_id INTEGER,
        patient_number TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'de_scoped',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_scope_events_device_seq
    ON sync_scope_events(device_id, event_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_state (
        device_id TEXT PRIMARY KEY,
        patient_cursor INTEGER NOT NULL DEFAULT 0,
        removal_cursor INTEGER NOT NULL DEFAULT 0,
        scope_version INTEGER NOT NULL DEFAULT 1,
        target_scope_version INTEGER,
        reset_state TEXT NOT NULL DEFAULT 'IDLE'
            CHECK(reset_state IN ('IDLE', 'RESET_REQUIRED', 'PURGING', 'BASELINE_SYNC')),
        last_sync_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_outbox (
        change_id TEXT PRIMARY KEY,
        patient_id INTEGER NOT NULL REFERENCES patients(patient_id) ON DELETE RESTRICT,
        patient_number TEXT NOT NULL,
        version INTEGER NOT NULL,
        payload TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'in_flight', 'synced', 'conflict', 'cancelled')),
        batch_id TEXT,
        created_at TEXT NOT NULL,
        sent_at TEXT,
        acknowledged_at TEXT,
        server_note TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_outbox_status_created
    ON sync_outbox(status, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_outbox_patient
    ON sync_outbox(patient_id, version)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_outbox_batch
    ON sync_outbox(batch_id)
    """,
)


def iter_tables():
    """Yield DDL statements in dependency-safe order."""
    yield from TABLES
