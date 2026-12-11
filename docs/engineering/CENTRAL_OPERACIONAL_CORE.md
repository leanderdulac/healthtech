# Central Operacional no Core — alertas, planos de cuidado e transições (010)

Leitura para a Web (BFF) com a mesma semântica de `GET /api/v1/visits`: escopo `wearables:read`,
território obrigatório (município → UBS → microárea em pares por índice) aplicado antes de
LIMIT/OFFSET, 422 sem território, 503 sem banco (sem vazar SQL/URL).

| Rota | Fonte | Observações |
|---|---|---|
| `GET /api/v1/alerts` | `ops_alerts` (010) | filtros `status`, `alert_id`; SLA de decisão da Enfermeira = recebimento + 2 h |
| `GET /api/v1/care-plans` | `wa_care_plans` + `wa_care_plan_items` (008, WHATSAPP_CARE_PLAN) | território pelo cadastro (`enrollments`) via `patient_ref` (índice cego); texto ao paciente (cifrado) nunca sai |
| `GET /api/v1/care-transitions` | episódio = `acs_hospitalizations` (011, app do ACS) + estado da transição em `ops_care_transitions` (010) | sem tabela de internação própria; alta sem estado gravado → transição derivada (1º contato = alta + 48 h, destino = UBS, plano via `wa_care_plans.hospitalization_id`); reinternação = alta anterior do paciente ≤ 30 dias; só o `hospital_label` sai do JSON cifrado da admissão |

Rastreabilidade: cada linha guarda `source` (ALERT_MATRIX, RISK_ENGINE, ACS_APP, WEB, DEMO_SEED),
`source_ref`, `created_by` e `seed_tag`; cada escrita grava `ops_record_events` (só códigos). A API
devolve `events` (timeline) e `demo_seed` por item.

Motor de alertas: `central_store.alert_from_matrix()` converte o resultado da matriz de 158 regras
(nome e gravidade do catálogo do motor: leve=1, moderado=2, crítico=3) em `record_alert()`,
idempotente por `(source, source_ref)`. **Ainda não ligado ao ingest** (caminho crítico): ligar exige
decisão sobre quais severidades viram alerta da Central.

Migração: `CENTRAL_OPS_MIGRATION_CONFIRM=yes python scripts/apply_central_operacional_migration.py`
(aditiva, idempotente, fora do boot; backup on-demand antes).

Escrita da transição: `central_store.record_transition(hospitalization_id, ...)` (só para episódio com alta em
`acs_hospitalizations`); internação/alta continuam exclusivas da API do ACS (011).
