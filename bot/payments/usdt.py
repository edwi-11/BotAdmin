"""payments/usdt.py — pago en USDT (jetton sobre TON), verificado on-chain."""
from __future__ import annotations

import html

from . import ton_client as tc
from .base import PaymentError, PaymentProvider, Prepared, Quote, VerifyResult


class UsdtProvider(PaymentProvider):
    code = "usdt"
    label = "USDT (TON)"
    emoji = "🟢"

    def available(self, cfg) -> bool:
        return cfg.ton_enabled and bool(cfg.usdt_jetton_master)

    def missing_config(self, cfg) -> str:
        return "TON_WALLET_ADDRESS (y opcionalmente USDT_JETTON_MASTER)"

    async def quote(self, usd: float, stars: int, cfg) -> Quote:
        # USDT tiene 6 decimales: 1 USD = 1_000_000 unidades.
        return Quote(amount_native=int(round(usd * 1_000_000)), currency="USDT", destination=cfg.ton_wallet)

    async def prepare(self, order: dict, cfg, store, bot) -> Prepared:
        # Jitter único por pedido (≤ 0.0009 USDT) para identificar el pago aunque falte el comentario.
        amount = int(order["amount_native"]) + (order["id"] % 900) + 1
        await store.update_payment(order["id"], amount_native=amount)
        usdt = f"{amount / 1e6:.6f}"
        link = (f"https://app.tonkeeper.com/transfer/{cfg.ton_wallet}?jetton={cfg.usdt_jetton_master}"
                f"&amount={amount}&text={order['order_code']}")
        text = (
            f"🟢 <b>Pago con USDT (red TON)</b>\n\n"
            f"Pedido: <code>{html.escape(order['order_code'])}</code>\n"
            f"Envía EXACTAMENTE: <code>{usdt}</code> USDT\n"
            f"A la dirección:\n<code>{html.escape(cfg.ton_wallet)}</code>\n"
            f"Comentario (obligatorio): <code>{html.escape(order['order_code'])}</code>\n\n"
            "⚠️ Usa solo USDT en la red TON. El importe debe ser exacto. Detecto el pago "
            "automáticamente; también puedes tocar «Verificar pago»."
        )
        return Prepared(text=text, buttons=[("🟢 Abrir en Tonkeeper", link)])

    async def verify(self, order: dict, cfg, store) -> VerifyResult:
        try:
            events = await tc.fetch_events(cfg)
        except PaymentError as exc:
            return VerifyResult("pending", detail=str(exc))
        hit = tc.match_order(order, tc.incoming_usdt(events, cfg.ton_wallet, cfg.usdt_jetton_master))
        if hit is None:
            return VerifyResult("pending")
        return VerifyResult("confirmed", provider_ref=hit.ref, extra={"sender": hit.sender})
