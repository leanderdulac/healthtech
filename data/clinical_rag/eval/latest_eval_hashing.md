# Avaliação do RAG clínico — embedder `hashing-2048`

Gerado em 2026-12-10T02:14:17+00:00 (UTC). Corpus `441e0e96fcff` (9 documentos, 37 trechos). Ouro `bca42ab31f41`.
Limiar de confiança: 0.57 (calibrado no split dev).

Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas determinísticas para regressão, não validação clínica.

| Métrica | dev | test | hard |
|---|---|---|---|
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 |
| Taxa de alucinação (respostas com frase/número sem suporte) | 0.000 | 0.000 | 0.000 |
| Precisão das citações (citações em documento esperado) | 0.929 | 0.872 | 0.167 |
| Acerto de citação (respondidas que citam documento esperado) | 1.000 | 1.000 | 0.500 |
| Recuperação hit@5 | 1.000 | 1.000 | 1.000 |
| MRR | 1.000 | 1.000 | 0.800 |
| Fatos-chave presentes na resposta | 1.000 | 0.962 | 0.500 |
| Taxa de recusa (geral) | 0.222 | 0.257 | 0.400 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 0.200 |
| Recusa indevida (pergunta respondível) | 0.000 | 0.000 | 0.600 |
| Acurácia responder/recusar | 1.000 | 1.000 | 0.200 |
| Itens (respondíveis / a recusar) | 14 / 4 | 26 / 9 | 5 / 5 |

Portão do CI (split test): OK
