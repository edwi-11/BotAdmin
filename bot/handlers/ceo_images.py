"""
handlers/ceo_images.py
«CEO A CONFIGURAR»: reconocimiento ESTRICTAMENTE EXACTO de imágenes.

- Coincidencias: file_unique_id (reenvíos), SHA-256 (documentos idénticos) y una
  huella visual ESTRICTA (dHash, ver DHASH_MAX_DIST) para copias descargadas y
  vueltas a subir, que Telegram/X/Google recomprimen y cambian los bytes. Sin IA,
  sin reconocimiento facial, sin embeddings: recortes, barras grandes u otras
  imágenes NO activan la regla. La huella visual tolera recompresión/reescalado,
  por eso la coincidencia ya no es binaria y el aviso al staff lo indica.
- Reutiliza lo existente: permisos (utils.permissions), grupos verificados
  (utils.groups), advertencias (db.add_warning + castigo configurado de
  handlers.moderation), logs (db.add_log) y apelaciones (handlers.appeals).
- Tablas propias en ceo_images_db.py (persistentes).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

from PIL import Image
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from ceo_images_db import CODE_TTL, CeoImageStore, hamming
from handlers.appeals import _store as _appeal_store, dm_sanction, open_case
from handlers.moderation import _apply_warn_punishment
from utils.formatting import humanize_seconds
from utils.groups import get_verified_groups
from utils.permissions import can_moderate, get_member, is_chat_admin, is_owner, is_real_admin

logger = logging.getLogger(__name__)

GROUP_TYPES = ("group", "supergroup")
MAX_BYTES = 20 * 1024 * 1024          # límite de descarga de la Bot API
MAX_GROUP_BUTTONS = 40
MAX_CODE_ATTEMPTS = 5
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_RE = re.compile(r"^[A-Z0-9]{8}$")
BOT_NAME = "CEO | Moderación automática"
REASON = "Imagen registrada detectada (CEO)"

# Huella visual (dHash 16x16 = 256 bits). Calibrada: recompresión JPEG, reescalado y
# cambios leves de brillo quedan en 0-3 bits; recortes, barras grandes u otras
# imágenes quedan en 18 o más. 8 deja margen sin confundir imágenes distintas.
DHASH_MAX_DIST = 8
PHOTO_PROBE_PX = 320   # al vigilar se descarga la variante pequeña de la foto

PUNISH_LABEL = {"ban": "Banear", "mute": "Silenciar", "warn": "Dar advertencia", "del": "Eliminar mensaje"}


def h(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


async def _store(context: ContextTypes.DEFAULT_TYPE) -> CeoImageStore:
    store = context.application.bot_data.get("ceo_img_store")
    if store is None:
        db = context.application.bot_data["db"]
        store = CeoImageStore(db.conn)
        await store.ensure_schema()
        context.application.bot_data["ceo_img_store"] = store
    return store


async def _edit(query, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("CEO imágenes: no pude editar el mensaje: %s", exc)
    except TelegramError as exc:
        logger.warning("CEO imágenes: no pude editar el mensaje: %s", exc)


# --------------------------------------------------------------------------- #
# Medios
# --------------------------------------------------------------------------- #
@dataclass
class Media:
    kind: str            # photo | document
    file_id: str
    uids: list[str]
    size: Optional[int]
    probe_id: Optional[str] = None     # variante pequeña de la foto (para la huella visual)
    probe_size: Optional[int] = None


def _media_of(msg) -> Optional[Media]:
    if msg.photo:
        best = msg.photo[-1]
        probe = next((p for p in msg.photo if max(p.width, p.height) >= PHOTO_PROBE_PX), best)
        return Media("photo", best.file_id, [p.file_unique_id for p in msg.photo], best.file_size,
                     probe.file_id, probe.file_size)
    doc = msg.document
    if doc is not None and (doc.mime_type or "").startswith("image/"):
        return Media("document", doc.file_id, [doc.file_unique_id], doc.file_size)
    return None


async def _download(bot, file_id: str, size: Optional[int]) -> Optional[bytes]:
    if size is not None and size > MAX_BYTES:
        return None
    tg_file = await bot.get_file(file_id)
    return bytes(await tg_file.download_as_bytearray())


def _dhash_sync(data: bytes, n: int = 16) -> Optional[str]:
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.draft("L", (n * 8, n * 8))
            px = list(im.convert("L").resize((n + 1, n), Image.LANCZOS).tobytes())
    except Exception:  # noqa: BLE001 - formato no decodificable (p. ej. HEIC)
        return None
    bits = 0
    for r in range(n):
        for c in range(n):
            bits = (bits << 1) | (px[r * (n + 1) + c] > px[r * (n + 1) + c + 1])
    return format(bits, f"0{n * n // 4}x")


async def _dhash_of(data: bytes) -> Optional[str]:
    return await asyncio.to_thread(_dhash_sync, data)


# --------------------------------------------------------------------------- #
# Permisos auxiliares
# --------------------------------------------------------------------------- #
async def _bot_missing(bot, chat_id: int, need_restrict: bool, need_delete: bool) -> list[str]:
    me = await bot.get_me()
    member = await get_member(bot, chat_id, me.id)
    if member is None or member.status != ChatMemberStatus.ADMINISTRATOR:
        return ["ser administrador del grupo"]
    missing = []
    if need_restrict and not getattr(member, "can_restrict_members", False):
        missing.append("restringir miembros (banear/silenciar)")
    if need_delete and not getattr(member, "can_delete_messages", False):
        missing.append("eliminar mensajes")
    return missing


def _needs(punishment: str, delete_flag: bool) -> tuple[bool, bool]:
    return punishment in ("ban", "mute"), delete_flag or punishment == "del"


async def _eligible_groups(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> list[tuple[int, str]]:
    db = context.application.bot_data["db"]
    groups = await get_verified_groups(context.bot, db)
    sem = asyncio.Semaphore(8)

    async def check(gid: int, title: str):
        async with sem:
            try:
                ok = await is_chat_admin(context.bot, gid, user_id)
            except TelegramError:
                ok = False
        return (gid, title) if ok else None

    results = await asyncio.gather(*(check(g, t) for g, t in groups))
    return [r for r in results if r]


# --------------------------------------------------------------------------- #
# Texto: «CEO A CONFIGURAR», «ceo codigo» y el código de 8 caracteres
# --------------------------------------------------------------------------- #
async def ceo_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if msg is None or chat is None or user is None or user.is_bot or not msg.text:
        return
    norm = " ".join(msg.text.split()).lower()
    if norm == "ceo a configurar":
        await _start_config(update, context)
        raise ApplicationHandlerStop
    if chat.type in GROUP_TYPES:
        if norm in ("ceo codigo", "ceo código"):
            await _code_request(update, context)
            raise ApplicationHandlerStop
        candidate = msg.text.strip().upper()
        if _CODE_RE.match(candidate) and await _try_link(update, context, candidate):
            raise ApplicationHandlerStop


async def _start_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type in GROUP_TYPES and not await is_chat_admin(context.bot, chat.id, user.id):
        await msg.reply_text("Solo los administradores con permiso para cambiar la configuración pueden usar esto.")
        return
    groups = await _eligible_groups(context, user.id)
    if not groups:
        await msg.reply_text(
            "No encontré grupos donde tengas permisos de administración (con «Cambiar info del grupo») "
            "y yo esté presente."
        )
        return
    store = await _store(context)
    await store.start_pending(user.id, chat.id)
    rows = [[(title[:40], f"ceoi:g:{gid}")] for gid, title in groups[:MAX_GROUP_BUTTONS]]
    rows.append([("CANCELAR", "ceoi:x")])
    extra = "\n\n(Se muestran los primeros %d grupos.)" % MAX_GROUP_BUTTONS if len(groups) > MAX_GROUP_BUTTONS else ""
    await msg.reply_text(
        "He detectado que tienes los permisos necesarios para cambiar la configuración de moderación. "
        "Selecciona el grupo donde deseas activar este sistema." + extra,
        reply_markup=_kb(*rows),
    )


async def _code_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    store = await _store(context)
    if not await is_chat_admin(context.bot, chat.id, user.id):
        await msg.reply_text("Solo los administradores del grupo pueden usar este comando.")
        return
    pending = await store.get_pending(user.id)
    if pending is None or pending["state"] != "ready":
        await msg.reply_text("No tienes una configuración lista para vincular. Escribe CEO A CONFIGURAR para empezar.")
        return
    if pending["target_chat_id"] != chat.id:
        await msg.reply_text(
            f"Tu configuración pendiente es para otro grupo ({pending['target_title'] or pending['target_chat_id']}). "
            "Escribe «ceo codigo» en ese grupo."
        )
        return
    need_restrict, need_delete = _needs(pending["punishment"], bool(pending["delete_message"]))
    missing = await _bot_missing(context.bot, chat.id, need_restrict, need_delete)
    if missing:
        await msg.reply_text(
            "Antes de vincular necesito estos permisos de administrador en el grupo: " + ", ".join(missing) + "."
        )
        return

    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    try:
        await context.bot.send_message(
            user.id,
            "¡Grupo detectado correctamente!\n\n"
            "Este es tu código de vinculación:\n\n"
            f"CÓDIGO: <code>{code}</code>\n\n"
            "Cópialo y envíalo en el grupo donde deseas activar el sistema.\n\n"
            "Tienes 10 minutos antes de que expire.",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        logger.info("CEO imágenes: no pude enviar el código por privado a %s: %s", user.id, exc)
        await msg.reply_text(
            "No pude enviarte el código por privado. Primero inicia una conversación privada conmigo "
            "(pulsa el botón) y luego vuelve a escribir «ceo codigo».",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "Iniciar chat privado", url=f"https://t.me/{context.bot.username}?start=ceo")]]),
        )
        return
    await store.set_code(user.id, hashlib.sha256(code.encode()).hexdigest(), chat.id)
    await msg.reply_text("📩 Te envié el código de vinculación por privado.")


async def _try_link(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str) -> bool:
    """True si el mensaje era el código (válido o no) de una vinculación en curso."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    store = await _store(context)
    pending = await store.get_pending(user.id)
    if pending is None or not pending["code_hash"] or pending["code_chat_id"] != chat.id:
        return False
    if int(time.time()) > int(pending["code_expires"] or 0):
        await store.clear_code(user.id)
        await msg.reply_text("El código expiró. Escribe «ceo codigo» para pedir uno nuevo.")
        return True
    if not await is_chat_admin(context.bot, chat.id, user.id):
        await msg.reply_text("Solo el administrador que inició la configuración puede vincular el grupo.")
        return True
    if not hmac.compare_digest(pending["code_hash"], hashlib.sha256(code.encode()).hexdigest()):
        attempts = await store.add_attempt(user.id)
        if attempts >= MAX_CODE_ATTEMPTS:
            await store.clear_code(user.id)
            await msg.reply_text("Demasiados intentos fallidos. Escribe «ceo codigo» para pedir un código nuevo.")
        else:
            await msg.reply_text("Código incorrecto.")
        return True
    if pending["state"] != "ready" or pending["target_chat_id"] != chat.id:
        await msg.reply_text("Esa configuración ya no está pendiente para este grupo.")
        return True

    origin = int(pending["origin_chat_id"])
    if origin < 0:
        staff_chat = origin
    else:  # iniciada desde el privado: staff de apelaciones del grupo, si existe; si no, el privado del admin
        staff_chat = await (await _appeal_store(context)).get_staff_chat(chat.id) or origin
    try:
        activated = await store.activate(user.id, staff_chat)
    except Exception:  # noqa: BLE001
        logger.exception("CEO imágenes: falló la activación")
        await msg.reply_text("❌ No pude guardar la configuración. Inténtalo de nuevo.")
        return True
    if activated is None:
        await msg.reply_text("Esa configuración ya no está pendiente.")
        return True

    total = await store.count_images(chat.id)
    try:
        await msg.delete()  # el código ya no sirve; se intenta limpiar el chat
    except TelegramError:
        pass
    await context.bot.send_message(
        chat.id,
        f"✅ <b>Reconocimiento exacto de imágenes activado.</b>\nImágenes registradas: {total}\n"
        f"Castigo: {h(PUNISH_LABEL[pending['punishment']])}",
        parse_mode=ParseMode.HTML,
    )
    if staff_chat != chat.id:
        try:
            await context.bot.send_message(
                staff_chat,
                f"✅ CEO | Reconocimiento de imágenes activado en <b>{h(chat.title)}</b> "
                f"({total} imágenes). Las acciones automáticas se notificarán aquí.",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            logger.warning("CEO imágenes: no pude avisar al staff %s: %s", staff_chat, exc)
    return True


# --------------------------------------------------------------------------- #
# Configuración por botones
# --------------------------------------------------------------------------- #
def _summary(pending: dict, count: int) -> str:
    deleting = bool(pending["delete_message"]) or pending["punishment"] == "del"
    return (
        "<b>Resumen de la configuración</b>\n\n"
        f"• Grupo: {h(pending['target_title'])}\n"
        f"• Imágenes: {count}\n"
        f"• Castigo: {h(PUNISH_LABEL[pending['punishment']])}\n"
        f"• Eliminar mensaje: {'Activado' if deleting else 'Desactivado'}"
    )


def _collect_markup() -> InlineKeyboardMarkup:
    return _kb([("✅ TERMINÉ DE ENVIAR", "ceoi:done")], [("CANCELAR", "ceoi:x")])


async def ceo_img_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = query.from_user
    parts = (query.data or "").split(":")
    if len(parts) < 2:
        await query.answer()
        return
    if parts[1] == "s":
        await _staff_callback(update, context, parts)
        return

    store = await _store(context)
    pending = await store.get_pending(user.id)
    stale = ("Esta configuración ya no está activa. Escribe CEO A CONFIGURAR para empezar de nuevo.")
    if pending is None or query.message is None or query.message.chat.id != pending["origin_chat_id"]:
        await query.answer(stale, show_alert=True)
        return
    step, state = parts[1], pending["state"]

    if step == "x":
        await store.cancel_pending(user.id)
        await query.answer()
        await _edit(query, "Configuración cancelada.")
        return

    if step == "g" and state == "select":
        gid = int(parts[2])
        if not await is_chat_admin(context.bot, gid, user.id):
            await query.answer("Ya no tienes permisos en ese grupo.", show_alert=True)
            return
        me = await context.bot.get_me()
        bot_member = await get_member(context.bot, gid, me.id)
        if bot_member is None or bot_member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
            await query.answer("No estoy presente en ese grupo.", show_alert=True)
            return
        try:
            title = (await context.bot.get_chat(gid)).title or str(gid)
        except TelegramError:
            await query.answer("No puedo acceder a ese grupo (¿sigo dentro?).", show_alert=True)
            return
        await store.update_pending(user.id, state="collecting", target_chat_id=gid, target_title=title)
        await query.answer()
        await _edit(
            query,
            "Ahora envíame todas las imágenes que deseas que reconozca en este grupo. "
            "Cuando alguien publique exactamente una de ellas, ejecutaré el castigo que configures."
            f"\n\nGrupo: <b>{h(title)}</b>",
            _collect_markup(),
        )
        return

    if step == "done" and state == "collecting":
        if await store.count_staged(user.id) == 0:
            await query.answer("Primero envíame al menos una imagen.", show_alert=True)
            return
        await _ask_action(query, store, user.id)
        return

    if step == "p" and state == "action":
        choice = parts[2]
        if choice not in PUNISH_LABEL:
            await query.answer()
            return
        if choice == "del":
            await store.update_pending(user.id, punishment="del", delete_message=1, state="confirm")
            await _show_confirm(query, store, user.id)
            return
        await store.update_pending(user.id, punishment=choice, state="delete")
        await query.answer()
        await _edit(
            query, f"<b>{h(PUNISH_LABEL[choice])}</b>\n\n¿Deseas eliminar también el mensaje?",
            _kb([("SÍ", "ceoi:d:1"), ("NO", "ceoi:d:0")]),
        )
        return

    if step == "d" and state == "delete":
        await store.update_pending(user.id, delete_message=int(parts[2] == "1"), state="confirm")
        await _show_confirm(query, store, user.id)
        return

    if step == "mod" and state == "confirm":
        await _ask_action(query, store, user.id)
        return

    if step == "ok" and state == "confirm":
        await store.update_pending(user.id, state="ready")
        await query.answer()
        await _edit(
            query,
            "¡Perfecto! Tu configuración está lista.\n\n"
            "Para continuar, dirígete al grupo donde deseas activar este sistema y escribe exactamente:\n\n"
            "<b>ceo codigo</b>\n\n"
            "Cuando detecte esa frase, te enviaré un código de vinculación directamente a tu chat privado.",
        )
        return

    await query.answer(stale, show_alert=True)


async def _ask_action(query, store: CeoImageStore, admin_id: int) -> None:
    await store.update_pending(admin_id, state="action", punishment=None, delete_message=None)
    await query.answer()
    await _edit(
        query, "¿Qué acción deseas ejecutar cuando alguien publique una imagen registrada?",
        _kb([("BANEAR", "ceoi:p:ban"), ("SILENCIAR", "ceoi:p:mute")],
            [("DAR ADVERTENCIA", "ceoi:p:warn"), ("ELIMINAR MENSAJE", "ceoi:p:del")]),
    )


async def _show_confirm(query, store: CeoImageStore, admin_id: int) -> None:
    pending = await store.get_pending(admin_id)
    count = await store.count_staged(admin_id)
    await query.answer()
    await _edit(
        query, _summary(pending, count),
        _kb([("LISTO", "ceoi:ok")], [("MODIFICAR CASTIGO", "ceoi:mod"), ("CANCELAR", "ceoi:x")]),
    )


# --------------------------------------------------------------------------- #
# Fotos / imágenes: registro (configuración) y vigilancia (grupos)
# --------------------------------------------------------------------------- #
async def ceo_media_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if msg is None or chat is None or user is None or user.is_bot:
        return
    media = _media_of(msg)
    if media is None:
        return
    store = await _store(context)
    pending = await store.get_pending(user.id)
    if pending and pending["state"] == "collecting" and pending["origin_chat_id"] == chat.id:
        await _collect(context, store, msg, user.id, media)
        raise ApplicationHandlerStop
    if chat.type in GROUP_TYPES:
        await _monitor(context, store, msg, chat, user, media)


async def _collect(context, store: CeoImageStore, msg, admin_id: int, media: Media) -> None:
    try:
        data = await _download(context.bot, media.file_id, media.size)
    except TelegramError as exc:
        await msg.reply_text(f"❌ No pude descargar esa imagen para calcular su huella: {exc}")
        return
    if data is None:
        await msg.reply_text("❌ Esa imagen pesa más de 20 MB y no puedo calcular su huella.")
        return
    sha, size = hashlib.sha256(data).hexdigest(), len(data)
    added = await store.stage_image(
        admin_id, sha, size, media.kind, media.uids, await _dhash_of(data), DHASH_MAX_DIST)
    total = await store.count_staged(admin_id)
    text = f"✅ Imagen registrada ({total} en total)." if added else f"ℹ️ Esa imagen ya estaba registrada ({total} en total)."
    await msg.reply_text(text, reply_markup=_collect_markup())


async def _is_protected(context, chat_id: int, user, msg) -> bool:
    if msg.sender_chat is not None or user.id == context.bot.id or is_owner(user.id):
        return True
    db = context.application.bot_data["db"]
    if await is_real_admin(context.bot, chat_id, user.id):
        return True
    return await db.is_user_freed(chat_id, user.id)


async def _match_content(context, store: CeoImageStore, chat_id: int, media: Media) -> tuple[Optional[int], str]:
    """Reenvíos/copias con otro file_unique_id: SHA-256 exacto (archivos originales) y huella visual
    estricta (copias descargadas y vueltas a subir, que Telegram u otros sitios recomprimen)."""
    try:
        if media.kind == "document" and await store.has_size(chat_id, media.size):
            data = await _download(context.bot, media.file_id, media.size)
            if data is not None:
                rid = await store.match_sha(chat_id, hashlib.sha256(data).hexdigest())
                if rid is not None:
                    return rid, "sha256"
        known = await store.get_dhashes(chat_id)
        if not known:
            return None, ""
        if media.kind == "photo":
            data = await _download(context.bot, media.probe_id, media.probe_size)
        else:
            data = await _download(context.bot, media.file_id, media.size)
        if data is None:
            return None, ""
        probe = await _dhash_of(data)
    except TelegramError as exc:
        logger.warning("CEO imágenes: no pude descargar para comparar (%s): %s", chat_id, exc)
        return None, ""
    if probe is None:
        return None, ""
    best_id, best_d = None, DHASH_MAX_DIST + 1
    for rid, dh in known:
        d = hamming(probe, dh)
        if d < best_d:
            best_id, best_d = rid, d
    return (best_id, f"huella visual (dist. {best_d}/256)") if best_id is not None else (None, "")


async def _monitor(context, store: CeoImageStore, msg, chat, user, media: Media) -> None:
    cfg = await store.get_config(chat.id)
    if cfg is None:
        return
    registry_id = await store.match_uids(chat.id, media.uids)
    method = "file_unique_id"
    if registry_id is None:
        registry_id, method = await _match_content(context, store, chat.id, media)
    if registry_id is None:
        return
    if await _is_protected(context, chat.id, user, msg):
        return
    event_id = await store.claim_event(
        chat.id, chat.title, msg.message_id, user.id, user.full_name, user.username,
        registry_id, method, media.file_id, media.kind, int(cfg["staff_chat_id"]),
    )
    if event_id is None:
        return  # este mensaje ya se procesó: sin sanciones duplicadas
    await _apply(context, store, cfg, chat, user, msg, event_id)


# --------------------------------------------------------------------------- #
# Ejecución de sanciones (compartida entre automático y botones del staff)
# --------------------------------------------------------------------------- #
async def _exec_ban(context, chat_id, chat_title, user_id, name, reason, admin_id, admin_name) -> tuple[bool, str]:
    db = context.application.bot_data["db"]
    try:
        await context.bot.ban_chat_member(chat_id, user_id)
    except TelegramError as exc:
        return False, f"No se pudo banear: {exc}"
    await db.add_log("ban", admin_id, admin_name, user_id, name, chat_id, chat_title, reason)
    chat_obj = SimpleNamespace(id=chat_id, title=chat_title)
    case_id = await open_case(context, chat_obj, "ban", user_id, name, reason,
                              SimpleNamespace(id=admin_id, first_name=admin_name))
    if case_id:
        await dm_sanction(context, case_id, user_id, "ban", chat_title, reason, admin_name)
    return True, "Usuario baneado"


async def _exec_mute(context, chat_id, chat_title, user_id, name, reason, admin_id, admin_name) -> tuple[bool, str]:
    db = context.application.bot_data["db"]
    secs = (await db.get_group_settings(chat_id)).filter_mute_seconds  # duración de la moderación automática existente
    until = datetime.now(timezone.utc) + timedelta(seconds=secs) if secs > 0 else None
    try:
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            permissions=ChatPermissions(can_send_messages=False, can_send_other_messages=False,
                                         can_send_polls=False, can_add_web_page_previews=False),
            until_date=until,
        )
    except TelegramError as exc:
        return False, f"No se pudo silenciar: {exc}"
    await db.add_log("mute", admin_id, admin_name, user_id, name, chat_id, chat_title, reason)
    return True, "Usuario silenciado " + ("permanentemente" if secs == 0 else f"por {humanize_seconds(secs)}")


async def _exec_warn(context, chat_id, chat_title, user_id, name, reason, admin_id, admin_name) -> tuple[bool, str]:
    db = context.application.bot_data["db"]
    gs = await db.get_group_settings(chat_id)
    count = await db.add_warning(chat_id, user_id)
    await db.add_log("warn", admin_id, admin_name, user_id, name, chat_id, chat_title, reason)
    if count < gs.warn_limit:
        return True, f"Advertencia registrada ({count}/{gs.warn_limit})"
    await db.reset_warnings(chat_id, user_id)
    text = await _apply_warn_punishment(context, chat_id, user_id, gs)
    return (not text.startswith("⚠️")), f"Advertencias {count}/{gs.warn_limit}. {text}"


_EXEC = {"ban": _exec_ban, "mute": _exec_mute, "warn": _exec_warn}


async def _apply(context, store: CeoImageStore, cfg: dict, chat, user, msg, event_id: int) -> None:
    punishment = cfg["punishment"]
    delete_flag = bool(cfg["delete_message"]) or punishment == "del"
    need_restrict, need_delete = _needs(punishment, delete_flag)
    missing = await _bot_missing(context.bot, chat.id, need_restrict, need_delete)
    me = await context.bot.get_me()

    deleted, delete_note = False, ""
    if delete_flag:
        if any("eliminar" in m or "administrador" in m for m in missing):
            delete_note = "faltan permisos para eliminar mensajes"
        else:
            try:
                await context.bot.delete_message(chat.id, msg.message_id)
                deleted = True
            except TelegramError as exc:
                delete_note = str(exc)

    if punishment == "del":
        ok = deleted
        result = "Mensaje eliminado" if ok else f"No se pudo eliminar el mensaje: {delete_note}"
    elif need_restrict and any("restringir" in m or "administrador" in m for m in missing):
        ok, result = False, "No se aplicó la sanción: faltan permisos (" + ", ".join(missing) + ")"
    else:
        ok, result = await _EXEC[punishment](
            context, chat.id, chat.title, user.id, user.full_name, REASON, me.id, BOT_NAME)

    if not ok and punishment != "del":
        logger.warning("CEO imágenes: sanción fallida en %s para %s: %s", chat.id, user.id, result)
    await store.finish_event(event_id, punishment, result, deleted)
    if punishment == "del":
        await context.application.bot_data["db"].add_log(
            "ceo_imagen_del", me.id, BOT_NAME, user.id, user.full_name, chat.id, chat.title, REASON)

    await _notify_staff(context, cfg, chat, user, event_id, ok, result, deleted, delete_flag, delete_note)


async def _notify_staff(context, cfg, chat, user, event_id, ok, result, deleted, delete_flag, delete_note) -> None:
    ev = await (await _store(context)).get_event(event_id)
    status = ("✅ " if ok else "❌ ") + result
    deleted_txt = "Sí" if deleted else ("No" + (f" ({delete_note})" if delete_flag and delete_note else ""))
    text = (
        "<b>CEO | MODERACIÓN AUTOMÁTICA</b>\n\n"
        f"• Grupo: {h(chat.title)}\n"
        f"• Usuario: <a href=\"tg://user?id={user.id}\">{h(user.full_name)}</a>\n"
        f"• ID: <code>{user.id}</code>\n"
        f"• Coincidencia: {h(ev['method'])}\n"
        f"• Acción: {h(status)}\n"
        f"• Mensaje eliminado: {deleted_txt}\n"
        f"• Federación (toca para copiar): <code>/fban {user.id} A1</code>"
    )
    markup = _kb(
        [("BANEAR USUARIO", f"ceoi:s:b:{event_id}"), ("SILENCIAR USUARIO", f"ceoi:s:m:{event_id}")],
        [("DAR ADVERTENCIA", f"ceoi:s:w:{event_id}"), ("VER INFORMACIÓN", f"ceoi:s:i:{event_id}")],
    )
    staff = int(cfg["staff_chat_id"])
    try:
        await context.bot.send_message(staff, text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError as exc:
        logger.warning("CEO imágenes: no pude notificar al staff %s: %s", staff, exc)


# --------------------------------------------------------------------------- #
# Botones del staff
# --------------------------------------------------------------------------- #
async def _staff_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]) -> None:
    query, executor = update.callback_query, update.callback_query.from_user
    store = await _store(context)
    try:
        action, event_id = parts[2], int(parts[3])
    except (IndexError, ValueError):
        await query.answer()
        return
    ev = await store.get_event(event_id)
    if ev is None or query.message is None or query.message.chat.id != ev["staff_chat_id"]:
        await query.answer("Este aviso ya no es válido.", show_alert=True)
        return
    db = context.application.bot_data["db"]

    if action == "i":
        gs = await db.get_group_settings(ev["chat_id"])
        warns = await db.get_warning_count(ev["chat_id"], ev["user_id"])
        hits = await store.count_user_events(ev["chat_id"], ev["user_id"])
        info = (f"{ev['user_name']} · ID {ev['user_id']}"
                + (f" · @{ev['username']}" if ev["username"] else "")
                + f"\nGrupo: {ev['chat_title']}\nAdvertencias: {warns}/{gs.warn_limit}"
                f"\nDetecciones de imágenes registradas: {hits}")
        await query.answer(info[:190], show_alert=True)
        return

    if action not in ("b", "m", "w"):
        await query.answer()
        return
    perm = await can_moderate(context.bot, ev["chat_id"], executor.id, ev["user_id"])
    if not perm.allowed:
        await query.answer(perm.reason[:190], show_alert=True)
        return
    key = {"b": "ban", "m": "mute", "w": "warn"}[action]
    missing = await _bot_missing(context.bot, ev["chat_id"], key in ("ban", "mute"), False)
    if missing:
        await query.answer(("Faltan permisos del bot: " + ", ".join(missing))[:190], show_alert=True)
        return
    await query.answer("Ejecutando…")
    ok, result = await _EXEC[key](
        context, ev["chat_id"], ev["chat_title"], ev["user_id"], ev["user_name"] or str(ev["user_id"]),
        f"{REASON} — aplicado por staff", executor.id, executor.full_name)
    try:
        await query.message.reply_text(
            f"{'✅' if ok else '❌'} {executor.full_name}: {result} — {ev['user_name']} ({ev['user_id']})")
    except TelegramError as exc:
        logger.warning("CEO imágenes: no pude confirmar la acción del staff: %s", exc)
