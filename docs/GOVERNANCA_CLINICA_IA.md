# Governança clínica da IA — Next2U (Saúde Responsiva)

Documento de escopo e supervisão humana para gestores municipais, jurídico e investidores.
Descreve o que o software faz hoje neste repositório. Não é parecer jurídico, não declara
certificação e não substitui protocolo institucional do município.

## 1. Limite de atuação

A Next2U apoia o **acompanhamento pós-alta** e a **coordenação do cuidado** na atenção
primária. A matriz de 158 regras lê telemetria de wearable e abre alerta de apoio à decisão
(`decision_support`). Cada alerta sai **sem conduta obrigatória**.

O sistema **não**:

- emite diagnóstico autônomo;
- prescreve dose, exame ou internação;
- substitui avaliação presencial, protocolo da UBS ou decisão do profissional;
- promove o laboratório (TCN 6h/24h/72h, intervalo conformal, Language v1, hemodinâmica,
  BMO, conselho multi-agente) à resposta do piloto.

No piloto, a resposta clínica operacional vem da **regra**. Sem o classificador `.pkl` no
disco, as regras continuam valendo. O F1 do classificador treinado em dataset sintético
**não** é validação clínica.

## 2. Fluxos assistidos por IA ou automação

| Fluxo | O que a automação faz | O que ela não faz | Supervisão humana |
|---|---|---|---|
| Triagem e alertas de telemetria | Companion → `POST /api/v1/wearables/ingest` → matriz de regras → Central (`ops_alerts`). Crítico abre nível 3; moderado abre nível 2 salvo filtro de falso positivo; leve só vira alerta na 3ª ocorrência em 7 dias. | Não confirma doença. Predição de modelo, escore ou fluxo sozinhos **não** abrem alerta. | Enfermeira da Central assume, encaminha, descarta, sobrescreve ou encerra. Médico / RT entra no escalonamento (`REFER_RT`, `OPERATIONS_RT`). |
| Lembretes e plano de cuidado | A Central confirma consulta/visita; o plano WhatsApp só dispara com seleção ativa, consentimento do canal e conteúdo aprovado. | Não envia lembrete de consulta antiga, cancelada ou já ocorrida. Não altera prescrição. | Profissional da Central confirma, remarca ou cancela. Conteúdo ao paciente exige aprovação. |
| Resumos assistivos | RAG clínico (`src/clinical_rag/`) busca protocolo/literatura pública e conteúdo sintético. Gerador extrativo, com citação, para revisão. Linguagem leiga por dicionário curado. Recusa urgência, dose, criança/gestante, conduta pessoal e pergunta com dado de paciente. | Não redige parecer clínico por modelo de linguagem. Não entra na matriz de alertas nem no escore. Language v1 só busca teses. | Resposta sai `pendente_revisao_clinica`. Rotas de produção exigem escopo admin. |

Sessão com `ingest_source=ble_sim` **não** conta como piloto. Contam `ble_hband` e `ble_standard`.

## 3. Papel do profissional humano

A decisão que muda o estado do alerta é humana.

- **Enfermagem na Central:** assume (`ACKNOWLEDGE`), anota, encaminha, **descarta** (`DISMISS`),
  **sobrescreve** a decisão automática (`OVERRIDE`) ou **encerra** (`RESOLVE`).
- **Médico / RT de operações:** recebe o escalonamento (`AWAITING_RT` / `OPERATIONS_RT`) e
  pode registrar override com papel `PHYSICIAN` ou `OPERATIONS_RT`.
- **ACS:** visita, instalação do relógio e registro de internação/alta no tablet. Não substitui
  a decisão da Central sobre o alerta.

Descartar, sobrescrever ou encerrar **exige**:

1. `actor_role` (`NURSE`, `PHYSICIAN` ou `OPERATIONS_RT`);
2. `override_reason` padronizado:
   - `SENSOR_FALSE_ALARM` — falso alarme de sensor
   - `MOTION_ARTIFACT` — artefato de movimento
   - `ALREADY_EVALUATED_STABLE` — já avaliado / estável
   - `CONDUCT_ADJUSTED` — conduta ajustada
   - `READING_ERROR` — erro de leitura
   - `OTHER` — outro (**observação curta obrigatória**, até 280 caracteres)
3. Nos demais motivos a observação é opcional.

Sem motivo, o Core recusa o comando (422) e o alerta permanece como estava.

## 4. Trilha de auditoria

Toda escrita da Central grava:

- `ops_record_events` (010) — só códigos, append-only;
- `ops_record_details` (014) — `correlation_id` do BFF, código do motivo, nota **cifrada**
  (`enc1:`), `actor_ref` (`web:<professional_id>`);
- `ops_alert_overrides` (017) — quem decidiu, papel, timestamp UTC, alerta/regra,
  decisão original (`fonte:regra:status`) versus decisão humana (`DISMISS` / `OVERRIDE` /
  `RESOLVE`) e o motivo estruturado.

A nota não vai para log. Fora do território autorizado a API responde 404, sem revelar
que o registro existe.

O scorecard (`GET /api/v1/scorecard` e `GET /api/v1/ops/scorecard`) devolve **somente
agregados** por município/UBS e janela (padrão 30 dias): pacientes ativos, telemetria
recente, alertas gerados e escalonados, taxa de override, distribuição dos motivos e
desfechos de acompanhamento. Sem PII. Território sem evento devolve zeros.

Migração 017: aditiva, idempotente, fora do boot.

```
CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \
python scripts/apply_central_operacional_migration.py
```

## 5. Consentimento LGPD

A hipótese registrada em `docs/privacidade/base-legal.md` é o consentimento específico
do art. 11, I, para telemetria de saúde.

- **Companion do paciente:** o envio só ocorre depois do aceite de `ConsentNotice`
  (versão gravada no aparelho). Sem aceite, medição, simulador e outbox não saem.
  Revogar interrompe coleta nova.
- **App ACS / cadastro na UBS:** o tablet cadastra o paciente no território da lotação;
  campos pessoais seguem cifra de campo (R8) quando a chave existe. O termo de
  consentimento do atendimento e o opt-in do titular no fluxo ACS são condição de
  tratamento — o Core não substitui esse aceite por cadastro administrativo.
- **Canal WhatsApp do plano de cuidado:** envio exige consentimento `GRANTED` com
  escopo do conteúdo, identidade verificada pela equipe e seleção ativa. Opt-out
  revoga na hora.

Controlador, encarregado e instrumento de transferência internacional continuam
nos documentos de `docs/privacidade/`. Este texto não inventa esses atos.

## 6. Posicionamento técnico

A decisão do piloto é a **matriz de regras** sobre telemetria, com filtro de qualidade
e falso positivo. Há arquitetura de **rede neural própria** no laboratório (modelos
temporais e adaptação de modelos, inclusive a família NVIDIA Nemotron quando usada
como base de adaptação). Essa frente **não** entra na resposta do piloto, no app nem
em texto de risco ao usuário.

Protocolos e literatura de referência do RAG são **públicos** (classificação de
pressão, NEWS2, oximetria, frequência cardíaca e correlatos), mais conteúdo sintético
do corpus. Nenhum segredo, chave ou dado de paciente integra este documento.

A supervisão humana, o motivo obrigatório de override e o scorecard agregado são os
controles de governança desta entrega. Eles não transformam o alerta em diagnóstico
nem dispensam o protocolo do município.
