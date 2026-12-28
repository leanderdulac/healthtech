# Conector próprio Core ↔ SM Click (plano de cuidado via WhatsApp)

> Estado: **construído, desligado**. Nada foi implantado; nenhum Scheduler, secret ou webhook foi criado.
> `SMCLICK_CONNECTOR_ENABLED=false` e `SMCLICK_CONNECTOR_DRY_RUN=true` são os padrões.

Por que existe: os workflows do SM Click só reagem a eventos de atendimento (5 gatilhos, nenhum
periódico — https://docs-new.smclick.com.br/docs/gestor/atendimentos/workflows/gatilhos/).
Então alguém de fora precisa chamar o `/due` do Core a cada 5 min e repassar ao SM Click.

Código: `saude_responsiva_secure/app/connectors/smclick_care/` (isolado: fala com o Core só por HTTP,
com a mesma chave que o SM Click usaria, `next2u-smclick-care-plan-key`). Testes:
`tests/test_smclick_connector.py` (mocks + dados sintéticos).

## Fluxo

1. **Executor** (`python -m app.connectors.smclick_care run`, Cloud Run Job disparado pelo Scheduler):
   - desligado → sai sem chamar nada; dry-run → `GET /due?claim=false` só para contar (não reserva);
   - confere que os 10 modelos `next2u_*_v1` estão `APPROVED` na instância; se faltar um, **não reserva nada**;
   - trava (advisory lock) para nunca rodar duas execuções juntas; esvazia o outbox de eventos pendentes;
   - `GET /due?claim=true`; WELCOME antes dos clínicos; grava `dispatch_id`/`idempotency_key` (únicos) **antes** de enviar;
   - `POST /instances/messages` tipo `template`, variáveis posicionais na ordem `nome, conteudo, quando` (só as presentes);
   - recusa explícita (4xx / `status:false`) → `FAILED` no Core; timeout/5xx/429 → **UNCERTAIN, sem reenvio e sem post**
     (o Core vira UNCERTAIN quando o lease vence e abre revisão humana);
   - bloqueios locais → `FAILED` com motivo: lease prestes a vencer,
     modelo não aprovado ou telefone inválido;
   - `deferred_same_recipient` (já há envio sem confirmação para o mesmo telefone): estado local `DEFERRED`, o Core devolve o dispatch a `PENDING` e a próxima janela tenta de novo, até o limite de tentativas ou o fim da graça. Não abre revisão de entrega falha.
2. **Receptor de webhook** (`... serve`, serviço Cloud Run próprio, `POST /smclick/webhook/{token}`):
   - token de 64 hex no caminho (HMAC do `SMCLICK_WEBHOOK_SECRET`), erro → 404; limite 300 req/min; corpo ≤ 256 KB;
   - **desligado (`SMCLICK_CONNECTOR_ENABLED=false`): responde 200 `DISABLED_DROPPED` sem ler o corpo, sem banco, sem Core e sem log de conteúdo** (o evento é descartado);
   - só a instância `SMCLICK_INSTANCE_ID`; só eventos `new-chat-message*`; confere a mensagem na API
     (`GET /attendances/chats/message?protocol=`) antes de qualquer efeito;
   - `processing`/`sent` de um `template` nosso → vincula o ID do SM Click ao dispatch (único candidato aceito
     para aquele hash de telefone na janela de 15 min); `sent` → `POST /status SENT`; `stage=failed` → `FAILED`;
   - resposta do paciente: correlação pela mensagem citada (`quoted`); sem citação, só se todos os envios recentes
     ao telefone forem do mesmo consentimento (telefone compartilhado → AMBIGUOUS, nada postado);
     rótulo do botão → `report_code`; SAIR/PARAR/STOP/CANCELAR/DESCADASTRAR → `keyword`; texto livre → `OTHER` (o texto não sai);
   - idempotente por `smc:{message.id}:{fase}`; falha no Core → fica PENDING e o próximo `run` reenvia;
   - resposta automática ao paciente (texto sugerido pelo Core) só com `SMCLICK_CONNECTOR_SEND_REPLIES=true`.
3. **Store próprio** (`smc_conn_dispatches`, `smc_conn_events`): sem telefone em claro (só hash HMAC), sem texto,
   nome ou patient_id. `purge` apaga fechados com mais de 90 dias (padrão só simula).

## O que a documentação do SM Click confirma (consultada em 10/12/2026)

| Item | Fonte |
|---|---|
| Base `https://api.smclick.com.br`, header `X-API-KEY`, chave gerada em Integrações → Documentação API (regerar invalida a anterior) | https://docs-new.smclick.com.br/docs/api-publica/referencia/ · OpenAPI https://docs-new.smclick.com.br/generated/openapi.json |
| `POST /instances/messages` com `type: template`, `content{telephone, template_id, variables{header, body[], button_url}}` (só API oficial); enviar variáveis só se o modelo tiver | Postman https://documenter.getpostman.com/view/27810792/2sAYBYgqT9 |
| Resposta 200 = `{"status": true, "message": "Mensagem enviada com sucesso"}` — **sem ID de mensagem** | idem |
| `GET /instances/{id}/templates/` → `id, name, category, lang, status` | idem |
| `GET /attendances/chats/message?protocol=` → mensagens com `id, status, fail_reason, from_me, stage, sent_at` | idem |
| Webhook: envelope `{event, infos{chat, message}, event_time}`; sem token, cabeçalho ou assinatura; 1 por conta; 1 nova tentativa em falha | https://docs-new.smclick.com.br/docs/gestor/atendimentos/webhooks/ · https://docs-new.smclick.com.br/docs/api-publica/webhooks/ |
| `new-chat-message` cobre recebidas e enviadas; `stage` ∈ processing/sent/received/failed/excluded; `quoted`; tipos incluem `template`, `list_response` | Postman |
| `new-chat-message-sent`: `from_me=true`, `whatsapp_id` preenchido, `sent_at` | Postman |
| Nenhum gatilho periódico em workflows | https://docs-new.smclick.com.br/docs/gestor/atendimentos/workflows/gatilhos/ |
| API de integração vira produto pago a partir de 01/01/2027 (planos Gamma, Ômega, Zetta) | https://docs-new.smclick.com.br/docs/gestor/integracoes/documentacao-api/produto-api-de-integracao/ |

## A confirmar com o time do SM Click (isolado em adaptadores no código)

1. Envio não devolve ID: há outro campo/endpoint para obter o ID da mensagem enviada? (hoje: vínculo pelo evento `processing/sent`).
2. 200 significa aceito pela Meta ou apenas enfileirado? Códigos de erro e limite de requisições.
3. Formato do telefone (`5521...` sem `+`?).
4. `new-chat-message*` dispara para envio via API **fora** de atendimento ativo? (se não, nada vira SENT e o Core marca UNCERTAIN).
5. Haverá entregue/lido? (hoje o conector só reporta SENT/FAILED).
6. Formato da resposta de botão de modelo (vem como `text`, `list_response` ou outro? onde fica o rótulo?) e se `quoted` vem preenchido.
7. O evento traz o nome do modelo enviado? (se trouxer, reduz ainda mais ambiguidade).
8. Garantias de entrega do webhook: reenvios, duplicatas, ID único de evento, IPs de origem para validar.
9. Ordem `{{1}} {{2}} {{3}}` dos modelos aprovados = `nome, conteudo, quando` (proposta do PDF do Rafael, seções 03/04).

Modelos submetidos à Meta em 10/12/2026 (texto idêntico aos do Core; variáveis `{{n}}` = só as variáveis presentes na ordem nome, conteudo, quando; botões de resposta rápida = rótulos `REPLY_OPTIONS_*`).
Nota de modelo: o rodapé da Meta aceita 80 caracteres; o texto de emergência/SAIR (91) vai no **fim do corpo**.

## Guia de implantação (desligado) — NÃO executado

```bash
PROJECT=healthtech-gcp-2026; REGION=us-central1
IMAGE=<mesma imagem do healthtech-secure-api>
SA=5794833455-compute@developer.gserviceaccount.com

# 0) Secrets (criar só com OK do Leandro; valores nunca no terminal compartilhado)
#    next2u-smclick-api-token       (NOVO: chave X-API-KEY gerada no painel SM Click)
#    next2u-smclick-webhook-secret  (NOVO: ≥32 chars aleatórios; URL do webhook + hash de telefone)
#    next2u-smclick-care-plan-key   (existe)   healthtech-secure-api-database-url (existe)

COMMON_SECRETS="SMCLICK_API_TOKEN=next2u-smclick-api-token:latest,SMCLICK_WEBHOOK_SECRET=next2u-smclick-webhook-secret:latest,SMCLICK_CARE_PLAN_API_KEY=next2u-smclick-care-plan-key:latest,SMCLICK_CONNECTOR_DATABASE_URL=healthtech-secure-api-database-url:latest"
COMMON_ENV="SMCLICK_CONNECTOR_ENABLED=false,SMCLICK_CONNECTOR_DRY_RUN=true,SMCLICK_INSTANCE_ID=d59bac46-1cd8-4fe7-a299-3d95030d8b74,SMCLICK_CONNECTOR_CORE_BASE_URL=https://<url-do-core>"

# 1) Job do executor
gcloud run jobs create smclick-care-connector --project $PROJECT --region $REGION --image $IMAGE \
  --service-account $SA --set-cloudsql-instances $PROJECT:$REGION:healthtech-pg --max-retries 0 --task-timeout 240s \
  --command python --args=-m,app.connectors.smclick_care,run \
  --set-env-vars "$COMMON_ENV" --set-secrets "$COMMON_SECRETS"

# 2) Schema (uma vez)
gcloud run jobs execute smclick-care-connector --project $PROJECT --region $REGION \
  --args=-m,app.connectors.smclick_care,migrate,--confirm --wait

# 3) Serviço do webhook (público, mas só responde no caminho com token)
gcloud run deploy smclick-care-webhook --project $PROJECT --region $REGION --image $IMAGE --service-account $SA \
  --set-cloudsql-instances $PROJECT:$REGION:healthtech-pg --allow-unauthenticated --max-instances 2 \
  --command python --args=-m,app.connectors.smclick_care,serve \
  --set-env-vars "$COMMON_ENV" --set-secrets "$COMMON_SECRETS"

# 4) Scheduler: gcloud não tem --paused no create; pausar logo em seguida (o job segue ENABLED=false de qualquer forma)
gcloud scheduler jobs create http smclick-care-connector-5min --project $PROJECT --location $REGION \
  --schedule "*/5 * * * *" --time-zone America/Sao_Paulo \
  --uri "https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/smclick-care-connector:run" \
  --http-method POST --oauth-service-account-email $SA
gcloud scheduler jobs pause smclick-care-connector-5min --project $PROJECT --location $REGION

# 5) Preflight sem reservar nada
gcloud run jobs execute smclick-care-connector --args=-m,app.connectors.smclick_care,check --wait ...
```

URL a cadastrar no SM Click (1 webhook por conta, eventos `new-chat-message`, `new-chat-message-processing`,
`new-chat-message-sent`): `https://<smclick-care-webhook>/smclick/webhook/<token>`; o token é
`ConnectorSettings.webhook_path_token()` — calcular dentro do serviço/Cloud Shell, nunca colar em chat.

## Para ligar (ordem)

1. 10 modelos `next2u_*_v1` aprovados na instância "Modelo teste" (rodapé ≤ 80; aviso SAIR no corpo; `{{1}}..` na ordem combinada).
2. Respostas do time SM Click aos itens acima (principalmente 1, 4 e 6).
3. Chave da API gerada no painel e guardada como `next2u-smclick-api-token`; criar `next2u-smclick-webhook-secret`.
4. Contrato do produto API de integração (obrigatório a partir de 01/01/2027).
5. PR revisado e mergeado com OK do Leandro; imagem publicada.
6. Job + serviço implantados (passos 1–3), schema migrado, `check` limpo.
7. Webhook cadastrado no SM Click.
8. Homologação: `SMCLICK_CONNECTOR_ENABLED=true`, `DRY_RUN=true` (só conta); depois `DRY_RUN=false` com
   `SMCLICK_CONNECTOR_PATIENT_ALLOWLIST=PAT-HOMOLOG-...` e telefone da equipe; executar o job à mão.
   Use uma fila e um banco do conector exclusivos de homologação, com dados fictícios.
   Com allowlist, o executor chama `POST /due/scoped`; a Core limita materialização, expiração
   e reserva aos pacientes listados. Se a revisão da Core não suportar a rota, não há fallback.
   Um item fora da lista devolvido por engano não é enviado nem recebe status do conector.
   Nesse modo, a outbox compartilhada não é reprocessada automaticamente.
9. Despausar o Scheduler. `SMCLICK_CONNECTOR_SEND_REPLIES=true` só depois de validar respostas.

Desligar: pausar o Scheduler e `SMCLICK_CONNECTOR_ENABLED=false` (`--update-env-vars`) no job e no serviço.
