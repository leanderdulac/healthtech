-- 010_central_operacional.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Central Operacional: alertas, internações/transições de cuidado e trilha de eventos.
-- ADITIVA e idempotente: só cria tabelas/índices novos. Não altera nem apaga nada existente.
-- Planos de cuidado NÃO ganham tabela nova: a Central lê wa_care_plans/wa_care_plan_items (008).
--
-- FORA do boot. Aplicar só com backup on-demand do Cloud SQL feito antes:
--   CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_central_operacional_migration.py
--
-- Rastreabilidade: toda linha guarda source (ALERT_MATRIX | RISK_ENGINE | ACS_APP | WEB | DEMO_SEED),
-- source_ref, created_by e seed_tag (DEMO-SEED nos dados fictícios); toda escrita feita pelo Core
-- também gera uma linha em ops_record_events (append-only, sem texto clínico livre).
--
-- Rollback (só depois de remover o código; apaga o histórico da Central):
--   DROP TABLE IF EXISTS ops_record_events, ops_care_transitions, ops_hospitalizations, ops_alerts;

CREATE TABLE IF NOT EXISTS ops_alerts (
    alert_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    alert_level INTEGER NOT NULL CHECK (alert_level IN (1, 2, 3)),
    alert_type TEXT NOT NULL,
    display_name TEXT,
    risk_level TEXT CHECK (risk_level IS NULL OR risk_level IN ('LOW', 'MODERATE', 'HIGH', 'CRITICAL')),
    status TEXT NOT NULL CHECK (status IN ('NEW', 'IN_REVIEW', 'AWAITING_RT', 'ESCALATED', 'CLOSED')),
    responsible_role TEXT CHECK (responsible_role IS NULL OR responsible_role IN ('NURSE', 'OPERATIONS_RT')),
    occurred_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    nurse_conduct_deadline_at TIMESTAMPTZ,
    closed_at TIMESTAMPTZ,
    source TEXT NOT NULL,
    source_ref TEXT,
    engine_version TEXT,
    seed_tag TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_alerts_territory
    ON ops_alerts (municipality_id, ubs_id, microarea_id, received_at DESC, alert_id);
CREATE INDEX IF NOT EXISTS ix_ops_alerts_patient ON ops_alerts (patient_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_alerts_source_ref ON ops_alerts (source, source_ref);

CREATE TABLE IF NOT EXISTS ops_hospitalizations (
    hospitalization_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    facility_id TEXT,
    facility_name TEXT,
    outside_municipality BOOLEAN,
    admitted_at TIMESTAMPTZ NOT NULL,
    discharged_at TIMESTAMPTZ,
    status TEXT NOT NULL CHECK (status IN ('HOSPITALIZED', 'DISCHARGED')),
    previous_hospitalization_id TEXT,
    readmission_flag BOOLEAN,
    origin_alert_id TEXT,
    source TEXT NOT NULL,
    source_ref TEXT,
    seed_tag TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_hospitalizations_territory
    ON ops_hospitalizations (municipality_id, ubs_id, microarea_id, admitted_at DESC, hospitalization_id);
CREATE INDEX IF NOT EXISTS ix_ops_hospitalizations_patient ON ops_hospitalizations (patient_id);

CREATE TABLE IF NOT EXISTS ops_care_transitions (
    transition_id TEXT PRIMARY KEY,
    hospitalization_id TEXT NOT NULL UNIQUE REFERENCES ops_hospitalizations (hospitalization_id),
    status TEXT NOT NULL CHECK (status IN ('WAITING_COUNTERREFERRAL', 'WAITING_CARE_PLAN', 'ACTIVE_POST_DISCHARGE', 'COMPLETED')),
    destination_health_unit_id TEXT,
    risk_score_at_discharge INTEGER,
    risk_level_at_discharge TEXT CHECK (risk_level_at_discharge IS NULL OR risk_level_at_discharge IN ('LOW', 'MODERATE', 'HIGH', 'CRITICAL')),
    care_plan_id TEXT,
    responsible_professional_id TEXT,
    first_contact_deadline_at TIMESTAMPTZ,
    first_contact_at TIMESTAMPTZ,
    counterreferral_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (counterreferral_status IN ('PENDING', 'AVAILABLE_TO_UNIT')),
    completed_at TIMESTAMPTZ,
    source TEXT NOT NULL,
    source_ref TEXT,
    seed_tag TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Trilha append-only. Só códigos e identificadores (nada de texto clínico ou contato).
CREATE TABLE IF NOT EXISTS ops_record_events (
    event_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('ALERT', 'HOSPITALIZATION', 'CARE_TRANSITION', 'CARE_PLAN')),
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    source TEXT NOT NULL,
    seed_tag TEXT,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_record_events_entity ON ops_record_events (entity_type, entity_id, occurred_at);
