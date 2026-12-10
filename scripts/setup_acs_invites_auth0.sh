#!/usr/bin/env bash
# Configuração do Auth0 para os convites de ACS/enfermeira (cadastro só por indicação).
# NÃO imprime segredos. Só `--check` é leitura; os demais modos MUDAM o tenant e
# exigem o OK do Leandro antes de rodar.
#
# Pré-requisito: `auth0 login` no tenant dev-p77rvfq2qzt4y8qr.us.auth0.com e gcloud
# no projeto healthtech-gcp-2026.
#
# Uso:
#   scripts/setup_acs_invites_auth0.sh --check            # (padrão) só lê e mostra o estado
#   scripts/setup_acs_invites_auth0.sh --m2m              # cria o app M2M + grant + grava 2 secrets
#   scripts/setup_acs_invites_auth0.sh --signup-action    # Action pre-user-registration: nega signup vindo do app do tablet
#   scripts/setup_acs_invites_auth0.sh --signup-connection <nome>  # disable_signup na conexão (afeta TODOS os apps dela)
set -euo pipefail

TENANT="dev-p77rvfq2qzt4y8qr.us.auth0.com"
ACS_APP_NAME="Next2U ACS (tablet)"
M2M_NAME="Next2U Core - convites ACS"
ACTION_NAME="next2u-acs-bloqueia-signup-publico"
ROLE_NAME="acs"
PROJECT="healthtech-gcp-2026"
SA="5794833455-compute@developer.gserviceaccount.com"
SECRET_ID="next2u-acs-invites-auth0-client-id"
SECRET_KEY="next2u-acs-invites-auth0-client-secret"
SCOPES='["read:users","create:users","update:users","create:user_tickets","create:role_members","delete:role_members"]'
G=(--project "$PROJECT" --billing-project="$PROJECT")
MODE="${1:---check}"

command -v auth0 >/dev/null || { echo "auth0 CLI ausente"; exit 1; }
active=$(auth0 tenants list --json 2>/dev/null | python3 -c "import sys,json;print(next((t['name'] for t in json.load(sys.stdin) if t.get('active')),''))" 2>/dev/null || true)
[[ "$active" == "$TENANT" ]] || { echo "Tenant ativo da CLI é '$active', esperado $TENANT. Rode: auth0 login && auth0 tenants use $TENANT"; exit 1; }
auth0 apps list --json --no-input >/dev/null 2>&1 || { echo "Sessão da CLI expirada. Rode: auth0 login"; exit 1; }

app_id() {  # client_id público pelo nome (sem segredo)
  auth0 apps list --json --no-input | NAME="$1" python3 -c "
import sys,json,os
print(next((a['client_id'] for a in json.load(sys.stdin) if a.get('name')==os.environ['NAME']),''))"
}
ACS_ID=$(app_id "$ACS_APP_NAME")
M2M_ID=$(app_id "$M2M_NAME")
ROLE_ID=$(auth0 roles list --json --no-input | python3 -c "
import sys,json
print(next((r['id'] for r in json.load(sys.stdin) if r.get('name')=='$ROLE_NAME'),''))")

check() {
  echo "App do tablet '$ACS_APP_NAME': ${ACS_ID:-NÃO ENCONTRADO}"
  echo "Papel '$ROLE_NAME': ${ROLE_ID:-NÃO ENCONTRADO}   (vai em ACS_AUTH0_ROLE_ID)"
  echo "App M2M '$M2M_NAME': ${M2M_ID:+existe (${M2M_ID:0:6}…)}${M2M_ID:-não existe}"
  for s in "$SECRET_ID" "$SECRET_KEY"; do
    n=$(gcloud secrets versions list "$s" "${G[@]}" --filter=state=enabled --format='value(name)' 2>/dev/null | wc -l | tr -d ' ' || true)
    echo "secret $s: $n versão(ões) ativa(s)"
  done
  echo "Conexões habilitadas para o app do tablet:"
  auth0 api get connections --no-input | ACS_ID="$ACS_ID" python3 -c '
import json, os, subprocess, sys
acs = os.environ["ACS_ID"]
for c in json.load(sys.stdin):
    path = "connections/%s/clients" % c["id"]
    out = subprocess.run(["auth0", "api", "get", path, "--no-input"], capture_output=True, text=True)
    try:
        clients = [x["client_id"] for x in json.loads(out.stdout or "{}").get("clients", [])]
    except Exception:
        clients = c.get("enabled_clients", [])
    if acs and acs in clients:
        signup = "desligado" if c.get("options", {}).get("disable_signup") else "LIGADO"
        print("  - %s (%s): signup %s; %d app(s) usam esta conexão" % (c["name"], c["strategy"], signup, len(clients)))
'
  echo "Actions em pre-user-registration:"
  auth0 api get actions/triggers/pre-user-registration/bindings --no-input | python3 -c '
import json,sys
b=json.load(sys.stdin).get("bindings",[])
print("  (nenhuma)" if not b else "\n".join("  - "+x.get("display_name","?") for x in b))'
}

case "$MODE" in
  --check) check; exit 0 ;;

  --m2m)
    [[ -n "$M2M_ID" ]] && { echo "App M2M já existe (${M2M_ID:0:6}…). Nada criado."; exit 1; }
    for s in "$SECRET_ID" "$SECRET_KEY"; do
      gcloud secrets describe "$s" "${G[@]}" >/dev/null 2>&1 || gcloud secrets create "$s" "${G[@]}" --replication-policy=automatic >/dev/null
      gcloud secrets add-iam-policy-binding "$s" "${G[@]}" --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
    done
    auth0 apps create --name "$M2M_NAME" --type m2m --description "Core: convites de ACS/enfermeira (Management API mínima)" \
        --reveal-secrets --json --no-input | PROJECT="$PROJECT" SID="$SECRET_ID" SKEY="$SECRET_KEY" python3 -c '
import json, os, subprocess, sys
app = json.load(sys.stdin)
g = ["--project", os.environ["PROJECT"], "--billing-project=" + os.environ["PROJECT"]]
for name, val in ((os.environ["SID"], app["client_id"]), (os.environ["SKEY"], app["client_secret"])):
    subprocess.run(["gcloud", "secrets", "versions", "add", name, *g, "--data-file=-", "--format=value(name)"],
                   input=val.encode(), check=True, stdout=subprocess.DEVNULL)
    print("gravado:", name)
open("/tmp/acs_m2m_id", "w").write(app["client_id"])
'
    NEW_ID=$(cat /tmp/acs_m2m_id); rm -f /tmp/acs_m2m_id
    auth0 api post client-grants --no-input --data "{\"client_id\":\"$NEW_ID\",\"audience\":\"https://$TENANT/api/v2/\",\"scope\":$SCOPES}" >/dev/null
    echo "App M2M criado (${NEW_ID:0:6}…) com escopos: $SCOPES"
    echo "Papel acs: $ROLE_ID  → ACS_AUTH0_ROLE_ID"
    ;;

  --signup-action)
    [[ -n "$ACS_ID" ]] || { echo "App do tablet não encontrado"; exit 1; }
    code=$(cat <<JS
/** Next2U: o tablet ACS não aceita cadastro público. Conta só por convite (Core). */
exports.onExecutePreUserRegistration = async (event, api) => {
  if (event.client && event.client.client_id === "$ACS_ID") {
    api.access.deny("acs_signup_por_convite", "Cadastro só por convite da coordenação Next2U.");
  }
};
JS
)
    id=$(auth0 actions create --name "$ACTION_NAME" --trigger pre-user-registration --code "$code" --runtime node22 --json --no-input | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
    auth0 actions deploy "$id" --no-input >/dev/null
    # PATCH de bindings SUBSTITUI a lista: preserva as existentes e acrescenta a nova.
    auth0 api get actions/triggers/pre-user-registration/bindings --no-input | ID="$id" NAME="$ACTION_NAME" python3 -c '
import json, os, subprocess, sys
cur = [{"ref": {"type": "action_id", "value": b["action"]["id"]}, "display_name": b.get("display_name") or b["action"]["name"]}
       for b in json.load(sys.stdin).get("bindings", [])]
cur.append({"ref": {"type": "action_id", "value": os.environ["ID"]}, "display_name": os.environ["NAME"]})
subprocess.run(["auth0", "api", "patch", "actions/triggers/pre-user-registration/bindings", "--no-input",
                "--data", json.dumps({"bindings": cur})], check=True, stdout=subprocess.DEVNULL)
print("Action ligada em pre-user-registration (%d binding(s))." % len(cur))
'
    ;;

  --signup-connection)
    name="${2:?informe o nome da conexão}"
    cid=$(auth0 api get connections --no-input | NAME="$name" python3 -c "
import sys,json,os
print(next((c['id'] for c in json.load(sys.stdin) if c['name']==os.environ['NAME']),''))")
    [[ -n "$cid" ]] || { echo "Conexão '$name' não encontrada"; exit 1; }
    # PATCH de options substitui o objeto: lê, altera só disable_signup e devolve.
    body=$(auth0 api get "connections/$cid" --no-input | python3 -c '
import json,sys
c=json.load(sys.stdin); o=c.get("options",{}); o["disable_signup"]=True
print(json.dumps({"options":o}))')
    auth0 api patch "connections/$cid" --no-input --data "$body" >/dev/null
    echo "disable_signup=true na conexão '$name'. ATENÇÃO: vale para todos os apps dessa conexão."
    ;;

  *) echo "modo desconhecido: $MODE"; exit 2 ;;
esac
