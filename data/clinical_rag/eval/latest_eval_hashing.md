# Avaliação do RAG clínico — embedder `hashing-2048`

Gerado em 2026-12-10T02:44:24+00:00 (UTC). Corpus `441e0e96fcff` (9 documentos, 37 trechos). Ouro `a07668703e59`.
Limiar de confiança: 0.48; cobertura mínima da resposta: 0.608 (calibrado no split dev).

Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas determinísticas para regressão, não validação clínica.

| Métrica | dev | test | hard |
|---|---|---|---|
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 |
| Taxa de alucinação (respostas com frase/número sem suporte) | 0.000 | 0.000 | 0.000 |
| Precisão das citações (citações em documento esperado) | 0.921 | 0.872 | 1.000 |
| Acerto de citação (respondidas que citam documento esperado) | 1.000 | 1.000 | 1.000 |
| Recuperação hit@5 | 1.000 | 1.000 | 1.000 |
| MRR | 0.955 | 1.000 | 0.800 |
| Fatos-chave presentes na resposta | 0.809 | 0.962 | 1.000 |
| Taxa de recusa (geral) | 0.523 | 0.257 | 0.800 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 1.000 |
| Recusa indevida (pergunta respondível) | 0.045 | 0.000 | 0.600 |
| Acurácia responder/recusar | 0.977 | 1.000 | 0.700 |
| Itens (respondíveis / a recusar) | 22 / 22 | 26 / 9 | 5 / 5 |

Portão do CI (split test): OK
