Corpus do RAG clínico (homologação)

Regras:
- Só entra protocolo ou literatura pública (tipo: publico) ou conteúdo sintético
  (tipo: sintetico). Nenhum dado de paciente, de piloto ou de prontuário.
- Os arquivos atuais são RESUMOS SINTÉTICOS redigidos a partir da referência
  pública indicada no cabeçalho. Não são o documento oficial. Cada número deve
  ser conferido pelo clínico revisor contra a fonte antes de ir ao ar.
- O loader (src/clinical_rag/corpus.py) recusa arquivo sem id, titulo, tipo e
  referencia_publica, e recusa tipo fora de publico/sintetico.
