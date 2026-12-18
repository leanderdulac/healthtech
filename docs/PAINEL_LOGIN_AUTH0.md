# Login de usuário no painel do servidor principal (Auth0)

Status: **PR draft, desligado por padrão**. Nada muda no `healthtech-responsive`
até alguém definir `DASHBOARD_AUTH_MODE` no Cloud Run. Secrets criados em
30/11/2026; app do Auth0 e env do Cloud Run ainda não.

## Como o painel autentica hoje

- `/dashboard/*` é estático e público.
- `GET /api/v1/ops/fleet-summary` é **público**: devolve `device_id`,
  `patient_id`, último FC/SpO2/PA/passos de cada relógio sem nenhuma credencial.
- WebSocket `/ws/telemetry`, detalhe do aparelho (`/api/v1/ops/devices/{id}`),
  histórico e rotas admin exigem chave (`X-API-Key` ou `?api_key=` no WS).
- O operador **cola a chave de leitura no navegador**; ela fica em
  `localStorage` e vai na query string do WebSocket.
- Não existe usuário, papel nem logout.

## Desenho

Auth0 OIDC, **Authorization Code + PKCE (S256) com client secret**, com o
FastAPI fazendo papel de BFF. O navegador só recebe um cookie de sessão
`HttpOnly`; nenhuma chave de API vai mais para o navegador.

| Peça | Onde |
| --- | --- |
| Sessão, PKCE, validação do ID token (RS256/JWKS, iss, aud, exp, nonce), papéis | `src/security/dashboard_session.py` |
| `/api/v1/ops/auth/login`, `/callback`, `/logout` (POST), `/me` | `src/ops/dashboard_auth_routes.py` |
| Portão de `/dashboard/*` e WebSocket por sessão | `src/api_monolith_runtime.py` |
| Frota exige sessão em `required` | `src/ops/dashboard_routes.py` |
| Sessão aceita no lugar de `X-API-Key` | `src/security/auth.py`, `saude_responsiva_secure/app/security/auth.py` |
| Tela de login e botão Entrar/Sair | `dashboard/login.html`, `dashboard/login.js`, `dashboard/app.js` |

### Flag `DASHBOARD_AUTH_MODE`

| Valor | Efeito |
| --- | --- |
| `off` (padrão) | Igual a hoje. Rotas `/api/v1/ops/auth/*` respondem 404. |
| `optional` | Botão **Entrar** aparece; quem entra usa a sessão; a chave colada continua valendo; frota continua pública. Bom para testar com as 3 contas sem afetar ninguém. |
| `required` | `/dashboard/*` (exceto a tela de login) redireciona para o login; `fleet-summary` exige sessão ou chave de leitura no header (scripts e next2u-web continuam); a caixa de chave some do painel. |

Rollback: voltar a flag para `off` (nova revisão, sem rebuild).

### Papéis

| Papel | Escopos | Pode |
| --- | --- | --- |
| `admin` | `wearables:read`, `admin` | Tudo do painel, inclusive overrides aparelho→paciente |
| `leitura` | `wearables:read` | Frota, detalhe, WebSocket; histórico só dentro de `ALLOWED_PATIENT_IDS` (mesma regra da chave de leitura) |
| sem papel | — | Negado (`?erro=sem_acesso`) |

A sessão **nunca** recebe `wearables:write`: ingestão continua só com a chave
do aparelho.

O papel vem de (admin vence):

1. claim de papéis no ID token (`DASHBOARD_ROLES_CLAIM`, padrão
   `https://higianext2u.com.br/roles`) ou `permissions`, com `painel:admin` /
   `painel:leitura` — exige uma Action de Post-Login no Auth0; **ou**
2. listas de e-mail no ambiente: `DASHBOARD_ADMIN_EMAILS`,
   `DASHBOARD_READ_EMAILS` (CSV).

E-mail não verificado no Auth0 nunca ganha papel
(`DASHBOARD_REQUIRE_EMAIL_VERIFIED=true`).

### Segurança

- Cookie `__Host-n2u_painel` (`Secure`, `HttpOnly`, `SameSite=Lax`, `Path=/`),
  assinado com HMAC-SHA256, validade padrão 8 h (`DASHBOARD_SESSION_TTL_SECONDS`, 5 min–24 h).
  Conteúdo: hash do `sub`, e-mail, papel, expiração. Sem token do Auth0 e sem PHI.
- Transação de login (state, nonce, verifier) em cookie assinado de 10 min,
  restrito a `/api/v1/ops/auth`.
- CSRF: métodos não seguros e WebSocket só aceitam a sessão com `Origin` igual
  a `DASHBOARD_BASE_URL`. Logout é POST com o mesmo teste.
- `return_to` só aceita caminhos `/dashboard/...` (sem open redirect).
- Sessão é stateless: logout apaga o cookie e encerra a sessão no Auth0; para
  derrubar todas as sessões, troque `DASHBOARD_SESSION_SECRET`.
- Header `X-API-Key`, quando presente, tem prioridade sobre a sessão.

## O que precisa ser configurado (não feito neste PR)

### 1. Auth0 (tenant atual do next2u-web)

Criar **uma aplicação nova** (não reutilizar a do next2u-web):

- Tipo: *Regular Web Application*, nome sugerido `Next2U Painel Core`.
- Token Endpoint Authentication Method: *Client Secret (Post)*.
- Grant types: só *Authorization Code* (e *Refresh Token* desligado).
- Allowed Callback URLs:
  `https://healthtech-responsive-5794833455.us-central1.run.app/api/v1/ops/auth/callback`
  (+ o domínio próprio do painel, se houver, ex. `https://painel.higianext2u.com.br/api/v1/ops/auth/callback`).
- Allowed Logout URLs: `https://healthtech-responsive-5794833455.us-central1.run.app/dashboard/login.html`
  (+ domínio próprio).
- Allowed Web Origins: a mesma origem.
- Connections: só a base de usuários usada no next2u-web; signup desligado.
- Opcional (papéis pelo Auth0 em vez de lista de e-mail): Action Post-Login que
  coloca `painel:admin`/`painel:leitura` em `https://higianext2u.com.br/roles`
  no ID token, a partir de Roles do Auth0.

### 2. Secret Manager (`healthtech-gcp-2026`) — **criados em 30/11/2026**

| Secret | Conteúdo | Estado |
| --- | --- | --- |
| `next2u-painel-auth0-client-id` | Client ID do app `Next2U Painel Core` | criado, **sem versão** até o app existir |
| `next2u-painel-auth0-client-secret` | Client Secret do app | criado, **sem versão** até o app existir |
| `next2u-painel-session-secret` | 32 bytes aleatórios (hex) | versão 1 ativa |

Os três dão `roles/secretmanager.secretAccessor` à service account do
`healthtech-responsive` (`5794833455-compute@developer.gserviceaccount.com`).

O domínio do Auth0 **não** usa o secret `next2u-auth0-domain` (ele é do
next2u-web e só a SA do next2u-web lê). Vai como variável comum, porque não é
segredo: `DASHBOARD_AUTH0_DOMAIN=dev-p77rvfq2qzt4y8qr.us.auth0.com`.

Para criar o app e gravar client id/secret sem passar pelo terminal:

```
auth0 login                              # navegador; o token da CLI expira
scripts/setup_painel_auth0_app.sh        # cria o app e grava os 2 secrets
scripts/setup_painel_auth0_app.sh --check
```

O script habilita o app só nas conexões que o next2u-web já usa. Signup no
Auth0 é por **conexão** (afeta também o next2u-web); o script mostra o estado.
Para barrar signup só no painel, uma Action `pre-user-registration` que negue
quando `event.client.client_id` for o do painel.

### 3. Cloud Run `healthtech-responsive` (decidido em 09/12/2026)

Acesso **só** para estes três, todos admin. Qualquer outro e-mail, mesmo
autenticado no Auth0, recebe 403 no callback e não ganha sessão.

```
DASHBOARD_AUTH_MODE=required
DASHBOARD_BASE_URL=https://healthtech-responsive-5794833455.us-central1.run.app
DASHBOARD_AUTH0_DOMAIN=dev-p77rvfq2qzt4y8qr.us.auth0.com
DASHBOARD_ADMIN_EMAILS=leandro.mello@iainstituto.org.br,leanderdulac@gmail.com,rafaeldepaulafigo@gmail.com
DASHBOARD_READ_EMAILS=
DASHBOARD_TRUST_ROLE_CLAIMS=false      # claims de papel do Auth0 não contam
DASHBOARD_AUTH0_CLIENT_ID      = secret next2u-painel-auth0-client-id:latest
DASHBOARD_AUTH0_CLIENT_SECRET  = secret next2u-painel-auth0-client-secret:latest
DASHBOARD_SESSION_SECRET       = secret next2u-painel-session-secret:latest
```

As contas de teste `+enfermeira`, `+salaops` e `+semacesso` ficam fora e são barradas. Domínio próprio
(`painel.higianext2u.com.br`) fica para depois: exige novo callback/logout no
Auth0 e trocar `DASHBOARD_BASE_URL`.

Tudo isso está em `deploy_painel_login.sh` (raiz do repo): `preflight`,
`deploy` (build da main em revisão **sem tráfego** com tag `painel-login`),
`smoke`, `promote`, `required`, `optional`, `off`, `rollback`. Só usa
`--update-env-vars`/`--update-secrets`, então o resto do ambiente é preservado.
Rodar só depois do ensaio do go-live e com o PR mesclado.

### 4. Ensaio sugerido (modo `optional`)

1. `leandro.mello@…` → admin: vê frota, detalhe, overrides.
2. `+salaops` / `+enfermeira` → leitura: vê frota e detalhe; overrides 403.
3. `+semacesso` → tela "sua conta não tem acesso".
4. Sair → volta para a tela de login; `/api/v1/ops/auth/me` → `authenticated: false`.
5. Só então trocar para `required`.

## Testes

`pytest tests/test_security_dashboard_login.py` (22 testes): cookie assinado,
open redirect, papéis, validação do ID token (nonce/aud/iss/exp/assinatura/kid/alg),
modo off idêntico ao atual, portão do painel e da frota, fluxo PKCE completo,
admin × leitura × sem papel, CSRF por Origin, cookie forjado, logout e WebSocket.

## Correções de login (17/12/2026)

- O `/authorize` envia `prompt=select_account` e, por padrão, `connection=google-oauth2`: vai direto ao Google, que pergunta qual conta usar, sem passar pela tela de e-mail/senha e sem reaproveitar em silêncio uma sessão antiga. `DASHBOARD_AUTH0_CONNECTION` troca a conexão; vazia, `none` ou `off` volta à tela padrão do Auth0.
- A página 403 mostra o e-mail que entrou (escapado com `html.escape`) e o link **Entrar com outra conta** (`GET /api/v1/ops/auth/switch-account`), que apaga a sessão do painel e encerra a sessão no Auth0 (`/v2/logout`), voltando para `/dashboard/login.html?saiu=1`.
- Callback com `state` ausente, inválido ou expirado reinicia o login uma única vez (cookie `n2u_painel_retry`, 5 min). Se falhar de novo, mostra `sessao_expirada`. Erro devolvido pelo próprio Auth0 não é repetido.
