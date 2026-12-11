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
(nome do catálogo do motor; nível = maior entre a gravidade do catálogo e a final da leitura: leve=1,
moderado=2, crítico=3) em payload de alerta.

### Matriz → Central no ingest dos relógios (ligado em 11/12/2026)

`POST /api/v1/wearables/ingest` e `/batch-ingest` (API secure) chamam
`central_store.ingest_matrix_result()` **depois** de a leitura ser aceita (`ingest_status=accepted`;
duplicata não passa). Qualquer falha vira só log (`central_matrix falhou`) e a leitura segue aceita;
no Postgres a escrita tem `lock_timeout` 2 s e `statement_timeout` 3 s e é serializada por
paciente + regra (`pg_advisory_xact_lock`). Desligar sem mudar código: `CENTRAL_MATRIX_ALERTS=off`.

Política aprovada pelo Leandro (`central_store.matrix_decision`):

| Saída da matriz | Resultado |
|---|---|
| `critico` | alerta **nível 3** na hora (visita no mesmo dia) |
| `moderado` | alerta **nível 2** (48 h); se o filtro de falso positivo da matriz marcou a leitura (`is_false_positive` ou `decision=suppressed_*`) → só histórico |
| `leve` | só histórico; na **3ª ocorrência da mesma regra em 7 dias** (mesmo paciente, ainda não consumida por alerta) → alerta **nível 1** (7 dias), com as ocorrências anteriores na timeline |
| `none` | nada |

- Só abre alerta quando uma **regra da matriz dispara** (`primary_rule_id` presente em `rule_hits`).
  Predição do modelo, escore, doença ou fluxo de cuidado sozinhos nunca abrem.
- **Dedupe**: no máximo um alerta aberto (`status <> CLOSED`, `source=ALERT_MATRIX`) por paciente + regra.
  Ocorrência nova entra na timeline (`ALERT_MATRIX_REPEAT`); se a gravidade subir, o nível sobe
  (`ALERT_LEVEL_RAISED`, `received_at` e SLA de 2 h recontados da escalada). Nunca desce sozinho.
- Prazos por nível (3 = mesmo dia, 2 = 48 h, 1 = 7 dias) seguem calculados pela Web a partir de
  `received_at`; decisão da Enfermeira = recebimento + 2 h.
- Leitura suprimida pela própria matriz (falso positivo, pulseira fora do pulso, amostra repetida) fica
  no histórico como `HISTORY_FALSE_POSITIVE`, qualquer que seja a gravidade das regras que dispararam.
- Paciente sem município/UBS/microárea no cadastro (`enrollments`): sem alerta, ocorrência
  `NO_TERRITORY` no histórico.
- Histórico: `ops_matrix_occurrences` (migração **012**, só códigos), idempotente por
  (paciente, regra, `reading_ref`).

Migração: `CENTRAL_OPS_MIGRATION_CONFIRM=yes python scripts/apply_central_operacional_migration.py`
(aplica 010 e 012; aditiva, idempotente, fora do boot; backup on-demand antes).

Escrita da transição: `central_store.record_transition(hospitalization_id, ...)` (só para episódio com alta em
`acs_hospitalizations`); internação/alta continuam exclusivas da API do ACS (011).
