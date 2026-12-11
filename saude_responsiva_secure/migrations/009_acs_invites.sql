-- 009_acs_invites.sql — convites de ACS/enfermeira (cadastro por indicação). DRAFT.
-- Atrás de ACS_INVITES_ENABLED (desligada por padrão). Aditiva e idempotente.
-- NÃO aplicar em produção sem o OK do Leandro. Depende da 007 (acs_assignments/acs_audit_events).
-- Dados pessoais mínimos: e-mail e nome da profissional (cifrados quando FIELD_ENCRYPTION_KEY existe),
-- nenhum dado de paciente. O link de uso único NUNCA é gravado.
-- Rollback (só após remover o código ou com a flag desligada):
--   DROP TABLE IF EXISTS acs_invites;

CREATE TABLE IF NOT EXISTS acs_invites (
    invite_id TEXT PRIMARY KEY,
    email_ref TEXT NOT NULL,              -- índice cego (HMAC) do e-mail normalizado
    email TEXT NOT NULL,                  -- cifrado (aad acs_invite.email)
    display_name TEXT NOT NULL,           -- cifrado (aad acs_invite.display_name)
    auth0_user_id TEXT,                   -- cifrado (aad acs_invite.auth0_user_id)
    actor_ref TEXT,                       -- hash do sub do Auth0 (mesmo de acs_assignments)
    territories TEXT NOT NULL,            -- JSON [{municipality_id, ubs_id, microarea_id}] (sem PHI)
    status TEXT NOT NULL,                 -- PENDING | ACCEPTED | REVOKED (EXPIRED é calculado)
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    link_count INTEGER NOT NULL DEFAULT 0,
    last_link_at TIMESTAMPTZ,
    created_by TEXT NOT NULL,             -- rótulo mascarado do admin (sessão do painel ou chave)
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Um convite em aberto por e-mail (revogados não contam).
CREATE UNIQUE INDEX IF NOT EXISTS ux_acs_invites_email_open ON acs_invites (email_ref) WHERE status <> 'REVOKED';
CREATE INDEX IF NOT EXISTS ix_acs_invites_actor ON acs_invites (actor_ref, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_acs_invites_created ON acs_invites (created_at DESC);
