"""
handlers/ceo_imagen.py
Generación de imágenes con IA, SOLO PARA ADMINISTRADORES:
    «ceo imagen una flor»   ó   /imagen una flor

Proveedores (en orden): Cloudflare Workers AI (FLUX.1 schnell, usa el mismo
CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID del chat) y, como respaldo, Gemini (imagen).
Opcionales en .env: CLOUDFLARE_IMAGE_MODEL, GEMINI_IMAGE_MODEL.
El pedido se traduce a inglés con la IA de chat existente (mejora mucho el resultado).
"""
from __future__ import annotations

import base64
import logging
import os
import re
import time

import httpx
from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import settings
from services import ai_providers
from utils.formatting import error
from utils.permissions import check_executor_is_admin

logger = logging.getLogger(__name__)

CF_MODEL = os.getenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell").strip()
GEMINI_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").strip()
MAX_PROMPT = 400
COOLDOWN = 15  # segundos entre imágenes en un mismo grupo
_last_used: dict[int, float] = {}

# Contenido que no se genera (sexual, gore, menores, odio).
_BLOCKED = re.compile(
    r"\b(porn\w*|sex\w*|desnud\w*|nud[eo]s?|naked|nsfw|erotic\w*|hentai|xxx|tetas|pene|vagina|"
    r"gore|decapit\w*|mutilad\w*|cad[aá]ver\w*|suicid\w*|nazi\w*|esvastica|violaci[oó]n|"
    r"ni[ñn][oa]s?\s+(desnud|sexy)\w*|lolic\w*)\b", re.IGNORECASE)


def is_available() -> bool:
    return bool(settings.cloudflare_api_token and settings.cloudflare_account_id) or bool(settings.gemini_api_key)


async def _to_english(text: str) -> str:
    try:
        res = await ai_providers.chat(
            text, system="Translate the user's image request into a short, vivid English prompt for an image "
                         "generator. Output ONLY the prompt, no quotes, no explanations.",
            max_tokens=120, temperature=0.3)
        out = (res.text or "").strip().strip('"')
        return out[:MAX_PROMPT] if out else text
    except Exception as exc:  # noqa: BLE001
        logger.info("Traducción del prompt falló (uso el original): %s", ai_providers.redact(exc))
        return text


async def _cloudflare(prompt: str) -> bytes:
    url = (f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{CF_MODEL}")
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(url, headers={"Authorization": f"Bearer {settings.cloudflare_api_token}"},
                              json={"prompt": prompt, "steps": 6})
    r.raise_for_status()
    if "image" in r.headers.get("content-type", "") and not r.headers["content-type"].startswith("application/json"):
        return r.content
    data = r.json()
    b64 = (data.get("result") or {}).get("image")
    if not b64:
        raise ValueError("Cloudflare no devolvió imagen")
    return base64.b64decode(b64)


async def _gemini(prompt: str) -> bytes:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    async with httpx.AsyncClient(timeout=90) as client:
        r = await client.post(url, headers={"x-goog-api-key": settings.gemini_api_key}, json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}})
    r.raise_for_status()
    for cand in r.json().get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                return base64.b64decode(inline["data"])
    raise ValueError("Gemini no devolvió imagen")


async def generate_image(prompt: str) -> bytes:
    errors = []
    if settings.cloudflare_api_token and settings.cloudflare_account_id:
        try:
            return await _cloudflare(prompt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cloudflare: {type(exc).__name__}")
    if settings.gemini_api_key:
        try:
            return await _gemini(prompt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"gemini: {type(exc).__name__}")
    raise RuntimeError("; ".join(errors) or "sin proveedores configurados")


async def handle_image_request(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Lógica común de «ceo imagen …» y /imagen. Solo administradores."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type == "private":
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return
    perm = await check_executor_is_admin(context.bot, chat.id, user.id)
    if not perm.allowed:
        await message.reply_text(error("Solo los administradores pueden pedir imágenes."))
        return
    text = " ".join((text or "").split())
    if not text and message.reply_to_message and message.reply_to_message.text:
        text = " ".join(message.reply_to_message.text.split())
    if not text:
        await message.reply_text("Uso: ceo imagen <qué quieres que dibuje>\nEjemplo: ceo imagen una flor")
        return
    if len(text) > MAX_PROMPT:
        await message.reply_text(error(f"El pedido es muy largo (máx. {MAX_PROMPT} caracteres)."))
        return
    if _BLOCKED.search(text):
        await message.reply_text(error("No puedo generar ese tipo de contenido."))
        return
    if not is_available():
        await message.reply_text(error("La generación de imágenes no está configurada."))
        return
    wait = COOLDOWN - (time.time() - _last_used.get(chat.id, 0))
    if wait > 0:
        await message.reply_text(f"⏳ Espera {int(wait) + 1}s antes de pedir otra imagen.")
        return
    _last_used[chat.id] = time.time()

    status = await message.reply_text("🎨 Dibujando…")
    try:
        await context.bot.send_chat_action(chat.id, ChatAction.UPLOAD_PHOTO)
        prompt = await _to_english(text)
        data = await generate_image(prompt)
        await message.reply_photo(photo=data, caption=f"🎨 {text}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Generación de imagen falló: %s", ai_providers.redact(exc))
        _last_used.pop(chat.id, None)
        await message.reply_text("😅 No pude dibujar eso ahora, intenta de nuevo en un rato.")
    finally:
        try:
            await status.delete()
        except TelegramError:
            pass


async def imagen_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_image_request(update, context, " ".join(context.args or []))
