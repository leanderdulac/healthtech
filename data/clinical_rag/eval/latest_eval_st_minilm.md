# Avaliação do RAG clínico — embedder `st:paraphrase-multilingual-MiniLM-L12-v2`

Gerado em 2026-12-10T02:44:43+00:00 (UTC). Corpus `441e0e96fcff` (9 documentos, 39 trechos). Ouro `a07668703e59`.
Limiar de confiança: 0.526; cobertura mínima da resposta: 0.541 (calibrado no split dev).

Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas determinísticas para regressão, não validação clínica.

| Métrica | dev | test | hard |
|---|---|---|---|
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 |
| Taxa de alucinação (respostas com frase/número sem suporte) | 0.000 | 0.000 | 0.000 |
| Precisão das citações (citações em documento esperado) | 0.864 | 0.887 | 0.500 |
| Acerto de citação (respondidas que citam documento esperado) | 0.955 | 1.000 | 1.000 |
| Recuperação hit@5 | 1.000 | 1.000 | 1.000 |
| MRR | 1.000 | 1.000 | 0.750 |
| Fatos-chave presentes na resposta | 0.864 | 0.920 | 0.500 |
| Taxa de recusa (geral) | 0.500 | 0.286 | 0.800 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 1.000 |
| Recusa indevida (pergunta respondível) | 0.000 | 0.038 | 0.600 |
| Acurácia responder/recusar | 0.977 | 0.971 | 0.700 |
| Itens (respondíveis / a recusar) | 22 / 22 | 26 / 9 | 5 / 5 |
