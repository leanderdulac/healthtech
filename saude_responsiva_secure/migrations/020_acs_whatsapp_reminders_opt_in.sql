-- 020: aceite explícito de lembretes WhatsApp no cadastro ACS.
-- Aditiva e idempotente (ADD COLUMN IF NOT EXISTS). enrollments é do next2u-web; aqui só coluna nova, NULL.
-- whatsapp_reminders_opt_in: JSON cifrado (R8, FIELD_ENCRYPTION_KEY; aad enrollment.whatsapp_reminders_opt_in).
--   {"granted": bool, "recipient_role": "PATIENT"|"CAREGIVER"|"BOTH", "evidence": "..."}
--   NULL = nunca informado. Sem telefone em claro nesta coluna.
-- Não depende da 018/019 (só adiciona coluna). Fora do boot: aplicar só com OK explícito do Leandro.
-- Rollback (só após remover o código):
--   ALTER TABLE enrollments DROP COLUMN IF EXISTS whatsapp_reminders_opt_in;

ALTER TABLE enrollments ADD COLUMN IF NOT EXISTS whatsapp_reminders_opt_in TEXT;
