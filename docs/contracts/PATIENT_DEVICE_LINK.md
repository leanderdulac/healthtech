# Contrato: vínculo automático de relógio (Fluxo A e Fluxo B)

Status: DRAFT. Sem PII em logs, erros ou na tabela de códigos.
Migração `saude_responsiva_secure/migrations/022_patient_link_codes.sql` (aditiva, fora do boot).

## Normalização de MAC

`normalize_device_id` aceita `AA:BB:CC:DD:EE:FF`, `aa-bb-cc-dd-ee-ff` e `aabbccddeeff`, e devolve o canônico `AA:BB:CC:DD:EE:FF`. Outro `device_id` válido só sofre `strip`.

## Fluxo A — cadastro/edição ACS

`POST /api/v1/acs/patients` e `PATCH /api/v1/acs/patients/{patient_id}` aceitam `device_id` opcional.

Quando informado (não vazio), o Core tenta o mesmo vínculo de `create_installation` / `upsert_override` com motivo `acs_enrollment`. Conflito ou `device_id` inválido **não** desfaz o cadastro. A resposta inclui:

```json
{"device_link": {"status": "LINKED", "device_id": "AA:BB:CC:DD:EE:FF"}}
```

`status`: `LINKED` | `CONFLICT` | `INVALID`. Sem `device_id`, `device_link` é `null`.

## Fluxo B — código curto / QR

Código de 8 caracteres no alfabeto `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`, devolvido como `XXXX-XXXX`.
`qr_payload` e `deep_link`: `next2u://link?c=<8CHARS_SEM_HIFEN>`.
Validade padrão 24 h; `ttl_hours` opcional, limitado a 1..168.
A tabela guarda só o SHA-256 hex do código normalizado (sem hífen, maiúsculo).
Ao gerar um código novo para o mesmo `patient_id`, os códigos pendentes anteriores
(ainda não usados e ainda dentro da validade) são expirados na mesma transação,
marcando `expires_at` com o instante da geração. A migração 022 não tem `revoked_at`;
não há migração nova. Só o código mais recente permanece resgatável. Código já
usado continua `LINK_CODE_USED`; o anterior pendente passa a `LINK_CODE_EXPIRED`.

### Geração ACS

`POST /api/v1/acs/patients/{patient_id}/link-code`

Auth: Bearer Auth0 do ACS. Mesmas checagens de território e paciente ativo não arquivado. Mutação exige `Idempotency-Key`.

### Geração Hígia

`POST /api/v1/patients/{patient_id}/link-code`

Auth: `care_plan:write` ou `admin`. Paciente precisa existir e não estar arquivado.

Resposta `201` (campos novos são aditivos; `code`, `qr_payload`, `expires_at` e `patient_id` permanecem):

```json
{
  "code": "K7M9-P2QR",
  "qr_payload": "next2u://link?c=K7M9P2QR",
  "deep_link": "next2u://link?c=K7M9P2QR",
  "share_message": "Abra o app Next2U e informe o código K7M9-P2QR ou o link next2u://link?c=K7M9P2QR para vincular o relógio. Válido até 2026-12-22 04:00 UTC.",
  "expires_at": "2026-12-22T04:00:00+00:00",
  "patient_id": "PAT-TESTE-0001"
}
```

`share_message` é instrução curta para o ACS/Hígia encaminhar por canal já autorizado
(ligação, visita, SMS institucional). Sem nome, telefone ou outro dado do paciente.

### WhatsApp / SM Click

O catálogo aprovado `wa-care-v1-2026-12-10` (SM Click / Meta) cobre só
`next2u_welcome_*_v1`, `next2u_care_item_*_v1`, `next2u_medication_dose_*_v1`,
`next2u_confirmed_event_*_v1` e `next2u_post_discharge_followup_*_v1`.
**Não existe modelo aprovado para código ou link de vínculo de relógio.**
A geração **não** envia WhatsApp, mesmo com opt-in ativo: mensagem livre fora de
modelo Meta é recusada. Encaminhar o código fica a cargo do ACS/Hígia com
`share_message` / `deep_link`, até haver modelo UTILITY específico aprovado.

### Resgate App Paciente

`POST /api/v1/wearables/link-codes/redeem`

Auth: `X-API-Key` com `wearables:write` (igual ao ingest).

```json
{"code": "K7M9-P2QR", "device_id": "AA:BB:CC:DD:EE:FF"}
```

Código aceito com ou sem hífen/espaços, case-insensitive.

| HTTP | error_code / status |
| --- | --- |
| 200 | `LINKED` ou `ALREADY_LINKED` |
| 422 | `INVALID_DEVICE_ID` |
| 404 | `LINK_CODE_INVALID` |
| 410 | `LINK_CODE_EXPIRED`, `LINK_CODE_USED`, `PATIENT_ARCHIVED` |
| 409 | `DEVICE_BOUND_TO_OTHER_PATIENT` |
| 429 | `LINK_CODE_REDEEM_RATE_LIMITED` |

O App Paciente usa a chave de ingestão compartilhada. O resgate limita tentativas
**por IP** (`RATE_LIMIT_LINK_CODE_REDEEM`, padrão `20/minute`), não só por API key.
Atrás do Cloud Run, o IP vem do salto à direita de `X-Forwarded-For`
(`LINK_CODE_REDEEM_TRUST_FORWARDED_FOR=true`, `LINK_CODE_REDEEM_TRUSTED_PROXY_HOPS=1`):
o cliente pode prefixar valores falsos, então o primeiro hop não é usado.
Sem cabeçalho válido, vale o IP remoto. Outro IP não herda o bloqueio.

Sucesso: `{"ok": true, "status": "LINKED"|"ALREADY_LINKED", "patient_id": "...", "device_id": "..."}`.
Vínculo novo grava override com motivo `patient_app_link_code`.
