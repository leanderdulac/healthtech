# Avaliação do RAG clínico — embedder `hashing-2048`

Gerado em 2026-12-10T16:01:37+00:00 (UTC). Corpus `441e0e96fcff` (9 documentos, 37 trechos). Ouro `cc727a2021e0`.
Limiar de confiança: 0.534; cobertura mínima da resposta: 0.558 (calibrado no split dev).

Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas determinísticas para regressão, não validação clínica.

| Métrica | dev | test | lay_test | hard |
|---|---|---|---|---|
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 | 1.000 |
| Taxa de alucinação (respostas com frase/número sem suporte) | 0.000 | 0.000 | 0.000 | 0.000 |
| Precisão das citações (citações em documento esperado) | 0.907 | 0.929 | 0.860 | 0.900 |
| Acerto de citação (respondidas que citam documento esperado) | 1.000 | 1.000 | 1.000 | 1.000 |
| Recuperação hit@5 | 1.000 | 1.000 | 1.000 | 1.000 |
| MRR | 0.978 | 0.981 | 0.964 | 0.900 |
| Fatos-chave presentes na resposta | 0.733 | 0.962 | 0.920 | 0.800 |
| Taxa de recusa (geral) | 0.430 | 0.257 | 0.405 | 0.500 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 1.000 | 1.000 |
| Recusa indevida (pergunta respondível) | 0.000 | 0.000 | 0.107 | 0.000 |
| Acurácia responder/recusar | 1.000 | 1.000 | 0.929 | 1.000 |
| Leigas: taxa de resposta (respondíveis) | 1.000 | — | 0.893 | 1.000 |
| Leigas: respondidas com citação certa | 1.000 | — | 0.893 | 1.000 |
| Leigas: recusa correta (a recusar) | 1.000 | — | 1.000 | — |
| Leigas: faithfulness | 1.000 | — | 1.000 | 1.000 |
| Itens (respondíveis / a recusar) | 45 / 34 | 26 / 9 | 28 / 14 | 5 / 5 |

Sem as guardas de escopo (só recuperação + confiança + cobertura):

| Métrica | dev | test | lay_test | hard |
|---|---|---|---|---|
| Acurácia responder/recusar | 1.000 | 1.000 | 0.929 | 0.900 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 1.000 | 0.800 |
| Recusa indevida (pergunta respondível) | 0.000 | 0.000 | 0.107 | 0.000 |
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 | 1.000 |
| Leigas: taxa de resposta (respondíveis) | 1.000 | — | 0.893 | 1.000 |

Portão do CI (split test): OK
