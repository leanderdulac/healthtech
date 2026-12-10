#!/usr/bin/env bash
# Deploy / rollback do login do painel (PR #45) no Cloud Run healthtech-responsive.
# Rodar SÓ depois do ensaio do go-live e com o PR #45 mesclado na main.
#
#   ./deploy_painel_login.sh preflight   # checa merge, secrets, IAM e revisão atual (não muda nada)
#   ./deploy_painel_login.sh deploy      # build da main, nova revisão SEM tráfego (tag painel-login), modo required
#   ./deploy_painel_login.sh auth0       # depois de criar o app Auth0: liga client id/secret no serviço
#   ./deploy_painel_login.sh smoke       # testa a revisão tagueada
#   ./deploy_painel_login.sh promote     # 100% do tráfego para a revisão nova
#   ./deploy_painel_login.sh required    # depois que as 3 contas funcionarem: DASHBOARD_AUTH_MODE=required
#   ./deploy_painel_login.sh optional    # volta de required para optional
#   ./deploy_painel_login.sh off         # desliga o login (nova revisão, mesma imagem)
#   ./deploy_painel_login.sh rollback    # 100% do tráfego de volta para a revisão salva no preflight/deploy
#
# Só usa --update-env-vars / --update-secrets: o resto do ambiente do serviço é preservado.
# Nunca imprime valores de secret.
set -euo pipefail

PROJECT="healthtech-gcp-2026"
REGION="us-central1"
SERVICE="healthtech-responsive"
BASE="https://healthtech-responsive-5794833455.us-central1.run.app"
AUTH0_DOMAIN="dev-p77rvfq2qzt4y8qr.us.auth0.com"
ADMIN_EMAILS="leandro.mello@iainstituto.org.br,leanderdulac@gmail.com,rafaeldepaulafigo@gmail.com"
READ_EMAILS=""   # decisão 09/12: ninguém só-leitura
PR_COMMIT_MSG="feat(painel): login de usuário via Auth0"
TAG="painel-login"
SA="5794833455-compute@developer.gserviceaccount.com"
STATE_FILE="$HOME/.next2u_painel_login_rollback_revision"
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
G=(--project "$PROJECT" --billing-project="$PROJECT")
R=(--region "$REGION")

current_revision() {
  gcloud run services describe "$SERVICE" "${R[@]}" "${G[@]}" \
    --format=json | python3 -c "import sys,json;print(next(t['revisionName'] for t in json.load(sys.stdin)['status']['traffic'] if t.get('percent')==100))"
}

secrets_ok() {
  local ok=0
  for s in next2u-painel-auth0-client-id next2u-painel-auth0-client-secret next2u-painel-session-secret; do
    n=$(gcloud secrets versions list "$s" "${G[@]}" --filter=state=enabled --format='value(name)' 2>/dev/null | wc -l | tr -d ' ')
    acc=$(gcloud secrets get-iam-policy "$s" "${G[@]}" --format=json 2>/dev/null | grep -c "serviceAccount:$SA" || true)
    echo "  $s: versões ativas=$n, accessor SA=$([[ $acc -gt 0 ]] && echo sim || echo NÃO)"
    [[ "$n" -ge 1 && "$acc" -gt 0 ]] || ok=1
  done
  return $ok
}

preflight() {
  echo "== Preflight"
  git -C "$REPO_DIR" fetch -q origin main
  if git -C "$REPO_DIR" log origin/main --oneline -200 | grep -q "$PR_COMMIT_MSG"; then
    echo "  PR #45 está na main: sim"
  else
    echo "  PR #45 está na main: NÃO — mescle antes (gh pr ready 45 && gh pr merge 45)"; return 1
  fi
  rev=$(current_revision); echo "  Revisão com tráfego agora: $rev"
  [[ -f "$STATE_FILE" ]] || { echo "$rev" > "$STATE_FILE"; echo "  Rollback salvo em $STATE_FILE"; }
  echo "  Rollback aponta para: $(cat "$STATE_FILE")"
  echo "  Secrets:"; secrets_ok || { echo "  Faltam secrets/IAM (rode scripts/setup_painel_auth0_app.sh)"; return 1; }
}

has_version() {
  [[ $(gcloud secrets versions list "$1" "${G[@]}" --filter=state=enabled --format='value(name)' 2>/dev/null | wc -l | tr -d ' ') -ge 1 ]]
}

client_secrets_flag() {
  if has_version next2u-painel-auth0-client-id && has_version next2u-painel-auth0-client-secret; then
    echo "DASHBOARD_AUTH0_CLIENT_ID=next2u-painel-auth0-client-id:latest,DASHBOARD_AUTH0_CLIENT_SECRET=next2u-painel-auth0-client-secret:latest,"
  fi
}

deploy() {
  preflight || [[ "${FORCE_NO_AUTH0:-}" == 1 ]]
  local src; src=$(mktemp -d /tmp/healthtech-main-XXXX)
  git -C "$REPO_DIR" worktree add -q --detach "$src" origin/main
  local cs; cs=$(client_secrets_flag)
  [[ -n "$cs" ]] || echo "  AVISO: app Auth0 ainda sem secrets — login responde 503 até rodar ./deploy_painel_login.sh auth0"
  echo "== Build da main ($(git -C "$src" rev-parse --short HEAD)) em revisão sem tráfego (tag $TAG), modo ${MODE:-required}"
  gcloud run deploy "$SERVICE" "${R[@]}" "${G[@]}" --quiet \
    --source "$src" \
    --no-traffic --tag "$TAG" \
    --update-env-vars "^|^DASHBOARD_AUTH_MODE=${MODE:-required}|DASHBOARD_BASE_URL=$BASE|DASHBOARD_AUTH0_DOMAIN=$AUTH0_DOMAIN|DASHBOARD_ADMIN_EMAILS=$ADMIN_EMAILS|DASHBOARD_READ_EMAILS=$READ_EMAILS|DASHBOARD_TRUST_ROLE_CLAIMS=false" \
    --update-secrets "${cs}DASHBOARD_SESSION_SECRET=next2u-painel-session-secret:latest"
  git -C "$REPO_DIR" worktree remove --force "$src"
  smoke || true
  echo "Se o smoke passou: ./deploy_painel_login.sh promote"
}

auth0_secrets() {
  has_version next2u-painel-auth0-client-id && has_version next2u-painel-auth0-client-secret \
    || { echo "Rode antes: auth0 login && scripts/setup_painel_auth0_app.sh"; exit 1; }
  echo "== Liga client id/secret do Auth0 no serviço (nova revisão, mesma imagem)"
  gcloud run services update "$SERVICE" "${R[@]}" "${G[@]}" \
    --update-secrets "DASHBOARD_AUTH0_CLIENT_ID=next2u-painel-auth0-client-id:latest,DASHBOARD_AUTH0_CLIENT_SECRET=next2u-painel-auth0-client-secret:latest"
  smoke "$BASE" || true
}

tag_url() {
  gcloud run services describe "$SERVICE" "${R[@]}" "${G[@]}" --format=json \
    | python3 -c "import sys,json;print(next(t['url'] for t in json.load(sys.stdin)['status']['traffic'] if t.get('tag')=='$TAG'))"
}

smoke() {
  local u="${1:-$(tag_url)}"
  echo "== Smoke em $u (anônimo)"
  local fail=0
  chk() { local p=$1 want=$2; c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$u$p"); echo "  $p → $c (esperado $want)"; [[ "$want" == *"$c"* ]] || fail=1; }
  chk /api/health 200
  chk /dashboard/login.html 200
  chk /dashboard/index.html 303
  chk /dashboard/app.js 303
  chk /api/v1/ops/fleet-summary 401
  chk /openapi.json 401
  chk /api/v1/ops/devices/x 401
  chk /api/v1/wearables/batch-ingest 405
  c=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$u/api/v1/wearables/batch-ingest"); echo "  POST batch-ingest sem chave → $c (esperado 401)"; [[ $c == 401 ]] || fail=1
  me=$(curl -s "$u/api/v1/ops/auth/me"); echo "  /api/v1/ops/auth/me → $me"
  c=$(curl -s -o /dev/null -w '%{http_code}' "$u/api/v1/ops/auth/login"); echo "  /api/v1/ops/auth/login → $c (303 com Auth0 configurado, 503 sem)"
  return $fail
}

promote() {
  echo "== 100% do tráfego para a revisão tagueada $TAG"
  gcloud run services update-traffic "$SERVICE" "${R[@]}" "${G[@]}" --to-tags "$TAG=100"
  smoke "$BASE"
  echo "Teste agora no navegador: $BASE/dashboard/login.html com as 3 contas."
}

set_mode() {
  echo "== DASHBOARD_AUTH_MODE=$1 (nova revisão, mesma imagem, tráfego vai para ela)"
  gcloud run services update "$SERVICE" "${R[@]}" "${G[@]}" --update-env-vars "DASHBOARD_AUTH_MODE=$1"
  smoke "$BASE" || true
}

rollback() {
  [[ -f "$STATE_FILE" ]] || { echo "Sem $STATE_FILE. Revisão anterior conhecida: healthtech-responsive-00071-wos"; exit 1; }
  rev=$(cat "$STATE_FILE")
  echo "== Rollback: 100% para $rev"
  gcloud run services update-traffic "$SERVICE" "${R[@]}" "${G[@]}" --to-revisions "$rev=100"
  curl -s -o /dev/null -w "  /api/health → %{http_code}\n" "$BASE/api/health"
}

case "${1:-}" in
  preflight) preflight ;;
  deploy) deploy ;;
  smoke) smoke "${2:-}" ;;
  promote) promote ;;
  required) set_mode required ;;
  optional) set_mode optional ;;
  off) set_mode off ;;
  rollback) rollback ;;
  auth0) auth0_secrets ;;
  *) sed -n 2,15p "$0"; exit 1 ;;
esac
