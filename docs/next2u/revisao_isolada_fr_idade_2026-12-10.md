# Revisão de 10/12/2026 — "medida isolada", frequência respiratória e idade

Pedido do Leandro (10/12/2026): começar pelas 23 regras em que a R2 diz
"medida isolada" e o predicado não reflete isso (inclui a n2u_007, "persistente"
no nome e "isolada" no texto), e considerar idade e frequência respiratória (FR)
nos alertas.

Tudo aqui é apoio à decisão; nada substitui avaliação clínica. Sem dados de
pacientes: os testes e a matriz usam só cenários sintéticos.

## 1. As 23 regras "isoladas"

**Decisão: as 23 continuam disparando já na 1ª leitura válida e também quando a
leitura se repete.** Nenhuma é ★★★ e nenhuma perde sensibilidade. O código
passou a registrar a decisão por regra em `next2u_bases.ISOLATED_READING_POLICY`
e os testes `tests/test_next2u_isolated_reading.py` travam o comportamento.

Por que não exigir "leitura única":

1. A própria R2 ramifica essas regras com "confirmação ou persistência →
   promover para ★★" (ex.: 007.3, 007.5). "Isolada" ali não exclui a repetição;
   a persistência sobe estrelas em `next2u_promotion`.
2. O ingest só calcula `consecutive_valid` por SpO2 e glicemia. Para PA,
   temperatura e FC, "leitura única" não tem como ser medida, e exigir isso
   apagaria alertas.
3. Onde "isolada" quer dizer "sem outro sinal associado", a regra combinada
   mais grave vence pela precedência. A R3 trava casos em que a regra isolada é
   o principal mesmo com outro sinal (n2u_009 → n2u_008; n2u_069 → n2u_061).
4. "Medida válida / tecnicamente válida" já é garantida no ingest (faixas
   aceitas, `wear_status`, PA sistólica > diastólica, estimativa phantom não
   confiável descartada).

| Regra | Texto R2 | Decisão |
|---|---|---|
| n2u_007 | pressão arterial 140–159/90–99 isolada | Mantida. Dispara na 1ª leitura; o 'persistente' do nome (catálogo R2) é tratado pela promoção por persistência (★→★★, variantes 007.3/007.5). Divergência nome × texto anotada para revisão clínica. |
| n2u_008 | pressão arterial 160–179/100–109 isolada | Mantida. 'Sem outros sinais' resolvido pela precedência; a R3 trava n2u_009 → n2u_008, então precisa disparar mesmo com SpO2 93–94%. |
| n2u_011 | pressão arterial sistólica 130–139 milímetros de mercúrio ou pressão arterial diastólica 80–89 milímetros de mercúrio em medida isolada | Mantida. Leitura única basta; não há regra irmã 'persistente' — exigir leitura única apagaria o alerta na 2ª leitura. |
| n2u_012 | pressão arterial sistólica 140–159 milímetros de mercúrio com pressão arterial diastólica <90 milímetros de mercúrio em medida isolada | Mantida. 'Sistólica isolada' é o termo clínico (HSI: PAS alta com PAD normal), não 'leitura única'. R3: principal n2u_011. |
| n2u_013 | pressão arterial diastólica 90–99 milímetros de mercúrio com pressão arterial sistólica <140 milímetros de mercúrio em medida isolada | Mantida. 'Diastólica isolada' é o termo clínico (HDI). R3: principal n2u_011. |
| n2u_014 | pressão arterial sistólica 160–179 milímetros de mercúrio com pressão arterial diastólica <100 milímetros de mercúrio em medida isolada | Mantida. HSI importante; sem irmã persistente — exigir leitura única reduziria sensibilidade. |
| n2u_015 | pressão arterial diastólica 100–109 milímetros de mercúrio com pressão arterial sistólica <160 milímetros de mercúrio em medida isolada | Mantida. HDI importante; sem irmã persistente. |
| n2u_022 | pressão arterial sistólica 101–110 isolada | Mantida. Duplicata R2 de n2u_026; dispara na 1ª leitura; PA não tem persistência medida no ingest. |
| n2u_023 | pressão arterial sistólica 91–100 isolada | Mantida. Duplicata R2 de n2u_027; idem. |
| n2u_026 | pressão arterial sistólica 101–110 milímetros de mercúrio em medida isolada | Mantida. Igual a n2u_022 (R3: principal n2u_022). |
| n2u_027 | pressão arterial sistólica 91–100 milímetros de mercúrio em medida isolada | Mantida. Igual a n2u_023 (R3: principal n2u_023). |
| n2u_030 | saturação periférica de oxigênio 95–96% isolada | Mantida. A versão persistente é n2u_043 (★★), que vence por gravidade com 2 leituras; não excluir a 2ª leitura evita perder o hit se a confirmação falhar. |
| n2u_031 | saturação periférica de oxigênio 93–94% isolada | Mantida. R3 trava n2u_044 → n2u_031. |
| n2u_042 | saturação periférica de oxigênio 92% isolada, em leitura tecnicamente válida | Mantida. 'Tecnicamente válida' é garantida no ingest (faixa 50–100%, wear_status, duplicata). |
| n2u_044 | Queda isolada de saturação periférica de oxigênio ≥3 pontos em relação ao basal, com valor final de 93–94% | Mantida. 'Queda isolada' = sem outro sinal; R3: principal n2u_031. |
| n2u_052 | 38,1–39,0 graus Celsius isolada | Mantida. Duplicata R2 de n2u_057; temperatura sem persistência medida no ingest. |
| n2u_053 | 35,1–36,0 graus Celsius isolada | Mantida. R3: principal n2u_060. |
| n2u_057 | Temperatura 38,1–39,0 graus Celsius em medida isolada válida | Mantida. R3: principal n2u_052; validade garantida no ingest. |
| n2u_058 | Temperatura ≥39,1 graus Celsius em medida isolada válida | Mantida. Febre ≥39,1 °C ★★ não pode depender de leitura única; validade no ingest. |
| n2u_059 | Temperatura 35,1–36,0 graus Celsius em medida isolada válida | Mantida. R3: principal n2u_060. |
| n2u_061 | Glicemia 54–69 miligramas por decilitro isolada | Mantida. A R3 trava n2u_069 (hipoglicemia persistente) → principal n2u_061, então n2u_061 tem de disparar também com 2 leituras. |
| n2u_070 | Glicemia 70–79 miligramas por decilitro em medida isolada válida | Mantida. A versão persistente é n2u_071 (★★), que vence por gravidade com 2 leituras. |
| n2u_094 | frequência cardíaca 91–110 batimentos por minuto isolada, em repouso | Mantida. FC não tem persistência medida no ingest; R3: principal n2u_100. Pendência clínica: n2u_100 ('persistente' no nome) não exige persistência. |

Gabarito R3 (`tests/fixtures/r3_principal_gabarito.json`): **sem mudança**. Os
75 principais travados continuam iguais.

Pendências clínicas anotadas (não mudam código):
- n2u_007: o nome no catálogo diz "persistente" e o texto diz "isolada". Nome mantido.
- n2u_100: "taquicardia leve persistente" não exige persistência (e FC não tem
  persistência medida no ingest).

## 2. Frequência respiratória (FR)

Fonte dos cortes: Royal College of Physicians. *National Early Warning Score
(NEWS) 2*. London: RCP, 2017 (Chart 1).

| Regra | Condição | Pontos NEWS2 | Gravidade |
|---|---|---|---|
| fr_001 | FR ≤8 ou ≥25 irpm | 3 | crítico (★★★) |
| fr_002 | FR 21–24 irpm | 2 | moderado (★★) |
| fr_003 | FR 9–11 irpm | 1 | leve (★) |
| — | FR 12–20 irpm | 0 | sem alerta |

- Campo opcional de ponta a ponta: `respiratory_rate` (4–60 irpm) no schema do
  ingest (`WearableTelemetryRequest`), no OpenAPI, em `vitals_from_ingest_context`
  (`VitalSnapshot.resp_rate`) e no frame persistido (`raw_telemetry.respiratory_rate`).
- **Sem migração**: `wearable_readings` guarda o frame em JSONB e `metric_type`
  é texto livre; `metric_type=respiratory_rate` já tem valor/unidade (`breaths_per_min`).
- Sem FR na leitura (ou FR inválida), nenhuma regra de FR dispara nem quebra.
- As regras entram no catálogo depois de n2u_158: não roubam desempate de
  regra-base. Ficam fora do catálogo de 971 (next2u_id `201.x`, `202.x`, `203.x`)
  e fora do treino sintético do classificador (não há FR em `FEATURE_COLUMNS`).

O que os apps precisariam enviar (não mexemos neles): no `POST /wearables/ingest`,
o campo numérico `respiratory_rate` em irpm, só quando houver medição real
(ausência fica ausente, nunca valor padrão). Hoje o Core não recebe FR de nenhum
app, e a cópia local do App Paciente (HBand-) não lê FR do relógio nem do
Health Connect. Uma fonte possível é o `RespiratoryRateRecord` do Health Connect,
se o Samsung Health ou o relógio gravarem FR nele (a confirmar no aparelho).

## 3. Idade

Hoje o Core **não tem idade nem data de nascimento cadastradas**: a tabela
`enrollments` não tem a coluna (e é do next2u-web, que não mexemos). A idade
entra pelo contexto do paciente no payload: `patient_context.age_years` ou
`patient_context.birth_date` (AAAA-MM-DD). No topo do payload de telemetria só
valem `age_years` ou data de nascimento (um `age` solto não é lido). Fora de
0–120 anos vira "sem idade".

Sem idade, o comportamento é idêntico ao de antes. A idade só promove ou
sensibiliza; nunca rebaixa nem cria ★★★ sozinha.

| Regra | O que faz | Referência |
|---|---|---|
| id_001 | ≥65 anos e temperatura 37,8–38,0 °C → alerta leve (★) "Possível febre em pessoa idosa" | High KP et al., IDSA, Clin Infect Dis 2009;48:149-171 (febre no idoso: oral única >37,8 °C) |
| Promoção perfil 5 | ≥65 anos: alerta ★ de hipoglicemia → ★★ | ADA Standards of Care in Diabetes—2026, seções 6 e 13 (Referência 1 do documento técnico) |
| Promoção perfil 12 | ≥65 anos: alerta ★ de queda/síncope/imobilidade → ★★ | Montero-Odasso M et al., World Falls Guidelines, Age Ageing 2022;51:afac205; AGS Beers 2023 (Referência 3) |

A promoção não passa de ★★ e mantém o `next2u_id` da variante do catálogo; fica
registrada na explicação e nas notas clínicas. Idade não ajusta cortes de PA
para baixo (SBC 2020 / SBGG admitem metas menos rígidas em idosos frágeis, mas
isso reduziria alertas).

## 4. Matriz (1.990 cenários sintéticos) — antes × depois

| Métrica | Antes (main 83846da) | Depois (sem FR/idade nos cenários) |
|---|---|---|
| Alerta-base dispara | 1942/1942 | 1942/1942 |
| Faixa de risco = R2 | 1942/1942 | 1942/1942 |
| Principal = alerta-base R2 | 1012/1942 | 1012/1942 |
| Principal = gabarito R3 (75) | 1942/1942 | 1942/1942 |
| Estrelas = R2 | 1816/1942 | 1816/1942 |
| Negativos sem alerta | 48/48 | 48/48 |

Nenhum dos 1.990 cenários mudou (principal, hits, estrelas, faixa, id). Testes de estresse
com os mesmos cenários:
- idade 70 em todos: 24 promoções ★→★★ (perfis 5 e 12), 28 cenários ganham o hit id_001
  sem mudar o principal, 0 rebaixamentos;
- FR 22 / 30 / 10 em todos: as regras fr_002 / fr_001 / fr_003 disparam como esperado
  (inclusive nos 48 negativos, que deixam de ser negativos por terem FR alterada).
