-- 016: cadastro ampliado do paciente (ACS) + termo de consentimento LGPD.
-- Aditiva e idempotente. enrollments é do next2u-web; aqui só colunas novas, todas NULL.
-- Dados pessoais (cpf, mother_name, birth_date, sex, address, record_number, functional_status)
-- vão cifrados (R8, FIELD_ENCRYPTION_KEY). cpf_bidx = índice cego HMAC do CPF (duplicidade no território).
-- CNS não é guardado (decisão de 16/12/2026: só CPF).
-- Rollback (só após remover o código):
--   DROP TABLE IF EXISTS acs_patient_consents;
--   DROP INDEX IF EXISTS ix_enrollments_territory_cpf_bidx;
--   ALTER TABLE enrollments DROP COLUMN IF EXISTS cpf, DROP COLUMN IF EXISTS cpf_bidx, DROP COLUMN IF EXISTS mother_name,
--     DROP COLUMN IF EXISTS birth_date, DROP COLUMN IF EXISTS sex, DROP COLUMN IF EXISTS address,
--     DROP COLUMN IF EXISTS record_number, DROP COLUMN IF EXISTS functional_status;

ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS cpf TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS cpf_bidx TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS mother_name TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS birth_date TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS sex TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS address TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS record_number TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS functional_status TEXT;
CREATE INDEX IF NOT EXISTS ix_enrollments_territory_cpf_bidx
    ON enrollments (municipality_id, ubs_id, microarea_id, cpf_bidx);

CREATE TABLE IF NOT EXISTS acs_patient_consents (
    consent_id TEXT PRIMARY KEY,           -- CON-... (opaco; também é o nome do objeto no bucket)
    patient_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    collected_by TEXT NOT NULL,            -- actor_ref (hash do sub do ACS que coletou)
    collected_at TIMESTAMPTZ NOT NULL,     -- recebido pelo servidor
    captured_at TIMESTAMPTZ NULL,          -- informado pelo aparelho (foto)
    term_version TEXT NOT NULL,
    purpose TEXT NOT NULL,
    legal_basis TEXT NOT NULL,
    object_bucket TEXT NOT NULL,
    object_path TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE', -- ACTIVE | REVOKED
    revoked_at TIMESTAMPTZ NULL,
    revoked_by TEXT NULL,
    revoke_reason TEXT NULL,               -- cifrado
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_acs_patient_consents_patient
    ON acs_patient_consents (patient_id, collected_at DESC);
CREATE INDEX IF NOT EXISTS ix_acs_patient_consents_territory
    ON acs_patient_consents (municipality_id, ubs_id, microarea_id);
