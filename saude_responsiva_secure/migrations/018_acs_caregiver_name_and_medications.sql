-- 018: nome do cuidador/responsável e medicamentos do cadastro do ACS (Onda 1).
-- Aditiva e idempotente (ADD COLUMN IF NOT EXISTS). enrollments é do next2u-web; aqui só colunas novas, NULL.
-- caregiver_name: texto cifrado (R8, FIELD_ENCRYPTION_KEY; aad enrollment.caregiver_name).
-- medications: JSON [{"name": ..., "dosage": ...}] cifrado como um único texto
--   (aad enrollment.medications). NULL = nunca informado; '[]' = lista vazia informada.
-- Não depende da 016/017 (só adiciona colunas). Fora do boot: aplicar só com OK explícito do Leandro.
-- Rollback (só após remover o código):
--   ALTER TABLE enrollments DROP COLUMN IF EXISTS caregiver_name, DROP COLUMN IF EXISTS medications;

ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS caregiver_name TEXT;
ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS medications TEXT;
