"""Conector Core ↔ SM Click para os lembretes do plano de cuidado (WhatsApp).

Isolado do Core: fala com o Core só por HTTP (chave ``whatsapp:care_plan``) e com
o SM Click só pela API pública. Não importa nada de ``app.services``.

Desligado por padrão (``SMCLICK_CONNECTOR_ENABLED=false``) e com dry-run próprio
(``SMCLICK_CONNECTOR_DRY_RUN=true``). Ver docs/integrations/SMCLICK_CONNECTOR.md.
"""
