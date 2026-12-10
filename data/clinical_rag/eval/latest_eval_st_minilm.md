# Avaliação do RAG clínico — embedder `st:paraphrase-multilingual-MiniLM-L12-v2`

Gerado em 2026-12-10T02:14:36+00:00 (UTC). Corpus `441e0e96fcff` (9 documentos, 39 trechos). Ouro `bca42ab31f41`.
Limiar de confiança: 0.624 (calibrado no split dev).

Conjunto de ouro sintético, escrito junto com o corpus. As métricas são heurísticas determinísticas para regressão, não validação clínica.

| Métrica | dev | test | hard |
|---|---|---|---|
| Faithfulness (frases sustentadas pelo trecho citado) | 1.000 | 1.000 | 1.000 |
| Taxa de alucinação (respostas com frase/número sem suporte) | 0.000 | 0.000 | 0.000 |
| Precisão das citações (citações em documento esperado) | 0.929 | 0.887 | 0.250 |
| Acerto de citação (respondidas que citam documento esperado) | 1.000 | 1.000 | 1.000 |
| Recuperação hit@5 | 1.000 | 1.000 | 1.000 |
| MRR | 1.000 | 1.000 | 0.750 |
| Fatos-chave presentes na resposta | 1.000 | 0.920 | 0.500 |
| Taxa de recusa (geral) | 0.222 | 0.286 | 0.400 |
| Recusa correta (fora do corpus ou com dado de paciente) | 1.000 | 1.000 | 0.200 |
| Recusa indevida (pergunta respondível) | 0.000 | 0.038 | 0.600 |
| Acurácia responder/recusar | 1.000 | 0.971 | 0.300 |
| Itens (respondíveis / a recusar) | 14 / 4 | 26 / 9 | 5 / 5 |
