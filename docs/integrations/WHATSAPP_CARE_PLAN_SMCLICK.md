# WhatsApp (SM Click): lembretes de medicação e avisos de plano de cuidado

Status: **PROPOSTO, desligado**. Código no branch `feat/whatsapp-care-plan`, PR em rascunho.
Não há deploy, a migração 007 não foi aplicada, nenhuma credencial foi criada e
nenhuma mensagem real foi enviada. Os testes usam só dados sintéticos.

Origem do pedido: roadmap `docs/engineering/WHATSAPP_CARE_PLAN_ROADMAP.md` do
next2u-web (PR #72, Rafael) e pedido do Leandro em 07/12/2026 ("construa e integre").
O roadmap marca a frente como PROPOSED / CONCEPTUAL e pede contrato de backend antes
de qualquer endpoint. Este PR é essa proposta de contrato, implementada atrás de
flag para o Rafael validar. Nada aqui vale como aprovação clínica.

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
| admin | todos | operação | `GET /status`, `POST /push/run` |

`ALLOWED_PATIENT_IDS` continua valendo para as chaves não-admin: o SM Click só
recebe devidos e só reporta envios dos pacientes liberados (hoje os 7 do piloto).

## Modelo de dados (migração 007, aditiva, fora do boot)

`saude_responsiva_secure/migrations/007_whatsapp_care_plan.sql`. Só faz `CREATE TABLE/INDEX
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
| `wa_care_dispatches` | log de envios; `dispatch_key` UNIQUE = agenda + horário UTC + destinatário |
| `wa_care_dispatch_events` | recibos do provedor; `provider_event_id` UNIQUE |
| `wa_care_reports` | relatos com códigos fechados, sem texto livre; `identity_verified` sempre falso |
| `wa_care_review_items` | fila da enfermeira; só `care_plan:write` resolve |

Texto ao paciente, instrução do remédio, data/local do evento, nome autorizado e
telefone gravam o envelope `enc1:` da R8 quando `FIELD_ENCRYPTION_KEY` está ativa.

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
  "template_version": "wa-care-v0-proposto",
  "items": [
    {
      "dispatch_id": "wad_…",
      "idempotency_key": "wa1.<sha256>",
      "claim_token": "…",
      "lease_until": "2026-12-09T15:10:00.000Z",
      "patient_id": "PAT-…",
      "priority": "POST_DISCHARGE",
      "message_kind": "MEDICATION_DOSE",
      "scheduled_for": "2026-12-09T15:00:00.000Z",
      "recipient": {"consent_id": "cons_…", "role": "PATIENT", "phone_e164": "+55…"},
      "message_text": "Este é um lembrete do horário registrado pela equipe para …",
      "reply_options": [{"code": "DONE", "label": "Já segui"}, {"code": "DOUBT", "label": "Tenho dúvida"}],
      "template_version": "wa-care-v0-proposto",
      "content_version": "med:MED-…:v1"
    }
  ]
}
```

O SM Click deve usar `idempotency_key` como chave externa do disparo. Se receber o
mesmo item de novo, não envia outra vez. Envie `message_text` como está: o Core
já aplicou o conteúdo aprovado.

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
 "declared_respondent_role": "PATIENT|CAREGIVER|UNKNOWN", "occurred_at": "…"}
```

| Código | Efeito no Core |
|---|---|
| `DONE`, `NOT_DONE`, `DONT_KNOW` | só registra. Não conclui item, plano, visita ou transição |
| `NEED_HELP`, `DOUBT`, `ACCESS_DIFFICULTY`, `OUT_OF_MEDICATION`, `OTHER` | item de revisão; a rotina segue |
| `UNWELL`, `HUMAN_REQUESTED` | item de revisão + rotina **pausada** até a enfermeira retomar |
| `WRONG_NUMBER`, `REFUSED` | canal **suspenso**; exige novo consentimento |
| `OPT_OUT` | consentimento **revogado** |

A resposta traz `decision` (`RECORDED` ou `HUMAN_REVIEW`). Para `DOUBT`, traz também
`suggested_reply_text` com o texto-base do roadmap ("Essa dúvida precisa ser avaliada
pela equipe…"). Silêncio não é adesão, recusa ou confirmação. O SM Click não
deve inventar triagem: mal-estar segue o protocolo de urgência já aprovado pela equipe.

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
| `GET /review-items?status=OPEN` | fila da enfermeira |
| `POST /review-items/{id}/resolve` | `{resolved_by, resolution_code, resume_routine}` |
| `POST /dispatches/{id}/requeue` | decisão humana de tentar o mesmo envio (dentro da tolerância) |

## Flags (todas desligadas ou conservadoras por padrão)

| Env | Padrão | Efeito |
|---|---|---|
| `WHATSAPP_CARE_PLAN_ENABLED` | `false` | `/due` e push respondem 503 |
| `WHATSAPP_CARE_PLAN_TEMPLATES_APPROVED_VERSION` | vazio | precisa ser igual a `wa-care-v0-proposto` (ou à versão aprovada) para liberar |
| `WHATSAPP_CARE_PLAN_MODE` | `pull` | `push` liga `POST /push/run` e desliga `/due` |
| `WHATSAPP_CARE_PLAN_DRY_RUN` | `true` | push não chama o provedor; envio fica `DRY_RUN` |
| `WHATSAPP_CARE_PLAN_WINDOW_START` / `_END` | `08:00` / `20:00` | horários fora da janela são recusados |
| `WHATSAPP_CARE_PLAN_MAX_PER_PATIENT_DAY` | `6` | limite de lembretes/dia |
| `WHATSAPP_CARE_PLAN_LOOKAHEAD_MINUTES` / `_GRACE_MINUTES` / `_CLAIM_LEASE_MINUTES` | 15 / 60 / 10 | antecedência, tolerância e reserva |
| `SMCLICK_PUSH_URL` / `SMCLICK_PUSH_TOKEN` | vazio | só no push real; a URL tem de ser https |

Fusos aceitos: IANA brasileiros com offset fixo (o Brasil não tem horário de verão
desde 2019), sem depender de tzdata na imagem.

## Para ativar (nada disso foi feito)

1. Rafael valida o contrato e os textos; Leandro dá OK ao merge.
2. Deploy da revisão sem tráfego, com a flag desligada; teste e troca de tráfego.
3. Aplicar a migração 007 (script com confirmação).
4. Criar no Secret Manager `next2u-care-plan-write-key` e `next2u-smclick-care-plan-key`
   e ligar ao Cloud Run como `CARE_PLAN_WRITE_API_KEY` / `SMCLICK_CARE_PLAN_API_KEY`.
   Entregar a chave do SM Click só por canal seguro (nunca WhatsApp ou e-mail).
5. Definir a versão de textos aprovada e ligar a flag em homologação, com um
   destinatário da própria equipe e paciente sintético.
6. SM Click implementa o pull (ou confirma a API para o push) e mapeia os botões nos códigos de relato.
7. Produção com um paciente pós-alta selecionado, depois ampliar.

## Pendências de decisão (Rafael)

1. **Textos clínicos.** Os modelos vêm das mensagens-base do roadmap (`wa-care-v0-proposto`). Precisam de aprovação e de versão.
2. **Modelos da Meta.** Mensagem iniciada pela empresa fora da janela de 24 h exige modelo (template) aprovado no WhatsApp Business. Falta confirmar com o SM Click como os textos viram modelos e variáveis.
3. **Janela e cadência.** O padrão conservador é 08:00–20:00 no fuso do paciente, até 6 por dia, antecedência de 15 min e tolerância de 60 min.
4. **Quem cadastra e concilia a medicação.** A proposta é a enfermeira responsável do plano (`reconciled_by`). O Core não extrai posologia de texto livre.
5. **Opt-in e identidade.** Falta definir o termo, a base legal LGPD, os métodos aceitos de verificação e a política para o cuidador.
6. **Primeiro contato.** Apresentação institucional antes do primeiro conteúdo clínico: o modelo "Apresentar plano" do roadmap ainda não foi ativado.
7. **Urgência.** Hoje o Core só pausa a rotina e enfileira quando o relato é de mal-estar. Falta o texto do protocolo que o SM Click mostra.
8. **Telas da Web.** Seleção, consentimento, agenda, prévia, log e fila. Contrato acima; proposta no next2u-web em branch próprio.
9. **R8.** `patient_id` está em claro nas tabelas novas, como estava em `device_patient_overrides` antes da 005. Falta decidir se entra índice cego.
10. **Retenção.** Prazo de guarda do log de envios e dos relatos.

## Testes

`tests/test_whatsapp_care_plan.py`: 32 casos com dados sintéticos. Rodam em SQLite
por padrão e em Postgres real com `WA_CARE_TEST_POSTGRES_URL`. O push usa
`httpx.MockTransport`; nenhuma rede real é chamada.
