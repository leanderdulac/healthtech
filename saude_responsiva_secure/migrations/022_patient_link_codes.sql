-- 022: códigos curtos de vínculo relógio↔paciente (Fluxo B: ACS/Hígia geram, App Paciente resgata).
-- Aditiva e idempotente (CREATE TABLE/INDEX IF NOT EXISTS). Sem PII: só hash SHA-256 do código.
-- code_hash: SHA-256 hex do código normalizado (8 caracteres, sem hífen, maiúsculo).
-- used_at / used_device_id: preenchidos no resgate; o código em claro nunca é persistido.
-- Fora do boot: aplicar só com OK explícito do Leandro.
-- Rollback (só após remover o código):
--   DROP INDEX IF EXISTS ix_patient_link_codes_expires_at;
--   DROP INDEX IF EXISTS ix_patient_link_codes_patient_created;
--   DROP TABLE IF EXISTS patient_link_codes;

CREATE TABLE IF NOT EXISTS patient_link_codes (
    code_hash TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ NULL,
    used_device_id TEXT NULL,
    created_by TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_patient_link_codes_patient_created
    ON patient_link_codes (patient_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_patient_link_codes_expires_at
    ON patient_link_codes (expires_at);
