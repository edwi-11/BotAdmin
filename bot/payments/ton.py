"""payments/ton.py — pago en TON nativo, verificado on-chain (destinatario, importe exacto, comentario)."""
from __future__ import annotations

import html
import math

from . import ton_client as tc
from .base import PaymentError, PaymentProvider, Prepared, Quote, VerifyResult


class TonProvider(PaymentProvider):
    code = "ton"
    label = "TON"
    emoji = "💎"

    def available(self, cfg) -> bool:
        return cfg.ton_enabled

    def missing_config(self, cfg) -> str:
        return "TON_WALLET_ADDRESS"

    async def quote(self, usd: float, stars: int, cfg) -> Quote:
        rate = await tc.fetch_ton_usd_rate(cfg)
        # Se redondea hacia arriba a 0.001 TON (múltiplo de 1_000_000 nanoTON); el importe queda
        # fijado en el pedido, así que la cotización no cambia después.
        nano = math.ceil(usd / rate * 1000) * 1_000_000
        return Quote(amount_native=nano, currency="TON", destination=cfg.ton_wallet)

    async def prepare(self, order: dict, cfg, store, bot) -> Prepared:
        # Jitter único por pedido (≤ 0.0001 TON): permite identificar el pago aunque falte el comentario.
        amount = int(order["amount_native"]) + (order["id"] * 7919) % 99991 + 1
        await store.update_payment(order["id"], amount_native=amount)
        ton = f"{amount / 1e9:.9f}"
        link = f"https://app.tonkeeper.com/transfer/{cfg.ton_wallet}?amount={amount}&text={order['order_code']}"
        text = (
            f"💎 <b>Pago con TON</b>\n\n"
            f"Pedido: <code>{html.escape(order['order_code'])}</code>\n"
            f"Envía EXACTAMENTE: <code>{ton}</code> TON\n"
            f"A la dirección:\n<code>{html.escape(cfg.ton_wallet)}</code>\n"
            f"Comentario (obligatorio): <code>{html.escape(order['order_code'])}</code>\n\n"
            "El importe y el comentario deben coincidir exactamente. Detecto el pago automáticamente "
            "(puede tardar un par de minutos); también puedes tocar «Verificar pago»."
        )
        return Prepared(text=text, buttons=[("💎 Abrir en Tonkeeper", link)])

    async def verify(self, order: dict, cfg, store) -> VerifyResult:
        try:
            events = await tc.fetch_events(cfg)
        except PaymentError as exc:
            return VerifyResult("pending", detail=str(exc))
        hit = tc.match_order(order, tc.incoming_ton(events, cfg.ton_wallet))
        if hit is None:
            return VerifyResult("pending")
        return VerifyResult("confirmed", provider_ref=hit.ref, extra={"sender": hit.sender})
