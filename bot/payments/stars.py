"""
payments/stars.py — Telegram Stars (XTR), API oficial de pagos de servicios digitales.

Flujo: send_invoice(currency="XTR", provider_token="") -> pre_checkout_query (se valida el
pedido) -> successful_payment (mensaje firmado por Telegram). Esa confirmación es la única
fuente de verdad: por eso `verify()` nunca confirma por su cuenta.
"""
from __future__ import annotations

import html
import logging

from telegram import LabeledPrice

from .base import PaymentProvider, Prepared, Quote, VerifyResult

logger = logging.getLogger(__name__)

PAYLOAD_PREFIX = "ads:"


class StarsProvider(PaymentProvider):
    code = "stars"
    label = "Telegram Stars"
    emoji = "⭐"

    async def quote(self, usd: float, stars: int, cfg) -> Quote:
        return Quote(amount_native=int(stars), currency="XTR")

    async def prepare(self, order: dict, cfg, store, bot) -> Prepared:
        text = (
            f"⭐ <b>Pago con Telegram Stars</b>\n\n"
            f"Pedido: <code>{html.escape(order['order_code'])}</code>\n"
            f"Total: <b>{order['amount_native']} ⭐</b>\n\n"
            "Te envié la factura aquí abajo. Al pagarla, tu suscripción se activa automáticamente."
        )
        return Prepared(text=text, can_verify=False, invoice=True)

    async def send_invoice(self, bot, chat_id: int, order: dict, title: str, description: str) -> None:
        await bot.send_invoice(
            chat_id=chat_id,
            title=title[:32],
            description=description[:255],
            payload=PAYLOAD_PREFIX + order["order_code"],
            provider_token="",            # Stars no usa proveedor
            currency="XTR",
            prices=[LabeledPrice(label=title[:32], amount=int(order["amount_native"]))],
        )

    async def verify(self, order: dict, cfg, store) -> VerifyResult:
        return VerifyResult("pending", detail="Stars se confirma con el evento successful_payment de Telegram.")

    async def refund(self, bot, user_id: int, charge_id: str) -> None:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
