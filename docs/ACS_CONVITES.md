# Convites do tablet ACS / enfermagem — cadastro só por indicação

Status: **PR draft, desligado por padrão** (`ACS_INVITES_ENABLED=false`). Nada foi
aplicado no Auth0, no banco de produção ou no Cloud Run.

## O que faz

1. Leandro ou Rafael (admins do painel) abrem **Painel → Convites do tablet**
   (`/dashboard/acs-convites.html`) e registram: e-mail profissional, nome,
   município/UBS/microárea e validade do link (1 a 168 h; padrão 72 h).
2. O Core cria a conta no Auth0 (ou reaproveita uma existente com o mesmo e-mail),
   com senha aleatória que ninguém conhece, dá o papel `acs` e já grava a lotação
   em `acs_assignments`.
3. O Core pede ao Auth0 um **link de uso único** para a profissional criar a senha.
   O link aparece **uma vez** na tela para o admin copiar e entregar por canal seguro.
   Ele não é gravado em lugar nenhum. **Nenhum e-mail ou WhatsApp sai** por padrão.
4. Ela abre o link, cria a senha e entra no tablet com "Entrar com conta Next2U"
   (Universal Login, como hoje). No primeiro login o convite vira **Acesso ativo**.
5. **Esqueci minha senha**: o link "Esqueceu a senha?" da tela de login do Auth0
   (Universal Login), sem mudar o app. Depende do provedor de e-mail do tenant (ver
   pendências). Alternativa sem e-mail: o admin clica **Link p/ nova senha** na lista.

Ações na lista: **Novo link** (renova a validade de convite pendente/vencido),
**Link p/ nova senha** (conta já ativa) e **Revogar**.

## Garantias

| Regra | Como |
| --- | --- |
| Só convidadas entram | O Core exige papel `acs` **e** lotação ativa (já era assim). Quem se cadastrasse sozinha no Auth0 não tem nenhum dos dois → 403. O bloqueio de signup no Auth0 é só para não confundir (ver abaixo). |
| Convite vence | Convite pendente vencido barra o login (`403 ACS_INVITE_EXPIRED`), mesmo que a pessoa tenha criado senha por "Esqueci minha senha". |
| Revogar corta na hora | Desliga a lotação no Core (próxima chamada já é 403) e depois, no Auth0, tira o papel e bloqueia a conta. Se o Auth0 falhar, o Core continua revogado e a tela avisa. Convite revogado continua barrando mesmo se alguém refizer a lotação por `PUT /assignments`; para devolver o acesso, crie um convite novo. |
| Sem e-mail automático | `verify_email=false` na criação; o link sai por ticket (API não envia e-mail). `ACS_INVITE_EMAIL_DELIVERY=true` (desligado) troca o link por e-mail do Auth0 — só com OK do Leandro. |
| Auditoria | `acs_audit_events`: `admin.invite.create/resend/revoke`, `invite.accept`, `auth.invite_expired`, `auth.access_revoked`. Referências em hash; admin aparece como `painel:<hash>` ou `admin:<chave mascarada>`. |
| LGPD | Só e-mail e nome da profissional, cifrados (R8) quando `FIELD_ENCRYPTION_KEY` existe; busca por índice cego. Nada de paciente. E-mail, nome, link e token não vão para log (o filtro também tira a URL do log do httpx). |
| Contas antigas | Lotação feita antes por `PUT /api/v1/admin/acs/assignments` (ex.: `acs.teste+homolog@…`) continua funcionando: sem convite, o portão não interfere. |

## API (admin)

Escopo `admin`: chave admin na API secure ou sessão admin do painel
(`DASHBOARD_ADMIN_EMAILS`; POST exige `Origin` do painel). Respostas com `Cache-Control: no-store`.

| Método | Rota | |
| --- | --- | --- |
| GET | `/api/v1/admin/acs/invites/territories` | Catálogo somente leitura município → UBS → microárea (IDs em uso em `enrollments`/`acs_assignments` + nomes opcionais). Sem dado de paciente. |
| GET | `/api/v1/admin/acs/invites[?status=PENDING\|ACCEPTED\|EXPIRED\|REVOKED]` | Lista (sem link) |
| POST | `/api/v1/admin/acs/invites` | `{email, display_name, assignments:[{municipality_id, ubs_id, microarea_id}], ttl_hours?}` → 201 com `link` (uma vez) |
| POST | `/api/v1/admin/acs/invites/{id}/resend` | `{ttl_hours?}` → novo `link` |
| POST | `/api/v1/admin/acs/invites/{id}/revoke` | → `auth0: blocked\|failed\|skipped` |

Erros: `409 ACS_INVITE_EXISTS` (já há convite aberto para o e-mail), `409 ACS_INVITE_REVOKED`,
`503 ACS_INVITES_NOT_CONFIGURED` (M2M ausente), `502 ACS_INVITE_AUTH0_*`.

## Configuração (nada aplicado — precisa do OK do Leandro)

### 1. Auth0 (`scripts/setup_acs_invites_auth0.sh`)

- `--check` (só leitura): app do tablet, id do papel `acs`, conexões do tablet e se o signup está ligado, Actions de pre-user-registration.
- `--m2m`: cria o app M2M **"Next2U Core - convites ACS"** com só estes escopos da Management API:
  `read:users, create:users, update:users, create:user_tickets, create:role_members, delete:role_members`,
  e grava client id/secret em `next2u-acs-invites-auth0-client-id` / `-client-secret` (Secret Manager), com acesso da SA dos dois serviços.
- Bloqueio de signup público (escolher **um**):
  - `--signup-action` (recomendado se a conexão é compartilhada com o next2u-web): Action pre-user-registration que nega cadastro vindo do app do tablet. Preserva as Actions já ligadas.
  - `--signup-connection <nome>`: `disable_signup` na conexão. Vale para **todos** os apps dela.

### 2. Banco

`009_acs_invites.sql` (aditiva, idempotente, depende da 007). Backup antes, depois:
`ACS_INVITES_MIGRATION_CONFIRM=yes python scripts/apply_acs_invites_migration.py`.
Rollback: `DROP TABLE IF EXISTS acs_invites;` (com a flag desligada).

### 3. Cloud Run (`--no-traffic` + tag, `--update-env-vars`, smoke, depois tráfego)

Nos **dois** serviços (o portão de expiração roda na API secure; a tela roda no painel):

| Variável | Valor |
| --- | --- |
| `ACS_INVITES_ENABLED` | `true` |
| `ACS_AUTH0_ROLE_ID` | id do papel `acs` (do `--check`) |
| `ACS_AUTH0_MGMT_CLIENT_ID` / `ACS_AUTH0_MGMT_CLIENT_SECRET` | secrets do passo 1 |
| `ACS_AUTH0_CONNECTION` | conexão do tablet (padrão `Username-Password-Authentication`) |
| `ACS_INVITE_TTL_HOURS` | opcional (padrão 72) |
| `ACS_INVITE_RESULT_URL` | opcional: página para onde o Auth0 manda depois de criar a senha |
| `ACS_INVITE_EMAIL_DELIVERY` | **não definir** (fica `false`) |

No `healthtech-responsive` também: `ACS_AUTH0_DOMAIN=dev-p77rvfq2qzt4y8qr.us.auth0.com` e `ACS_AUTH0_NATIVE_CLIENT_ID` (públicos).
As rotas de convite não dependem de `ACS_API_ENABLED` (o painel não precisa montar a API do tablet).

Desligar: `ACS_INVITES_ENABLED=false` (nova revisão, sem rebuild). Os convites e lotações ficam no banco.

## Tablet

Nenhuma mudança obrigatória: o app já usa o Universal Login, que mostra "Esqueceu a senha?",
e a criação de senha acontece no link. Melhoria opcional para uma próxima versão: texto
"Primeiro acesso? Use o link enviado pela coordenação" e um botão "Esqueci minha senha"
que abre o Universal Login direto na tela de redefinição, além de mensagens para
`ACS_INVITE_EXPIRED` / `ACS_ACCESS_REVOKED`.


## Catálogo de territórios (somente leitura)

`GET /api/v1/admin/acs/invites/territories` alimenta os seletores encadeados da tela
"Convidar enfermeira" (next2u-web), para ninguém digitar IDs. Resposta:
`{"municipalities":[{"id","name","ubs":[{"id","name","microareas":[{"id","name"}]}]}]}`.

- Fonte dos IDs: `DISTINCT` de município/UBS/microárea em `enrollments` e lotações ativas em
  `acs_assignments` (só os três campos territoriais; nenhum dado de paciente).
- O Core **não tem tabela de nomes**. `name` vem `null` e a tela mostra o ID. Para exibir nomes
  (e incluir territórios ainda sem pacientes) defina `ACS_TERRITORY_CATALOG_JSON`, p. ex.
  `{"BH":{"name":"Belo Horizonte","ubs":{"BH01":{"name":"UBS 01","microareas":{"Belvedere":"Belvedere"}}}}}`.
  JSON inválido é ignorado (log de aviso). Só rótulos/IDs, nunca dado de paciente.
- Mesmo portão das demais rotas de convite: `ACS_INVITES_ENABLED` + escopo `admin`. O filtro por
  escopo do usuário é feito pelo BFF do web; a validação final continua no `POST` de convite.


## Acesso Web da enfermeira convidada (reconciliação com o Identity)

- `GET /api/v1/admin/acs/invites/web-access` (escopo `admin`, `no-store`) devolve `{"items":[{invite_id, subject, status, assignments}]}`:
  o `subject` Auth0, a lotação do convite e a situação efetiva (`PENDING`, `ACCEPTED`, `EXPIRED`, `REVOKED`). Sem e-mail,
  nome ou dado de paciente. Quem consome é o executor do Identity (next2u-web, comando `sync-invites`), que concede/encerra
  o acesso ao painel Web só para o território do convite (`patient:read` + `wearable:read`; nunca `acs:invite:manage`).
- `GET /api/v1/patients` aceita `microarea_id` (repetível, pareado por índice com `ubs_id`; vazio = UBS inteira; microárea
  sem UBS no mesmo índice = 400). O filtro roda no SQL antes da paginação e cada paciente volta com `microarea_id`.
