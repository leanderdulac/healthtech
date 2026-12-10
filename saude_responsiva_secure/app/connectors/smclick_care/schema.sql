-- Conector SM Click (estado próprio). Aditivo, fora do boot do Core.
-- Sem telefone em claro (só hash ph1.), sem texto de mensagem, sem nome, sem patient_id.
CREATE TABLE IF NOT EXISTS smc_conn_dispatches (
    dispatch_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    consent_id TEXT NOT NULL,
    message_kind TEXT NOT NULL,
    template_name TEXT NOT NULL,
    phone_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    error_code TEXT,
    reply_map TEXT,
    lease_until TEXT,
    provider_message_id TEXT,
    provider_whatsapp_id TEXT,
    accepted_at TEXT,
    bound_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_smc_conn_dispatches_phone ON smc_conn_dispatches (phone_hash, state);
CREATE INDEX IF NOT EXISTS ix_smc_conn_dispatches_provider ON smc_conn_dispatches (provider_message_id);
CREATE INDEX IF NOT EXISTS ix_smc_conn_dispatches_wa ON smc_conn_dispatches (provider_whatsapp_id);
CREATE TABLE IF NOT EXISTS smc_conn_events (
    event_key TEXT PRIMARY KEY,
    event_name TEXT NOT NULL,
    dispatch_id TEXT,
    outcome TEXT NOT NULL,
    forward_kind TEXT,
    forward_payload TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    reply_sent BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_smc_conn_events_outcome ON smc_conn_events (outcome);
