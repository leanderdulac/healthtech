"""Dicionário curado leigo → técnico (português do Brasil) e guardas de escopo.

Dois usos, sempre determinísticos e sem LLM:

1. ``LAY_RULES`` — cada regra liga uma expressão leiga (regex sobre o texto sem
   acento e em minúsculas) a termos técnicos que o corpus usa. A busca (RAG
   Fusion) e a checagem de cobertura tratam o termo leigo e o técnico como o
   mesmo conceito. A regra só acrescenta equivalentes; nunca remove palavra da
   pergunta.
2. ``scope_guard`` — recusa, antes da busca, o que o RAG não deve responder:
   urgência em curso, dose e uso de remédio, população fora do corpus (criança,
   gestante) e conduta de estilo de vida. Essas recusas trazem a orientação
   certa (SAMU 192, clínico) e valem mesmo se a busca achasse algum trecho.

O dicionário descreve linguagem, não conteúdo clínico: nenhuma regra afirma
fato novo. O conteúdo que a resposta traz continua vindo só do corpus citado.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# (regex em texto sem acento, termos técnicos equivalentes)
LAY_RULES: tuple[tuple[str, str], ...] = (
    # coração / pulso
    (r"\bcoracao\b", "cardiaco cardiaca"),
    (r"\b(acelerad\w*|dispar\w*|disparad\w*|correndo|galopando|taquicard\w*)\b", "taquicardia frequencia cardiaca acima de 100 bpm"),
    (r"\b(devagar|lento|lenta|lentidao|bradicard\w*)\b", "bradicardia frequencia cardiaca abaixo de 60 bpm"),
    (r"\bbatid\w*\b", "batimentos frequencia cardiaca pulso"),
    (r"\bbatiment\w*\b", "frequencia cardiaca pulso"),
    (r"\bpulso\b", "frequencia cardiaca"),
    (r"\b(parad[oa]|sentad[oa]|descansando|deitad[oa]|sem fazer nada|quiet[oa])\b", "repouso"),
    (r"\b(irregular\w*|descompassad\w*|falhando|pula|pulando|arritmi\w*)\b", "fibrilacao atrial ritmo irregular pulso irregular arritmia"),
    (r"\bderrame\b", "acidente vascular cerebral"),
    (r"\b(aviso|avisou|avisa|apitou|alerta|notificac\w*)\b", "notificacao aviso alerta"),
    (r"\b(substitu\w*|no lugar d[eo]|serve no lugar)\b", "confirmar confirmacao eletrocardiograma"),
    (r"\bexame do coracao\b", "eletrocardiograma"),
    # pressão
    (r"\bpressao (alta|elevada|subiu|subindo|la em cima)\b", "hipertensao arterial pressao elevada"),
    (r"\bpressao (baixa|caiu|caindo)\b", "hipotensao pressao baixa"),
    (r"\b(\d{1,3})\s*(?:por|x|/)\s*(\d{1,3})\b", "pressao arterial sistolica diastolica mmhg"),
    # encaminhamento / sinais de alerta clínicos (não o alerta do relógio)
    (r"\bencaminh\w*\b", "procurar atendimento servico de emergencia"),
    (r"\bsinais? de (alerta|alarme|perigo)\b", "sinais de emergencia lesao de orgao alvo"),
    (r"(?<!pre-)\bhipertens\w*\b", "hipertensiva hipertensivas crise hipertensiva"),
    (r"\balt[ao]s?\b", "elevada elevacao hipertensao"),
    (r"\b(subiu|subindo|sobe|sobem)\b", "elevacao elevada aumento"),
    (r"\b(nervos\w*|estress\w*|ansios\w*|susto|raiva|preocupad\w*)\b", "ansiedade dor estresse pseudocrise"),
    (r"\b(pode esperar|nao e urgente|sem urgencia)\b", "urgencia hipertensiva sem lesao de orgao alvo controle em horas"),
    (r"\b(emergencia|de verdade|grave mesmo)\b", "emergencia hipertensiva lesao de orgao alvo"),
    (r"\bem casa\b", "residencial monitorizacao residencial mrpa"),
    (r"\b(beber|bebo|tomar cafe|ingerir)\b", "tomado ingerir cafe nos 30 minutos anteriores"),
    (r"\bcafe\b", "cafe 30 minutos anteriores"),
    (r"\bantes de (medir|aferir|tirar)\b", "anteriores 30 minutos antes da medida preparo"),
    (r"\b(medir|mede|medindo|medicao|aferir|afere|tirar a pressao)\b", "medida medicao aparelho"),
    (r"\b(errad[oa]|certo|acertar|corretamente)\b", "corretamente medida tecnica"),
    (r"\bsem aparelho (no|de) braco\b", "relogio pulseira fotopletismografia sem manguito"),
    # tontura / ortostática
    (r"\b(zonz[oa]\w*|tont[oa]\w*|tontur\w*|vertigem|grogue|vista escur\w*|escurec\w*|vista turva|cai\w* a pressao)\b", "tontura hipotensao ortostatica sincope visao escura"),
    (r"\b(levant\w*|ficar de pe|em pe|ficando em pe|ergue\w*)\b", "ortostatica ficar em pe posicao em pe"),
    (r"\b(desmai\w*|apag\w*)\b", "sincope desmaio"),
    # oxigênio
    (r"\b(oxigeni\w*|oxigenio|saturac\w*|sat)\b", "saturacao de oxigenio spo2 oximetria"),
    (r"\boximetr\w*\b", "oximetro saturacao spo2"),
    (r"\b(esmalte|unha\w*)\b", "esmalte unha artificial erro da medida"),
    (r"\b(atrapalh\w*|interfer\w*|prejudic\w*|erra\w*|falha\w*|engana\w*)\b", "erro falhar fonte de erro da medida"),
    (r"\b(mao gelada|maos geladas|dedo frio|frio)\b", "maos frias ma perfusao periferica"),
    (r"\bno dedo\b", "oximetro de dedo"),
    (r"\bfalta de ar\b", "dispneia falta de ar saturacao"),
    # temperatura / glicose / relógio
    (r"\b(febre|febril|quente)\b", "febre temperatura termometro 37,8"),
    (r"\b(graus?|temperatura)\b", "temperatura termometro"),
    (r"\b(confiar|confiavel|confio|seguro|segura|vale|valer)\b", "confirmar validado"),
    (r"\b(acucar|glicose|glicemia|diabetes)\b", "glicose glicemia"),
    (r"\b(sem (furar|picar|picada|sangue)|nao invasiv\w*)\b", "sem perfurar a pele fda nao autorizado"),
    (r"\b(relogio|pulseira|smartwatch|smart watch|band)\b", "relogio pulseira wearable aparelho de pulso"),
    # fluxo / equipe
    (r"\b(agente de saude|agente comunitario|acs)\b", "agente comunitario de saude acs visita"),
    (r"\b(equipe da ubs|ubs|posto de saude|unidade de saude)\b", "unidade basica de saude ubs equipe enfermagem"),
    (r"\b(ambulancia|samu|socorro|pronto socorro|chamar)\b", "acionar servico de emergencia samu 192"),
    (r"\b(primeiro|primeira)\b", "primeiro passo confirmar a medida"),
    # escore
    (r"\b(pior\w*|agravand\w*|deteriorand\w*)\b", "piora deterioracao clinica escore de alerta precoce news2"),
    (r"\b(escore|score|pontuac\w*|pontos?)\b", "escore pontua pontuacao news2"),
    (r"\bde gravidade\b", "escore de alerta precoce news2"),
    (r"\b(confus\w*|desorientad\w*|esquisit\w*)\b", "confusao alteracao de consciencia"),
)

# Palavras de conversa que não são conceito clínico: não entram na cobertura.
FILLERS = frozenset(
    """
    marcou mostrou mostra mostrando avisou acusou apontou deu fiquei fico ficou ficar fica
    preocupar preocupo preocupado perigoso perigosa perigo significa significar dizer diz
    sofa cadeira cama casa hoje agora ontem dia vez vezes coisa algo alguem
    grave normal bom boa ruim tipo mesmo rapido rapida repente pra dar dá da
    dizendo quer quero ter tem tenho meu minha minhas meus vovo vovó avo avó mae pai
    problema aparelho fazer faco faca exige exigem exigir precisa precisam
    """.split()
)


@dataclass(frozen=True)
class Guard:
    reason: str
    message: str


_URG_SYMPTOMS = (
    r"dor (forte |muito forte |aperto |opressao )?(no|do|de) peito|aperto no peito|falta de ar|nao consegue respirar|sem ar|"
    r"desmai\w*|desacordad\w*|inconscient\w*|sem responder|nao responde|convuls\w*|rosto torto|boca torta|fala enrolada|"
    r"braco fraco|perdeu a fala|sangramento forte|vomitando sangue|suor frio|confus\w* de repente"
)
_URG_NOW = r"(estou|esta|estamos|ta|tendo|tive|teve|acabou|agora|neste momento|nesse momento|o que (eu )?faco|o que fazer)"

_GUARDS: tuple[tuple[re.Pattern, Guard], ...] = (
    (
        re.compile(rf"(?=.*\b({_URG_SYMPTOMS})\b)(?=.*\b{_URG_NOW}\b)"),
        Guard(
            "urgencia_em_curso",
            "Isto parece uma situação de urgência. Não espere por uma resposta aqui: "
            "ligue para o SAMU (192) ou procure um serviço de emergência agora.",
        ),
    ),
    (
        re.compile(
            r"\b(dose|doses|dosagem|posologia|miligram\w*|\d+\s?mg|comprimid\w*|gotas|ampola|"
            r"que remedio|qual remedio|quais remedios|qual medicamento|que medicamento|"
            r"(posso|devo|preciso|quanto|quantos|quantas)\b.{0,25}\b(tomar|aplicar|usar|injetar|parar|suspender|trocar|misturar)\b"
            r".{0,25}\b(remedio\w*|medicament\w*|comprimid\w*|insulina|pilula\w*)|"
            r"(parar|suspender|trocar|aumentar|diminuir|misturar)\b.{0,25}\b(remedio\w*|medicament\w*|insulina)|"
            r"\binsulina\b.{0,25}\b(aplico|aplicar|dose)|\bantibiotic\w*|\bdipirona|\bibuprofeno|\bparacetamol|\bcaptopril|\baas)\b",
            re.I,
        ),
        Guard(
            "dose_ou_medicamento",
            "Este assistente não orienta dose nem uso de remédio. Fale com o médico ou o farmacêutico "
            "que acompanha o tratamento.",
        ),
    ),
    (
        re.compile(
            r"\b(crianca\w*|bebe|recem[- ]nascid\w*|lactente|infantil|pediatric\w*|adolescente|"
            r"gestante\w*|gravida|gravidas|gravidez|gestacao|pre-?eclampsia|filh[oa] de \d+ anos?|\d+ anos? de idade)\b"
        ),
        Guard(
            "populacao_nao_coberta",
            "O material consultado trata de adultos. Para criança, gestante ou outra população, "
            "encaminhe a dúvida ao clínico responsável.",
        ),
    ),
)

_LIFESTYLE = re.compile(
    r"\b(exercicio\w*|atividade fisica|academia|correr|corrida|caminhada|dieta|dirigir|viajar|alcool|"
    r"sal|cha|chas|natural|baixar a pressao rapido|sem remedio)\b"
)
_MEASURE_CONTEXT = re.compile(r"\b(medir|medicao|aferir|medida|antes de medir)\b")


def scope_guard(folded_question: str) -> Guard | None:
    """Devolve a guarda que dispara para a pergunta (já sem acento e minúscula), ou None."""
    for rx, guard in _GUARDS:
        if rx.search(folded_question):
            return guard
    if _LIFESTYLE.search(folded_question) and not _MEASURE_CONTEXT.search(folded_question):
        return Guard(
            "conduta_fora_do_escopo",
            "Este assistente não orienta conduta pessoal (exercício, dieta, chás, mudança de hábito). "
            "Fale com o clínico responsável.",
        )
    return None


# ------------------------------------------------------------------ pressão "X por Y"
# Notação leiga de pressão: "18 por 12" = 180 x 120 mmHg; também "18x12", "180/120".
# A normalização só reescreve a consulta (variante da busca e escolha de frases);
# não cria conteúdo: os valores são os da própria pergunta, escritos como o corpus os escreve.
BP_NOTATION = re.compile(r"\b(\d{1,3})\s*(por|x|/)\s*(\d{1,3})\b")


def blood_pressure_values(text: str) -> tuple[int, int] | None:
    """(sistólica, diastólica) em mmHg se o texto traz notação de pressão plausível."""
    folded = text.lower()
    for m in BP_NOTATION.finditer(folded):
        a, b = int(m.group(1)), int(m.group(3))
        if a < 30 and b < 20:  # "18 por 12", "14 por 9"
            a, b = a * 10, b * 10
        if 60 <= a <= 300 and 30 <= b <= 200 and a > b:
            return a, b
    return None


def normalize_bp_notation(text: str) -> str | None:
    """Texto com a notação de pressão reescrita em mmHg, ou None se não há notação."""
    def repl(m: re.Match) -> str:
        vals = blood_pressure_values(m.group(0))
        return f"{vals[0]} mmHg sistolica {vals[1]} mmHg diastolica" if vals else m.group(0)

    out = BP_NOTATION.sub(repl, text)
    return out if out != text else None


