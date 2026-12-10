#!/bin/bash
# deploy_to_gcp.sh — Deploy automatizado no GCP / Cloud Run (com hardening)
# Suporta APP_MODE=full (monólito) ou APP_MODE=secure (API enxuta)
set -euo pipefail

# ==============================================================================
# CONFIGURAÇÕES
# ==============================================================================
DEFAULT_PROJECT=$(gcloud config get-value project 2>/dev/null || echo "")
GCP_PROJECT_ID=${GCP_PROJECT_ID:-"$DEFAULT_PROJECT"}
GCP_PROJECT_ID=${GCP_PROJECT_ID:-"healthtech-gcp-2026"}
GCP_REGION=${GCP_REGION:-"us-central1"}
# full | secure
APP_MODE=${APP_MODE:-"full"}
if [[ "$APP_MODE" != "full" && "$APP_MODE" != "secure" ]]; then
  echo "ERRO: APP_MODE deve ser 'full' ou 'secure' (recebido: $APP_MODE)"
  exit 1
fi

if [[ "$APP_MODE" == "secure" ]]; then
  SERVICE_NAME=${SERVICE_NAME:-"healthtech-secure-api"}
  MEMORY=${MEMORY:-"1Gi"}
  CPU=${CPU:-"1"}
  SOURCE_DIR=${SOURCE_DIR:-"./saude_responsiva_secure"}
else
  SERVICE_NAME=${SERVICE_NAME:-"healthtech-responsive"}
  MEMORY=${MEMORY:-"4Gi"}
  CPU=${CPU:-"1"}
  SOURCE_DIR=${SOURCE_DIR:-"."}
fi

# IAM: preferir false em produção real (somente identidades autenticadas no Cloud Run).
ALLOW_UNAUTHENTICATED=${ALLOW_UNAUTHENTICATED:-"true"}
# Chaves: NUNCA commitar valores reais. Exija env ou Secret Manager.
if [[ -z "${API_KEY:-}" || -z "${INGEST_API_KEY:-}" || -z "${READ_API_KEY:-}" ]]; then
  echo "AVISO: API_KEY / INGEST_API_KEY / READ_API_KEY não definidos."
  echo "        Defina-os no ambiente ou use Secret Manager antes do deploy de produção."
fi
API_KEY=${API_KEY:-""}
INGEST_API_KEY=${INGEST_API_KEY:-""}
READ_API_KEY=${READ_API_KEY:-""}
if [[ -z "$API_KEY" || -z "$INGEST_API_KEY" ]]; then
  echo "ERRO: defina API_KEY e INGEST_API_KEY (openssl rand -hex 32)."
  exit 1
fi
READ_API_KEY=${READ_API_KEY:-"$API_KEY"}
# SECRET_SALT: preserve existing Cloud Run value when unset (stable FHIR hashes)
if [[ -z "${SECRET_SALT:-}" ]]; then
  EXISTING_SALT=$(gcloud run services describe "$SERVICE_NAME" \
    --region "$GCP_REGION" --project "$GCP_PROJECT_ID" --format=json 2>/dev/null \
    | python3 -c "
import json,sys
try:
    d=json.load(sys.stdin)
    envs=d['spec']['template']['spec']['containers'][0].get('env') or []
    print(next((e['value'] for e in envs if e.get('name')=='SECRET_SALT'), ''), end='')
except Exception:
    pass
" || true)
  if [[ -n "${EXISTING_SALT:-}" ]]; then
    SECRET_SALT="$EXISTING_SALT"
    echo "Reusando SECRET_SALT do serviço Cloud Run existente."
  else
    SECRET_SALT=$(openssl rand -hex 32 2>/dev/null || echo "healthtech_strong_salt_$(date +%s)")
    echo "Gerando novo SECRET_SALT."
  fi
fi
CORS_ORIGINS=${CORS_ORIGINS:-"https://healthtech-responsive-5794833455.us-central1.run.app,http://localhost:8000"}
# Skip BigQuery/Chroma pré-deploy (redeploy rápido só da API)
SKIP_PREP=${SKIP_PREP:-"false"}

if [[ -z "$GCP_PROJECT_ID" || "$GCP_PROJECT_ID" == "project-placeholder" ]]; then
  echo "ERRO: defina GCP_PROJECT_ID com o ID real do projeto."
  exit 1
fi

STAGING_BUCKET="gs://${GCP_PROJECT_ID}-vertex-staging"

# Vertex endpoints a partir de deploy_state.json (não perder no --set-env-vars)
DEPLOY_STATE="${DEPLOY_STATE:-data/vertex_deploy/deploy_state.json}"
if [[ -f "$DEPLOY_STATE" ]]; then
  VERTEX_ENDPOINT_ID=${VERTEX_ENDPOINT_ID:-$(python3 -c "import json;print(json.load(open('$DEPLOY_STATE')).get('VERTEX_ENDPOINT_ID') or '')" 2>/dev/null || true)}
  VERTEX_MODEL_NAME=${VERTEX_MODEL_NAME:-$(python3 -c "import json;print(json.load(open('$DEPLOY_STATE')).get('VERTEX_MODEL_NAME') or '')" 2>/dev/null || true)}
  VERTEX_TCN_ENDPOINT_ID=${VERTEX_TCN_ENDPOINT_ID:-$(python3 -c "import json;print(json.load(open('$DEPLOY_STATE')).get('VERTEX_TCN_ENDPOINT_ID') or '')" 2>/dev/null || true)}
fi
VERTEX_ENDPOINT_ID=${VERTEX_ENDPOINT_ID:-""}
VERTEX_MODEL_NAME=${VERTEX_MODEL_NAME:-""}
VERTEX_TCN_ENDPOINT_ID=${VERTEX_TCN_ENDPOINT_ID:-""}

echo "========================================================================"
echo " INICIANDO DEPLOY NA NUVEM (GCP & VERTEX AI) "
echo "========================================================================"
echo "Projeto GCP ID: $GCP_PROJECT_ID"
echo "Região:         $GCP_REGION"
echo "Bucket GCS:     $STAGING_BUCKET"
echo "Serviço Cloud Run: $SERVICE_NAME"
echo "APP_MODE:       $APP_MODE"
echo "Source:         $SOURCE_DIR"
echo "Memória/CPU:    $MEMORY / $CPU"
echo "Auth público:   $ALLOW_UNAUTHENTICATED"
echo "========================================================================"

echo "Habilitando APIs do GCP..."
gcloud services enable \
    run.googleapis.com \
    cloudbuild.googleapis.com \
    artifactregistry.googleapis.com \
    aiplatform.googleapis.com \
    bigquery.googleapis.com \
    secretmanager.googleapis.com \
    storage.googleapis.com --project="$GCP_PROJECT_ID"

if [[ "$APP_MODE" == "full" && "$SKIP_PREP" != "true" ]]; then
  echo "Garantindo Bucket GCS para Staging e Modelos..."
  if ! gsutil ls -b "$STAGING_BUCKET" >/dev/null 2>&1; then
      gsutil mb -l "$GCP_REGION" "$STAGING_BUCKET"
      echo "Bucket $STAGING_BUCKET criado com sucesso."
  else
      echo "Bucket $STAGING_BUCKET já existe."
  fi

  echo "Provisionando infraestrutura do BigQuery Data Lake..."
  export GCP_PROJECT_ID="$GCP_PROJECT_ID"
  python src/data_warehouse/bigquery_setup.py

  echo "Ingerindo base de conhecimento USP inicial para o GCS (se CSV existir)..."
  export GCS_STAGING_BUCKET="$STAGING_BUCKET"
  if [[ -f teses_usp_saude.csv ]]; then
    python src/data_warehouse/datalake_manager.py
  else
    echo "Aviso: teses_usp_saude.csv não encontrado — pulando ingestão inicial."
  fi

  echo "Indexando corpus no ChromaDB (opcional)..."
  python -c "
from src.ml_pipeline.slm_search_engine import SLMSearchEngine
from src.data_warehouse.datalake_manager import DataLakeManager
dl = DataLakeManager(lake_path='data/lake')
slm = SLMSearchEngine()
try:
    slm.index_datalake(dl)
except Exception as e:
    print('Indexação pulada/falhou (não bloqueante):', e)
" || true
elif [[ "$APP_MODE" == "full" && "$SKIP_PREP" == "true" ]]; then
  echo "SKIP_PREP=true — pulando BigQuery/GCS/Chroma (redeploy só do container)."
else
  echo "Modo secure: pulando BigQuery/GCS/Chroma pré-deploy (API enxuta)."
fi

AUTH_FLAG="--allow-unauthenticated"
AUTH_DISABLED_VAL="false"

# Rate limits: wearables em streaming + flushes de outbox (override via env)
RATE_LIMIT_DEFAULT=${RATE_LIMIT_DEFAULT:-"120/minute"}
RATE_LIMIT_INGEST=${RATE_LIMIT_INGEST:-"300/minute"}
RATE_LIMIT_BATCH=${RATE_LIMIT_BATCH:-"60/minute"}
RATE_LIMIT_ADMIN=${RATE_LIMIT_ADMIN:-"10/minute"}
# Bridge dashboard (full) → secure-api (ingest do companion)
SECURE_API_BASE_URL=${SECURE_API_BASE_URL:-"https://healthtech-secure-api-5794833455.us-central1.run.app"}
# A chave de leitura do monólito também lê a frota na API segura.
SECURE_READ_API_KEY=${SECURE_READ_API_KEY:-${READ_API_KEY}}

ALLOWED_PATIENT_IDS=${ALLOWED_PATIENT_IDS:-"*"}
CLOUDSQL_INSTANCE=${CLOUDSQL_INSTANCE:-"${GCP_PROJECT_ID}:us-central1:healthtech-pg"}
DATABASE_URL=${DATABASE_URL:-""}

# Delimitador ~ : o @ da URL do Postgres quebraria o delimitador padrão @.
ENV_VARS="^~^GCP_PROJECT_ID=${GCP_PROJECT_ID}~GCS_STAGING_BUCKET=${STAGING_BUCKET}~GCP_LOCATION=${GCP_REGION}~ENVIRONMENT=production~APP_MODE=${APP_MODE}~AUTH_DISABLED=${AUTH_DISABLED_VAL}~API_KEY=${API_KEY}~ADMIN_API_KEY=${API_KEY}~INGEST_API_KEY=${INGEST_API_KEY}~READ_API_KEY=${READ_API_KEY}~SECRET_SALT=${SECRET_SALT}~CORS_ORIGINS=${CORS_ORIGINS}~RATE_LIMIT_DEFAULT=${RATE_LIMIT_DEFAULT}~RATE_LIMIT_INGEST=${RATE_LIMIT_INGEST}~RATE_LIMIT_BATCH=${RATE_LIMIT_BATCH}~RATE_LIMIT_ADMIN=${RATE_LIMIT_ADMIN}~SECURE_API_BASE_URL=${SECURE_API_BASE_URL}~SECURE_READ_API_KEY=${SECURE_READ_API_KEY}~ALLOWED_PATIENT_IDS=${ALLOWED_PATIENT_IDS}"
if [[ -n "$DATABASE_URL" ]]; then
  ENV_VARS="${ENV_VARS}~DATABASE_URL=${DATABASE_URL}"
fi
if [[ -n "$VERTEX_ENDPOINT_ID" ]]; then
  ENV_VARS="${ENV_VARS}~VERTEX_ENDPOINT_ID=${VERTEX_ENDPOINT_ID}"
fi
if [[ -n "$VERTEX_MODEL_NAME" ]]; then
  ENV_VARS="${ENV_VARS}~VERTEX_MODEL_NAME=${VERTEX_MODEL_NAME}"
fi
if [[ -n "$VERTEX_TCN_ENDPOINT_ID" ]]; then
  ENV_VARS="${ENV_VARS}~VERTEX_TCN_ENDPOINT_ID=${VERTEX_TCN_ENDPOINT_ID}"
fi
echo "Vertex IF:  ${VERTEX_ENDPOINT_ID:-'(não definido)'}"
echo "Vertex TCN: ${VERTEX_TCN_ENDPOINT_ID:-'(não definido)'}"
echo "Pacientes READ: ${ALLOWED_PATIENT_IDS}"
echo "Cloud SQL:      ${CLOUDSQL_INSTANCE}"
if [[ -n "$DATABASE_URL" ]]; then
  echo "DATABASE_URL:   definida (valor oculto)"
else
  echo "DATABASE_URL:   (não definida — /patients retorna 503)"
fi

echo "Compilando imagem Docker e enviando para o Google Cloud Run..."
# Cloud SQL unix socket: both APP_MODE=secure and full must pass
# --add-cloudsql-instances when DATABASE_URL is set (default instance
# ${GCP_PROJECT_ID}:us-central1:healthtech-pg). Omitting this on secure
# left run.googleapis.com/cloudsql unset and GET /api/v1/patients 503'd.
SQL_FLAG=()
if [[ -n "$DATABASE_URL" ]]; then
  SQL_FLAG=(--add-cloudsql-instances "$CLOUDSQL_INSTANCE")
fi
if [[ "$APP_MODE" == "secure" ]]; then
  echo "Sincronizando vendor clinical_intelligence + clinical_rag + ops → ${SOURCE_DIR}/_vendor_src/ e _vendor_data/"
  python3 scripts/sync_secure_vendor.py
  python3 scripts/sync_secure_vendor.py --check
  # Imagem enxuta a partir de saude_responsiva_secure/Dockerfile
  gcloud run deploy "$SERVICE_NAME" \
      --quiet \
      --source "$SOURCE_DIR" \
      --region "$GCP_REGION" \
      --platform managed \
      $AUTH_FLAG \
      --set-env-vars "$ENV_VARS" \
      "${SQL_FLAG[@]}" \
      --port 8080 \
      --memory "$MEMORY" \
      --cpu "$CPU" \
      --project="$GCP_PROJECT_ID"
else
  # Monólito full a partir do Dockerfile raiz (APP_MODE=full)
  gcloud run deploy "$SERVICE_NAME" \
      --quiet \
      --source "$SOURCE_DIR" \
      --region "$GCP_REGION" \
      --platform managed \
      $AUTH_FLAG \
      --set-env-vars "$ENV_VARS" \
      "${SQL_FLAG[@]}" \
      --port 8080 \
      --memory "$MEMORY" \
      --cpu "$CPU" \
      --project="$GCP_PROJECT_ID"
fi

echo "========================================================================"
echo " DEPLOY CONCLUÍDO "
echo "========================================================================"
SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --platform managed \
  --region "$GCP_REGION" \
  --format 'value(status.url)' \
  --project="$GCP_PROJECT_ID")
echo "URL: $SERVICE_URL"
echo "Modo: $APP_MODE"
echo "Health: curl -s ${SERVICE_URL}/api/health"
echo "Lembrete: envie header X-API-Key nas requisições REST."
echo ""
echo "Exemplos:"
echo "  APP_MODE=full   ./deploy_to_gcp.sh   # monólito + dashboard"
echo "  APP_MODE=secure ./deploy_to_gcp.sh   # API secure enxuta"
echo "========================================================================"
