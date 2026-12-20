-- 019: avaliação oficial de risco de internação e elegibilidade (Onda 2, regra next2u-hospitalization-risk-v1).
-- Aditiva e idempotente. Separada da 018 para cada onda poder ser revertida sozinha.
-- Histórico preservado: uma linha por avaliação (nunca sobrescreve a anterior); a vigente é a mais recente do paciente.
-- risk_input (fatos clínicos informados pelo ACS) e assessment (resultado oficial calculado no Core) vão cifrados
--   (R8, FIELD_ENCRYPTION_KEY; aad acs_patient_risk.risk_input:<assessment_id> / acs_patient_risk.assessment:<assessment_id>).
-- Chave de deduplicação: patient_id + registry_version + risk_rule_version (uma avaliação oficial por versão do cadastro e da regra).
-- Fora do boot: aplicar só com OK explícito do Leandro.
-- Rollback (só após remover o código): DROP TABLE IF EXISTS acs_patient_risk_assessments;

CREATE TABLE IF NOT EXISTS acs_patient_risk_assessments (
    assessment_id TEXT PRIMARY KEY,          -- RSK-... (opaco)
    patient_id TEXT NOT NULL,
    registry_version INTEGER NOT NULL,       -- versão do cadastro avaliada
    risk_rule_version TEXT NOT NULL,
    risk_input TEXT NOT NULL,                -- JSON cifrado dos fatos normalizados
    assessment TEXT NOT NULL,                -- JSON cifrado do resultado oficial
    facts_source TEXT NOT NULL,              -- ACS_TABLET
    evaluated_by TEXT NOT NULL,              -- actor_ref (hash) de quem enviou os fatos
    evaluated_at TIMESTAMPTZ NOT NULL,       -- gerado pelo servidor
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (patient_id, registry_version, risk_rule_version)
);
CREATE INDEX IF NOT EXISTS ix_acs_patient_risk_patient
    ON acs_patient_risk_assessments (patient_id, evaluated_at DESC);
