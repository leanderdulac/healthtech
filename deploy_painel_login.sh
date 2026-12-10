#!/usr/bin/env bash
# Deploy / rollback do login do painel (PR #45) no Cloud Run healthtech-responsive.
# Rodar SÓ depois do ensaio do go-live e com o PR #45 mesclado na main.
#
#   ./deploy_painel_login.sh preflight   # checa merge, secrets, IAM e revisão atual (não muda nada)
#   ./deploy_painel_login.sh deploy      # build da main, nova revisão SEM tráfego (tag painel-login), modo optional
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
    --format='value(status.traffic[0].revisionName)'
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
  echo "  Secrets:"; secrets_ok || { echo "  Faltam secrets/IAM (rode scripts/setup_painel_auth0_app.sh)"; return 1; }
  rev=$(current_revision); echo "  Revisão com tráfego agora: $rev"
  [[ -f "$STATE_FILE" ]] || { echo "$rev" > "$STATE_FILE"; echo "  Rollback salvo em $STATE_FILE"; }
  echo "  Rollback aponta para: $(cat "$STATE_FILE")"
}

deploy() {
  preflight
  local src; src=$(mktemp -d /tmp/healthtech-main-XXXX)
  git -C "$REPO_DIR" worktree add -q --detach "$src" origin/main
  echo "== Build da main ($(git -C "$src" rev-parse --short HEAD)) em revisão sem tráfego (tag $TAG)"
  gcloud run deploy "$SERVICE" "${R[@]}" "${G[@]}" --quiet \
    --source "$src" \
    --no-traffic --tag "$TAG" \
    --update-env-vars "^|^DASHBOARD_AUTH_MODE=optional|DASHBOARD_BASE_URL=$BASE|DASHBOARD_AUTH0_DOMAIN=$AUTH0_DOMAIN|DASHBOARD_ADMIN_EMAILS=$ADMIN_EMAILS|DASHBOARD_READ_EMAILS=$READ_EMAILS|DASHBOARD_TRUST_ROLE_CLAIMS=false" \
    --update-secrets "DASHBOARD_AUTH0_CLIENT_ID=next2u-painel-auth0-client-id:latest,DASHBOARD_AUTH0_CLIENT_SECRET=next2u-painel-auth0-client-secret:latest,DASHBOARD_SESSION_SECRET=next2u-painel-session-secret:latest"
  git -C "$REPO_DIR" worktree remove --force "$src"
  smoke
  echo "Se o smoke passou: ./deploy_painel_login.sh promote"
}

tag_url() {
  gcloud run services describe "$SERVICE" "${R[@]}" "${G[@]}" --format=json \
    | python3 -c "import sys,json;print(next(t['url'] for t in json.load(sys.stdin)['status']['traffic'] if t.get('tag')=='$TAG'))"
}

smoke() {
  local u="${1:-$(tag_url)}"
  echo "== Smoke em $u"
  local fail=0
  for p in /api/health /dashboard/index.html /dashboard/login.html /api/v1/ops/fleet-summary /api/v1/ops/dashboard-bootstrap; do
    c=$(curl -s -o /dev/null -w '%{http_code}' "$u$p"); echo "  $p → $c"; [[ "$c" == 200 ]] || fail=1
  done
  me=$(curl -s "$u/api/v1/ops/auth/me"); echo "  /api/v1/ops/auth/me → $me"
  echo "$me" | grep -q '"configured":true' || { echo "  login NÃO configurado"; fail=1; }
  c=$(curl -s -o /dev/null -w '%{http_code}' "$u/api/v1/ops/auth/login"); echo "  /api/v1/ops/auth/login → $c (esperado 303)"
  [[ "$c" == 303 ]] || fail=1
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
  *) sed -n 2,15p "$0"; exit 1 ;;
esac
