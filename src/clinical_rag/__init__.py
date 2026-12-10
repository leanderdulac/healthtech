"""RAG clínico do Next2U (Saúde Responsiva).

Busca em protocolos/literatura pública e conteúdo sintético, com citação
obrigatória e revisão do clínico. Não decide alerta nem escore: isso continua
na matriz determinística (``src.clinical_intelligence``). Não recebe dado de
paciente.
"""

from .engine import ClinicalRAG, RagAnswer, RagConfig, detect_phi

__all__ = ["ClinicalRAG", "RagAnswer", "RagConfig", "detect_phi"]
