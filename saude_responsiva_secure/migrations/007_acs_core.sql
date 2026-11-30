-- 007_acs_core.sql — API do ACS (DRAFT, atrás de ACS_API_ENABLED)
-- Aditiva e idempotente. NÃO aplicar antes do OK do Leandro e da revisão do
-- dono do schema de `enrollments` (next2u-web / Rafael).
-- Rollback (só após remover o código):
--   DROP TABLE IF EXISTS acs_device_installations, acs_visits, acs_idempotency, acs_audit_events, acs_assignments;
--   ALTER TABLE enrollments DROP COLUMN IF EXISTS microarea_id, DROP COLUMN IF EXISTS registry_version;

ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS microarea_id TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS registry_version INTEGER NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS ix_enrollments_territory_microarea
    ON enrollments (municipality_id, ubs_id, microarea_id, updated_at DESC, patient_id);

CREATE TABLE IF NOT EXISTS acs_assignments (
    actor_ref TEXT NOT NULL,              -- hash do sub do Auth0 (nunca o sub cru)
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,                 -- ≡ health_unit_id (PATIENT_TERRITORY_AUTHZ_P0)
    microarea_id TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (actor_ref, municipality_id, ubs_id, microarea_id)
);

CREATE TABLE IF NOT EXISTS acs_idempotency (
    actor_ref TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,    -- sha256 do comando (sem conteúdo)
    status_code INTEGER NOT NULL,
    response TEXT NOT NULL,               -- resposta cifrada (R8) quando a chave existe
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (actor_ref, idem_key)
);
CREATE INDEX IF NOT EXISTS ix_acs_idempotency_created ON acs_idempotency (created_at);

CREATE TABLE IF NOT EXISTS acs_audit_events (
    event_id TEXT PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor_ref TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_ref TEXT,                    -- hash do recurso
    outcome TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_acs_audit_actor_time ON acs_audit_events (actor_ref, occurred_at DESC);

CREATE TABLE IF NOT EXISTS acs_visits (
    visit_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    scheduled_for DATE NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    outcome TEXT,
    report TEXT,                          -- JSON cifrado (aad acs_visit.report)
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_acs_visits_territory_date
    ON acs_visits (municipality_id, ubs_id, microarea_id, scheduled_for, visit_id);
CREATE INDEX IF NOT EXISTS ix_acs_visits_patient ON acs_visits (patient_id);

CREATE TABLE IF NOT EXISTS acs_device_installations (
    installation_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    device_ref TEXT NOT NULL,             -- hash do device_id
    device_id TEXT NOT NULL,              -- cifrado (aad acs_installation.device_id)
    visit_id TEXT,
    municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL,
    microarea_id TEXT NOT NULL,
    installed_at TIMESTAMPTZ NOT NULL,
    installed_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_acs_installations_patient ON acs_device_installations (patient_id);
