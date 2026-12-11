-- 013_acs_invite_identities.sql — acesso garantido no 1º login do tablet (11/12/2026).
-- Quem foi convidado por e-mail (acs_invites) e entra por OUTRA conta Auth0 com o MESMO e-mail VERIFICADO
-- (ex.: botão Google em vez da senha do convite) fica vinculado ao convite aqui. Aditiva e idempotente.
-- Sem dado de paciente; o sub do Auth0 fica cifrado (aad acs_invite.auth0_user_id) e em hash (actor_ref).
-- Rollback (só com o código anterior no ar): DROP TABLE IF EXISTS acs_invite_identities;
CREATE TABLE IF NOT EXISTS acs_invite_identities (
    invite_id TEXT NOT NULL REFERENCES acs_invites (invite_id),
    actor_ref TEXT NOT NULL,              -- hash do sub do Auth0 (mesmo de acs_assignments)
    auth0_user_id TEXT NOT NULL,          -- cifrado (aad acs_invite.auth0_user_id)
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (invite_id, actor_ref)
);
CREATE INDEX IF NOT EXISTS ix_acs_invite_identities_actor ON acs_invite_identities (actor_ref);
