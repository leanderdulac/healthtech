# WhatsApp (SM Click): lembretes de medicação e avisos de plano de cuidado

Status: **canal pronto no servidor, envio real DESLIGADO (dry-run)**. As 10 pendências
de decisão foram **decididas pela equipe Next2U em 10/12/2026** (seção "Decisões"),
com a responsabilidade assumida pela Next2U no lugar da validação do Rafael.
Envio real só com `WHATSAPP_CARE_PLAN_DRY_RUN=false` depois de os modelos estarem
aprovados na Meta e o SM Click homologado. Os testes usam só dados sintéticos.

Origem do pedido: roadmap `docs/engineering/WHATSAPP_CARE_PLAN_ROADMAP.md` do
next2u-web (PR #72, Rafael) e pedido do Leandro em 07/12/2026 ("construa e integre").
O roadmap marca a frente como PROPOSED / CONCEPTUAL e pede contrato de backend antes
de qualquer endpoint. Este documento é esse contrato. Os textos não fazem conduta
clínica: só lembram o que a equipe registrou e encaminham urgência ao SAMU 192.

## Arquitetura

```
Web (BFF, care_plan:write) ──► Core /api/v1/whatsapp-care ──► SM Click (whatsapp:care_plan)
                                    │  estado oficial: plano, consentimento,
                                    │  agenda, log de envios, relatos, fila
                                    └► fila de revisão ◄── enfermeira da sala de operações
```

- A Web nunca fala com o SM Click e nunca compõe a mensagem. O Core monta o texto
  a partir do conteúdo aprovado.
- Agendamento e geração dos devidos acontecem no servidor, com a Web fechada.
- Modo padrão: **pull**. O SM Click consulta `GET /due` (ex.: a cada 5 min), envia e
  devolve recibo e relato. O modo **push** (o Core chama o SM Click) existe atrás
  de flag, com adaptador e dry-run. A API de disparo do SM Click ainda não foi
  confirmada.

## Chaves e escopos (nenhum herda do outro)

| Chave (Secret Manager → env) | Escopo | Quem usa | Pode |
|---|---|---|---|
| `CARE_PLAN_WRITE_API_KEY` | `care_plan:write` | BFF da Web | cadastrar plano, itens, medicação, seleção, consentimento, agenda; ver prévia, log e fila; resolver item de revisão; retomar envio |
| `SMCLICK_CARE_PLAN_API_KEY` | `whatsapp:care_plan` | SM Click | `GET /due`, `POST /dispatches/{id}/status`, `POST /reports` |
| `SMCLICK_READ_API_KEY` (já existe) | `wearables:read` | SM Click | **nada** neste canal (403). Ver o paciente não autoriza enviar conteúdo |
| admin | todos | operação | `GET /status`, `POST /push/run`, `POST /retention/run` |

`ALLOWED_PATIENT_IDS` continua valendo para as chaves não-admin: o SM Click só
recebe devidos e só reporta envios dos pacientes liberados (hoje os 7 do piloto).

## Modelo de dados (migração 008, aditiva, fora do boot)

`saude_responsiva_secure/migrations/008_whatsapp_care_plan.sql`. Só faz `CREATE TABLE/INDEX
IF NOT EXISTS` e não está em `MIGRATION_NAMES`, então subir o código não cria tabela.
Aplicar só com OK:

```
WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM=yes DATABASE_URL=... python scripts/apply_whatsapp_care_plan_migration.py
```

| Tabela | Conteúdo |
|---|---|
| `wa_care_plans` | espelho do CarePlan oficial (`care_plan_id`, `patient_id`, origem PERSONALIZED / ALERT_AFTER_ACS_VISIT / HOSPITAL_DISCHARGE, status DRAFT/ACTIVE/COMPLETED, `hospitalization_id`, `transition_id`, versão, fuso) |
| `wa_care_plan_items` | item oficial, um dos 8 tipos, `catalog_ref` separado do ID, **texto ao paciente** aprovado (cifrado), versão do conteúdo, evento oficial confirmado (consulta/visita) |
| `wa_care_medications` | orientação conciliada: `official_orientation_ref`, instrução literal (cifrada), "se necessário", origem, conciliado por/em, vigência, ACTIVE/SUSPENDED |
| `wa_care_selections` | paciente selecionado na Web, prioridade POST_DISCHARGE/STANDARD, episódio de alta |
| `wa_care_consents` | opt-in por paciente × canal × destinatário (PACIENTE/CUIDADOR), telefone cifrado + índice cego, escopos CARE_PLAN/MEDICATION, evidência, quem verificou a identidade e como |
| `wa_care_schedules` | horários locais definidos pela equipe (HH:MM), dias, fuso, vigência; ACTIVE/PAUSED/CANCELLED/NEEDS_REVIEW |
| `wa_care_dispatches` | log de envios; `dispatch_key` UNIQUE. Lembrete de medicação: paciente + horário UTC + destinatário (várias medicações no mesmo horário entram numa mensagem). Demais tipos: agenda + horário UTC + destinatário |
| `wa_care_dispatch_events` | recibos do provedor; `provider_event_id` UNIQUE |
| `wa_care_reports` | relatos com códigos fechados, sem texto livre; `identity_verified` sempre falso |
| `wa_care_review_items` | fila da enfermeira; só `care_plan:write` resolve |

Texto ao paciente, instrução do remédio, data/local do evento, nome autorizado e
telefone gravam o envelope `enc1:` da R8 quando `FIELD_ENCRYPTION_KEY` está ativa.
`patient_id` **não fica em claro** em nenhuma tabela do canal: `patient_ref` é o índice
cego `bi1.` (HMAC com `FIELD_BLIND_INDEX_KEY`, contexto `wa_care.patient_id`) usado nas
buscas, e `patient_id_enc` é o envelope `enc1:` usado para devolver o ID à API.
O texto final da mensagem não é gravado; o Core o remonta a partir do conteúdo aprovado.

## Regras do SM Click → onde estão garantidas

| Regra | Implementação |
|---|---|
| Referência de catálogo (ex.: `001.1`) não é ID de ocorrência | todo ID oficial recusa o formato `NNN(.N)*` com 422; `catalog_ref` é campo à parte |
| Permissão de ver ≠ permissão de enviar | envio exige seleção ativa + consentimento GRANTED com o escopo do conteúdo + conteúdo aprovado; chave de leitura do SM Click recebe 403 |
| "Sou o paciente" ou um nome não provam identidade | consentimento exige `identity_verified_by` + `identity_verification_method` registrados pela equipe; relato grava `identity_verified=false` e nunca muda destinatário ou consentimento a favor de quem se declarou |
| Encerrar atendimento no SM Click não resolve alerta | `SESSION_CLOSED` é só registrado (`applied=false`); nenhum item de revisão, plano ou alerta muda |
| Reenvio/falha não cria visita/OS nova; idempotência | uma ocorrência = um `dispatch_id` para sempre (`ON CONFLICT DO NOTHING`); recibo e relato são idempotentes por `provider_event_id`; falha vai para a fila, sem reenvio automático; retomar reusa o MESMO `dispatch_id` e `idempotency_key` |
| Bot/IA não decide encaminhamento | ajuda, dúvida, mal-estar, dificuldade, falta de remédio, pedido humano, número errado, recusa e opt-out viram item de revisão; o SM Click não resolve (403) |
| Alertas e escores determinísticos | o módulo não calcula escore nem alerta; elegibilidade é regra fixa e sem modelo |

Regras do roadmap que também entraram:

- Rascunho não gera lembrete; plano concluído, item concluído e seleção encerrada cancelam o que estava na fila.
- Medicação: sem instrução literal, sem conciliação, "se necessário", sem início de vigência ou fora dela → não agenda (422, com os motivos).
- Mudança da instrução → agendas da medicação ficam `NEEDS_REVIEW` e a fila é cancelada. Suspensão → agendas canceladas. Suspender a mensagem não orienta suspender o remédio.
- Mesma `official_orientation_ref` em dois planos com agenda ativa → 409 (a equipe revisa; o bot não prioriza instrução).
- Consulta e visita só viram lembrete com `official_event_id` + confirmação + data/local. Necessidade de agendar não é consulta marcada.
- **Fonte oficial = Central Operacional (migração 015, 11/12/2026).** `POST /api/v1/care-plans/{id}/items/{item}/appointment`
  (`central:write`, BFF auditado) com `command` = `CONFIRM` | `RESCHEDULE` | `CANCEL`:
  - CONFIRM grava `official_event_id` (protocolo ou `central-apt-<hex>`), `event_confirmed_at`, `event_scheduled_at` (data/hora exata,
    informada em -03:00), local cifrado, `event_state=CONFIRMED`, `event_revision`; aprova o texto padrão "Consulta na UBS" /
    "Visita domiciliar da UBS" se o item não tiver texto aprovado; cria a agenda do item só no dia anterior e no dia da consulta,
    com `valid_until` = horário da consulta. Paciente sem seleção/consentimento: a consulta fica registrada e a resposta traz `blocked_reasons`.
  - RESCHEDULE (exige `expected_revision`) cancela a agenda e os lembretes PENDING/CLAIMED anteriores e cria agenda NOVA (chaves de envio novas, sem duplicar).
  - CANCEL marca `event_state=CANCELLED`, zera a confirmação e cancela agenda e lembretes, sem concluir o item.
  - Travas: consulta cancelada ou já ocorrida não gera lembrete; nenhuma ocorrência depois de `valid_until`; no `PUT .../items/{id}`,
    mudar `official_event_id`, `event_when_text` ou `event_scheduled_at` cancela os lembretes já gerados.
- Cada envio é revalidado no momento da entrega: seleção, plano, item/medicação, vigência, consentimento e escopo.
- Expirou a reserva do SM Click sem recibo → `UNCERTAIN` + item de revisão. Não há reenvio cego.
- Pós-alta tem prioridade na fila (`POST_DISCHARGE` antes de `STANDARD`).

## Contrato para o SM Click

Base: `https://<core>/api/v1/whatsapp-care`, header `X-API-Key: <SMCLICK_CARE_PLAN_API_KEY>`.

### 1. Buscar devidos: `GET /due?limit=50&claim=true`

Gera os devidos de forma idempotente (antecedência de 15 min, tolerância de 60 min),
revalida e reserva cada item por 10 min. Responde 503 se o canal estiver desligado,
os textos não estiverem aprovados ou o modo não for pull.

```json
{
  "ok": true,
  "dry_run": false,
  "template_version": "wa-care-v1-2026-12-10",
  "items": [
    {
      "dispatch_id": "wad_…",
      "idempotency_key": "wa1.<sha256>",
      "claim_token": "…",
      "dry_run": false,
      "lease_until": "2026-12-09T15:10:00.000Z",
      "patient_id": "PAT-…",
      "priority": "POST_DISCHARGE",
      "message_kind": "MEDICATION_DOSE",
      "scheduled_for": "2026-12-09T15:00:00.000Z",
      "recipient": {"consent_id": "cons_…", "role": "PATIENT", "phone_e164": "+55…"},
      "message_text": "Next2U: lembrete do horário registrado pela sua equipe: … Emergência: ligue 192 (SAMU) ou vá ao pronto-socorro. Para não receber mais, responda SAIR.",
      "meta_template": {"name": "next2u_medication_dose_patient_v1", "language": "pt_BR", "category": "UTILITY",
                        "variables": {"conteudo": "…"}},
      "reply_options": [{"code": "DONE", "label": "Já segui"}, {"code": "DOUBT", "label": "Tenho dúvida"}],
      "template_version": "wa-care-v1-2026-12-10",
      "content_version": "med:MED-…:v1"
    }
  ]
}
```

O SM Click deve usar `idempotency_key` como chave externa do disparo. Se receber o
mesmo item de novo, não envia outra vez. Envie `message_text` como está (ou o modelo
`meta_template` com as variáveis dadas): o Core já aplicou o conteúdo aprovado.

O primeiro item de cada consentimento é sempre `message_kind: "WELCOME"` (apresentação).
Nenhum lembrete clínico daquele destinatário sai antes de a apresentação ter recibo
`SENT`/`DELIVERED`/`READ` (ou `DRY_RUN` em homologação).

**Dry-run** (`WHATSAPP_CARE_PLAN_DRY_RUN=true`, padrão): `/due` monta a mensagem, marca o
envio como `DRY_RUN` (terminal), devolve `dry_run: true`, `claim_token: null` e o telefone
**mascarado**. Item dry-run não deve ser enviado.

### 2. Recibo: `POST /dispatches/{dispatch_id}/status`

```json
{"status": "SENT|DELIVERED|READ|FAILED|SESSION_CLOSED", "provider_event_id": "id-único-do-evento",
 "occurred_at": "…", "provider_message_id": "…", "error_code": "…"}
```

O status nunca volta atrás (DELIVERED depois SENT fica DELIVERED). Repetir o
`provider_event_id` devolve `duplicate: true`. `FAILED` abre item de revisão.

### 3. Relato: `POST /reports`

```json
{"dispatch_id": "wad_…", "provider_event_id": "id-único", "report_code": "DONE",
 "keyword": "SAIR", "declared_respondent_role": "PATIENT|CAREGIVER|UNKNOWN", "occurred_at": "…"}
```

`keyword` é opcional e serve só para opt-out: se o paciente digitar SAIR, PARAR, STOP,
CANCELAR ou DESCADASTRAR (maiúsculas, minúsculas ou acentos tanto faz), mande a palavra
em `keyword`; o Core trata como `OPT_OUT` mesmo sem `report_code`. A palavra não é gravada.

| Código | Efeito no Core |
|---|---|
| `DONE`, `NOT_DONE`, `DONT_KNOW` | só registra. Não conclui item, plano, visita ou transição |
| `NEED_HELP`, `DOUBT`, `ACCESS_DIFFICULTY`, `OUT_OF_MEDICATION`, `OTHER` | item de revisão; a rotina segue |
| `UNWELL`, `HUMAN_REQUESTED` | item de revisão + rotina **pausada** até a enfermeira retomar |
| `WRONG_NUMBER`, `REFUSED` | canal **suspenso**; exige novo consentimento |
| `OPT_OUT` | consentimento **revogado** |

A resposta traz `decision` (`RECORDED` ou `HUMAN_REVIEW`), `urgent` (mal-estar ou pedido
de humano) e `suggested_reply_text`, o texto curto aprovado que o SM Click deve responder
(ex.: urgência → "se for uma emergência, ligue agora para o SAMU (192) ou vá ao
pronto-socorro mais próximo…"). Silêncio não é adesão, recusa ou confirmação. O SM Click
não faz triagem nem dá orientação clínica.

## Contrato para a Web (BFF, `care_plan:write`)

| Método e rota | Uso |
|---|---|
| `PUT /plans/{care_plan_id}` | espelha o plano oficial (versão monotônica; Patient 1:N CarePlan) |
| `PUT /plans/{id}/items/{care_plan_item_id}` | item + texto ao paciente + `content_approved_by` (a aprovação vale para o texto enviado nesta chamada) |
| `PUT /plans/{id}/medications/{medication_entry_id}` | orientação conciliada |
| `POST /selections`, `POST /selections/{id}/end` | selecionar/encerrar o paciente no canal (prioridade pós-alta exige episódio) |
| `POST /consents`, `POST /consents/{id}/revoke` | opt-in explícito por destinatário |
| `POST /schedules`, `POST /schedules/{id}/pause|resume|cancel` | horários definidos pela equipe |
| `GET /patients/{id}/preview` | prévia individual: texto por destinatário, motivos de bloqueio, telefone mascarado |
| `GET /patients/{id}/dispatches` | programado, reservado, enviado, entregue, lido, falha, incerto, cancelado |
| `GET /review-items?status=OPEN` | fila da enfermeira; itens `urgent: true` vêm primeiro |
| `POST /review-items/{id}/resolve` | `{resolved_by, resolution_code, resume_routine}` |
| `POST /dispatches/{id}/requeue` | decisão humana de tentar o mesmo envio (dentro da tolerância) |

## Flags (todas desligadas ou conservadoras por padrão)

| Env | Padrão | Efeito |
|---|---|---|
| `WHATSAPP_CARE_PLAN_ENABLED` | `false` | `/due` e push respondem 503 |
| `WHATSAPP_CARE_PLAN_TEMPLATES_APPROVED_VERSION` | vazio | precisa ser igual a `wa-care-v1-2026-12-10` para liberar |
| `WHATSAPP_CARE_PLAN_MODE` | `pull` | `push` liga `POST /push/run` e desliga `/due` |
| `WHATSAPP_CARE_PLAN_DRY_RUN` | `true` | **interruptor do envio real.** Vale para pull e push: o envio fica `DRY_RUN`, o telefone sai mascarado e o provedor não é chamado. Envio real = `false` |
| `WHATSAPP_CARE_PLAN_WINDOW_START` / `_END` | `08:00` / `20:00` | horários fora da janela são recusados na agenda e ignorados na geração dos devidos |
| `WHATSAPP_CARE_PLAN_MAX_PER_PATIENT_DAY` | `6` | limite de lembretes/dia |
| `WHATSAPP_CARE_PLAN_LOOKAHEAD_MINUTES` / `_GRACE_MINUTES` / `_CLAIM_LEASE_MINUTES` | 15 / 60 / 10 | antecedência, tolerância e reserva |
| `SMCLICK_PUSH_URL` / `SMCLICK_PUSH_TOKEN` | vazio | só no push real; a URL tem de ser https |

Fusos aceitos: IANA brasileiros com offset fixo (o Brasil não tem horário de verão
desde 2019), sem depender de tzdata na imagem.

## Ativação (10/12/2026)

1. Decisões abaixo registradas; merge do PR #47 com OK do Leandro.
2. Backup on-demand do Cloud SQL e migração 008 aplicada (aditiva) por job com confirmação.
3. Segredos `next2u-care-plan-write-key` e `next2u-smclick-care-plan-key` criados no Secret
   Manager e ligados ao Cloud Run como `CARE_PLAN_WRITE_API_KEY` / `SMCLICK_CARE_PLAN_API_KEY`.
   A chave do SM Click só vai por canal seguro (nunca WhatsApp ou e-mail).
4. Revisão nova com `WHATSAPP_CARE_PLAN_ENABLED=true`, versão de textos `wa-care-v1-2026-12-10`,
   modo `pull` e **`WHATSAPP_CARE_PLAN_DRY_RUN=true`**. Homologação com paciente fictício.
5. Falta (fora do Core): o SM Click submeter os modelos `next2u_*_v1` à Meta (categoria
   UTILITY, pt_BR), implementar o pull a cada 5 min, mapear botões → `report_code`, mandar
   SAIR/PARAR em `keyword` e responder com `suggested_reply_text`.
6. Envio real: depois da aprovação dos modelos na Meta e de um teste com telefone da
   própria equipe, trocar só `WHATSAPP_CARE_PLAN_DRY_RUN=false` (com `--update-env-vars`).
   Começar com um paciente pós-alta selecionado e consentido, depois ampliar.

## Decisões (decididas pela equipe Next2U em 10/12/2026)

Antes eram "pendências de decisão (Rafael)". A Next2U assumiu a responsabilidade e decidiu
pelo caminho mais conservador, alinhado à ANS e à LGPD.

1. **Textos.** Versão `wa-care-v1-2026-12-10`. Mensagens curtas, não diagnósticas, sem
   conduta clínica, sempre com o prefixo "Next2U:" e o rodapé fixo "Emergência: ligue 192
   (SAMU) ou vá ao pronto-socorro. Para não receber mais, responda SAIR." O texto ao paciente
   cadastrado pela equipe tem no máximo 300 caracteres (instrução do remédio: 200) e não pode
   ter link ou endereço de site (antiphishing). O Core só repete o que a equipe registrou.
2. **Modelos da Meta.** Um modelo UTILITY por tipo de mensagem × destinatário, em pt_BR,
   chamado `next2u_<tipo>_<destinatário>_v1` (ex.: `next2u_medication_dose_patient_v1`),
   com as variáveis `nome`, `conteudo` e `quando`. Cada item devolve `meta_template`. Nada
   sai de verdade antes da aprovação dos modelos na Meta.
3. **Janela e cadência.** 08:00–20:00 no fuso do paciente, até 6 lembretes por dia,
   antecedência de 15 min, tolerância de 60 min. A janela vale na agenda e de novo na
   geração dos devidos.
4. **Medicação.** Só a enfermeira ou o médico responsável cadastra e concilia
   (`reconciled_by` = ID do profissional). Nunca o ACS, o bot ou o SM Click. O Core não
   extrai posologia de texto livre; sem conciliação não há lembrete.
5. **Opt-in e identidade.** Opt-in explícito por paciente × canal × destinatário, com
   evidência e verificação de identidade registradas pela equipe (base legal: LGPD art. 11,
   II, "f" — tutela da saúde — mais o consentimento específico para o canal). Cuidador só
   com nome autorizado. Opt-out a qualquer momento por SAIR (também PARAR, STOP, CANCELAR,
   DESCADASTRAR): consentimento revogado na hora e resposta de confirmação.
6. **Primeiro contato.** Mensagem de apresentação (`WELCOME`) obrigatória por consentimento
   antes de qualquer conteúdo clínico. Se a apresentação falhar, nada clínico sai até a
   enfermeira resolver o item de revisão.
7. **Urgência.** Mal-estar ou pedido de humano: rotina pausada, item de revisão marcado
   `urgent` (primeiro da fila) e resposta fixa encaminhando ao SAMU 192 ou ao pronto-socorro.
   O bot não faz triagem nem orienta conduta.
8. **Telas da Web.** As telas (next2u-web PR #82) são especificação, não pré-requisito da
   ativação. Até a Web existir, a sala de operações usa a API do Core com a chave
   `care_plan:write`. O PR #82 segue sem merge.
9. **Pseudonimização (R8).** `patient_id` não fica em claro: `patient_ref` = índice cego
   `bi1.` e `patient_id_enc` = envelope `enc1:` em todas as tabelas do canal.
10. **Retenção mínima.** O texto da mensagem não é gravado. Log de envios, recibos, relatos
   e itens de revisão resolvidos: 90 dias. Consentimento revogado ou suspenso: telefone e
   nome apagados após 30 dias; o registro do consentimento (quem, quando, evidência,
   revogação) fica como prova enquanto o plano existir. Rotina: `POST /retention/run`
   (admin; sem `apply=true` só conta). Ainda sem agendador automático.

## Testes

`tests/test_whatsapp_care_plan.py`: 39 casos com dados sintéticos. Rodam em SQLite
por padrão e em Postgres real com `WA_CARE_TEST_POSTGRES_URL`. O push usa
`httpx.MockTransport`; nenhuma rede real é chamada.
