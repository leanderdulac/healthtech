"""Horários sugeridos a partir da posologia do cadastro ACS.

Determinístico, sem modelo. Não falha quando a posologia não é reconhecida:
devolve lista vazia e a equipe (ou o tablet) informa ``times`` explicitamente.
Horários fora da janela de envio do WhatsApp (padrão 08:00–20:00) são omitidos.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Iterable, List, Mapping, Optional, Sequence

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DEFAULT_DAYS = (1, 2, 3, 4, 5, 6, 7)

# Intervalo: 12/12h, 12/12, de 12 em 12 horas, de 12h em 12h, 12h em 12h, 8/8h.
_INTERVAL_RE = re.compile(
    r"(?:de\s+)?(\d{1,2})\s*(?:h(?:oras?)?)?\s*(?:/|em)\s*\1\s*(?:h(?:oras?)?)?",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(
    r"(?:(?<![a-z])as|(?<![a-z])a)\s*(\d{1,2})(?:[:h](\d{2}))?\s*h?",
    re.IGNORECASE,
)
_BARE_HOUR_RE = re.compile(r"\b(\d{1,2})\s*h(?:oras?)?\b", re.IGNORECASE)
_NX_RE = re.compile(r"\b([123])\s*x\s*(?:ao\s+dia|\/\s*dia|dia)?\b", re.IGNORECASE)
_DOSE_UNIT = (
    r"(?:cp|cps|pc|pcs|comp|comps|comprimidos?|capsulas?|caps?|drageas?|"
    r"gotas?|ui|ml|saches?|envelopes?|ampolas?)?"
)
_DAILY_COUNT_RE = re.compile(
    rf"\b([123]|uma|duas|tres)\s*(?:x|vez(?:es)?)?\s*{_DOSE_UNIT}\s*(?:ao|por|/)\s*dia\b",
    re.IGNORECASE,
)
_ONCE_A_DAY_RE = re.compile(
    r"\b(1x ao dia|uma vez ao dia|uma vez por dia|1 vez ao dia|1 vez por dia|"
    r"diario|diariamente|todo dia|todos os dias)\b",
    re.IGNORECASE,
)
_TWICE_A_DAY_RE = re.compile(
    r"\b(2x ao dia|duas vezes ao dia|duas vezes por dia|2 vezes ao dia|2 vezes por dia)\b",
    re.IGNORECASE,
)
_THRICE_A_DAY_RE = re.compile(
    r"\b(3x ao dia|tres vezes ao dia|tres vezes por dia|3 vezes ao dia|3 vezes por dia)\b",
    re.IGNORECASE,
)
_COUNT_WORDS = {"uma": 1, "duas": 2, "tres": 3}


def send_window() -> tuple[str, str]:
    start = (os.environ.get("WHATSAPP_CARE_PLAN_WINDOW_START") or "08:00").strip() or "08:00"
    end = (os.environ.get("WHATSAPP_CARE_PLAN_WINDOW_END") or "20:00").strip() or "20:00"
    if not _HHMM_RE.fullmatch(start):
        start = "08:00"
    if not _HHMM_RE.fullmatch(end):
        end = "20:00"
    return start, end


def normalize_hhmm(value: Any) -> Optional[str]:
    raw = str(value or "").strip()
    if _HHMM_RE.fullmatch(raw):
        return raw
    return None


def times_in_window(times: Iterable[str], *, start: Optional[str] = None, end: Optional[str] = None) -> List[str]:
    win_start, win_end = send_window()
    lo = start or win_start
    hi = end or win_end
    out: List[str] = []
    seen = set()
    for item in times:
        hhmm = normalize_hhmm(item)
        if not hhmm or hhmm in seen:
            continue
        if lo <= hhmm <= hi:
            seen.add(hhmm)
            out.append(hhmm)
    return sorted(out)


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _hour_token(hour: int, minute: int = 0) -> Optional[str]:
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _spread(count: int) -> List[str]:
    if count <= 1:
        return ["08:00"]
    if count == 2:
        return ["08:00", "20:00"]
    return ["08:00", "14:00", "20:00"]


def _interval_times(step: int) -> List[str]:
    found: List[str] = []
    hour = 8
    guard = 0
    while guard < 12:
        token = _hour_token(hour % 24)
        if token:
            found.append(token)
        hour += step
        guard += 1
        if hour >= 8 + 24:
            break
    return times_in_window(found)


def _count_from_token(token: str) -> Optional[int]:
    raw = (token or "").strip().lower()
    if raw in _COUNT_WORDS:
        return _COUNT_WORDS[raw]
    if raw.isdigit():
        value = int(raw)
        if 1 <= value <= 3:
            return value
    return None


def suggest_times_from_dosage(dosage: Optional[str]) -> List[str]:
    """Sugere HH:MM a partir de posologia em português. Lista vazia se não reconhecer."""
    raw = (dosage or "").strip()
    if not raw:
        return []
    text = _fold(raw)
    found: List[str] = []

    interval = _INTERVAL_RE.search(text)
    if interval:
        step = int(interval.group(1))
        if step > 0:
            return _interval_times(step)

    clocks = []
    for match in _CLOCK_RE.finditer(text):
        token = _hour_token(int(match.group(1)), int(match.group(2) or 0))
        if token:
            clocks.append(token)
    if clocks:
        in_window = times_in_window(clocks)
        if in_window:
            return in_window
        # Horário explícito fora da janela (ex.: 21h): cai na regra de período
        # (noite → 20:00) quando a posologia também cita o período.

    if re.search(r"\b(noite|a noite|ao deitar|antes de dormir)\b", text):
        found.append("20:00")
    if re.search(r"\b(manha|pela manha|de manha|ao acordar|em jejum)\b", text):
        found.append("08:00")
    if re.search(r"\b(tarde|a tarde|apos o almoco|depois do almoco|almoco)\b", text):
        found.append("14:00")
    if found:
        return times_in_window(found)

    nx = _NX_RE.search(text)
    if nx:
        return times_in_window(_spread(int(nx.group(1))))
    daily = _DAILY_COUNT_RE.search(text)
    if daily:
        count = _count_from_token(daily.group(1))
        if count:
            return times_in_window(_spread(count))
    if _ONCE_A_DAY_RE.search(text):
        return times_in_window(["08:00"])
    if _TWICE_A_DAY_RE.search(text):
        return times_in_window(["08:00", "20:00"])
    if _THRICE_A_DAY_RE.search(text):
        return times_in_window(["08:00", "14:00", "20:00"])

    bare = _BARE_HOUR_RE.search(text)
    if bare:
        token = _hour_token(int(bare.group(1)))
        return times_in_window([token] if token else [])
    return []


def normalize_days(value: Any) -> List[int]:
    if value is None:
        return list(_DEFAULT_DAYS)
    if not isinstance(value, (list, tuple)):
        raise ValueError("days_of_week deve ser lista de inteiros 1..7")
    days = sorted({int(d) for d in value})
    if not days or any(d < 1 or d > 7 for d in days):
        raise ValueError("days_of_week usa 1 (segunda) a 7 (domingo)")
    return days


def public_medication(item: Mapping[str, Any]) -> dict[str, Any]:
    """Formato de leitura: {name, dosage} como hoje, mais campos opcionais se existirem."""
    out: dict[str, Any] = {
        "name": str(item.get("name") or ""),
        "dosage": str(item.get("dosage") or ""),
    }
    if "times" in item and item.get("times") is not None:
        times = [normalize_hhmm(t) for t in (item.get("times") or [])]
        out["times"] = [t for t in times if t]
    if "days_of_week" in item and item.get("days_of_week") is not None:
        try:
            out["days_of_week"] = normalize_days(item.get("days_of_week"))
        except (TypeError, ValueError):
            out["days_of_week"] = list(_DEFAULT_DAYS)
    if "as_needed" in item and item.get("as_needed") is not None:
        out["as_needed"] = bool(item.get("as_needed"))
    return out


def seal_medication(item: Mapping[str, Any]) -> dict[str, Any]:
    """JSON gravado no cadastro. Campos opcionais só entram se foram informados."""
    return public_medication(item)


def reminder_times_for(item: Mapping[str, Any]) -> List[str]:
    explicit = item.get("times")
    if isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)) and explicit:
        return times_in_window(str(t) for t in explicit)
    return suggest_times_from_dosage(str(item.get("dosage") or ""))
