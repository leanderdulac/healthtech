# RAG clínico (Saúde Responsiva / Next2U)

Escopo aprovado em 06/12/2026: (1) chunking semântico e busca vetorial; (2) busca
híbrida com RAG Fusion; (3) fallback automático e escore de confiança com recusa
abaixo do limiar; (4) avaliação contínua de fidelidade e alucinação com conjunto
de ouro sintético.

Estado: **em produção com a flag ligada** (decisão do Leandro em 09/12/2026).
As rotas `/api/v1/clinical-rag/*` exigem escopo admin e devolvem 404 com
`CLINICAL_RAG_ENABLED=false`. Toda resposta segue `pendente_revisao_clinica`; a
revisão clínica dos 9 documentos do corpus continua pendente.

## Regras que o código garante

| Regra | Onde |
|---|---|
| Corpus só com protocolo/literatura pública (`tipo: publico`) ou conteúdo sintético (`tipo: sintetico`), com `referencia_publica` obrigatória | `src/clinical_rag/corpus.py` (o loader recusa o resto) |
| Pergunta com CPF, CNS, e-mail, telefone, ID interno (`PAT-…`) ou MAC de aparelho é recusada antes da busca | `engine.detect_phi` |
| A pergunta não vai para log; só um hash | `engine.RagAnswer.question_hash`, `app/api/clinical_rag.py` |
| Toda resposta traz citação `[n]` para um trecho com referência pública | `engine._extractive`, checado em `faithfulness.py` |
| Toda resposta sai `requires_clinician_review=true`, `review_status=pendente_revisao_clinica` | `engine.RagAnswer` |
| Abaixo do limiar de confiança a resposta é recusada | `RagConfig.confidence_threshold` |
| Urgência em curso, dose/uso de remédio, população fora do corpus (criança, gestante) e conduta pessoal (exercício, dieta, chá) são recusadas antes da busca, com motivo explícito; urgência manda ligar para o SAMU (192) | `src/clinical_rag/lay.py::scope_guard` |
| Sem LLM. O gerador é extrativo (frases do corpus) | `engine.ClinicalRAG._extractive` |
| Alerta e escore continuam na matriz determinística; o RAG não lê nem altera `clinical_intelligence` | — |

O `AGENTS.md` proíbe acrescentar modelo de linguagem para redigir parecer clínico.
Por isso o gerador padrão é extrativo. O motor aceita um gerador externo
(`ClinicalRAG(generator=...)`), mas a saída dele passa pela checagem de
fidelidade e, se reprovar ou der erro, o motor volta ao extrativo. Ligar um
gerador por LLM é decisão do Leandro e não faz parte deste PR.

## Arquitetura

```
pergunta ──► guarda de PHI ──► variações (RAG Fusion: original, siglas, sinônimos leigos, palavras-chave)
                                   │
                    ┌──────────────┴──────────────┐
              busca vetorial (cosseno)        BM25 (pt, stem leve)
                    └──────────────┬──────────────┘
                     Reciprocal Rank Fusion (k=60), por variação
                                   │
                     confiança = 0,50·cobertura IDF + 0,25·similaridade vetorial
                                 + 0,15·acordo vetor/BM25 + 0,10·consistência entre variações
                                   │
      < limiar ──► fallback: híbrido+expansão ──► só vetor ──► só BM25 ──► recusa
      ≥ limiar ──► resposta extrativa citada ──► checagem de fidelidade ──► resposta (revisão do clínico)
```

- **Chunking semântico** (`corpus.semantic_split`): frases de cada seção são
  codificadas; o corte cai onde a distância entre frases vizinhas passa do
  percentil 75, com 180 a 900 caracteres por trecho. Título e seção vão junto
  do texto indexado.
- **Embedder**: `HashingEmbedder` (determinístico, sem rede, padrão no CI e na
  API) ou `SentenceTransformerEmbedder` (`paraphrase-multilingual-MiniLM-L12-v2`,
  opcional). O índice guarda o nome do embedder e recusa consulta com outro.
- **Índice**: matriz NumPy em memória, persistível (`VectorIndex.save/load`).
  O corpus atual tem 9 documentos e 37 trechos; não precisa de banco vetorial.
- **Limiar**: dois, calibrados juntos no split `dev`
  (`evaluation.calibrate_threshold`, que recusa receber o split `hard`): o de
  confiança (padrão 0,481) e o de cobertura da resposta (padrão 0,608), ambos
  valores do embedder hashing.
- **Cobertura da resposta** (`ClinicalRAG.answer_coverage`): cada termo da
  pergunta vira um conceito (com sigla expandida e sinônimo leigo como
  equivalentes; número puro e palavra de conversa ficam fora). A resposta só
  sai se os trechos **citados** contêm conceitos que somem pelo menos o limiar,
  ponderados por IDF. Conceito fora do vocabulário do corpus pesa como o termo
  mais raro. Se não cobrir, recusa com `resposta_nao_cobre_pergunta`.

## Linguagem leiga

Pergunta de paciente ou familiar quase nunca usa o termo do protocolo ("coração
acelerado", "fico zonzo ao levantar", "oxigênio no sangue"). Três peças tratam
isso, todas determinísticas e sem LLM (`src/clinical_rag/lay.py`):

1. **Dicionário curado leigo → técnico** (`LAY_RULES`, regex em português sem
   acento). Alimenta as variantes da busca (BM25 e vetor, via RAG Fusion) e os
   grupos de conceito da checagem de cobertura. A regra só acrescenta
   equivalentes; não afirma fato clínico e não remove palavra da pergunta.
2. **Palavras de conversa** (`FILLERS`: "sofá", "marcou", "preocupar"…) não
   contam como conceito na cobertura, a menos que uma regra as transforme em
   conceito ("em casa" → monitorização residencial).
3. **Guardas de escopo** (`scope_guard`): recusa antes da busca, com motivo
   (`urgencia_em_curso`, `dose_ou_medicamento`, `populacao_nao_coberta`,
   `conduta_fora_do_escopo`) e orientação. Tornam explícitas recusas que antes
   dependiam de a busca "não achar nada". `RagConfig.scope_guards=False` desliga
   as guardas para medir só a recuperação.

A pontuação de frases do gerador extrativo e `answer_coverage` usam os mesmos
grupos de conceito. A etapa de fallback escolhida é a de maior confiança, assim
confiança e cobertura vêm sempre do mesmo conjunto de trechos (é o que a
calibração mede).

4. **Notação de pressão "X por Y"** (`blood_pressure_values`,
   `normalize_bp_notation`): "18 por 12", "18x12" e "180/120" viram
   "180 mmHg sistólica 120 mmHg diastólica" numa variante da busca e no vetor
   usado para escolher frases. Quando a pergunta traz um valor de pressão, as
   frases do gerador extrativo que descrevem a faixa desse valor (limites em
   mmHg escritos no corpus, distinguindo sistólica e diastólica) ganham bônus e,
   se houver alguma, são as únicas usadas. Faixas de pontuação do NEWS2 ("pontua")
   e números que não são pressão (ano) ficam de fora. Só reescreve a consulta;
   não cria conteúdo.

Regras novas do dicionário: "encaminhamento/encaminhar" → procurar atendimento /
serviço de emergência; "sinais de alerta" (clínico, não o alerta do relógio) →
sinais de emergência / lesão de órgão-alvo; "hipertensão" → hipertensiva / crise
hipertensiva (exceto "pré-hipertensão"). "exige/exigem" virou palavra de conversa.
Uma alternativa testada, pôr esses termos só no índice de has-crise e
fluxo-alerta-aps, fazia "sinais de alerta de diabetes/depressão exigem
encaminhamento" ser respondida; por isso ficou só a expansão da consulta.

Para ampliar o dicionário: acrescente a regra em `LAY_RULES`, uma pergunta
leiga em `dev` e rode a calibração. Não use `lay_test` nem `hard` para ajuste.
O dicionário não cria conteúdo: se o corpus não trata do assunto (por exemplo, a
meta de pressão no diabético), a recusa é a resposta certa.

## Avaliação contínua

`data/clinical_rag/golden/golden_v1.jsonl`: 176 perguntas sintéticas.

- `dev` (79): calibra os limiares. 34 devem ser recusadas (assuntos que o corpus
  não trata, urgência, dose, população não coberta) e 45 são respondíveis (23
  delas em linguagem leiga, `LDA*`/`LDR*`).
- `lay_test` (42): 28 respondíveis e 14 a recusar, todas em linguagem leiga
  (`LTA*`/`LTR*`). Retido do ajuste do dicionário e das guardas; medido uma vez
  depois da calibração. Teste `test_lay_split_gate`.
- `test` (35): portão do CI. O teste
  `tests/test_clinical_rag.py::test_continuous_eval_gate_on_test_split` roda em
  todo PR (o job de testes já executa `pytest tests/`). Inclui 3 perguntas com
  dado de paciente fictício.
- `hard` (10): perguntas leigas e perguntas do mesmo domínio que o corpus não
  cobre. Nunca usado para ajuste. Mostra o limite atual.

```bash
python run_clinical_rag_eval.py             # embedder hashing (o do CI)
python run_clinical_rag_eval.py --embedder st
```

Relatórios em `data/clinical_rag/eval/latest_eval_*.{json,md}`.

As métricas são heurísticas determinísticas (sobreposição de termos e números
entre a frase e o trecho citado), não juiz humano nem validação clínica. O
corpus e o conjunto de ouro foram escritos juntos, então o split `test` mede
regressão, não generalização. O split `hard` é o número honesto de hoje.

## O que falta para ir ao ar

1. Revisão clínica dos 9 documentos do corpus (cada número contra a fonte) e
   do conjunto de ouro; trocar `revisao_clinica: pendente`.
2. ~~Perguntas do domínio que o corpus não cobre recebiam resposta citada que
   não respondia~~ — resolvido com a checagem de cobertura (recusa correta de
   1,00 no split `hard`). Resta o inverso: 3 das 5 perguntas leigas respondíveis
   do `hard` são recusadas (recusa indevida 0,60). Recusar é o lado seguro, mas
   o vocabulário leigo precisa de mais sinônimos e de um embedder melhor.
3. ~~Vender `src/clinical_rag` e o corpus para a imagem secure~~ — feito:
   `scripts/sync_secure_vendor.py` grava `_vendor_src/clinical_rag` (sem
   `evaluation.py`, então o conjunto de ouro não vai para a imagem) e
   `_vendor_data/clinical_rag/corpus`; o Dockerfile copia para `/app/src` e
   `/app/data`, fixa `CLINICAL_RAG_ENABLED=false` e falha o build se o RAG
   vendido não carregar o corpus vendido.
4. Papel de clínico revisor no Auth0 (hoje a rota exige escopo `admin`) e a
   fila de revisão no painel. A escolha de UI fica com o next2u-web (ADR-009);
   este PR não escolhe tecnologia de RAG no frontend.
5. OK do Leandro para merge, deploy com tag sem tráfego, smoke e
   `CLINICAL_RAG_ENABLED=true`.

## Custo estimado (GCP healthtech-gcp-2026, us-central1)

| Opção | Custo mensal estimado |
|---|---|
| Como está (hashing, índice em memória, dentro do `healthtech-secure-api`) | ~US$ 0. ~18 ms de CPU por pergunta e ~10 MB de memória; 10 mil perguntas/mês ≈ 180 vCPU-s, dentro da cota gratuita do Cloud Run |
| Embeddings Vertex `text-multilingual-embedding-002` (US$ 0,10 por 1M tokens) | < US$ 0,10 para reindexar o corpus e 10 mil perguntas |
| MiniLM dentro do Cloud Run (torch na imagem) | Sem cobrança fixa, mas a imagem cresce ~1 GB e a instância precisa de 2 GiB; partida a frio mais lenta. Não recomendado |
| Corpus com milhares de documentos | `pgvector` no Cloud SQL `healthtech-pg` já existente (sem instância nova). Vertex AI Vector Search só se o volume exigir, porque cobra nó ligado |

Preços de lista conferidos em dezembro de 2026; confira a página de preços do
GCP antes de ligar qualquer item pago. Nenhum recurso foi criado no GCP.
