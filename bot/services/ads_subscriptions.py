"""
services/ads_subscriptions.py
Lógica de negocio de la publicidad por suscripción. NO programa mensajes por su cuenta:
usa el motor de mensajes recurrentes que ya tenía el bot (tabla recurring_messages +
JobQueue, handlers/recurring.py) y solo agrega el enlace dueño/suscripción/campaña/vencimiento.

Piezas:
  - Pedidos y confirmación idempotente (solo un pago CONFIRMADO activa servicios).
  - Suscripciones (alta, renovación que suma días al vencimiento, complemento premium).
  - Puente con el motor recurrente: sync_campaign() crea/actualiza/pausa la fila recurrente.
  - Ganchos que el motor llama antes/después de publicar: can_publish() / log_publication().
  - Tareas periódicas (JobQueue existente): verificación de pagos, vencimientos, avisos, copias.
"""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ads_config import AdsConfig
from ads_store import AdsStore
from payments import PaymentError, PaymentProvider, Prepared, build_providers
from services.ads_receipts import render_receipt_async

logger = logging.getLogger(__name__)

DAY = 86400
MAX_OPEN_ORDERS = 5
METHOD_ORDER = ("stars", "paypal", "ton", "usdt")


def fmt_dt(cfg: AdsConfig, ts: Optional[int]) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, cfg.tz).strftime("%d/%m/%Y %H:%M")


def fmt_interval(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    return f"{seconds // 60} min"


def format_amount(p: Any) -> str:
    """Importe legible según el método del pago."""
    cur, n = p["currency"], int(p["amount_native"])
    if cur == "XTR":
        return f"{n} Stars"
    if cur == "USD":
        return f"{n / 100:.2f} USD"
    if cur == "TON":
        return f"{n / 1e9:.4f} TON"
    return f"{n / 1e6:.4f} USDT"


class AdsService:
    def __init__(self, application: Any, db: Any, store: AdsStore, cfg: AdsConfig,
                 providers: Optional[dict[str, PaymentProvider]] = None) -> None:
        self.app = application
        self.db = db
        self.store = store
        self.cfg = cfg
        self.providers = providers or build_providers()
        self._last_error_alert: dict[int, float] = {}
        self._confirm_lock = asyncio.Lock()

    @property
    def bot(self):
        return self.app.bot

    # ------------------------------------------------------------------ #
    # Utilidades
    # ------------------------------------------------------------------ #
    def is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_ids

    async def notify_admins(self, text: str, reply_markup=None) -> list[tuple[int, int]]:
        sent: list[tuple[int, int]] = []
        for admin_id in self.cfg.admin_ids:
            try:
                m = await self.bot.send_message(admin_id, text, parse_mode="HTML", reply_markup=reply_markup,
                                                disable_web_page_preview=True)
                sent.append((admin_id, m.message_id))
            except Exception as exc:  # el admin no inició el bot, bloqueó, etc.
                logger.warning("No pude avisar al admin %s: %s", admin_id, exc)
        return sent

    async def _safe_send(self, user_id: int, text: str, reply_markup=None) -> bool:
        try:
            await self.bot.send_message(user_id, text, parse_mode="HTML", reply_markup=reply_markup,
                                        disable_web_page_preview=True)
            return True
        except Exception as exc:
            logger.warning("No pude escribirle al usuario %s: %s", user_id, exc)
            return False

    def premium_active(self, sub: Any, now: Optional[int] = None) -> bool:
        now = now or int(time.time())
        return bool(sub["premium_until"] and sub["premium_until"] > now and sub["expires_at"] > now)

    async def allowed_intervals(self, sub: Any) -> list[int]:
        """Frecuencias que puede elegir el cliente: ≥ 60 min gratis; 30 min solo con premium vigente."""
        from handlers.recurring import INTERVAL_OPTIONS
        free_min = await self.store.get_int("free_min_interval")
        premium = await self.store.get_int("premium_interval")
        opts = sorted({sec for _, sec in INTERVAL_OPTIONS if sec >= free_min})
        if self.premium_active(sub):
            opts = sorted({premium, *opts})
        return opts

    async def enabled_methods(self) -> list[tuple[PaymentProvider, bool, bool]]:
        """[(proveedor, habilitado_por_admin, configurado)] en orden de menú."""
        out = []
        for code in METHOD_ORDER:
            prov = self.providers[code]
            on = bool(await self.store.get_int(f"method_{code}"))
            out.append((prov, on, prov.available(self.cfg)))
        return out

    # ------------------------------------------------------------------ #
    # Pedidos
    # ------------------------------------------------------------------ #
    async def totals(self, plan_code: str, premium: bool) -> tuple[float, int]:
        plan = await self.store.get_plan(plan_code)
        if plan is None or not plan["active"]:
            raise PaymentError("Ese plan ya no está disponible.")
        usd, stars = float(plan["price_usd"]), int(plan["stars"])
        if premium:
            usd += float(await self.store.get_setting("premium_usd"))
            stars += await self.store.get_int("premium_stars")
        return usd, stars

    async def create_order(self, user_id: int, method: str, plan_code: str, premium: bool,
                           renew_sub_id: Optional[int] = None) -> tuple[dict, Prepared]:
        if await self.store.is_suspended(user_id):
            raise PaymentError("Tu cuenta está suspendida. Contacta a soporte con /ayuda.")
        prov = self.providers.get(method)
        if prov is None or not await self.store.get_int(f"method_{method}"):
            raise PaymentError("Ese método de pago no está habilitado.")
        if not prov.available(self.cfg):
            raise PaymentError("Ese método de pago aún no está configurado.")
        if await self.store.count_open_orders(user_id) >= MAX_OPEN_ORDERS:
            raise PaymentError("Tienes demasiados pedidos sin pagar. Cancela alguno o espera a que expiren.")
        if renew_sub_id is not None:
            sub = await self.store.get_subscription(renew_sub_id)
            if sub is None or sub["user_id"] != user_id:
                raise PaymentError("Suscripción no encontrada.")
        usd, stars = await self.totals(plan_code, premium)
        quote = await prov.quote(usd, stars, self.cfg)
        ttl = self.cfg.order_ttl_minutes * 60
        code = "AD-" + secrets.token_hex(4).upper()
        pid = await self.store.create_payment(
            order_code=code, user_id=user_id, method=method, plan_code=plan_code, premium=premium,
            renew_subscription_id=renew_sub_id, amount_usd=usd, amount_native=quote.amount_native,
            currency=quote.currency, destination=quote.destination,
            # Stars paga dentro de Telegram al instante; aun así el pedido caduca para no acumular basura.
            expires_at=int(time.time()) + ttl,
        )
        order = dict(await self.store.get_payment(pid))
        try:
            prepared = await prov.prepare(order, self.cfg, self.store, self.bot)
        except Exception:
            await self.store.update_payment(pid, status="rejected")
            raise
        return dict(await self.store.get_payment(pid)), prepared

    async def order_title(self, order: Any) -> tuple[str, str]:
        plan = await self.store.get_plan(order["plan_code"])
        name = plan["name"] if plan else order["plan_code"]
        title = f"Publicidad: {name}"
        desc = f"{name} ({plan['days'] if plan else '?'} días)"
        if order["premium"]:
            desc += " + complemento premium (cada 30 min)"
        return title, desc

    async def cancel_order(self, order_id: int, user_id: int) -> bool:
        p = await self.store.get_payment(order_id)
        if p is None or p["user_id"] != user_id or p["status"] != "pending":
            return False
        await self.store.update_payment(order_id, status="rejected")
        return True

    async def verify_order(self, order_id: int) -> str:
        """Verifica un pedido directamente con el proveedor. Devuelve: confirmed | pending | failed | done."""
        p = await self.store.get_payment(order_id)
        if p is None:
            return "failed"
        if p["status"] == "confirmed":
            return "done"
        if p["status"] not in ("pending", "processing"):
            return "failed"
        prov = self.providers[p["method"]]
        try:
            res = await prov.verify(dict(p), self.cfg, self.store)
        except Exception as exc:
            logger.warning("verify %s (%s) falló: %s", p["order_code"], p["method"], exc)
            return "pending"
        if res.status == "confirmed" and res.provider_ref:
            await self.confirm_payment(order_id, res.provider_ref)
            return "confirmed"
        if res.status == "failed":
            await self.store.update_payment(order_id, status="rejected")
            await self.notify_admins(
                f"⚠️ Pago <code>{html.escape(p['order_code'])}</code> ({p['method']}) rechazado: "
                f"{html.escape(res.detail)}"
            )
            await self._safe_send(
                p["user_id"],
                f"❌ No pude validar tu pago <code>{html.escape(p['order_code'])}</code>: {html.escape(res.detail)}\n"
                "Si crees que es un error, escribe /ayuda.",
            )
            return "failed"
        return "pending"

    # ------------------------------------------------------------------ #
    # Confirmación (idempotente) y activación
    # ------------------------------------------------------------------ #
    async def confirm_payment(self, payment_id: int, provider_ref: str) -> Optional[int]:
        """Único punto por el que un pago pasa a CONFIRMADO y activa una suscripción.
        claim_confirmation() es atómico: si dos eventos llegan a la vez, o la misma transacción
        del proveedor se intenta usar en otro pedido, solo uno gana y los demás reciben None."""
        async with self._confirm_lock:
            if not await self.store.claim_confirmation(payment_id, provider_ref):
                return None
            p = await self.store.get_payment(payment_id)
            sub_id = await self.apply_payment(p)
        await self._after_confirmed(p, sub_id)
        return sub_id

    async def apply_payment(self, p: Any) -> int:
        """Crea o renueva la suscripción. Renovar anticipado SUMA los días al vencimiento anterior."""
        plan = await self.store.get_plan(p["plan_code"])
        days = int(plan["days"]) if plan else 30
        now = int(time.time())
        rid = p["renew_subscription_id"]
        sub = await self.store.get_subscription(rid) if rid else None
        if sub is not None:
            new_exp = max(now, sub["expires_at"]) + days * DAY
            premium_until = new_exp if p["premium"] else sub["premium_until"]
            fields: dict[str, Any] = dict(expires_at=new_exp, premium_until=premium_until, plan_code=p["plan_code"],
                                          reminder_sent=0, expired_notified=0)
            if sub["status"] == "expired":
                fields["status"] = "active"
            await self.store.update_subscription(sub["id"], **fields)
            sub_id = sub["id"]
        else:
            new_exp = now + days * DAY
            sub_id = await self.store.create_subscription(
                p["user_id"], p["plan_code"], now, new_exp, new_exp if p["premium"] else None
            )
        await self.store.update_payment(p["id"], subscription_id=sub_id)
        return sub_id

    async def receipt_data(self, p: Any) -> dict:
        user = await self.store.get_user(p["user_id"])
        sub = await self.store.get_subscription(p["subscription_id"])
        plan = await self.store.get_plan(p["plan_code"])
        prov = self.providers.get(p["method"])
        premium_label = "No"
        if p["premium"]:
            premium_label = f"Sí (cada {fmt_interval(await self.store.get_int('premium_interval'))})"
        username = f"@{user['username']}" if user and user["username"] else ""
        return {
            "number": "", "name": (user["first_name"] if user else None) or str(p["user_id"]),
            "username": username, "user_id": p["user_id"], "plan": plan["name"] if plan else p["plan_code"],
            "method": prov.label if prov else p["method"], "amount": format_amount(p), "premium": premium_label,
            "purchased": fmt_dt(self.cfg, p["confirmed_at"] or p["created_at"]),
            "starts": fmt_dt(self.cfg, sub["starts_at"] if sub else None),
            "expires": fmt_dt(self.cfg, sub["expires_at"] if sub else None), "status": "PAGADO",
        }

    async def make_receipt(self, p: Any) -> Optional[Any]:
        existing = await self.store.get_receipt_by_payment(p["id"])
        if existing:
            return existing
        data = await self.receipt_data(p)
        path = self.cfg.receipts_dir / f"{p['order_code']}.png"
        data["number"] = f"REC-{p['id']:06d}"
        await render_receipt_async(data, path)
        return await self.store.create_receipt(p["id"], p["user_id"], str(path))

    async def _after_confirmed(self, p: Any, sub_id: int) -> None:
        from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
        sub = await self.store.get_subscription(sub_id)
        receipt = None
        try:
            receipt = await self.make_receipt(await self.store.get_payment(p["id"]))
        except Exception:
            logger.exception("No se pudo generar el comprobante del pago %s", p["id"])
        kb = K([[B("📣 Configurar mi publicidad", callback_data=f"ad:sub:{sub_id}")],
                [B("🧾 Mis comprobantes", callback_data="ad:rcp:0")]])
        text = (
            "✅ <b>¡Pago confirmado!</b>\n\n"
            f"Tu suscripción está activa hasta el <b>{fmt_dt(self.cfg, sub['expires_at'])}</b>.\n"
            "Te dejo abajo tu recibo y el panel para configurar tu anuncio."
        )
        await self._safe_send(p["user_id"], text, kb)
        if receipt is not None:
            await self.send_receipt(p["user_id"], receipt)
        # Justo después del recibo se abre el editor del anuncio (si aún no tiene uno),
        # o el panel de la suscripción si es una renovación con anuncio ya cargado.
        try:
            from handlers.ads_client import _editor_view, _new_draft, _sub_view
            ad = await self.store.get_ad(sub_id)
            sub = await self.store.get_subscription(sub_id)
            if ad is None:
                panel_text, panel_kb = _editor_view(_new_draft(sub_id))
                panel_text = "🎉 <b>¡Vamos a crear tu anuncio!</b>\n\n" + panel_text
            else:
                panel_text, panel_kb = await _sub_view(self, sub)
            await self._safe_send(p["user_id"], panel_text, panel_kb)
        except Exception:
            logger.exception("No pude abrir el panel de publicidad tras el pago %s", p["id"])
        # Renovación de una campaña ya aprobada: se reanuda sola con la nueva vigencia.
        try:
            await self.sync_campaign(sub_id)
        except Exception:
            logger.exception("sync_campaign tras pago %s", p["id"])
        user = await self.store.get_user(p["user_id"])
        who = f"@{user['username']}" if user and user["username"] else str(p["user_id"])
        await self.notify_admins(
            f"💰 <b>Nuevo pago</b> <code>{html.escape(p['order_code'])}</code>\n"
            f"{html.escape(who)} · {html.escape(format_amount(p))} · {p['method']}"
            f"{' · renovación' if p['renew_subscription_id'] else ''}"
        )

    async def send_receipt(self, chat_id: int, receipt: Any) -> bool:
        path = Path(receipt["file_path"])
        if not path.is_file():  # se regenera si el archivo se perdió
            p = await self.store.get_payment(receipt["payment_id"])
            data = await self.receipt_data(p)
            data["number"] = receipt["number"]
            await render_receipt_async(data, path)
        try:
            with open(path, "rb") as fh:
                await self.bot.send_document(chat_id, fh, filename=f"{receipt['number']}.png",
                                             caption=f"🧾 Comprobante {receipt['number']}")
            return True
        except Exception as exc:
            logger.warning("No pude enviar el comprobante %s: %s", receipt["number"], exc)
            return False

    # ------------------------------------------------------------------ #
    # Anuncios: aprobación
    # ------------------------------------------------------------------ #
    async def submit_ad(self, sub_id: int) -> str:
        """Envía el anuncio guardado a revisión (o lo aprueba directo si la revisión está apagada)."""
        sub = await self.store.get_subscription(sub_id)
        ad = await self.store.get_ad(sub_id)
        if sub is None or ad is None:
            return "missing"
        if await self.store.get_int("require_approval"):
            await self.store.save_ad(ad["user_id"], sub_id, status="pending")
            await self._notify_pending_ad(ad["id"])
            return "pending"
        await self.store.save_ad(ad["user_id"], sub_id, status="approved")
        await self.sync_campaign(sub_id)
        return "approved"

    async def _notify_pending_ad(self, ad_id: int) -> None:
        from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
        ad = await self.store.get_ad_by_id(ad_id)
        user = await self.store.get_user(ad["user_id"])
        who = f"@{user['username']}" if user and user["username"] else str(ad["user_id"])
        kb = K([[B("✅ Aprobar", callback_data=f"adm:ap:{ad_id}"), B("❌ Rechazar", callback_data=f"adm:rj:{ad_id}")],
                [B("👁 Ver anuncio", callback_data=f"adm:adv:{ad_id}")]])
        await self.notify_admins(f"📝 <b>Anuncio pendiente de aprobación</b> de {html.escape(who)} "
                                 f"(suscripción #{ad['subscription_id']}).", kb)

    async def approve_ad(self, ad_id: int) -> bool:
        ad = await self.store.get_ad_by_id(ad_id)
        if ad is None:
            return False
        await self.store.save_ad(ad["user_id"], ad["subscription_id"], status="approved", reject_reason=None)
        await self.sync_campaign(ad["subscription_id"])
        await self._safe_send(ad["user_id"], "✅ <b>Tu anuncio fue aprobado</b> y se publicará según tu frecuencia.")
        return True

    async def reject_ad(self, ad_id: int, reason: str = "") -> bool:
        ad = await self.store.get_ad_by_id(ad_id)
        if ad is None:
            return False
        await self.store.save_ad(ad["user_id"], ad["subscription_id"], status="rejected", reject_reason=reason or None)
        extra = f"\nMotivo: {html.escape(reason)}" if reason else ""
        await self._safe_send(ad["user_id"], "❌ <b>Tu anuncio no fue aprobado.</b>" + extra +
                              "\nPuedes editarlo y volver a enviarlo desde tu panel.")
        return True

    # ------------------------------------------------------------------ #
    # Puente con el motor de mensajes recurrentes
    # ------------------------------------------------------------------ #
    async def _retire_message(self, rec: Any) -> None:
        """Quita del grupo el último anuncio publicado (best effort) al detener la campaña."""
        if rec is not None and rec.last_message_id:
            try:
                await self.bot.delete_message(rec.group_id, rec.last_message_id)
            except Exception:
                pass
            await self.db.clear_recurring_last_message(rec.id)

    async def _disable_recurring(self, camp: Any) -> None:
        from handlers.recurring import unschedule_recurring_job
        if not camp["recurring_id"]:
            return
        rec = await self.db.get_recurring_message(camp["recurring_id"])
        if rec is None:
            return
        unschedule_recurring_job(self.app, rec.id)
        if rec.enabled:
            await self.db.set_recurring_enabled(rec.id, False)
            await self._retire_message(rec)

    async def sync_campaign(self, sub_id: int) -> None:
        """Deja la fila de recurring_messages y el job exactamente como lo dicta el estado actual:
        suscripción vigente + anuncio aprobado + campaña no pausada + cliente no suspendido => publica."""
        from handlers.recurring import schedule_recurring_job
        sub = await self.store.get_subscription(sub_id)
        if sub is None:
            return
        now = int(time.time())
        camp = await self.store.ensure_campaign(sub["user_id"], sub_id, await self.store.get_int("free_min_interval"))
        ad = await self.store.get_ad(sub_id)
        suspended = await self.store.is_suspended(sub["user_id"])

        if sub["status"] != "active" or sub["expires_at"] <= now:
            if camp["state"] != "expired":
                await self.store.update_campaign(camp["id"], state="expired")
            await self._disable_recurring(camp)
            return
        if suspended:  # cliente suspendido: se detiene sin tocar el estado de la campaña (al reactivar se reanuda)
            await self._disable_recurring(camp)
            return
        if camp["state"] in ("paused", "paused_admin"):
            await self._disable_recurring(camp)
            return
        if ad is None or ad["status"] != "approved" or not self.cfg.target_chat_id:
            if camp["state"] == "expired":
                await self.store.update_campaign(camp["id"], state="idle")
            # Edición pendiente/rechazada de un anuncio ya publicado: sigue el último contenido aprobado.
            if not (camp["recurring_id"] and ad and ad["status"] in ("pending", "rejected")
                    and camp["state"] == "active"):
                await self._disable_recurring(camp)
            return

        # --- Debe publicar: crear o actualizar la fila recurrente existente ---
        interval = int(camp["interval_seconds"])
        free_min = await self.store.get_int("free_min_interval")
        if interval < free_min and not self.premium_active(sub, now):
            interval = free_min
        if camp["state"] != "active":
            await self.store.update_campaign(camp["id"], state="active")
        content = dict(content_type=ad["content_type"], text=ad["text"], entities=ad["entities"],
                       file_id=ad["file_id"], buttons=ad["buttons"], interval_seconds=interval)
        link = dict(owner_user_id=sub["user_id"], subscription_id=sub_id, campaign_id=camp["id"],
                    expires_at=sub["expires_at"], ad_status="active")
        rec = await self.db.get_recurring_message(camp["recurring_id"]) if camp["recurring_id"] else None
        if rec is None:
            rec_id = await self.db.add_recurring_message(
                self.cfg.target_chat_id, ad["content_type"], ad["text"], ad["entities"], ad["file_id"],
                ad["buttons"], interval, pin=True, delete_previous=True, created_by=sub["user_id"],
            )
            await self.db.update_recurring_message(rec_id, **link)
            await self.store.update_campaign(camp["id"], recurring_id=rec_id, interval_seconds=interval)
            first: Optional[float] = 10  # primera emisión casi inmediata
        else:
            rec_id = rec.id
            await self.db.update_recurring_message(rec_id, **content, **link)
            await self.store.update_campaign(camp["id"], interval_seconds=interval)
            if not rec.enabled:
                await self.db.set_recurring_enabled(rec_id, True)
            # Respeta el intervalo contratado: tiempo restante desde la última emisión.
            first = (rec.last_sent_at + interval - now) if rec.last_sent_at else 10
        # schedule_recurring_job quita antes cualquier job con el mismo nombre: nunca hay duplicados.
        schedule_recurring_job(self.app, rec_id, interval, first=first)

    async def set_interval(self, sub_id: int, seconds: int) -> bool:
        sub = await self.store.get_subscription(sub_id)
        if sub is None or seconds not in await self.allowed_intervals(sub):
            return False
        camp = await self.store.ensure_campaign(sub["user_id"], sub_id, seconds)
        await self.store.update_campaign(camp["id"], interval_seconds=seconds)
        await self.sync_campaign(sub_id)
        return True

    async def set_paused(self, sub_id: int, paused: bool, by_admin: bool = False) -> bool:
        sub = await self.store.get_subscription(sub_id)
        if sub is None:
            return False
        camp = await self.store.ensure_campaign(sub["user_id"], sub_id, await self.store.get_int("free_min_interval"))
        if paused:
            await self.store.update_campaign(camp["id"], state="paused_admin" if by_admin else "paused")
        else:
            if camp["state"] == "paused_admin" and not by_admin:
                return False  # lo pausó el administrador: solo él puede reanudar
            await self.store.update_campaign(camp["id"], state="idle")
        await self.sync_campaign(sub_id)
        return True

    async def set_user_suspended(self, user_id: int, suspended: bool) -> None:
        await self.store.set_suspended(user_id, suspended)
        for sub in await self.store.user_subscriptions(user_id):
            await self.sync_campaign(sub["id"])
        await self._safe_send(user_id, "🚫 Tu cuenta de publicidad fue suspendida. Escribe /ayuda para contactar a soporte."
                              if suspended else "✅ Tu cuenta de publicidad fue reactivada.")

    # ------------------------------------------------------------------ #
    # Ganchos que llama el motor recurrente (handlers/recurring.py)
    # ------------------------------------------------------------------ #
    async def can_publish(self, rec: Any) -> bool:
        now = int(time.time())
        sub = await self.store.get_subscription(rec.subscription_id)
        if sub is None or sub["status"] != "active" or sub["expires_at"] <= now:
            return False
        if await self.store.is_suspended(sub["user_id"]):
            return False
        camp = await self.store.get_campaign_by_id(rec.campaign_id) if rec.campaign_id else None
        return camp is not None and camp["state"] == "active"

    async def log_publication(self, rec: Any, message_id: Optional[int], error: Optional[str]) -> None:
        try:
            await self.store.add_publication_log(rec.id, rec.campaign_id, rec.subscription_id, rec.owner_user_id,
                                                 rec.group_id, message_id, error)
        except Exception:
            logger.exception("No se pudo registrar la publicación de %s", rec.id)
            return
        if error:
            # Aviso al admin como máximo una vez por hora y campaña.
            last = self._last_error_alert.get(rec.id, 0)
            if time.time() - last > 3600:
                self._last_error_alert[rec.id] = time.time()
                await self.notify_admins(
                    f"⚠️ <b>Error al publicar</b> (campaña #{rec.campaign_id}, suscripción #{rec.subscription_id}):\n"
                    f"<code>{html.escape(error[:300])}</code>"
                )

    # ------------------------------------------------------------------ #
    # Tareas periódicas (JobQueue existente)
    # ------------------------------------------------------------------ #
    async def verify_job(self, context: Any = None) -> None:
        """Repaso automático de pedidos abiertos de PayPal/TON/USDT: confirma solo, sin intervención."""
        now = int(time.time())
        for p in await self.store.open_payments(("paypal", "ton", "usdt")):
            if p["expires_at"] and p["expires_at"] < now:
                continue
            try:
                await self.verify_order(p["id"])
            except Exception:
                logger.exception("verify_job pedido %s", p["order_code"])

    async def housekeeping_job(self, context: Any = None) -> None:
        from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
        now = int(time.time())
        await self.store.expire_stale_payments(now)

        # Recuperación tras caídas: pagos confirmados sin suscripción / sin comprobante.
        for p in await self.store.unapplied_payments():
            if now - (p["confirmed_at"] or 0) < 90:
                continue  # recién confirmado: lo está activando confirm_payment()
            async with self._confirm_lock:
                fresh = await self.store.get_payment(p["id"])
                if fresh["subscription_id"] is not None:
                    continue
                logger.warning("Recuperando pago confirmado sin aplicar: %s", p["order_code"])
                sub_id = await self.apply_payment(fresh)
            await self._after_confirmed(fresh, sub_id)
        for p in await self.store.unreceipted_payments():
            try:
                receipt = await self.make_receipt(p)
                if receipt:
                    await self.send_receipt(p["user_id"], receipt)
            except Exception:
                logger.exception("Recuperando comprobante %s", p["order_code"])

        # Avisos de vencimiento (3 días antes por defecto).
        days = await self.store.get_int("reminder_days")
        for sub in await self.store.subs_due_reminder(now, days * DAY):
            await self.store.update_subscription(sub["id"], reminder_sent=1)
            await self._safe_send(
                sub["user_id"],
                "⏰ <b>¡Tu publicidad está próxima a vencer!</b>\n\n"
                f"Tu suscripción finalizará el <b>{fmt_dt(self.cfg, sub['expires_at'])}</b>.\n\n"
                "Renueva ahora para mantener tu anuncio publicado sin interrupciones.",
                K([[B("🔄 RENOVAR", callback_data=f"ad:renew:{sub['id']}")]]),
            )

        # Vencimientos: se detienen las publicaciones, el anuncio se conserva.
        for sub in await self.store.subs_expired(now):
            await self.store.update_subscription(sub["id"], status="expired")
            await self.sync_campaign(sub["id"])
            if not sub["expired_notified"]:
                await self.store.update_subscription(sub["id"], expired_notified=1)
                await self._safe_send(
                    sub["user_id"],
                    "⛔ <b>Tu suscripción de publicidad venció.</b>\n\n"
                    "Detuve las publicaciones, pero tu anuncio sigue guardado. "
                    "Renueva y se vuelve a publicar al instante.",
                    K([[B("🔄 Renovar ahora", callback_data=f"ad:renew:{sub['id']}")]]),
                )

        # Premium vencido (renovaron sin el complemento): se baja a la frecuencia gratuita.
        free_min = await self.store.get_int("free_min_interval")
        for camp in await self.store.campaigns_needing_downgrade(now, free_min):
            await self.store.update_campaign(camp["id"], interval_seconds=free_min)
            await self.sync_campaign(camp["subscription_id"])
            await self._safe_send(camp["user_id"],
                                  f"ℹ️ Tu complemento premium terminó: la frecuencia pasó a cada {fmt_interval(free_min)}.")

    async def backup_job(self, context: Any = None) -> Optional[Path]:
        return await asyncio.to_thread(self._backup_sync)

    def _backup_sync(self) -> Optional[Path]:
        """Copia consistente de la base con la API de backup de SQLite; conserva las últimas N."""
        try:
            self.cfg.backups_dir.mkdir(parents=True, exist_ok=True)
            dest = self.cfg.backups_dir / f"bot-{datetime.now(self.cfg.tz).strftime('%Y%m%d-%H%M%S')}.db"
            src = sqlite3.connect(self.db._path)
            try:
                dst = sqlite3.connect(dest)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            old = sorted(self.cfg.backups_dir.glob("bot-*.db"))[:-self.cfg.backup_keep]
            for f in old:
                f.unlink(missing_ok=True)
            return dest
        except Exception:
            logger.exception("Falló la copia de seguridad")
            return None

    async def refund(self, payment_id: int) -> tuple[bool, str]:
        """Reembolso administrativo: Stars por API oficial; otros métodos se devuelven fuera del bot."""
        p = await self.store.get_payment(payment_id)
        if p is None or p["status"] != "confirmed":
            return False, "El pago no está confirmado."
        note = ""
        if p["method"] == "stars":
            try:
                await self.providers["stars"].refund(self.bot, p["user_id"], p["provider_ref"])
            except Exception as exc:
                return False, f"Telegram rechazó el reembolso: {exc}"
        else:
            note = " Recuerda devolver el dinero manualmente en el proveedor."
        await self.store.update_payment(payment_id, status="refunded")
        if p["subscription_id"]:
            sub = await self.store.get_subscription(p["subscription_id"])
            if sub is not None:
                await self.store.update_subscription(sub["id"], status="expired", expires_at=int(time.time()))
                await self.sync_campaign(sub["id"])
        await self._safe_send(p["user_id"], f"↩️ Tu pago <code>{html.escape(p['order_code'])}</code> fue reembolsado.")
        return True, "Pago reembolsado y suscripción detenida." + note

    def schedule_jobs(self) -> None:
        jq = self.app.job_queue
        if jq is None:
            logger.warning("JobQueue no disponible: las tareas de publicidad no se programaron.")
            return
        jq.run_repeating(self.verify_job, interval=45, first=20, name="ads_verify")
        jq.run_repeating(self.housekeeping_job, interval=60, first=15, name="ads_housekeeping")
        jq.run_repeating(self.backup_job, interval=24 * 3600, first=600, name="ads_backup")


async def init_ads(application: Any, db: Any, cfg: AdsConfig) -> AdsService:
    """Crea tablas, el servicio, reprograma tareas y lo deja en bot_data['ads'] (lo usa recurring.py)."""
    store = AdsStore(db)
    await store.setup()
    service = AdsService(application, db, store, cfg)
    application.bot_data["ads"] = service
    application.bot_data["ads_store"] = store
    service.schedule_jobs()
    if not cfg.target_chat_id:
        logger.warning("ADS_TARGET_CHAT_ID no está configurado: los anuncios no se publicarán hasta definirlo.")
    return service
