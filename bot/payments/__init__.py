"""
payments/
Un módulo por método de pago (stars, paypal, ton, usdt), todos con la misma interfaz
(`PaymentProvider`) y la misma estructura interna de pedidos (tabla `payments`).
La activación de la suscripción NUNCA ocurre aquí: los proveedores solo verifican y
devuelven un `VerifyResult`; quien confirma es `services.ads_subscriptions.AdsService`.
"""
from __future__ import annotations

from .base import PaymentError, PaymentProvider, Prepared, Quote, VerifyResult
from .paypal import PayPalProvider
from .stars import StarsProvider
from .ton import TonProvider
from .usdt import UsdtProvider


def build_providers() -> dict[str, PaymentProvider]:
    providers = [StarsProvider(), PayPalProvider(), TonProvider(), UsdtProvider()]
    return {p.code: p for p in providers}


__all__ = ["PaymentError", "PaymentProvider", "Prepared", "Quote", "VerifyResult", "build_providers"]
