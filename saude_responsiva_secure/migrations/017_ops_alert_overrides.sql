-- 017_ops_alert_overrides.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Governança clínica: trilha append-only de override humano sobre alerta da Central.
-- Quando a enfermagem ou o médico descarta, sobrescreve ou encerra um alerta, o Core
-- exige motivo estruturado e grava quem decidiu, o papel, o instante UTC, a regra, a
-- decisão original da matriz/Central e a decisão humana.
-- Só códigos e identificadores operacionais (sem nome, telefone, vital ou texto clínico).
-- A nota curta, quando houver, fica cifrada em ops_record_details (014), não aqui.
-- ADITIVA e idempotente: só cria tabela/índices novos. Não altera nem apaga nada existente.
--
-- FORA do boot. Aplicar só com backup on-demand do Cloud SQL feito antes:
--   CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_central_operacional_migration.py
--
-- Rollback (só depois de remover o código; apaga a trilha de override):
--   DROP TABLE IF EXISTS ops_alert_overrides;

CREATE TABLE IF NOT EXISTS ops_alert_overrides (
    override_id TEXT PRIMARY KEY,
    alert_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    actor_role TEXT NOT NULL CHECK (actor_role IN ('NURSE', 'PHYSICIAN', 'OPERATIONS_RT')),
    decided_at TIMESTAMPTZ NOT NULL,
    original_decision TEXT NOT NULL,
    original_status TEXT NOT NULL,
    human_decision TEXT NOT NULL CHECK (human_decision IN ('DISMISS', 'OVERRIDE', 'RESOLVE')),
    override_reason TEXT NOT NULL CHECK (override_reason IN (
        'SENSOR_FALSE_ALARM', 'MOTION_ARTIFACT', 'ALREADY_EVALUATED_STABLE',
        'CONDUCT_ADJUSTED', 'READING_ERROR', 'OTHER'
    )),
    event_id TEXT,
    correlation_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_alert_overrides_territory_time
    ON ops_alert_overrides (municipality_id, ubs_id, decided_at DESC, override_id);
CREATE INDEX IF NOT EXISTS ix_ops_alert_overrides_alert
    ON ops_alert_overrides (alert_id, decided_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_alert_overrides_event
    ON ops_alert_overrides (event_id) WHERE event_id IS NOT NULL;
