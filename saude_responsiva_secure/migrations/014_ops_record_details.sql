-- 014_ops_record_details.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Central Operacional — ações de escrita pela Web (alertas, planos de cuidado, transições pós-alta).
-- ops_record_events (010) continua a trilha append-only só com códigos. Esta tabela guarda, para o evento
-- principal de cada comando da Web: o correlation_id do BFF (liga à auditoria do Identity, 0010), o código do
-- motivo/encaminhamento e a nota do profissional CIFRADA (enc1:, FIELD_ENCRYPTION_KEY). Nunca texto em claro.
-- correlation_id é UNIQUE: o mesmo comando repetido (retry/duplo clique) não grava duas vezes.
-- ADITIVA e idempotente: só cria tabela/índice novos. Não altera nem apaga nada existente.
--
-- FORA do boot. Aplicar só com backup on-demand do Cloud SQL feito antes:
--   CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_central_operacional_migration.py
--
-- Rollback (só depois de remover o código; apaga notas e vínculos de correlação):
--   DROP TABLE IF EXISTS ops_record_details;

CREATE TABLE IF NOT EXISTS ops_record_details (
    event_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('ALERT', 'CARE_TRANSITION', 'CARE_PLAN')),
    entity_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL UNIQUE,
    command TEXT NOT NULL,
    reason_code TEXT,
    note_enc TEXT,
    actor_ref TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ops_record_details_entity ON ops_record_details (entity_type, entity_id);
