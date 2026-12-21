-- 021: arquivamento (soft-delete) auditado de cadastros em enrollments.
-- Aditiva e idempotente (ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS).
-- enrollments é do next2u-web; aqui só colunas novas, todas NULL.
-- archived_at: instante do arquivamento; NULL = cadastro ativo.
-- archived_by: identificador do ator autenticado (chave mascarada ou sessão), sem segredo.
-- archive_reason: motivo opcional informado na operação (até 240 caracteres).
-- Índice parcial: listagem ativa filtra archived_at IS NULL.
-- Unicidade de CPF continua na aplicação (cpf_bidx); o índice da 016 não é UNIQUE.
-- Fora do boot: aplicar só com OK explícito do Leandro.
-- Rollback (só após remover o código):
--   DROP INDEX IF EXISTS idx_enrollments_archived_at;
--   ALTER TABLE enrollments DROP COLUMN IF EXISTS archived_at,
--     DROP COLUMN IF EXISTS archived_by, DROP COLUMN IF EXISTS archive_reason;

ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS archived_by TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS archive_reason TEXT;
CREATE INDEX IF NOT EXISTS idx_enrollments_archived_at
    ON enrollments (archived_at) WHERE archived_at IS NULL;
