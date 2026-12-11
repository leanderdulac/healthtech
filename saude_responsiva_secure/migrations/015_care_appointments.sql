-- 015_care_appointments.sql
-- Cloud SQL: healthtech-pg (project healthtech-gcp-2026)
--
-- Central Operacional como fonte oficial das consultas (UBS_APPOINTMENT) e visitas (ACS_VISIT) do plano de
-- cuidado: confirmar, remarcar e cancelar pela Web (BFF auditado). Colunas novas em wa_care_plan_items (008):
--   event_scheduled_at  data/hora exata da consulta (UTC; a Web informa em America/Sao_Paulo, -03:00);
--   event_location_enc  local da consulta CIFRADO (enc1:, FIELD_ENCRYPTION_KEY);
--   event_state         CONFIRMED | RESCHEDULED | CANCELLED (NULL = sem consulta registrada pela Central);
--   event_revision      contador de confirmações/remarcações/cancelamentos (concorrência otimista);
--   event_recorded_by   actor_ref (web:<professional_id>) de quem registrou a última mudança.
-- ADITIVA e idempotente: só ADD COLUMN IF NOT EXISTS. Não altera nem apaga dado existente; revisões antigas
-- do Core ignoram as colunas novas.
--
-- FORA do boot. Aplicar só com backup on-demand do Cloud SQL feito antes:
--   CARE_APPOINTMENTS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
--   python scripts/apply_care_appointments_migration.py
--
-- Rollback (só depois de voltar o Core para uma revisão sem a 015; perde o estado das consultas):
--   ALTER TABLE wa_care_plan_items DROP COLUMN IF EXISTS event_scheduled_at, DROP COLUMN IF EXISTS event_location_enc,
--     DROP COLUMN IF EXISTS event_state, DROP COLUMN IF EXISTS event_revision, DROP COLUMN IF EXISTS event_recorded_by;

ALTER TABLE wa_care_plan_items ADD COLUMN IF NOT EXISTS event_scheduled_at TIMESTAMPTZ;
ALTER TABLE wa_care_plan_items ADD COLUMN IF NOT EXISTS event_location_enc TEXT;
ALTER TABLE wa_care_plan_items ADD COLUMN IF NOT EXISTS event_state TEXT CHECK (event_state IS NULL OR event_state IN ('CONFIRMED', 'RESCHEDULED', 'CANCELLED'));
ALTER TABLE wa_care_plan_items ADD COLUMN IF NOT EXISTS event_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE wa_care_plan_items ADD COLUMN IF NOT EXISTS event_recorded_by TEXT;
