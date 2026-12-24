# CONTRATO CORE — API do tablet ACS (v1)

**Status:** **DRAFT** — implementação mínima atrás de `ACS_API_ENABLED` (desligada por padrão).
**Data:** 30/11/2026 (BRT)
**Autoridade proposta:** Leandro França de Mello (`leanderdulac`) — HealthTech Core
**Consumidor:** tablet ACS (`rafaeldepaulafigo-web/next2u-acs-tablet`)
**OpenAPI:** [acs-api-v1.yaml](./acs-api-v1.yaml) (gerado de `src/acs/routes.py`)
**Depende de:** [PATIENT_TERRITORY_AUTHZ_P0](./PATIENT_TERRITORY_AUTHZ_P0.md) e
[AUTHORIZED_PATIENT_ENUMERATION_P0](./AUTHORIZED_PATIENT_ENUMERATION_P0.md) (CONFIRMED);
alinhado com o DRAFT [SHARED_PATIENT_REGISTRY_MUTATIONS_P1](./SHARED_PATIENT_REGISTRY_MUTATIONS_P1.md) (issue #12 / PR #13).
**Login:** reaproveita o tenant e o verificador RS256 do PR #45 (login do painel), agora em `src/security/oidc_jwt.py`.

## 1. Princípios

1. **Core é a fonte de verdade** de `patient_id`, território e vínculo relógio↔paciente.
2. **Identidade humana via Auth0**; **território via Core** (`acs_assignments`, gerido por admin). Token sem lotação ativa => 403.
3. **Authz antes de paginar**: o filtro de lotação entra no `WHERE` antes de `LIMIT/OFFSET` e do `COUNT` (mesmo invariante do fix P0).
4. **Fora do território = 404** (não confirma existência).
5. **Idempotência**: toda mutação exige `Idempotency-Key` (8–128 `[A-Za-z0-9._:-]`). Chave por ator; mesma chave + mesmo conteúdo => mesma resposta (`Idempotent-Replayed: true`); conteúdo diferente => 409 `ACS_IDEMPOTENCY_KEY_REUSED`. Reserva da chave e escrita na mesma transação; falha desfaz as duas.
6. **Concorrência**: `PATCH` de paciente exige `If-Match: "{registry_version}"`; versão velha => 409 com o estado atual.
7. **LGPD**: campos de cadastro, relatório de visita, `device_id` da instalação e respostas guardadas para replay são cifrados (R8) quando a chave existe. Logs e auditoria só têm hashes (`actor_ref`, `pat_…`, `vis_…`, `dev_…`), nunca nome, telefone, doença, token ou `sub` cru.

## 2. Autenticação (login do ACS)

| Item | Valor |
| --- | --- |
| Fluxo | Authorization Code + PKCE (app nativo, sem client secret) |
| Header | `Authorization: Bearer <access_token>` |
| Token | RS256, `iss = https://{AUTH0_DOMAIN}/`, `aud` contém `ACS_AUTH0_AUDIENCE`, `exp/iat/nbf` com 60 s de folga; com várias audiences, `azp` = `ACS_AUTH0_NATIVE_CLIENT_ID` |
| Papel | claim `https://higianext2u.com.br/roles` (ou `permissions`) contendo `acs` / `next2u:acs` |
| Lotação | `acs_assignments(actor_ref, municipality_id, ubs_id, microarea_id)`; `actor_ref = "acs_" + sha256(sub)[:32]` |

Ordem de checagem: flag → configuração → Bearer → assinatura/claims → papel → lotação.
Erros: 401 `ACS_BEARER_REQUIRED` / `ACS_TOKEN_INVALID`; 403 `ACS_ROLE_REQUIRED` / `ACS_ASSIGNMENT_REQUIRED`; 503 `ACS_AUTH_NOT_CONFIGURED` / `ACS_AUTH_UNAVAILABLE`.

## 3. Endpoints

| Método | Path | Função |
| --- | --- | --- |
| GET | `/api/v1/acs/me` | Ator (hash) e lotações |
| GET | `/api/v1/acs/patients?limit&offset` | Pacientes da(s) microárea(s), `total` autorizado |
| GET | `/api/v1/acs/patients/{id}` | Detalhe; `ETag: "{registry_version}"`. ACS ou Hígia (`care_plan:write`/`admin`) |
| POST | `/api/v1/acs/patients` | Cadastro pelo ACS (só na própria lotação); `device_id` opcional vincula o relógio sem bloquear o cadastro |
| PATCH | `/api/v1/acs/patients/{id}` | Atualização; `If-Match`; ACS (lotação) ou Hígia (`care_plan:write`/`admin`); `device_id` opcional |
| POST | `/api/v1/acs/patients/{id}/link-code` | Gera código curto/QR de vínculo (Fluxo B); ver `PATIENT_DEVICE_LINK.md` |
| GET | `/api/v1/acs/agenda?from&to&limit&offset` | Visitas da lotação (janela ≤ 62 dias) |
| POST | `/api/v1/acs/visits` | Agendar visita (`ROUTINE`, `FOLLOW_UP`, `DEVICE_INSTALLATION`, `POST_DISCHARGE`) |
| POST | `/api/v1/acs/visits/{id}/start` | `SCHEDULED → IN_PROGRESS` |
| POST | `/api/v1/acs/visits/{id}/complete` | `→ COMPLETED` com `outcome` + relatório mínimo |
| POST | `/api/v1/acs/device-installations` | Vínculo VE30↔paciente com permissão `acs` (sem chave admin); grava `device_patient_overrides` |
| GET | `/api/v1/acs/device-installations/{id}` | Confirmação da primeira leitura (`AWAITING_FIRST_READING` / `CONFIRMED`), sem sinais vitais |
| GET | `/api/v1/acs/hospitalizations?patient_id&limit&offset` | Episódios de internação da(s) microárea(s) |
| POST | `/api/v1/acs/hospitalizations` | Registrar internação (paciente da lotação; um episódio aberto por paciente) |
| POST | `/api/v1/acs/hospitalizations/{id}/discharge` | `HOSPITALIZED → DISCHARGED` com estado, sintomas, AC e medicamentos informados |
| GET | `/api/v1/acs/professionals?limit&offset` | Equipe da(s) UBS da lotação (vínculo informativo; CPF mascarado) |
| POST | `/api/v1/acs/professionals` | Cadastrar profissional como vínculo informativo (sem login) |
| PATCH | `/api/v1/acs/professionals/{id}` | Atualização; `If-Match: "{version}"`; CPF e UBS não mudam |
| PUT | `/api/v1/admin/acs/assignments` | Admin (`X-API-Key` com `admin`): define a lotação de um `sub` |
| GET/POST | `/api/v1/admin/acs/invites…` | Admin: convites (cadastro por indicação), atrás de `ACS_INVITES_ENABLED`. Ver `docs/ACS_CONVITES.md` |

Instalação: o ACS **não** toma um relógio já vinculado a outro paciente (409 `ACS_DEVICE_BOUND_TO_OTHER_PATIENT`); isso continua exigindo admin. O vínculo usa `device_patient_overrides` (mesmo mecanismo da ingestão).

Cadastro: `medications` continua aceitando `{name, dosage}`. Campos opcionais de lembrete (`times`, `days_of_week`, `as_needed`) e `whatsapp_reminders_opt_in` estão em [ACS_DEVICE_LINK_AND_WHATSAPP_REMINDERS.md](./ACS_DEVICE_LINK_AND_WHATSAPP_REMINDERS.md). O ACS não concilia medicação; o plano nasce `DRAFT` até o comando da enfermagem.

Internação/alta: escopo = microárea do paciente. A alta **não** cria transição nem plano de cuidado e
**não** aceita score de risco calculado no tablet (avaliação oficial é do backend); o episódio
`DISCHARGED` é o insumo da frente de transições de cuidado. Erros: 409 `ACS_HOSPITALIZATION_ALREADY_OPEN`,
409 `ACS_HOSPITALIZATION_STATE_CONFLICT`, 404 `ACS_HOSPITALIZATION_NOT_FOUND`.

Profissionais (decisão de 11/12/2026): o ACS **não** cria profissionais com acesso. Conta, papel `acs`,
capabilities e lotação continuam só por convite (`acs_invites` / Identity com `acs:invite:manage`).
O cadastro do tablet é um **vínculo informativo** da equipe da UBS (`kind: INFORMATIONAL_LINK`,
`access_granted: false`): não cria usuário no Auth0, convite, atribuição nem capability. CPF guardado
cifrado, deduplicado por índice cego na UBS e devolvido só mascarado. Erros: 409 `ACS_PROFESSIONAL_DUPLICATE`,
409 `ACS_PROFESSIONAL_VERSION_CONFLICT`, 403 `ACS_TERRITORY_FORBIDDEN`.

## 4. Dados

Migração `saude_responsiva_secure/migrations/007_acs_core.sql` (aditiva, **não aplicada**):
`enrollments.microarea_id`, `enrollments.registry_version`, e as tabelas `acs_assignments`,
`acs_idempotency`, `acs_audit_events`, `acs_visits`, `acs_device_installations`.

Migração `saude_responsiva_secure/migrations/011_acs_hospitalizations_professionals.sql` (aditiva, idempotente;
aplicar com `scripts/apply_acs_records_migration.py`, backup antes): `acs_hospitalizations` e `acs_team_professionals`.
O número 010 fica reservado para a frente de alertas/planos/transições.

## 5. Configuração (não executada; fazer só com OK do Leandro)

**Auth0 (mesmo tenant do painel):**
1. *APIs → Create API*: identifier ex. `https://api.higianext2u.com.br/acs`, RS256, RBAC ligado, "Add Permissions in the Access Token" ligado; permissão `acs`.
2. *Applications → Create → Native*: "Next2U ACS". Grant: Authorization Code (+ Refresh Token, rotação ligada, expiração absoluta curta). Sem client secret.
   - Allowed Callback URLs: `next2uacs://auth/callback` (e `com.next2u.acs://auth/callback` se usar o esquema do pacote)
   - Allowed Logout URLs: `next2uacs://auth/logout`
3. Papel `acs` com a permissão `acs`; Action pós-login que já coloca papéis em `https://higianext2u.com.br/roles` (a mesma do painel) também no access token.
4. Usuários de teste com e-mails fictícios/`+acs`; nada de paciente real.

**Core (Cloud Run / Secret Manager) — nenhum valor é segredo, exceto os que já existem:**

| Variável | Exemplo | Observação |
| --- | --- | --- |
| `ACS_API_ENABLED` | `false` | ligar só depois de migração + Auth0 |
| `AUTH0_DOMAIN` | (já usado pelo painel) | ou `ACS_AUTH0_DOMAIN` |
| `ACS_AUTH0_AUDIENCE` | `https://api.higianext2u.com.br/acs` | identifier da API |
| `ACS_AUTH0_NATIVE_CLIENT_ID` | client id do app nativo | público |
| `ACS_ROLES_CLAIM` | `https://higianext2u.com.br/roles` | padrão |

Passos: aplicar `007_acs_core.sql` (staging primeiro) → definir lotações via `PUT /api/v1/admin/acs/assignments` → `ACS_API_ENABLED=true` em staging → smoke com o tablet.
Imagem enxuta (`saude_responsiva_secure/Dockerfile` + `_vendor_src`): incluir `src/acs` e `src/security/oidc_jwt.py` no vendor antes de ligar a flag nela; a imagem raiz já copia `src/` inteiro.

## 6. Decisões pendentes (workshop)

- Dono do schema de `enrollments` (next2u-web/Rafael?) aprova as colunas `microarea_id` e `registry_version`?
- Formato do `patient_id` criado pelo ACS (hoje `PAT-<20 hex>` gerado no Core) — mesma pergunta aberta no P1.
- CPF/data de nascimento/endereço ficam fora até a decisão de fingerprint/vault do P1.
- Quem agenda visitas além do ACS (enfermagem/painel) e se o ACS pode cancelar.
- Retenção de `acs_idempotency` (proposta: 30 dias) e de `acs_audit_events` (proposta: 5 anos).
- Lotação: só microárea (ACS) ou também UBS inteira (supervisor)?

## Regerar o OpenAPI

```bash
python scripts/generate_acs_openapi.py
```
O teste `test_contract_yaml_matches_routes` falha se o YAML divergir das rotas.
