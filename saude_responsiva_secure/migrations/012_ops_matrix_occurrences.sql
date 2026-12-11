-- 012_ops_matrix_occurrences.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Histórico das ocorrências da matriz de alertas que chegam pelo ingest dos relógios (regra disparada por paciente).
-- Serve à política aprovada em 11/12/2026: leve vira alerta nível 1 só na 3ª ocorrência da mesma regra em 7 dias;
-- moderado marcado pelo filtro de falso positivo fica só aqui; um alerta aberto por paciente + regra (ops_alerts, 010).
-- Só códigos e identificadores (nada de vitais, texto clínico ou contato).
-- ADITIVA e idempotente: só cria tabela/índices novos. Não altera nem apaga nada existente.
--
-- FORA do boot. Aplicar só com backup on-demand do Cloud SQL feito antes:
--   CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_central_operacional_migration.py      (aplica 010 e 012)
--
-- Rollback (só depois de remover o código; apaga o histórico de ocorrências):
--   DROP TABLE IF EXISTS ops_matrix_occurrences;

CREATE TABLE IF NOT EXISTS ops_matrix_occurrences (
    occurrence_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('leve', 'moderado', 'critico')),
    outcome TEXT NOT NULL CHECK (outcome IN ('ALERT_OPENED', 'ALERT_UPDATED', 'HISTORY', 'HISTORY_FALSE_POSITIVE', 'NO_TERRITORY')),
    counted BOOLEAN NOT NULL DEFAULT FALSE,
    alert_id TEXT,
    reading_ref TEXT,
    matrix_version TEXT,
    seed_tag TEXT,
    occurred_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_matrix_occ_patient_rule
    ON ops_matrix_occurrences (patient_id, rule_id, occurred_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_matrix_occ_reading
    ON ops_matrix_occurrences (patient_id, rule_id, reading_ref) WHERE reading_ref IS NOT NULL;
