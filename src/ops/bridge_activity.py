"""Quando a ponte de relógios (monólito → API secure) deve consultar o Core.

A ponte só existe para empurrar leituras novas ao WebSocket do painel. Sem
ninguém olhando, consultar o Core a cada 2 s mantém a instância do Core
ativa 24 h por dia sem benefício. Este módulo guarda o último sinal de uso do
painel (chamada a /api/v1/ops/fleet-summary, por exemplo) e acorda a ponte na
hora quando alguém volta — sem esperar o próximo ciclo.

Tudo roda no event loop do servidor (middleware HTTP e handler de WebSocket),
então não há disputa entre threads.
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

# Depois da última consulta do painel, a ponte segue ativa por este tempo.
ACTIVITY_WINDOW_SECONDS = 60.0
# Ociosa, a ponte reconfere o estado no máximo a cada N s (sem chamar o Core).
IDLE_RECHECK_SECONDS = 30.0
# Rotas HTTP que contam como "alguém está usando o painel".
PANEL_ACTIVITY_PATHS = frozenset({"/api/v1/ops/fleet-summary"})


class BridgeActivity:
    def __init__(
        self,
        window_seconds: float = ACTIVITY_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._last: Optional[float] = None
        self._event: Optional[asyncio.Event] = None

    def touch(self) -> None:
        """Registra uso do painel e acorda a ponte se ela estiver dormindo."""
        self._last = self._clock()
        self.wake()

    def wake(self) -> None:
        if self._event is not None:
            self._event.set()

    def recently_active(self) -> bool:
        if self._last is None:
            return False
        return (self._clock() - self._last) < self.window_seconds

    async def wait(self, timeout: float = IDLE_RECHECK_SECONDS) -> bool:
        """Dorme até `touch()`/`wake()` ou até `timeout`. True se foi acordada.

        O Event é criado aqui (no loop corrente) para não ficar preso a um
        loop antigo. Quem chama deve conferir o estado antes de dormir; como
        não há `await` entre a conferência e a criação do Event, nenhum aviso
        se perde.
        """
        event = asyncio.Event()
        self._event = event
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            if self._event is event:
                self._event = None

    def reset(self) -> None:
        """Utilitário de teste."""
        self._last = None
        self.wake()


bridge_activity = BridgeActivity()
