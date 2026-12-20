# Termo de consentimento (LGPD) e cadastro ampliado do paciente — API do ACS

Última revisão: 16/12/2026 (PR "cadastro com CPF + termo LGPD no servidor"). Este documento descreve o que o código faz.
Ele **não** substitui o RIPD nem o parecer do encarregado (DPO), e não declara conformidade certificada.

## 1. O que muda no cadastro

- Obrigatórios continuam só **nome completo** (2 a 120 caracteres) e **território** (vem da lotação do ACS).
- Campos opcionais novos em `PatientCreate`/`PatientPatch` (`src/acs/routes.py`):
  `cpf`, `mother_name`, `birth_date`, `sex`, `address`, `record_number`, `functional_status`.
- **CNS não é aceito nem guardado** (decisão de 16/12/2026: só CPF). Enviar `cns` resulta em 422 (`extra=forbid`).
- CPF: aceita com ou sem máscara, guarda só os 11 dígitos e é validado pelos **dois dígitos verificadores**
  (sequências repetidas são recusadas). Vazio vira `null` e não bloqueia o cadastro.
- Duplicidade: se já existir paciente com o mesmo CPF **no mesmo território** (município + UBS + microárea),
  o Core responde `409 ACS_PATIENT_CPF_DUPLICATE` com `existing_patient_id` (o ACS já enxerga esse paciente).
  A busca usa `cpf_bidx` (HMAC com `FIELD_BLIND_INDEX_KEY`), nunca o CPF em claro. Cadastro sem CPF nunca é barrado.
- Sexo: `FEMALE | MALE | INTERSEX | NOT_INFORMED`. Situação funcional:
  `INDEPENDENT | PARTIALLY_DEPENDENT | DEPENDENT_NOT_BEDRIDDEN | BEDRIDDEN`. Nascimento: AAAA-MM-DD, entre 1900 e hoje.

### Proteção desses dados

- Todos os campos cadastrais são **cifrados em repouso** (AES-GCM, R8, `FIELD_ENCRYPTION_KEY`) com AAD por campo.
- A lista `GET /api/v1/acs/patients` não devolve esses campos (minimização); só o detalhe do paciente devolve.
- Acesso continua restrito ao território do ACS (filtro no WHERE). Fora do território a resposta é 404.
- Nada disso vai para log: os logs só têm hash do ator e do recurso. O teste `test_no_pii_in_logs` cobre isso.
- Sem a migração 016 o Core **recusa** (503 `ACS_REGISTRY_SCHEMA_MISSING`) em vez de descartar dados em silêncio.

## 2. Termo de consentimento

### Rotas

| Rota | Quem | O que faz |
|---|---|---|
| `POST /api/v1/acs/patients/{patient_id}/consents` | ACS com lotação no território do paciente | Envia a foto do termo (data URI JPEG/PNG, até 3 MiB), `term_version`, `sha256` opcional (conferido) e `captured_at`. Exige `Idempotency-Key`. |
| `GET /api/v1/acs/patients/{patient_id}/consents` | ACS do território | Lista metadados (sem imagem e sem caminho do objeto). |
| `POST /api/v1/acs/patients/{patient_id}/consents/{consent_id}/revoke` | ACS do território | Revoga (motivo opcional, guardado cifrado). |
| `GET /api/v1/admin/acs/consents/{consent_id}/signed-url` | Chave com escopo `admin` | Emite **URL assinada V4 de 5 minutos** para ver a imagem. Cada emissão gera auditoria `consent.read_url`. |
| `POST /api/v1/admin/acs/consents/{consent_id}/revoke` | Chave com escopo `admin` | Revoga pelo canal do titular/encarregado. |

### Registro (`acs_patient_consents`, migração 016)

Cada termo gera uma linha com: paciente, território, `collected_by` (hash do ACS que coletou),
`collected_at` (hora do servidor, UTC), `captured_at` (hora da foto no aparelho), `term_version`,
**finalidade**, **base legal**, bucket/caminho do objeto, tipo, tamanho, **SHA-256 do arquivo** e status
(`ACTIVE`/`REVOKED`, com `revoked_at`, `revoked_by` e motivo cifrado).

- Finalidade gravada: cadastro e acompanhamento de saúde no programa Next2U/Higia (visitas do ACS,
  monitoramento remoto, alertas clínicos e contato da equipe de cuidado).
- Base legal gravada: LGPD art. 11, II, "f" (tutela da saúde) e art. 11, I (consentimento específico e destacado
  do titular ou responsável legal, registrado no termo).
- O texto do termo é versionado pelo app (`term_version`, ex.: `v1-2026-12`). Mudou o texto, sobe a versão.

### Armazenamento da imagem

- Bucket `gs://healthtech-gcp-2026-acs-consents` (região `southamerica-east1`, São Paulo), configurado com:
  - **Public access prevention = enforced** e **uniform bucket-level access** (sem ACL por objeto);
  - criptografia padrão do Google (AES-256 gerenciada pelo Google). CMEK não foi ligado nesta versão (exige
    chave KMS dedicada e rotação; fica como melhoria);
  - IAM só para a conta de serviço da API (`roles/storage.objectAdmin` no bucket). Para assinar URLs ela tem
    `roles/iam.serviceAccountTokenCreator` sobre si mesma (assinatura via IAM signBlob, sem chave privada em disco);
  - nome do objeto opaco (`acs-consents/CON-....jpg`), sem nome, CPF ou id do paciente; `Cache-Control: private, no-store`.
- Variável na API: `ACS_CONSENT_BUCKET=healthtech-gcp-2026-acs-consents`. Sem ela, o envio responde 503.

### Retenção

- **Regra de ciclo de vida: apagar objetos com mais de 7.300 dias (20 anos)**, alinhado ao prazo mínimo de guarda do
  prontuário (Lei 13.787/2018, art. 6º). O registro no banco segue o mesmo prazo e precisa de rotina de expurgo
  (pendente; não há dado antigo hoje).
- Sem *retention lock*: travar a política seria irreversível e impediria atender ordem de eliminação. A proteção
  contra apagamento acidental é o *soft delete* padrão do GCS (7 dias).
- Revogação **não apaga** a imagem nem o registro: eles são a prova de que o tratamento anterior foi consentido
  (art. 8º, §2º, e art. 16, I). Depois da revogação, o paciente não deve receber novo tratamento baseado em
  consentimento. A tutela da saúde (art. 11, II, "f") pode continuar valendo para o cuidado em andamento, conforme
  decisão do controlador e do encarregado.
- Pedido de **eliminação** (art. 18, VI): o admin apaga o objeto e o registro manualmente e deixa o motivo anotado no
  canal do encarregado. Ainda não existe rota própria para isso.

### Auditoria

Tabela `acs_audit_events` (referências em hash): `consent.create`, `consent.revoke`, `consent.read_url` (com
`outcome=ok|not_found`), além de `patient.create`/`patient.update`. O ator ACS aparece como hash do `sub` e o admin
como `admin:<chave mascarada>`.

## 3. Operação

- Migração: `saude_responsiva_secure/migrations/016_acs_patient_registry_consent.sql` (aditiva e idempotente; o rollback
  está no cabeçalho). Faça backup do Cloud SQL antes de aplicar. Ela foi aplicada por Cloud Run Job com a imagem da API.
- Testes: `pytest tests/test_acs_registry_consent.py`.
- O app ACS (modo REAL) envia os campos cadastrais e, depois do cadastro, o termo (obrigatório no modo REAL).
