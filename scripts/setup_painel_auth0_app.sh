#!/usr/bin/env bash
# Cria no Auth0 (tenant do next2u-web) o app "Next2U Painel Core" e grava
# client_id / client_secret direto no Secret Manager. NÃO imprime segredos.
#
# Pré-requisito: `auth0 login` válido no tenant dev-p77rvfq2qzt4y8qr.us.auth0.com
#   (o token da CLI expira; refaça `auth0 login` se der session_expired).
#
# Uso:  scripts/setup_painel_auth0_app.sh            # cria (idempotente: aborta se já existir)
#       scripts/setup_painel_auth0_app.sh --check    # só mostra estado (sem mudar nada)
set -euo pipefail

TENANT="dev-p77rvfq2qzt4y8qr.us.auth0.com"
APP_NAME="Next2U Painel Core"
BASE="https://healthtech-responsive-5794833455.us-central1.run.app"
PROJECT="healthtech-gcp-2026"
G=(--project "$PROJECT" --billing-project="$PROJECT")
MODE="${1:-create}"

command -v auth0 >/dev/null || { echo "auth0 CLI ausente (brew install auth0/auth0-cli/auth0)"; exit 1; }
active=$(auth0 tenants list --json 2>/dev/null | python3 -c "import sys,json;print(next((t['name'] for t in json.load(sys.stdin) if t.get('active')),''))")
[[ "$active" == "$TENANT" ]] || { echo "Tenant ativo da CLI é '$active', esperado $TENANT. Rode: auth0 tenants use $TENANT"; exit 1; }
auth0 apps list --json --no-input >/dev/null 2>&1 || { echo "Sessão da CLI expirada. Rode: auth0 login (navegador) e depois este script."; exit 1; }

existing=$(auth0 apps list --json --no-input | python3 -c "
import sys,json
print(next((a['client_id'] for a in json.load(sys.stdin) if a.get('name')=='$APP_NAME'),''))")

if [[ "$MODE" == "--check" ]]; then
  echo "App '$APP_NAME': ${existing:+existe (client_id ${existing:0:6}…)}${existing:-não existe}"
  for s in next2u-painel-auth0-client-id next2u-painel-auth0-client-secret next2u-painel-session-secret; do
    n=$(gcloud secrets versions list "$s" "${G[@]}" --filter=state=enabled --format='value(name)' 2>/dev/null | wc -l | tr -d ' ')
    echo "secret $s: $n versão(ões) ativa(s)"
  done
  exit 0
fi

if [[ -n "$existing" ]]; then
  echo "App '$APP_NAME' já existe (client_id ${existing:0:6}…). Nada criado."
  exit 1
fi

payload=$(python3 - <<PY
import json
print(json.dumps({
  "name": "$APP_NAME",
  "description": "Login do painel do servidor principal (healthtech-responsive)",
  "app_type": "regular_web",
  "is_first_party": True,
  "oidc_conformant": True,
  "token_endpoint_auth_method": "client_secret_post",
  "grant_types": ["authorization_code"],
  "callbacks": ["$BASE/api/v1/ops/auth/callback"],
  "allowed_logout_urls": ["$BASE/dashboard/login.html", "$BASE/dashboard/login.html?saiu=1"],
  "web_origins": ["$BASE"],
  "initiate_login_uri": "$BASE/api/v1/ops/auth/login",
  "jwt_configuration": {"alg": "RS256", "lifetime_in_seconds": 3600},
  "cross_origin_authentication": False,
}))
PY
)

# Cria e grava segredos sem passar pelo terminal
echo "$payload" | auth0 apps create --reveal-secrets --json --no-input | PROJECT="$PROJECT" python3 -c '
import json, os, subprocess, sys
app = json.load(sys.stdin)
cid, sec = app["client_id"], app["client_secret"]
g = ["--project", os.environ["PROJECT"], "--billing-project=" + os.environ["PROJECT"]]
for name, val in (("next2u-painel-auth0-client-id", cid), ("next2u-painel-auth0-client-secret", sec)):
    subprocess.run(["gcloud", "secrets", "versions", "add", name, *g, "--data-file=-", "--format=value(name)"],
                   input=val.encode(), check=True, stdout=subprocess.DEVNULL)
    print("gravado:", name)
print("app criado: client_id", cid[:6] + "…")
open("/tmp/painel_client_id", "w").write(cid)
'
NEW_ID=$(cat /tmp/painel_client_id); rm -f /tmp/painel_client_id

# Conexões: habilita o app só nas conexões que o next2u-web usa.
WEB_ID=$(gcloud secrets versions access latest --secret=next2u-auth0-client-id "${G[@]}")
auth0 api get connections --no-input | WEB_ID="$WEB_ID" NEW_ID="$NEW_ID" python3 -c '
import json, os, subprocess, sys
web, new = os.environ["WEB_ID"], os.environ["NEW_ID"]
for c in json.load(sys.stdin):
    cid = c["id"]
    out = subprocess.run(["auth0", "api", "get", f"connections/{cid}/clients", "--no-input"], capture_output=True, text=True)
    try:
        clients = [x["client_id"] for x in json.loads(out.stdout or "{}").get("clients", [])]
    except Exception:
        clients = c.get("enabled_clients", [])
    want = web in clients
    body = json.dumps([{"client_id": new, "status": want}])
    subprocess.run(["auth0", "api", "patch", f"connections/{cid}/clients", "--data", body, "--no-input"],
                   check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    signup = "desligado" if c.get("options", {}).get("disable_signup") else "LIGADO"
    print("conexão %s (%s): painel=%s, signup na conexão=%s" % (c["name"], c["strategy"], "habilitado" if want else "desabilitado", signup))
'
echo
echo "Se alguma conexão habilitada mostrar signup LIGADO: o signup é por conexão e"
echo "afeta também o next2u-web. Para bloquear só no painel, crie uma Action"
echo "pre-user-registration que negue quando event.client.client_id == $NEW_ID."
echo "Pronto. Confira com: scripts/setup_painel_auth0_app.sh --check"
