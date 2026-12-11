"""
handlers/appeals.py
Sistema de apelaciones de sanciones (mute, warn, ban, kick).

Flujo:
  1. El grupo principal configura su grupo staff con /apelargrupo.
  2. Al sancionar:
       - mute / warn: la tabla lleva un botón «Apelar» (enlace al privado del bot).
       - ban / kick:  el bot le escribe al usuario por privado con el botón «Apelar».
  3. El usuario escribe su apelación en el privado (texto, enlaces, fotos) y la envía.
  4. Llega al grupo staff como tabla (usuario con enlace a su perfil, texto,
     enlaces) y luego las fotos, con botones Aceptar / Negar.
  5. Al pulsar un botón el bot pide un texto opcional para el usuario; luego le
     avisa por privado de la decisión.

Solo se crean sanciones apelables en grupos que tengan staff configurado.
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.constants import ChatMemberStatus, MessageEntityType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from appeals_db import AppealStore
from utils.formatting import escape_md, mention
from utils.permissions import check_executor_is_admin, is_owner
from utils.rich_message import h, send_table, user_link

logger = logging.getLogger(__name__)

ACTION_LABEL = {
    "ban": "🔨 Baneo",
    "kick": "👢 Expulsión",
    "mute": "🔇 Silencio",
    "warn": "❗ Advertencia",
}

_DRAFT_KEY = "appeal_draft"
_DRAFT_TTL = 30 * 60          # borrador de apelación sin terminar
_NOTE_TTL = 5 * 60            # staff que debe escribir su texto opcional
_CODE_TTL = 10 * 60           # códigos / esperas de /apelargrupo
_MAX_PHOTOS = 5
_MAX_TEXT = 3000
_MAX_NOTE = 1000
_MAX_LINKS = 5


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
async def _store(context: ContextTypes.DEFAULT_TYPE) -> AppealStore:
    store = context.application.bot_data.get("appeal_store")
    if store is None:
        db = context.application.bot_data["db"]
        store = AppealStore(db.conn)
        await store.ensure_schema()
        context.application.bot_data["appeal_store"] = store
    return store


# Fila de tabla: (etiqueta, html, markdown_de_respaldo)
def _t(label: str, text: str) -> tuple[str, str, str]:
    return label, h(text), escape_md(text)


def _u(label: str, name: str, user_id: int) -> tuple[str, str, str]:
    return label, user_link(user_id, name), mention(user_id, name)


def _l(label: str, url: str) -> tuple[str, str, str]:
    short = url if len(url) <= 60 else url[:57] + "..."
    return label, f'<a href="{h(url)}">{h(short)}</a>', escape_md(url)


def _build(title: str, items: list[tuple[str, str, str]]) -> tuple[str, list[tuple[str, str]], str]:
    rows = [(label, html) for label, html, _ in items]
    fallback = f"*{escape_md(title)}*\n" + "\n".join(f"{escape_md(label)}: {md}" for label, _, md in items)
    return title, rows, fallback


def _kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text, callback_data=data) for text, data in row] for row in rows]
    )


def _clip(text: Optional[str], n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _expired(ts: float, ttl: int) -> bool:
    return time.time() - ts > ttl


# --------------------------------------------------------------------------- #
# API para moderation.py
# --------------------------------------------------------------------------- #
async def open_case(
    context: ContextTypes.DEFAULT_TYPE, chat, action: str, user_id: int, user_name: str,
    reason: str, admin,
) -> Optional[int]:
    """Registra una sanción apelable. Devuelve None si el grupo no tiene staff
    configurado (entonces no hay botón de apelar). Nunca rompe la moderación."""
    try:
        store = await _store(context)
        if await store.get_staff_chat(chat.id) is None:
            return None
        return await store.create_case(
            chat.id, chat.title, user_id, user_name, action, reason,
            getattr(admin, "id", None), getattr(admin, "first_name", None),
        )
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo registrar la sanción apelable")
        return None


def appeal_markup(context: ContextTypes.DEFAULT_TYPE, case_id: int) -> InlineKeyboardMarkup:
    """Botón «Apelar» para el grupo: abre el privado del bot con la apelación lista."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✍️ Apelar", url=f"https://t.me/{context.bot.username}?start=apelar_{case_id}")
    ]])


async def dm_sanction(
    context: ContextTypes.DEFAULT_TYPE, case_id: int, user_id: int, action: str,
    chat_title: Optional[str], reason: str, admin_name: str,
) -> bool:
    """Avisa por privado al usuario (ban/kick) con botón para apelar.
    Solo funciona si el usuario ya abrió el bot alguna vez; si no, se ignora."""
    title, rows, fallback = _build(
        f"{ACTION_LABEL.get(action, action)}: recibiste una sanción",
        [
            _t("🏠 Grupo", chat_title or "—"),
            _t("🏷 Sanción", ACTION_LABEL.get(action, action)),
            _t("🛡 Administrador", admin_name),
            _t("📝 Motivo", reason),
        ],
    )
    try:
        await send_table(
            context.bot, user_id, title, rows, fallback,
            reply_markup=_kb([("✍️ Apelar", f"ap:go:{case_id}")]),
        )
        return True
    except TelegramError as exc:
        logger.info("No pude avisar por privado a %s de su sanción: %s", user_id, exc)
        return False


# --------------------------------------------------------------------------- #
# Lado del usuario: escribir y enviar la apelación
# --------------------------------------------------------------------------- #
async def _begin_appeal(context: ContextTypes.DEFAULT_TYPE, user, case_id: int) -> None:
    """Valida y abre el borrador de apelación en el privado del usuario."""
    store = await _store(context)
    case = await store.get_case(case_id)
    send = context.bot.send_message

    if case is None:
        await send(user.id, "⚠️ Esta sanción no existe o ya no se puede apelar.")
        return
    if case["user_id"] != user.id:
        await send(user.id, "⚠️ Esta apelación no corresponde a tu cuenta.")
        return
    if case["appeal_status"] == "pending":
        await send(user.id, "⏳ Ya enviaste una apelación por esta sanción. El staff la está revisando.")
        return
    if case["appeal_status"] in ("accepted", "denied"):
        word = "aceptada" if case["appeal_status"] == "accepted" else "negada"
        await send(user.id, f"ℹ️ Tu apelación por esta sanción ya fue resuelta ({word}).")
        return
    if await store.get_staff_chat(case["chat_id"]) is None:
        await send(user.id, "⚠️ Este grupo ya no tiene un equipo de apelaciones configurado.")
        return

    context.user_data[_DRAFT_KEY] = {
        "case_id": case_id, "texts": [], "photos": [], "links": [], "ts": time.time(), "last_group": None,
    }
    await send(
        user.id,
        f"✍️ Apelación — {ACTION_LABEL.get(case['action'], case['action'])} en «{case['chat_title'] or 'el grupo'}»\n\n"
        "Por favor escribe tu apelación. Puedes enviar texto, enlaces y fotos "
        f"(hasta {_MAX_PHOTOS}). Cuando termines, pulsa «Enviar apelación».",
        reply_markup=_kb([("✖️ Cancelar", "ap:cancel")]),
    )


async def handle_appeal_start_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """/start apelar_<id> (botón «Apelar» de la tabla de mute/warn)."""
    args = context.args or []
    chat = update.effective_chat
    if not args or not args[0].startswith("apelar_") or chat is None or chat.type != "private":
        return False
    try:
        case_id = int(args[0].split("_", 1)[1])
    except ValueError:
        return False
    await _begin_appeal(context, update.effective_user, case_id)
    return True


async def try_consume_appeal_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Recoge texto / enlaces / fotos mientras el usuario redacta su apelación (privado)."""
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if chat is None or msg is None or user is None or chat.type != "private":
        return False
    draft = context.user_data.get(_DRAFT_KEY)
    if not draft:
        return False
    if _expired(draft["ts"], _DRAFT_TTL):
        context.user_data.pop(_DRAFT_KEY, None)
        await msg.reply_text("⌛ Tu borrador de apelación expiró. Pulsa «Apelar» de nuevo para empezar otra vez.")
        return True

    text = msg.text or msg.caption or ""
    photo = msg.photo[-1].file_id if msg.photo else None
    if not text.strip() and photo is None:
        await msg.reply_text("Solo puedo recibir texto, enlaces y fotos. Intenta de nuevo.")
        return True

    notes: list[str] = []
    if text.strip():
        total = sum(len(t) for t in draft["texts"])
        if total >= _MAX_TEXT:
            notes.append("Ya alcanzaste el máximo de texto, lo último no se guardó.")
        else:
            draft["texts"].append(_clip(text, _MAX_TEXT - total))
        # Enlaces (visibles u ocultos tras un texto)
        entities = tuple(msg.entities or ()) + tuple(msg.caption_entities or ())
        shown = (
            list(msg.parse_entities([MessageEntityType.URL]).values())
            if msg.text else list(msg.parse_caption_entities([MessageEntityType.URL]).values())
        )
        hidden = [e.url for e in entities if e.type == MessageEntityType.TEXT_LINK and e.url]
        for url in shown + hidden:
            if url not in draft["links"] and len(draft["links"]) < _MAX_LINKS:
                draft["links"].append(url)
    if photo is not None:
        if len(draft["photos"]) >= _MAX_PHOTOS:
            notes.append(f"Máximo {_MAX_PHOTOS} fotos: la última no se guardó.")
        else:
            draft["photos"].append(photo)
    draft["ts"] = time.time()

    # Un álbum llega como varios mensajes: respondemos una sola vez por álbum.
    group = msg.media_group_id
    if group and draft.get("last_group") == group:
        return True
    draft["last_group"] = group

    summary = f"✅ Recibido. Llevas {len(draft['texts'])} mensaje(s) de texto y {len(draft['photos'])} foto(s)."
    if notes:
        summary += "\n⚠️ " + " ".join(notes)
    summary += "\nPuedes enviar más o pulsar «Enviar apelación»."
    await msg.reply_text(summary, reply_markup=_kb([("📨 Enviar apelación", "ap:send")], [("✖️ Cancelar", "ap:cancel")]))
    return True


async def _post_to_staff(
    context: ContextTypes.DEFAULT_TYPE, case: dict, appeal_id: int, text: str,
    links: list[str], photos: list[str], staff_chat_id: int,
) -> Optional[int]:
    items = [
        _u("👤 Usuario", case["user_name"], case["user_id"]),
        _t("🆔 ID", str(case["user_id"])),
        _t("🏷 Sanción", ACTION_LABEL.get(case["action"], case["action"])),
        _t("🏠 Grupo", case["chat_title"] or str(case["chat_id"])),
    ]
    if case.get("admin_id"):
        items.append(_u("🛡 Aplicada por", case["admin_name"] or "Admin", case["admin_id"]))
    items += [
        _t("📝 Motivo original", case["reason"] or "No especificado"),
        _t("💬 Apelación", text or "(sin texto)"),
    ]
    for i, url in enumerate(links, 1):
        items.append(_l("🔗 Enlace" if len(links) == 1 else f"🔗 Enlace {i}", url))
    if photos:
        items.append(_t("📷 Fotos", f"{len(photos)} adjunta(s) abajo"))

    title, rows, fallback = _build("📨 Nueva apelación", items)
    msg_id = await send_table(
        context.bot, staff_chat_id, title, rows, fallback,
        reply_markup=_kb([("✅ Aceptar", f"ap:ok:{appeal_id}"), ("❌ Negar", f"ap:no:{appeal_id}")]),
    )
    if photos:
        try:
            if len(photos) == 1:
                await context.bot.send_photo(staff_chat_id, photos[0], reply_to_message_id=msg_id)
            else:
                await context.bot.send_media_group(
                    staff_chat_id, [InputMediaPhoto(f) for f in photos], reply_to_message_id=msg_id,
                )
        except TelegramError:
            logger.exception("No se pudieron enviar las fotos de la apelación %s", appeal_id)
    return msg_id


async def _submit_appeal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = query.from_user
    draft = context.user_data.get(_DRAFT_KEY)
    if not draft:
        await query.answer("No tienes una apelación en curso.", show_alert=True)
        return
    text = "\n\n".join(draft["texts"]).strip()
    if not text and not draft["photos"]:
        await query.answer("Escribe tu apelación primero.", show_alert=True)
        return

    store = await _store(context)
    case = await store.get_case(draft["case_id"])
    if case is None or case["user_id"] != user.id:
        context.user_data.pop(_DRAFT_KEY, None)
        await query.answer("Esta sanción ya no es apelable.", show_alert=True)
        return
    staff_chat_id = await store.get_staff_chat(case["chat_id"])
    if staff_chat_id is None:
        context.user_data.pop(_DRAFT_KEY, None)
        await query.answer("El grupo ya no tiene equipo de apelaciones.", show_alert=True)
        return
    if not await store.claim_case_for_appeal(case["id"]):
        context.user_data.pop(_DRAFT_KEY, None)
        await query.answer("Ya enviaste una apelación por esta sanción.", show_alert=True)
        return

    appeal_id = await store.create_appeal(case["id"], text, draft["links"], draft["photos"], staff_chat_id)
    try:
        msg_id = await _post_to_staff(
            context, case, appeal_id, text, draft["links"], draft["photos"], staff_chat_id,
        )
    except TelegramError:
        logger.exception("No se pudo entregar la apelación %s al grupo staff", appeal_id)
        await store.release_case(case["id"])
        await query.answer()
        await context.bot.send_message(
            user.id,
            "⚠️ No pude entregar tu apelación al equipo (puede que el grupo staff ya no esté disponible). "
            "Avísale a un administrador. Tu borrador se conserva: pulsa «Enviar apelación» para reintentar.",
        )
        return
    await store.set_staff_message(appeal_id, msg_id)
    context.user_data.pop(_DRAFT_KEY, None)
    await query.answer("Apelación enviada")
    try:
        await query.edit_message_text(
            "✅ Apelación enviada. El equipo la revisará y te avisaré aquí con su decisión."
        )
    except TelegramError:
        await context.bot.send_message(user.id, "✅ Apelación enviada. Te avisaré aquí con la decisión.")


# --------------------------------------------------------------------------- #
# Lado del staff: aceptar / negar con texto opcional
# --------------------------------------------------------------------------- #
def _pending_notes(context) -> dict:
    return context.application.bot_data.setdefault("appeal_pending_notes", {})


def _in_progress(context) -> dict:
    return context.application.bot_data.setdefault("appeal_in_progress", {})


async def _start_decision(update: Update, context: ContextTypes.DEFAULT_TYPE, appeal_id: int, accepted: bool) -> None:
    query = update.callback_query
    user = query.from_user
    chat = query.message.chat
    store = await _store(context)
    appeal = await store.get_appeal(appeal_id)
    if appeal is None or appeal["status"] != "pending":
        await query.answer("Esta apelación ya fue resuelta.", show_alert=True)
        return
    if chat.id != appeal["staff_chat_id"]:
        await query.answer()
        return
    perm = await check_executor_is_admin(context.bot, chat.id, user.id)
    if not perm.allowed:
        await query.answer("Solo los administradores del staff pueden resolver apelaciones.", show_alert=True)
        return

    progress = _in_progress(context)
    current = progress.get(appeal_id)
    if current and current["staff_id"] != user.id and not _expired(current["ts"], _NOTE_TTL):
        await query.answer(f"{current['name']} ya la está resolviendo.", show_alert=True)
        return
    if current:  # el mismo staff vuelve a pulsar: se reemplaza su aviso anterior
        _pending_notes(context).pop((current["chat_id"], current["staff_id"]), None)
        try:
            await context.bot.delete_message(current["chat_id"], current["prompt_id"])
        except TelegramError:
            pass

    verdict = "ACEPTAR ✅" if accepted else "NEGAR ❌"
    prompt = await context.bot.send_message(
        chat.id,
        f"{verdict} la apelación de {appeal['case_user_name']}.\n"
        f"✍️ {user.first_name}, escribe ahora el texto que quieres enviarle al usuario (opcional), "
        "o pulsa «Sin texto».",
        reply_markup=_kb([("➡️ Sin texto", f"ap:skip:{appeal_id}"), ("↩️ Cancelar", f"ap:back:{appeal_id}")]),
        reply_to_message_id=query.message.message_id,
    )
    entry = {
        "appeal_id": appeal_id, "accepted": accepted, "staff_id": user.id, "name": user.first_name,
        "chat_id": chat.id, "prompt_id": prompt.message_id, "ts": time.time(),
    }
    progress[appeal_id] = entry
    _pending_notes(context)[(chat.id, user.id)] = entry
    await query.answer()


async def _cancel_decision(update: Update, context: ContextTypes.DEFAULT_TYPE, appeal_id: int) -> None:
    query = update.callback_query
    entry = _in_progress(context).get(appeal_id)
    if entry is None:
        await query.answer("Ya no hay nada pendiente.")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return
    if entry["staff_id"] != query.from_user.id:
        await query.answer(f"Solo {entry['name']} puede hacerlo.", show_alert=True)
        return
    _clear_entry(context, entry)
    await query.answer("Cancelado")
    try:
        await query.message.delete()
    except TelegramError:
        pass


def _clear_entry(context, entry: dict) -> None:
    _in_progress(context).pop(entry["appeal_id"], None)
    _pending_notes(context).pop((entry["chat_id"], entry["staff_id"]), None)


async def _skip_note(update: Update, context: ContextTypes.DEFAULT_TYPE, appeal_id: int) -> None:
    query = update.callback_query
    entry = _in_progress(context).get(appeal_id)
    if entry is None:
        await query.answer("Ya no hay nada pendiente.")
        return
    if entry["staff_id"] != query.from_user.id:
        await query.answer(f"Solo {entry['name']} puede hacerlo.", show_alert=True)
        return
    await query.answer()
    await _finalize(context, entry, query.from_user, None)


async def try_consume_appeal_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """El staff que pulsó Aceptar/Negar escribe su texto opcional en el grupo staff."""
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if chat is None or msg is None or user is None or chat.type == "private":
        return False
    pending = context.application.bot_data.get("appeal_pending_notes")
    if not pending:
        return False
    entry = pending.get((chat.id, user.id))
    if entry is None or not msg.text:
        return False
    if _expired(entry["ts"], _NOTE_TTL):
        _clear_entry(context, entry)
        return False
    await _finalize(context, entry, user, _clip(msg.text, _MAX_NOTE))
    return True


async def _finalize(context: ContextTypes.DEFAULT_TYPE, entry: dict, staff_user, note: Optional[str]) -> None:
    store = await _store(context)
    _clear_entry(context, entry)
    try:
        await context.bot.delete_message(entry["chat_id"], entry["prompt_id"])
    except TelegramError:
        pass

    appeal_id, accepted = entry["appeal_id"], entry["accepted"]
    ok = await store.resolve_appeal(appeal_id, accepted, staff_user.id, staff_user.first_name, note)
    if not ok:
        await context.bot.send_message(entry["chat_id"], "ℹ️ Esa apelación ya había sido resuelta por otra persona.")
        return
    appeal = await store.get_appeal(appeal_id)

    # 1) Avisar al usuario por privado.
    verdict_title = "✅ Tu apelación fue aceptada" if accepted else "❌ Tu apelación fue negada"
    items = [
        _t("🏠 Grupo", appeal["case_chat_title"] or "—"),
        _t("🏷 Sanción", ACTION_LABEL.get(appeal["case_action"], appeal["case_action"])),
    ]
    if note:
        items.append(_t("💬 Mensaje del staff", note))
    title, rows, fallback = _build(verdict_title, items)
    notified = True
    try:
        await send_table(context.bot, appeal["case_user_id"], title, rows, fallback)
    except TelegramError as exc:
        notified = False
        logger.info("No pude avisar al usuario %s del resultado de su apelación: %s", appeal["case_user_id"], exc)

    # 2) Quitar los botones del mensaje original del staff.
    if appeal.get("staff_msg_id"):
        try:
            await context.bot.edit_message_reply_markup(
                appeal["staff_chat_id"], appeal["staff_msg_id"], reply_markup=None,
            )
        except TelegramError:
            pass

    # 3) Dejar constancia en el grupo staff.
    result_items = [
        _u("👤 Usuario", appeal["case_user_name"], appeal["case_user_id"]),
        _u("🛡 Resuelta por", staff_user.first_name, staff_user.id),
        _t("💬 Texto enviado", note or "(sin texto)"),
        _t("📬 Aviso al usuario", "Entregado" if notified else "No pude escribirle (no ha abierto el bot)"),
    ]
    title, rows, fallback = _build(
        "✅ Apelación aceptada" if accepted else "❌ Apelación negada", result_items,
    )
    await send_table(
        context.bot, appeal["staff_chat_id"], title, rows, fallback, reply_to=appeal.get("staff_msg_id"),
    )


# --------------------------------------------------------------------------- #
# Callback único (prefijo "ap:")
# --------------------------------------------------------------------------- #
async def appeal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None

    if action == "go" and arg is not None:
        await query.answer()
        await _begin_appeal(context, query.from_user, arg)
    elif action == "cancel":
        context.user_data.pop(_DRAFT_KEY, None)
        await query.answer("Cancelado")
        try:
            await query.edit_message_text("✖️ Apelación cancelada. Puedes volver a pulsar «Apelar» cuando quieras.")
        except TelegramError:
            pass
    elif action == "send":
        await _submit_appeal(update, context)
    elif action in ("ok", "no") and arg is not None:
        await _start_decision(update, context, arg, accepted=(action == "ok"))
    elif action == "skip" and arg is not None:
        await _skip_note(update, context, arg)
    elif action == "back" and arg is not None:
        await _cancel_decision(update, context, arg)
    else:
        await query.answer()


# --------------------------------------------------------------------------- #
# /apelargrupo — vincular el grupo staff
# --------------------------------------------------------------------------- #
def _wait_forward(context) -> dict:
    return context.application.bot_data.setdefault("appeal_wait_forward", {})


def _link_codes(context) -> dict:
    return context.application.bot_data.setdefault("appeal_link_codes", {})


async def _is_admin_in(bot, chat_id: int, user_id: int) -> bool:
    if is_owner(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


async def _link_staff(
    context: ContextTypes.DEFAULT_TYPE, main_chat_id: int, main_title: Optional[str],
    staff_chat_id: int, executor,
) -> tuple[bool, str]:
    """Valida y guarda el vínculo grupo principal -> grupo staff."""
    if staff_chat_id == main_chat_id:
        return False, "⚠️ El grupo staff debe ser un grupo distinto al principal."
    try:
        staff_chat = await context.bot.get_chat(staff_chat_id)
    except TelegramError:
        return False, "⚠️ No encuentro ese grupo. Agrégame primero al grupo staff."
    if staff_chat.type not in ("group", "supergroup"):
        return False, "⚠️ El staff debe ser un grupo o supergrupo."
    try:
        me = await context.bot.get_chat_member(staff_chat_id, context.bot.id)
    except TelegramError:
        return False, "⚠️ No estoy en ese grupo. Agrégame y vuelve a intentarlo."
    if me.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        return False, "⚠️ No estoy en ese grupo. Agrégame y vuelve a intentarlo."
    if not await _is_admin_in(context.bot, staff_chat_id, executor.id):
        return False, "⚠️ Debes ser administrador del grupo staff para vincularlo."

    store = await _store(context)
    await store.set_staff_chat(main_chat_id, staff_chat_id)
    try:
        await context.bot.send_message(
            staff_chat_id,
            f"✅ Este grupo recibirá las apelaciones de «{main_title or main_chat_id}». "
            "Cada apelación llegará con botones para aceptarla o negarla.",
        )
    except TelegramError:
        return False, "⚠️ Guardé el vínculo pero no puedo escribir en el grupo staff. Dame permiso para enviar mensajes."
    return True, f"✅ Listo. Las apelaciones de este grupo llegarán a «{staff_chat.title}»."


async def apelargrupo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/apelargrupo            -> en el grupo principal: empieza la vinculación
       /apelargrupo <código>   -> en el grupo staff: completa la vinculación
       /apelargrupo <id>       -> vincula directo por ID del grupo staff
       /apelargrupo off        -> quita el grupo staff (se acaban las apelaciones)"""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat is None or chat.type not in ("group", "supergroup"):
        await msg.reply_text("Este comando solo funciona en grupos.")
        return
    perm = await check_executor_is_admin(context.bot, chat.id, user.id)
    if not perm.allowed:
        await msg.reply_text(perm.reason)
        return

    store = await _store(context)
    arg = (context.args[0] if context.args else "").strip()

    if arg.lower() in ("off", "quitar", "desactivar"):
        await store.remove_staff_chat(chat.id)
        await msg.reply_text("🗑 Apelaciones desactivadas en este grupo. Las sanciones nuevas ya no llevarán botón de apelar.")
        return

    # Completar con código, desde el grupo staff.
    codes = _link_codes(context)
    entry = codes.get(arg.upper())
    if entry is not None:
        if _expired(entry["ts"], _CODE_TTL):
            codes.pop(arg.upper(), None)
            await msg.reply_text("⌛ Ese código expiró. Vuelve a ejecutar /apelargrupo en el grupo principal.")
            return
        if entry["user_id"] != user.id:
            await msg.reply_text("⚠️ Ese código lo generó otra persona.")
            return
        ok, text = await _link_staff(context, entry["chat_id"], entry["title"], chat.id, user)
        if ok:
            codes.pop(arg.upper(), None)
            try:
                await context.bot.send_message(
                    entry["chat_id"], f"✅ Grupo staff de apelaciones vinculado: «{chat.title}»."
                )
            except TelegramError:
                pass
        await msg.reply_text(text)
        return

    # Vincular directo por ID numérico.
    if arg.lstrip("-").isdigit():
        ok, text = await _link_staff(context, chat.id, chat.title, int(arg), user)
        await msg.reply_text(text)
        return

    # Empezar: esperar un mensaje reenviado del grupo staff.
    code = secrets.token_hex(3).upper()
    codes[code] = {"chat_id": chat.id, "title": chat.title, "user_id": user.id, "ts": time.time()}
    _wait_forward(context)[(chat.id, user.id)] = time.time()
    current = await store.get_staff_chat(chat.id)
    status = ""
    if current is not None:
        try:
            status = f"Ahora mismo las apelaciones van a «{(await context.bot.get_chat(current)).title}».\n\n"
        except TelegramError:
            status = "Ya hay un grupo staff configurado (no puedo verlo ahora).\n\n"
    await msg.reply_text(
        f"{status}Reenvía aquí un mensaje del grupo staff y lo vinculo.\n\n"
        "Si Telegram no me deja ver de qué grupo viene (pasa con mensajes de usuarios normales), "
        f"ve al grupo staff, agrégame y escribe allí:\n/apelargrupo {code}\n\n"
        "El código dura 10 minutos. Para desactivar: /apelargrupo off"
    )


async def try_consume_staff_forward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Mensaje reenviado del grupo staff, tras /apelargrupo en el grupo principal."""
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if chat is None or msg is None or user is None or chat.type == "private":
        return False
    waiting = context.application.bot_data.get("appeal_wait_forward")
    if not waiting:
        return False
    started = waiting.get((chat.id, user.id))
    if started is None:
        return False
    if _expired(started, _CODE_TTL):
        waiting.pop((chat.id, user.id), None)
        return False
    origin = getattr(msg, "forward_origin", None)
    if origin is None:
        return False
    source = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    if source is None:
        await msg.reply_text(
            "No puedo saber de qué grupo viene ese mensaje (Telegram lo oculta cuando lo escribió un usuario). "
            "Usa el código: escribe en el grupo staff /apelargrupo seguido del código que te di."
        )
        return True
    ok, text = await _link_staff(context, chat.id, chat.title, source.id, user)
    if ok:
        waiting.pop((chat.id, user.id), None)
    await msg.reply_text(text)
    return True
