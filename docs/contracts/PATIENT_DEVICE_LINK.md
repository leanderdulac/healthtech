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
`qr_payload`: `next2u://link?c=<8CHARS_SEM_HIFEN>`.
Validade padrão 24 h; `ttl_hours` opcional, limitado a 1..168.
A tabela guarda só o SHA-256 hex do código normalizado (sem hífen, maiúsculo).

### Geração ACS

`POST /api/v1/acs/patients/{patient_id}/link-code`

Auth: Bearer Auth0 do ACS. Mesmas checagens de território e paciente ativo não arquivado. Mutação exige `Idempotency-Key`.

### Geração Hígia

`POST /api/v1/patients/{patient_id}/link-code`

Auth: `care_plan:write` ou `admin`. Paciente precisa existir e não estar arquivado.

Resposta `201`:

```json
{
  "code": "K7M9-P2QR",
  "qr_payload": "next2u://link?c=K7M9P2QR",
  "expires_at": "2026-12-22T04:00:00+00:00",
  "patient_id": "PAT-TESTE-0001"
}
```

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

Sucesso: `{"ok": true, "status": "LINKED"|"ALREADY_LINKED", "patient_id": "...", "device_id": "..."}`.
Vínculo novo grava override com motivo `patient_app_link_code`.
