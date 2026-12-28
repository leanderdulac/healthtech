# Changelog

Formato baseado em [Keep a Changelog](https://keepachangelog.com/). O projeto segue versionamento por feature documentada em [`FEATURES.md`](FEATURES.md).

## [Unreleased]

### Changed
- **Código curto de vínculo do relógio** — gerar um código novo expira os pendentes anteriores do mesmo paciente (`expires_at` da migração 022, sem coluna nova). A resposta de geração ganha `deep_link` e `share_message` sem PII. `POST /api/v1/wearables/link-codes/redeem` limita tentativas por IP (`RATE_LIMIT_LINK_CODE_REDEEM`). Não há modelo Meta/SM Click aprovado para envio do código; o catálogo `wa-care-v1-2026-12-10` permanece intacto.

### Added
- **Lembretes WhatsApp agrupados por horário** — várias medicações no mesmo HH:MM viram uma mensagem (`conteudo` lista as instruções no modelo já aprovado); o limite diário conta horários distintos, não medicação × horário; ativação ACS de paciente polimedicado é atômica.
- **Conector SM Click** — `deferred_same_recipient` adia e retenta em vez de marcar `FAILED` definitivo.
- **Detalhe do paciente** — `GET /api/v1/acs/patients/{id}` e `GET /api/v1/patients/{id}` devolvem `linked_device_id` e `risk_input`.
- **Posologia, ativação WhatsApp, telefone BR e edição Hígia** — parser reconhece `1cp ao dia`, `1pc ao dia`, `1cp de 12h em 12h` e intervalos `8/8h`/`6/6h`; ativação com 0 agendas ou sem consentimento responde 422; telefone com `0` no DDD ou 12 dígitos deixa de descartar o consentimento do paciente; `GET`/`PATCH /api/v1/acs/patients/{id}` aceitam `care_plan:write`; comando `SET_MEDICATION_REMINDER_TIMES`.
- **Vínculo operacional do relógio e lembretes WhatsApp do cadastro ACS** — lista de devices sem PII, bind/unbind no prontuário, `/latest` pelo `device_id` vinculado, opt-in WhatsApp no ACS e ativação com conciliação da enfermagem. Contrato: `docs/contracts/ACS_DEVICE_LINK_AND_WHATSAPP_REMINDERS.md`. Migração `020_acs_whatsapp_reminders_opt_in.sql`.
- **Governança clínica da IA (18/12/2026)** — override humano obrigatório ao descartar, sobrescrever ou encerrar alerta (`override_reason` + `actor_role`, migração 017 `ops_alert_overrides`); scorecard agregado por município/UBS (`GET /api/v1/scorecard`, `GET /api/v1/ops/scorecard`, aba no painel) sem PII; documento `docs/GOVERNANCA_CLINICA_IA.md`.
- **Frequência respiratória e idade na matriz (10/12/2026)** — campo opcional `respiratory_rate` no ingest (sem migração); regras `fr_001`–`fr_003` com cortes NEWS2; idade (`patient_context.age_years`/`birth_date`) como modificador que só promove (`id_001` febre ≥65 anos; ★→★★ em hipoglicemia e queda ≥65 anos). As 23 regras R2 "isoladas" ficam como estão, com decisão documentada por regra. Detalhes: `docs/next2u/revisao_isolada_fr_idade_2026-12-10.md`
- **Idempotência no ingest de wearables (secure)** — `client_reading_id` / `Idempotency-Key` / chave natural; resend não duplica; batch com `results[]` por item (`accepted`/`duplicate`/`rejected`). Contrato: `docs/contracts/WEARABLE_INGEST_IDEMPOTENCY.md`
- **Leituras duráveis** — tabela `wearable_readings` no Postgres operacional (`DATABASE_URL`, Cloud SQL `healthtech-pg`); migração `saude_responsiva_secure/migrations/001_wearable_readings.sql`. Sem URL: memória. URL setada e banco caído: ingest/latest/history 503.
- **Vendor `src.ops` na imagem secure** — `timestamps`, `patients_routes`, `operational_patients`, `live_devices`, `device_registry` em `_vendor_src/` (ingest + GET `/api/v1/patients`; `--check` pega drift). Sem live_watch_bridge.
- **Caminho crítico vs laboratório** — `docs/CRITICAL_PATH.md`, marker pytest `critical`/`research`, CI exige `pytest -m critical` + vendor sync
- **Vendor sync** — `scripts/sync_secure_vendor.py` (imagem secure não fica com regras stale)
- **Companion Android MVP** — módulo Gradle `:client` (única fonte Retrofit), app Compose, outbox, **simulador BLE** (`ingest_source=ble_sim`) e gancho HBand SDK que não finge pairing
- **Conexões honestas** — `GET /api/v1/connections/{status,public}` distingue HTTP / simulado / BLE físico
- **Apoio à decisão** — `decision_support` em alertas; linhas ACS/enfermeira marcadas `mandatory: false`

### Changed
- **Wearable durable store (Postgres)** — `CAST(:extra AS jsonb)` / `CAST(:frame AS jsonb)` no lugar de `:extra::jsonb` (bind do SQLAlchemy). Chave natural em colunas estruturadas, sem `split(":")` no timestamp ISO. Suíte secure corre em PostgreSQL real e SQLite (`WEARABLE_TEST_DB`).
- **Deploy Cloud SQL (secure)** — `APP_MODE=secure` agora passa `--add-cloudsql-instances` quando `DATABASE_URL` está definido (mesmo comportamento do modo full; evita 503 em `GET /api/v1/patients` por socket Unix não montado)
- Pesos `.pkl`/`.pt`/`.joblib` e `data/chroma_db/` deixam de ser versionados
- Companion não embute URL de produção nem chave de teste no APK (default debug `http://10.0.2.2:8080`)
- CSP path-aware (API `default-src 'none'`; dashboard/docs permitem Chart.js/fonts)

### Previously added
- **Deploy Cloud Run** — `deploy_to_gcp.sh` preserva `SECRET_SALT` e injeta `VERTEX_*` de `deploy_state.json`; `SKIP_PREP=true` para redeploy rápido
- **Smoke online** — `run_online_smoke.py` valida Cloud Run (`/api/health` + ingest) e Vertex (IsolationForest + TCN); relatório em `data/vertex_deploy/online_smoke_last.json`
- **Vertex AI — IsolationForest online** — deploy do detector de anomalias no Endpoint Vertex + cliente `VertexOnlineDetector` no monólito; estado em `data/vertex_deploy/deploy_state.json`
- **Vertex AI — TCN custom container** — serving self-contained multi-horizonte (6h/24h/72h)
  - `src/integrations/vertex/deploy/tcn_server.py` — runtime + `/health` + `/predict` (contrato Vertex)
  - `src/integrations/vertex/deploy/Dockerfile.tcn` — imagem CPU (torch + flask)
  - `src/integrations/vertex/deploy/deploy_tcn_custom.py` — package → GCS → Artifact Registry → Model/Endpoint (não sobrescreve IF)
  - `run_vertex_deploy.py` — wrapper CLI (`--smoke-only`, `--deploy`, `--skip-build`)
  - Scaler portátil `temporal_scaler.json` (evita mismatch sklearn no container)
  - Testes: `tests/test_tcn_server.py`
- **Matriz de alertas clínicos + FP** — 51 regras (PA/SpO2/temp/glicemia/FC/passos-sono), dataset sintético, classificador `data/models/alert_matrix_classifier.pkl` (`run_alert_matrix_training.py`)
- **Ingest em tempo real** — `clinical_alerts` em `POST /api/v1/wearables/ingest` (monólito + secure) via `alert_ingest.py`; suprime FP e reforça anomalia quando regra crítica bate
- **HBand / Veepoo companion** — contrato OpenAPI `docs/openapi/hband-wearable.yaml`
- `HBandNormalizer` + `HBandCompanionAdapter` (`src/ingestion/real/hband_*`)
- Métricas Bronze: `blood_pressure_sys/dia`, `calories`, `distance_km`
- Checklist companion Android: `docs/HBAND_COMPANION_CHECKLIST.md` (backend ready / app MVP + simulador BLE)
- Testes: `tests/test_hband_normalizer.py`; registry ingestão fonte `hband`
- Pacote `saude_responsiva_secure/` — factory secure unificada, RBAC scopes, anti-IDOR, rate limit, audit log, LGPD; deploy dual `APP_MODE=full|secure`
- **F20** — Teoria e Algoritmos do Espaço BMO (Bounded Mean Oscillation) e VMO (`src/signal_processing/bmo_analysis.py`)
  - Denoising 1D adaptativo e filtragem 2D de imagens médicas (RM, TC, Ultrassom) preservando bordas sem efeito escada (*staircasing*).
  - Perfil multiescala BMO e índice VMO no `FractalChaosAnalyzer` e `HRVAnalyzer`.
  - Detector preditivo de anomalias `BMOAnomalyDetector` para UTI e wearables.
  - Endpoints REST `/api/v1/signal/bmo-analysis`, `/api/v1/signal/bmo-denoise`, `/api/v1/hrv/bmo-metrics` e WebSocket streaming.
- **Hardening de segurança** — `src/security/auth.py` (API key `X-API-Key`, CORS restrito, validação de `SECRET_SALT`)

- Auth nas APIs `health-aggregator` e `src/api_server.py` (REST + WebSocket `?api_key=`)
- Endpoint público `/api/health` e `/health` para probes
- Suite de testes `tests/` + `pytest.ini` + `requirements-dev.txt`
- CI GitHub Actions (`.github/workflows/ci.yml`)
- Dockerfile multi-stage com usuário não-root, HEALTHCHECK e uvicorn
- Deploy GCP exige `API_KEY`/`SECRET_SALT`; auth pública opt-in (`ALLOW_UNAUTHENTICATED`)
- **F18** — Dashboard glassmórfico, signal processing avançado, phantom data EKF/UKF, rede bayesiana, anomaly ensemble
- **F17** — Framework de produção (`src/integrations/production/`, `run_production_pipeline.py`)
- Ingestão real: Apple Health, Google Fit, BLE (`src/ingestion/real/`, `run_real_ingestion.py`)
- Integração clínica FHIR Server (`src/integrations/clinical/`, `run_clinical_sync.py`)
- Deploy Vertex AI dos 3 TCNs + IsolationForest (`src/integrations/vertex/deploy/`, `run_vertex_deploy.py`)
- Conformal prediction multi-horizonte (`run_conformal_calibration.py`)
- Validação clínica com relatório JSON (`run_clinical_validation.py`)
- Fase 9 no VertexIntegrationOrchestrator
- **F16** — Modelo temporal TCN+BiLSTM com features ghost+fuzzy (`run_temporal_training.py`)
- Predição multi-horizonte: 6h, 24h, 72h com BCE ponderada e early stopping
- **F15** — Inteligência clínica preditiva multimodal (`src/clinical_intelligence/`, `run_clinical_prediction.py`)
- Filtragem Kalman+Hampel, sinais fantasmas, fuzzy Mamdani, fusão Bayesiana, CUSUM
- Fase 8 no VertexIntegrationOrchestrator para predição com lead time
- **F14** — Módulo hemodinâmica grad/div/curl (`src/hemodynamics/`, `run_hemodynamics_analysis.py`)
- Simulador vascular 3D com cenários: normal, stenosis, aneurysm, turbulent
- Detecção de irregularidades (gradiente, divergência, curl) + alertas FHIR
- Fase 7 no VertexIntegrationOrchestrator para análise hemodinâmica
- **F13** — Ontologia médica integrada (`src/ontology/`, `run_ontology_integration.py`)
- Features ML enriquecidas com domínios ontológicos (`ont_cardiovascular`, etc.)
- FHIR CodeSystem exportado a partir da ontologia USP
- Fase 6 no VertexIntegrationOrchestrator para sync de ontologia
- **F12** — Scraper USP Teses de Medicina (`src/scraping/usp_teses/`, `run_usp_scraper.py`)
- Construtor de ontologia a partir de palavras-chave e áreas de concentração
- Corpus NLP (`training_corpus.txt`) para treino de modelos
- **F08** — Módulo FHIR R4/HL7 (`src/fhir/`) com terminologias LOINC, UCUM, SNOMED CT
- **F09** — Exportação FHIR: Bundle JSON, NDJSON bulk (`run_fhir_export.py`)
- **F10** — Tabela BigQuery `fhir_resources` com JSON nativo FHIR
- **F07** — Anonimização aprimorada com perfil HL7 de-identification
- Documentação: `README.md`, `docs/ARCHITECTURE.md`, `docs/FEATURES.md`, `docs/CHANGELOG.md`
- Diagrama `docs/diagrams/05-fhir-hl7.mmd`
- Variáveis de ambiente FHIR em `.env.example`
- Dependência `fhir.resources>=7.0.0,<8.0.0`

### Changed
- `DatalakeOrchestrator` exporta Bundle FHIR automaticamente após pipeline
- `BigQueryBridge` sincroniza `fhir_resources` além de tabelas legadas
- `bigquery_setup.py` provisiona schema FHIR nativo
- `data_generator.py` gera recursos FHIR com códigos LOINC
- `fluxo-completo.mmd` atualizado com fases FHIR
- Anonimização FHIR: remove `city` do endereço (minimização LGPD)
- `health-aggregator` default DB = SQLite local; PostgreSQL via `DATABASE_URL`
- `requirements.txt` sem duplicatas; ranges alinhados ao aggregator
- `.gitignore` ignora `data/chroma_db/` e `data/lake/`

### Fixed
- Compatibilidade `fhir.resources` v7 (R4) via `src/fhir/compat.py`
- IDs de Device normalizados para pattern FHIR `[A-Za-z0-9\-.]+`
- Import circular entre `datalake` e `fhir` resolvido com lazy import
- `datetime.utcnow()` substituído por `datetime.now(timezone.utc)` no aggregator/API

---

## [0.2.0] — 2026-06

### Added
- **F05** — Integração Vertex AI (treino, online, batch)
- **F06** — BigQuery Bridge com fallback local
- `run_vertex_integration.py`, `run_datalake_pipeline.py`
- `src/integrations/vertex/` — orquestrador, pipelines, feature builder
- Documentação visual: `docs/diagrams/`, apresentação PPTX

---

## [0.1.0] — 2026-06

### Added
- **F01** — Datalake Medallion (Bronze → Silver → Gold)
- **F02** — Simulação de telemetria 24h multi-wearable
- **F03** — Quality Gates entre camadas
- **F04** — Camada de extração (timeline, vitals, anomalias, coorte)
- **F11** — Reconciliação multi-sensor
- `main_simulation.py`, `src/datalake/`, `src/ml_pipeline/`