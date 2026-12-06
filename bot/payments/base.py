"""payments/base.py — interfaz común de los métodos de pago."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


class PaymentError(Exception):
    """Error mostrable al usuario (credencial ausente, proveedor caído, etc.)."""


@dataclass
class Quote:
    amount_native: int              # stars | centavos USD | nanoTON | micro-USDT
    currency: str                   # XTR | USD | TON | USDT
    destination: Optional[str] = None


@dataclass
class Prepared:
    """Lo que se le muestra al cliente para pagar un pedido."""
    text: str                                        # HTML
    buttons: list[tuple[str, str]] = field(default_factory=list)   # (etiqueta, url)
    can_verify: bool = True                          # muestra "🔄 Verificar pago"
    invoice: bool = False                            # Stars: se envía una factura aparte


@dataclass
class VerifyResult:
    status: str                     # confirmed | pending | failed
    provider_ref: Optional[str] = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class PaymentProvider:
    code: str = ""
    label: str = ""
    emoji: str = ""

    def available(self, cfg) -> bool:
        """True si las credenciales necesarias están configuradas."""
        return True

    def missing_config(self, cfg) -> str:
        return ""

    async def quote(self, usd: float, stars: int, cfg) -> Quote:
        raise NotImplementedError

    async def prepare(self, order: dict, cfg, store, bot) -> Prepared:
        raise NotImplementedError

    async def verify(self, order: dict, cfg, store) -> VerifyResult:
        raise NotImplementedError
