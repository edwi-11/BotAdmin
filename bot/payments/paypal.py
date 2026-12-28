"""
payments/paypal.py — PayPal Orders API v2 (crear orden -> el cliente aprueba -> captura).

No necesita servidor de webhooks: el bot consulta/captura la orden directamente con PayPal
(verificación contra el proveedor) cuando el cliente toca «Verificar» y en el repaso
automático periódico. Se confirma solo si la captura está COMPLETED, con el importe y la
moneda exactos y el custom_id del pedido.
"""
from __future__ import annotations

import base64
import html
import logging
import time
from decimal import Decimal

import httpx

from .base import PaymentError, PaymentProvider, Prepared, Quote, VerifyResult

logger = logging.getLogger(__name__)

_token_cache: dict[str, float | str] = {"token": "", "exp": 0.0}


class PayPalProvider(PaymentProvider):
    code = "paypal"
    label = "PayPal"
    emoji = "💳"

    def available(self, cfg) -> bool:
        return cfg.paypal_enabled

    def missing_config(self, cfg) -> str:
        return "PAYPAL_CLIENT_ID y PAYPAL_SECRET"

    async def _token(self, cfg, client: httpx.AsyncClient) -> str:
        if _token_cache["token"] and float(_token_cache["exp"]) > time.time() + 60:
            return str(_token_cache["token"])
        basic = base64.b64encode(f"{cfg.paypal_client_id}:{cfg.paypal_secret}".encode()).decode()
        r = await client.post(
            f"{cfg.paypal_base}/v1/oauth2/token",
            headers={"Authorization": f"Basic {basic}"}, data={"grant_type": "client_credentials"},
        )
        if r.status_code != 200:
            raise PaymentError("No pude autenticarme con PayPal. Revisa PAYPAL_CLIENT_ID/PAYPAL_SECRET/PAYPAL_ENV.")
        data = r.json()
        _token_cache.update(token=data["access_token"], exp=time.time() + int(data.get("expires_in", 300)))
        return data["access_token"]

    async def quote(self, usd: float, stars: int, cfg) -> Quote:
        return Quote(amount_native=int(round(usd * 100)), currency="USD")

    async def prepare(self, order: dict, cfg, store, bot) -> Prepared:
        value = f"{Decimal(order['amount_native']) / 100:.2f}"
        me = await bot.get_me()
        back = f"https://t.me/{me.username}"
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": order["order_code"], "custom_id": order["order_code"],
                "description": (order.get("concept") or "Publicidad en Telegram")[:127],
                "amount": {"currency_code": "USD", "value": value},
            }],
            "payment_source": {"paypal": {"experience_context": {
                "user_action": "PAY_NOW", "return_url": back, "cancel_url": back,
                "shipping_preference": "NO_SHIPPING",
            }}},
        }
        async with httpx.AsyncClient(timeout=20) as client:
            token = await self._token(cfg, client)
            r = await client.post(
                f"{cfg.paypal_base}/v2/checkout/orders", json=body,
                headers={"Authorization": f"Bearer {token}", "PayPal-Request-Id": order["order_code"]},
            )
        if r.status_code not in (200, 201):
            logger.error("PayPal create order %s: %s", r.status_code, r.text[:300])
            raise PaymentError("PayPal no pudo crear la orden. Intenta de nuevo en unos minutos.")
        data = r.json()
        link = next((l["href"] for l in data.get("links", []) if l.get("rel") in ("payer-action", "approve")), None)
        if not link:
            raise PaymentError("PayPal no devolvió un enlace de pago.")
        await store.update_payment(order["id"], provider_order_id=data["id"])
        text = (
            f"💳 <b>Pago con PayPal</b>\n\n"
            f"Pedido: <code>{html.escape(order['order_code'])}</code>\n"
            f"Total: <b>{value} USD</b>\n\n"
            "1) Toca «Pagar con PayPal» y aprueba el pago.\n"
            "2) Vuelve aquí y toca «Verificar pago» (también lo reviso automáticamente)."
        )
        return Prepared(text=text, buttons=[("💳 Pagar con PayPal", link)])

    async def verify(self, order: dict, cfg, store) -> VerifyResult:
        pp_id = order.get("provider_order_id")
        if not pp_id:
            return VerifyResult("pending", detail="Orden de PayPal aún no creada.")
        expected = f"{Decimal(order['amount_native']) / 100:.2f}"
        async with httpx.AsyncClient(timeout=20) as client:
            token = await self._token(cfg, client)
            headers = {"Authorization": f"Bearer {token}"}
            r = await client.get(f"{cfg.paypal_base}/v2/checkout/orders/{pp_id}", headers=headers)
            if r.status_code != 200:
                return VerifyResult("pending", detail=f"PayPal respondió {r.status_code}")
            data = r.json()
            status = data.get("status")
            if status == "APPROVED":
                cap = await client.post(
                    f"{cfg.paypal_base}/v2/checkout/orders/{pp_id}/capture",
                    headers={**headers, "PayPal-Request-Id": f"cap-{order['order_code']}",
                             "Content-Type": "application/json"},
                    content=b"{}",
                )
                if cap.status_code not in (200, 201):
                    return VerifyResult("pending", detail=f"Captura PayPal {cap.status_code}")
                data = cap.json()
                status = data.get("status")
        if status != "COMPLETED":
            if status in ("VOIDED",):
                return VerifyResult("failed", detail="Orden anulada en PayPal.")
            return VerifyResult("pending", detail=f"Estado PayPal: {status}")
        unit = (data.get("purchase_units") or [{}])[0]
        captures = (unit.get("payments") or {}).get("captures") or []
        cap = next((c for c in captures if c.get("status") == "COMPLETED"), None)
        if cap is None:
            return VerifyResult("pending", detail="Captura aún no completada.")
        amount = cap.get("amount") or {}
        if (amount.get("currency_code") != "USD" or amount.get("value") != expected
                or (cap.get("custom_id") or unit.get("custom_id")) != order["order_code"]):
            logger.error("PayPal: captura no coincide con el pedido %s: %s", order["order_code"], amount)
            return VerifyResult("failed", detail="El importe/moneda/pedido de PayPal no coincide.")
        return VerifyResult("confirmed", provider_ref=cap["id"])
