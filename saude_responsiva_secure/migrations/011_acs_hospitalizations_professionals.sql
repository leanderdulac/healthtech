-- 011_acs_hospitalizations_professionals.sql — internação/alta e vínculo informativo de
-- profissionais registrados pelo tablet do ACS. Aditiva e idempotente. Depende da 007
-- (enrollments.microarea_id, acs_idempotency, acs_audit_events).
-- O número 010 fica reservado para a frente paralela (alertas, planos de cuidado, transições).
-- Cada migração do Core é aplicada por script próprio (sem runner versionado), então a lacuna é aceita.
-- Dados: textos clínicos e pessoais cifrados (R8) quando FIELD_ENCRYPTION_KEY existe.
-- acs_team_professionals NÃO concede login, papel, capability nem lotação: é cadastro informativo da equipe.
-- Rollback (só após remover o código):
--   DROP TABLE IF EXISTS acs_team_professionals, acs_hospitalizations;

CREATE TABLE IF NOT EXISTS acs_hospitalizations (
    hospitalization_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('HOSPITALIZED', 'DISCHARGED')),
    admitted_at TIMESTAMPTZ NOT NULL,
    discharged_at TIMESTAMPTZ,
    admission TEXT NOT NULL,              -- JSON cifrado (aad acs_hospitalization.admission)
    discharge TEXT,                       -- JSON cifrado (aad acs_hospitalization.discharge)
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,             -- actor_ref (hash do sub)
    discharged_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- No máximo um episódio em aberto por paciente.
CREATE UNIQUE INDEX IF NOT EXISTS ux_acs_hospitalizations_open
    ON acs_hospitalizations (patient_id) WHERE status = 'HOSPITALIZED';
CREATE INDEX IF NOT EXISTS ix_acs_hospitalizations_territory
    ON acs_hospitalizations (municipality_id, ubs_id, microarea_id, admitted_at DESC, hospitalization_id);
CREATE INDEX IF NOT EXISTS ix_acs_hospitalizations_patient ON acs_hospitalizations (patient_id, admitted_at DESC);

CREATE TABLE IF NOT EXISTS acs_team_professionals (
    professional_id TEXT PRIMARY KEY,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,                 -- escopo: UBS da lotação do ACS
    cpf_ref TEXT NOT NULL,                -- índice cego (HMAC) do CPF, só para deduplicar
    personal TEXT NOT NULL,               -- JSON cifrado {display_name, cpf, mother_name, phone} (aad acs_professional.personal)
    role TEXT NOT NULL,                   -- categoria informada (não é papel de acesso)
    employment TEXT NOT NULL,
    cnes TEXT NOT NULL,
    ine TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_acs_team_professionals_cpf
    ON acs_team_professionals (municipality_id, ubs_id, cpf_ref);
CREATE INDEX IF NOT EXISTS ix_acs_team_professionals_unit
    ON acs_team_professionals (municipality_id, ubs_id, updated_at DESC, professional_id);
