# RAG clínico (Saúde Responsiva / Next2U)

Escopo aprovado em 06/12/2026: (1) chunking semântico e busca vetorial; (2) busca
híbrida com RAG Fusion; (3) fallback automático e escore de confiança com recusa
abaixo do limiar; (4) avaliação contínua de fidelidade e alucinação com conjunto
de ouro sintético.

Estado: **código e avaliação prontos, desligado**. As rotas existem na API
secure, mas devolvem 404 até `CLINICAL_RAG_ENABLED=true`. O pacote e o corpus
entram na imagem secure no próximo deploy, com a flag desligada. A flag só liga
depois da revisão clínica dos 9 documentos.

## Regras que o código garante

| Regra | Onde |
|---|---|
| Corpus só com protocolo/literatura pública (`tipo: publico`) ou conteúdo sintético (`tipo: sintetico`), com `referencia_publica` obrigatória | `src/clinical_rag/corpus.py` (o loader recusa o resto) |
| Pergunta com CPF, CNS, e-mail, telefone, ID interno (`PAT-…`) ou MAC de aparelho é recusada antes da busca | `engine.detect_phi` |
| A pergunta não vai para log; só um hash | `engine.RagAnswer.question_hash`, `app/api/clinical_rag.py` |
| Toda resposta traz citação `[n]` para um trecho com referência pública | `engine._extractive`, checado em `faithfulness.py` |
| Toda resposta sai `requires_clinician_review=true`, `review_status=pendente_revisao_clinica` | `engine.RagAnswer` |
| Abaixo do limiar de confiança a resposta é recusada | `RagConfig.confidence_threshold` |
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

## Avaliação contínua

`data/clinical_rag/golden/golden_v1.jsonl`: 89 perguntas sintéticas.

- `dev` (44): calibra os limiares. 22 devem ser recusadas (assuntos que o corpus
  não trata, parte deles do mesmo domínio clínico) e 22 são respondíveis (parte
  em linguagem leiga).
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
