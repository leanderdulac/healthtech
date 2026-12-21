# Contrato: vínculo de relógio ACS e lembretes WhatsApp do cadastro

Status: DRAFT para integração de `next2u-web` e `next2u-acs-tablet`.
Retrocompatível com App ACS 1.1.6/1.1.7, App Paciente e `next2u-web`.

## Frente 1 — vínculo do relógio

O App Paciente continua enviando o `patient_id` local. O ACS continua gerando `PAT-<20 hex>`.
`POST /api/v1/acs/device-installations` já grava `device_patient_overrides`.
O cadastro/edição ACS também aceita `device_id` opcional, e o Fluxo B (código/QR) está em [PATIENT_DEVICE_LINK.md](./PATIENT_DEVICE_LINK.md).
Leituras antigas **não são reescritas**. `GET /latest` e `GET /history` passam a
resolver também pelo `device_id` vinculado, então o prontuário vê a última leitura
logo após o vínculo.

### `GET /api/v1/wearables/devices/unlinked`

Auth: `wearables:read` **ou** `care_plan:write` **ou** `admin`.

Query:

| Param | Default | Valores |
| --- | --- | --- |
| `status` | `needs_action` | `unlinked`, `mismatch`, `linked`, `needs_action`, `all` |
| `limit` | 200 | 1..500 |

`needs_action` = `unlinked` + `mismatch`.

Resposta 200:

```json
{
  "ok": true,
  "status": "needs_action",
  "total": 1,
  "devices": [
    {
      "device_id": "AA:BB:CC:11:22:99",
      "last_reading_at": "2026-12-20T22:00:00+00:00",
      "current_patient_id": "PAT-APP-MARIA1",
      "reading_patient_id": "PAT-APP-MARIA1",
      "override_patient_id": null,
      "linked_to_enrollment": false,
      "link_status": "unlinked",
      "model": "VE30",
      "battery_pct": 81
    }
  ]
}
```

Sem nome, telefone, CPF ou sinal vital. 400 se `status` inválido. 401/403 de auth.

### `PUT` ou `POST /api/v1/wearables/devices/{device_id}/link`

Auth: `care_plan:write` ou `admin`.

```json
{"patient_id": "PAT-ABCDEF0123456789ABCD", "motivo": "ops_prontuario_link"}
```

- 200: `{"ok": true, "link": {device_id, patient_id, created_by, created_at, updated_at, motivo}, "latest_visible": true}`
- 400: `device_id`/`patient_id` inválido
- 404: `patient_id` inexistente em `enrollments`
- 401/403: auth

`created_by` é a chave mascarada. Rebind para outro paciente do cadastro é permitido neste endpoint operacional.

### `DELETE /api/v1/wearables/devices/{device_id}/link`

Auth: `care_plan:write` ou `admin`.

- 200: `{"ok": true, "deleted": true, "device_id": "AA:BB:CC:11:22:99"}`
- 404: sem vínculo

Admin legado continua em `/api/v1/admin/device-patient-overrides`.

## Frente 2 — lembretes a partir do cadastro ACS

### Cadastro

`MedicationItem` continua aceitando `{name, dosage}`. Campos opcionais:

- `times?: string[]` no formato `HH:MM`, dentro da janela (`WHATSAPP_CARE_PLAN_WINDOW_*`, padrão 08:00–20:00)
- `days_of_week?: int[]` 1..7
- `as_needed?: bool`

`POST /api/v1/acs/patients` e `PATCH /api/v1/acs/patients/{patient_id}` aceitam:

```json
{
  "whatsapp_reminders_opt_in": {
    "granted": true,
    "recipient_role": "PATIENT",
    "evidence": "ACS_ENROLLMENT_OPT_IN"
  }
}
```

`recipient_role`: `PATIENT` | `CAREGIVER` | `BOTH`. Sem o campo, o cliente antigo segue igual.

Migração `020_acs_whatsapp_reminders_opt_in.sql` (aditiva, fora do boot). Sem a coluna, enviar o campo preenchido responde 503 `ACS_WHATSAPP_OPT_IN_SCHEMA_MISSING`.

Com `granted: true` e telefone válido, o Core grava consentimento `MEDICATION` em `wa_care_consents` (evidência padrão `ACS_ENROLLMENT_OPT_IN`, verificação `ACS_IN_PERSON_TABLET`, quem colheu = `actor_ref` do ACS) e seleciona o paciente. Sem opt-in explícito, nada é enviado.

### Governança clínica

O ACS **não** concilia medicação (`WHATSAPP_CARE_PLAN_SMCLICK.md`, decisão 4).
No POST/PATCH com opt-in o plano nasce `DRAFT`, origem `ACS_ENROLLMENT`, medicações **sem** `reconciled_by` e **sem** agenda ativa.

A enfermagem/BFF ativa com o comando abaixo, informando `reconciled_by`.

### `GET /api/v1/patients/{patient_id}/whatsapp`

Auth: `care_plan:write` ou `admin`.

Inclui medicamentos do cadastro, horários explícitos ou sugeridos, telefones mascarados, opt-in, consentimentos, plano ACS, `can_activate` e `blocked_reasons`. Sem telefone em claro.

### `POST /api/v1/patients/{patient_id}/whatsapp/commands`

Auth: `care_plan:write` ou `admin`.

```json
{"command": "SYNC_FROM_ENROLLMENT"}
```

```json
{"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"}
```

- `SYNC_FROM_ENROLLMENT`: garante plano DRAFT e medicações idempotentes, sem conciliar.
- `ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT`: exige `reconciled_by`, concilia, ativa o plano e cria agendas.
- 200 com `result` e `overview`
- 422 comando inválido / regra do canal
- 404 paciente inexistente
- 503 cadastro ou migração 008 indisponível

O helper de posologia (`12/12h`, `8/8h`, `às 8h`, `1x ao dia`, `manhã`, `noite`) só sugere horários; posologia não reconhecida não falha o cadastro.
