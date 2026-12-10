-- 008_whatsapp_care_plan.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Lembretes de medicação e avisos de plano de cuidado via WhatsApp (SM Click).
-- ADITIVA e idempotente: só cria tabelas/índices novos. Não altera nem apaga
-- nada que já existe.
--
-- FORA do boot: NÃO está em MIGRATION_NAMES (durable_readings.apply_schema).
-- Subir este código no Cloud Run não cria estas tabelas. Aplicar só com OK
-- explícito do Leandro:
--   WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM=yes \
--   DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_whatsapp_care_plan_migration.py
--
-- Rollback (só depois de remover/desligar o código; apaga o histórico de envios):
--   DROP TABLE IF EXISTS wa_care_review_items, wa_care_reports, wa_care_dispatch_events,
--     wa_care_dispatches, wa_care_schedules, wa_care_consents, wa_care_selections,
--     wa_care_medications, wa_care_plan_items, wa_care_plans;
--
-- Pseudonimização (decisão Next2U 10/12/2026): patient_ref guarda o índice cego
-- bi1. do patient_id (FIELD_BLIND_INDEX_KEY); o valor só existe cifrado (enc1:)
-- em patient_id_enc. Texto clínico, telefone e nome autorizado gravam enc1:.
-- Retenção: ver purge_expired() (90 dias para log/relatos/fila resolvida).

CREATE TABLE IF NOT EXISTS wa_care_plans (
    care_plan_id TEXT PRIMARY KEY,
    patient_ref TEXT NOT NULL,
    patient_id_enc TEXT NOT NULL,
    origin TEXT NOT NULL,
    status TEXT NOT NULL,
    hospitalization_id TEXT,
    transition_id TEXT,
    plan_version INTEGER NOT NULL DEFAULT 1,
    responsible_professional_id TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'America/Sao_Paulo',
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_plans_patient ON wa_care_plans (patient_ref);

CREATE TABLE IF NOT EXISTS wa_care_plan_items (
    care_plan_item_id TEXT PRIMARY KEY,
    care_plan_id TEXT NOT NULL REFERENCES wa_care_plans (care_plan_id),
    care_type TEXT NOT NULL,
    catalog_ref TEXT,
    status TEXT NOT NULL,
    patient_content_enc TEXT,
    content_version INTEGER NOT NULL DEFAULT 1,
    content_approved_by TEXT,
    content_approved_at TIMESTAMPTZ,
    official_event_id TEXT,
    event_confirmed_at TIMESTAMPTZ,
    event_when_enc TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_plan_items_plan ON wa_care_plan_items (care_plan_id);

CREATE TABLE IF NOT EXISTS wa_care_medications (
    medication_entry_id TEXT PRIMARY KEY,
    care_plan_id TEXT NOT NULL REFERENCES wa_care_plans (care_plan_id),
    official_orientation_ref TEXT NOT NULL,
    instruction_enc TEXT,
    instruction_version INTEGER NOT NULL DEFAULT 1,
    as_needed BOOLEAN NOT NULL DEFAULT FALSE,
    source TEXT NOT NULL,
    reconciled_by TEXT,
    reconciled_at TIMESTAMPTZ,
    valid_from TIMESTAMPTZ,
    valid_until TIMESTAMPTZ,
    status TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_medications_plan ON wa_care_medications (care_plan_id);

CREATE TABLE IF NOT EXISTS wa_care_selections (
    selection_id TEXT PRIMARY KEY,
    patient_ref TEXT NOT NULL,
    patient_id_enc TEXT NOT NULL,
    priority TEXT NOT NULL,
    hospitalization_id TEXT,
    transition_id TEXT,
    status TEXT NOT NULL,
    selected_by TEXT NOT NULL,
    selected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_wa_care_selections_patient ON wa_care_selections (patient_ref);

CREATE TABLE IF NOT EXISTS wa_care_consents (
    consent_id TEXT PRIMARY KEY,
    patient_ref TEXT NOT NULL,
    channel TEXT NOT NULL,
    recipient_role TEXT NOT NULL,
    recipient_phone_enc TEXT NOT NULL,
    recipient_phone_index TEXT,
    authorized_patient_name_enc TEXT,
    content_scopes TEXT NOT NULL,
    status TEXT NOT NULL,
    consent_evidence TEXT NOT NULL,
    identity_verified_by TEXT NOT NULL,
    identity_verification_method TEXT NOT NULL,
    recorded_by TEXT NOT NULL,
    granted_at TIMESTAMPTZ NOT NULL,
    status_reason TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_consents_patient ON wa_care_consents (patient_ref);

CREATE TABLE IF NOT EXISTS wa_care_schedules (
    schedule_id TEXT PRIMARY KEY,
    patient_ref TEXT NOT NULL,
    care_plan_id TEXT NOT NULL REFERENCES wa_care_plans (care_plan_id),
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    local_times TEXT NOT NULL,
    days_of_week TEXT NOT NULL,
    timezone TEXT NOT NULL,
    valid_from TIMESTAMPTZ NOT NULL,
    valid_until TIMESTAMPTZ,
    status TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_schedules_patient ON wa_care_schedules (patient_ref);

-- Log de envios. dispatch_key é a idempotência: uma ocorrência
-- (agenda + horário UTC + destinatário) gera no máximo uma linha, para sempre.
CREATE TABLE IF NOT EXISTS wa_care_dispatches (
    dispatch_id TEXT PRIMARY KEY,
    dispatch_key TEXT NOT NULL UNIQUE,
    patient_ref TEXT NOT NULL,
    patient_id_enc TEXT NOT NULL,
    schedule_id TEXT NOT NULL REFERENCES wa_care_schedules (schedule_id),
    consent_id TEXT NOT NULL REFERENCES wa_care_consents (consent_id),
    message_kind TEXT NOT NULL,
    scheduled_for TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL,
    status_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    lease_until TIMESTAMPTZ,
    content_version TEXT,
    template_version TEXT,
    provider_message_id TEXT,
    dry_run BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_dispatches_status ON wa_care_dispatches (status, scheduled_for);
CREATE INDEX IF NOT EXISTS ix_wa_care_dispatches_patient ON wa_care_dispatches (patient_ref);

CREATE TABLE IF NOT EXISTS wa_care_dispatch_events (
    event_id TEXT PRIMARY KEY,
    dispatch_id TEXT NOT NULL REFERENCES wa_care_dispatches (dispatch_id),
    provider_event_id TEXT NOT NULL UNIQUE,
    event_status TEXT NOT NULL,
    applied BOOLEAN NOT NULL,
    occurred_at TIMESTAMPTZ,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    error_code TEXT
);

CREATE INDEX IF NOT EXISTS ix_wa_care_dispatch_events_dispatch ON wa_care_dispatch_events (dispatch_id);

-- Relatos recebidos (códigos fechados; sem texto livre do paciente).
CREATE TABLE IF NOT EXISTS wa_care_reports (
    report_id TEXT PRIMARY KEY,
    provider_event_id TEXT NOT NULL UNIQUE,
    dispatch_id TEXT NOT NULL REFERENCES wa_care_dispatches (dispatch_id),
    patient_ref TEXT NOT NULL,
    report_code TEXT NOT NULL,
    declared_respondent_role TEXT,
    identity_verified BOOLEAN NOT NULL DEFAULT FALSE,
    occurred_at TIMESTAMPTZ,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_wa_care_reports_patient ON wa_care_reports (patient_ref);

-- Fila para a enfermeira da sala de operações. Só care_plan:write resolve.
CREATE TABLE IF NOT EXISTS wa_care_review_items (
    review_id TEXT PRIMARY KEY,
    patient_ref TEXT NOT NULL,
    patient_id_enc TEXT NOT NULL,
    dispatch_id TEXT REFERENCES wa_care_dispatches (dispatch_id),
    report_id TEXT REFERENCES wa_care_reports (report_id),
    reason_code TEXT NOT NULL,
    status TEXT NOT NULL,
    routine_paused BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_by TEXT,
    resolved_at TIMESTAMPTZ,
    resolution_code TEXT
);

CREATE INDEX IF NOT EXISTS ix_wa_care_review_items_status ON wa_care_review_items (status, patient_ref);
