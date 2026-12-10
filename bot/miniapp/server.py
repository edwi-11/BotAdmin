"""
miniapp/server.py
Servidor HTTP interno de la Mini App de CEO. Corre dentro del mismo proceso
del bot (comparte la base de datos y la API de Telegram) y usa solo la
librería estándar: no agrega dependencias.

- Sirve el frontend estático (miniapp/web).
- API JSON bajo /api/*. Cada petición debe traer la cabecera
  X-Telegram-Init-Data (el initData de Telegram.WebApp). Se valida la firma
  HMAC con el token del bot; el user_id SIEMPRE sale de ahí, nunca del cliente.
- Los permisos son los mismos del bot: is_chat_admin() (propietario del bot o
  admin con can_change_info) y, para no propietarios, grupo activado con /activar.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, unquote

from telegram.error import TelegramError

from ceo_cleaner.shared import FREQUENCIES, compute_next_run
from config import settings
from miniapp import stats as st
from utils import global_store as gs
from utils.permissions import is_chat_admin, is_owner

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"
INIT_DATA_MAX_AGE = 24 * 3600
MAX_BODY = 256 * 1024

# --------------------------------------------------------------------- #
# Validación de ajustes (solo columnas que ya existen en group_settings)
# --------------------------------------------------------------------- #
BOOL_KEYS = {
    "welcome_enabled", "goodbye_enabled", "clean_welcome", "afk_enabled",
    "delete_join", "delete_leave", "delete_call", "delete_pin", "delete_commands",
    "filter_delete", "captcha_enabled", "xmod_enabled",
    "xmod_check_name", "xmod_check_bio", "xmod_check_photo",
}
TEXT_KEYS = {"welcome_text", "goodbye_text", "rules_text"}
ENUM_KEYS = {
    "filter_punishment": {"none", "mute", "ban"},
    "warn_action": {"mute", "kick", "ban"},
    "welcome_send_to": {"group", "private", "both"},
    "captcha_action": {"mute", "ban"},
    "xmod_punishment": {"ban", "mute"},
}
INT_KEYS = {  # (mín, máx)
    "filter_mute_seconds": (0, 365 * 86400),
    "warn_limit": (1, 20),
    "warn_mute_seconds": (0, 365 * 86400),
    "captcha_min_age": (0, 99),
    "captcha_max_age": (0, 99),
    "xmod_mute_seconds": (0, 365 * 86400),
}
SETTING_KEYS = (
    "welcome_enabled welcome_text welcome_send_to clean_welcome goodbye_enabled goodbye_text rules_text "
    "afk_enabled delete_join delete_leave delete_call delete_pin delete_commands "
    "filter_punishment filter_mute_seconds filter_delete warn_limit warn_action warn_mute_seconds "
    "captcha_enabled captcha_action captcha_min_age captcha_max_age "
    "xmod_enabled xmod_punishment xmod_mute_seconds xmod_check_name xmod_check_bio xmod_check_photo"
).split()


STATS_ACTIONS = {"overview", "messages", "admins", "history", "top", "search", "user"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def validate_init_data(init_data: str, bot_token: str) -> dict[str, Any]:
    """Valida la firma de Telegram.WebApp.initData y devuelve el usuario."""
    if not init_data:
        raise ApiError(401, "Abre la Mini App desde Telegram.")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise ApiError(401, "initData inválido.")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise ApiError(401, "Firma de Telegram inválida.")
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > INIT_DATA_MAX_AGE:
            raise ApiError(401, "La sesión expiró. Vuelve a abrir la Mini App.")
        user = json.loads(pairs.get("user", "{}"))
        int(user["id"])
    except (ValueError, KeyError, TypeError):
        raise ApiError(401, "initData inválido.")
    return user


class MiniAppServer:
    def __init__(self, application) -> None:
        self.app = application
        self._server: Optional[asyncio.AbstractServer] = None
        self._groups_cache: dict[int, tuple[float, list[dict]]] = {}
        self._avatar_cache: dict[int, tuple[float, Optional[bytes]]] = {}
        self._limiter = gs.LoginLimiter()

    # ------------------------------------------------------------------ #
    @property
    def db(self):
        return self.app.bot_data["db"]

    @property
    def bot(self):
        return self.app.bot

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, settings.miniapp_host, settings.miniapp_port)
        logger.info("Mini App escuchando en %s:%s (URL pública: %s)",
                    settings.miniapp_host, settings.miniapp_port, settings.miniapp_url or "no configurada")

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    # ------------------------------------------------------------------ #
    # HTTP mínimo
    # ------------------------------------------------------------------ #
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length = int(headers.get("content-length", "0") or 0)
            if length > MAX_BODY:
                raise ApiError(413, "Petición demasiado grande.")
            body = await asyncio.wait_for(reader.readexactly(length), timeout=15) if length else b""
            query_string = target.split("?", 1)[1] if "?" in target else ""
            for key, value in parse_qsl(query_string, keep_blank_values=True):
                if key == "initData" and not headers.get("x-telegram-init-data"):
                    headers["x-telegram-init-data"] = value
            path = unquote(target.split("?", 1)[0])
            if path.startswith("/api/"):
                status, ctype, payload = await self._api(method, path, headers, body)
            else:
                status, ctype, payload = self._static(path)
        except ApiError as exc:
            status, ctype, payload = exc.status, "application/json", json.dumps({"error": exc.message}).encode()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError):
            writer.close()
            return
        except Exception:
            logger.exception("Error en la Mini App")
            status, ctype, payload = 500, "application/json", json.dumps({"error": "Error interno."}).encode()
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                  413: "Payload Too Large", 429: "Too Many Requests", 500: "Internal Server Error"}.get(status, "OK")
        extra = "Cache-Control: no-store\r\n" if ctype.startswith("application/json") else "Cache-Control: public, max-age=300\r\n"
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(payload)}\r\n"
            f"{extra}X-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n".encode() + payload
        )
        try:
            await writer.drain()
        finally:
            writer.close()

    def _static(self, path: str) -> tuple[int, str, bytes]:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        file = (WEB_DIR / rel).resolve()
        if WEB_DIR.resolve() not in file.parents or not file.is_file():
            return 404, "text/plain", b"Not found"
        ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        return 200, ctype, file.read_bytes()

    # ------------------------------------------------------------------ #
    # API
    # ------------------------------------------------------------------ #
    async def _api(self, method: str, path: str, headers: dict, body: bytes) -> tuple[int, str, bytes]:
        user = validate_init_data(headers.get("x-telegram-init-data", ""), settings.bot_token)
        uid = int(user["id"])
        parts = [p for p in path.split("/") if p][1:]  # sin "api"
        data: dict = {}
        if method == "POST":
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                raise ApiError(400, "JSON inválido.")

        # Catálogo de stickers sociales. El usuario debe pertenecer al grupo.
        if len(parts) == 2 and parts[0] == "stickers" and parts[1].lstrip("-").isdigit() and method == "GET":
            gid = int(parts[1])
            try:
                member = await self.bot.get_chat_member(gid, uid)
                if member.status in ("left", "kicked"):
                    raise ApiError(403, "Debes pertenecer al grupo para ver sus stickers.")
            except TelegramError:
                raise ApiError(403, "No se pudo verificar tu acceso al grupo.")
            cur = await self.db.conn.execute(
                "SELECT id,author_name,likes,dislikes,created_at FROM quote_stickers "
                "WHERE group_id=? ORDER BY likes DESC, created_at DESC LIMIT 100", (gid,))
            return self._json({"stickers": [dict(r) for r in await cur.fetchall()]})
        if len(parts) == 2 and parts[0] == "sticker-file" and parts[1].isdigit() and method == "GET":
            cur = await self.db.conn.execute(
                "SELECT group_id,file_id FROM quote_stickers WHERE id=?", (int(parts[1]),))
            rec = await cur.fetchone()
            if rec is None:
                raise ApiError(404, "Sticker no encontrado.")
            try:
                member = await self.bot.get_chat_member(rec["group_id"], uid)
                if member.status in ("left", "kicked"):
                    raise ApiError(403, "No tienes acceso a este grupo.")
            except TelegramError:
                raise ApiError(403, "No se pudo verificar tu acceso al grupo.")
            tg_file = await self.bot.get_file(rec["file_id"])
            payload = bytes(await tg_file.download_as_bytearray())
            return 200, "image/webp", payload

        if parts == ["me"]:
            return self._json({"id": uid, "name": user.get("first_name", ""), "username": user.get("username"),
                               "is_owner": is_owner(uid)})
        if parts == ["groups"]:
            return self._json({"groups": await self._groups_for(uid, force=data.get("refresh") is True)})

        if parts and parts[0] == "global":
            return self._json(await self._global(uid, parts[1:], headers, data))

        if len(parts) >= 3 and parts[0] == "group" and parts[1].lstrip("-").isdigit():
            gid = int(parts[1])
            await self._require_access(uid, gid)
            action = parts[2]
            if action == "avatar" and method == "GET":
                return await self._avatar(gid)
            if action == "state" and method == "GET":
                return self._json(await self._state(gid))
            if action == "setting" and method == "POST":
                return self._json(await self._set_setting(gid, data))
            if action == "word" and method == "POST":
                return self._json(await self._word(gid, uid, data))
            if action == "recurring" and method == "POST":
                return self._json(await self._recurring(gid, data))
            if action == "cleaner" and method == "POST":
                return self._json(await self._cleaner(gid, uid, data))
            if action in STATS_ACTIONS and method == "POST":
                return self._json(await self._stats_any(gid, action, data))
        raise ApiError(404, "Ruta no encontrada.")

    @staticmethod
    def _json(obj: Any, status: int = 200) -> tuple[int, str, bytes]:
        return status, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode()

    # ------------------------------------------------------------------ #
    # Permisos (mismas reglas que handlers/menu.py::_admin_groups)
    # ------------------------------------------------------------------ #
    async def _can_manage(self, uid: int, gid: int) -> bool:
        if not is_owner(uid) and not await self.db.is_group_activated(gid):
            return False
        return await is_chat_admin(self.bot, gid, uid)

    async def _require_access(self, uid: int, gid: int) -> None:
        known = {g for g, _ in await self.db.get_known_groups()}
        if gid not in known or not await self._can_manage(uid, gid):
            raise ApiError(403, "No tienes permisos para administrar este grupo.")

    async def _groups_for(self, uid: int, force: bool = False) -> list[dict]:
        cached = self._groups_cache.get(uid)
        if cached and not force and time.time() - cached[0] < 45:
            return cached[1]
        from utils.groups import get_groups_report  # import tardío: evita ciclos al arrancar
        result: list[dict] = []
        for g in await get_groups_report(self.bot, self.db):
            if g.status != "activo" or not await self._can_manage(uid, g.group_id):
                continue
            result.append({"id": g.group_id, "title": g.title, "members": g.member_count})
        self._groups_cache[uid] = (time.time(), result)
        return result

    async def _avatar(self, gid: int) -> tuple[int, str, bytes]:
        cached = self._avatar_cache.get(gid)
        if not cached or time.time() - cached[0] > 3600:
            blob: Optional[bytes] = None
            try:
                chat = await self.bot.get_chat(gid)
                if chat.photo:
                    f = await self.bot.get_file(chat.photo.small_file_id)
                    blob = bytes(await f.download_as_bytearray())
            except TelegramError:
                blob = None
            cached = (time.time(), blob)
            self._avatar_cache[gid] = cached
        if not cached[1]:
            return 404, "text/plain", b"no photo"
        return 200, "image/jpeg", cached[1]

    # ------------------------------------------------------------------ #
    # Estado y cambios
    # ------------------------------------------------------------------ #
    async def _state(self, gid: int) -> dict:
        db = self.db
        s = await db.get_group_settings(gid)
        cfg = await db.get_cleaner_config(gid, settings.cleaner_timezone)
        recs = await db.get_recurring_messages(gid)
        users, total = await db.get_activity_group_totals(gid)
        week = await db.get_activity_week_total(gid)
        from handlers.auto_cleaner import _configured as cleaner_configured
        return {
            "id": gid,
            "title": await db.get_group_title(gid) or str(gid),
            "settings": {k: getattr(s, k) for k in SETTING_KEYS},
            "welcome_has_media": s.welcome_content_type != "text" and bool(s.welcome_file_id),
            "welcome_buttons": len(json.loads(s.welcome_buttons or "[]")),
            "captcha_log_title": s.captcha_log_title,
            "banned_words": await db.get_banned_words(gid),
            "xmod_words": await db.get_xmod_words(gid),
            "recurring": [
                {"id": r.id, "text": (r.text or "")[:160], "type": r.content_type, "interval": r.interval_seconds,
                 "pin": r.pin, "delete_previous": r.delete_previous, "enabled": r.enabled}
                for r in recs
            ],
            "cleaner": {
                "enabled": cfg.enabled, "hour": cfg.start_hour, "minute": cfg.start_minute,
                "interval": cfg.interval_minutes, "timezone": cfg.timezone, "next_run_at": cfg.next_run_at,
                "last_run_at": cfg.last_run_at, "last_status": cfg.last_status,
                "available": cleaner_configured(),
                "frequencies": [{"value": v, "label": l} for v, l in FREQUENCIES],
            },
            "stats": {"users": users, "messages": total, "week_messages": week},
        }

    async def _set_setting(self, gid: int, data: dict) -> dict:
        key, value = data.get("key"), data.get("value")
        if key in BOOL_KEYS:
            if not isinstance(value, bool):
                raise ApiError(400, "Valor inválido.")
            value = int(value)
        elif key in TEXT_KEYS:
            if not isinstance(value, str) or len(value) > 4000:
                raise ApiError(400, "El texto es demasiado largo (máx. 4000).")
            value = value.strip() or None  # vacío = restablecer al texto por defecto
        elif key in ENUM_KEYS:
            if value not in ENUM_KEYS[key]:
                raise ApiError(400, "Opción inválida.")
        elif key in INT_KEYS:
            lo, hi = INT_KEYS[key]
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                raise ApiError(400, f"Debe ser un número entre {lo} y {hi}.")
        else:
            raise ApiError(400, "Ajuste no permitido.")
        if key == "captcha_max_age" and value:
            if value < (await self.db.get_group_settings(gid)).captcha_min_age:
                raise ApiError(400, "La edad máxima no puede ser menor que la mínima.")
        if key == "captcha_min_age":
            mx = (await self.db.get_group_settings(gid)).captcha_max_age
            if mx and value > mx:
                raise ApiError(400, "La edad mínima no puede superar la máxima.")
        await self.db.set_group_setting(gid, key, value)
        s = await self.db.get_group_settings(gid)
        return {"ok": True, "key": key, "value": getattr(s, key)}

    async def _word(self, gid: int, uid: int, data: dict) -> dict:
        kind, op, word = data.get("kind"), data.get("op"), str(data.get("word", "")).strip().lower()
        if kind not in ("banned", "xmod") or op not in ("add", "remove") or not word or len(word) > 100:
            raise ApiError(400, "Datos inválidos.")
        db = self.db
        if kind == "banned":
            await (db.add_banned_word(gid, word, uid) if op == "add" else db.remove_banned_word(gid, word))
            words = await db.get_banned_words(gid)
        else:
            await (db.add_xmod_word(gid, word, uid) if op == "add" else db.remove_xmod_word(gid, word))
            words = await db.get_xmod_words(gid)
        return {"ok": True, "words": words}

    async def _recurring(self, gid: int, data: dict) -> dict:
        from handlers.recurring import schedule_recurring_job, unschedule_recurring_job
        db = self.db
        rec = await db.get_recurring_message(int(data.get("id", 0)))
        if rec is None or rec.group_id != gid:
            raise ApiError(404, "Mensaje recurrente no encontrado.")
        op = data.get("op")
        if op == "toggle":
            await db.set_recurring_enabled(rec.id, not rec.enabled)
            if rec.enabled:
                unschedule_recurring_job(self.app, rec.id)
            else:
                schedule_recurring_job(self.app, rec.id, rec.interval_seconds)
        elif op == "delete":
            unschedule_recurring_job(self.app, rec.id)
            await db.delete_recurring_message(rec.id)
        else:
            raise ApiError(400, "Operación inválida.")
        return {"ok": True}

    async def _cleaner(self, gid: int, uid: int, data: dict) -> dict:
        """Misma lógica que handlers/auto_cleaner.py (toggle / hora / frecuencia)."""
        from handlers import auto_cleaner as ac
        db = self.db
        cfg = await db.get_cleaner_config(gid, settings.cleaner_timezone)
        op = data.get("op")
        if op == "toggle":
            enabled_set: set = self.app.bot_data.setdefault(ac.ENABLED_KEY, set())
            if not cfg.enabled:
                if not ac._configured():
                    raise ApiError(400, "CEO Cleaner no está configurado en el servidor.")
                nxt = compute_next_run(cfg.start_hour, cfg.start_minute, cfg.interval_minutes, cfg.timezone)
                await db.update_cleaner_config(gid, settings.cleaner_timezone, enabled=1, next_run_at=nxt,
                                               last_cleaned_id=None, updated_by=uid)
                await db.clear_cleaner_marks(gid)
                ac._last_bucket.pop(gid, None)
                enabled_set.add(gid)
            else:
                await db.update_cleaner_config(gid, settings.cleaner_timezone, enabled=0, next_run_at=None, updated_by=uid)
                enabled_set.discard(gid)
        elif op in ("time", "freq"):
            fields: dict = {}
            if op == "time":
                h, m = data.get("hour"), data.get("minute")
                if not (isinstance(h, int) and isinstance(m, int) and 0 <= h <= 23 and 0 <= m <= 59):
                    raise ApiError(400, "Hora inválida.")
                fields = {"start_hour": h, "start_minute": m}
            else:
                v = data.get("interval")
                if v not in dict(FREQUENCIES):
                    raise ApiError(400, "Frecuencia inválida.")
                fields = {"interval_minutes": v}
            await db.update_cleaner_config(gid, settings.cleaner_timezone, updated_by=uid, **fields, **ac._reschedule(cfg, **fields))
        else:
            raise ApiError(400, "Operación inválida.")
        return {"ok": True}

    # ------------------------------------------------------------------ #
    # Estadísticas (compartido por el panel de grupo y el Panel Global)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _int(value, name: str = "valor") -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).lstrip("-").isdigit():
            raise ApiError(400, f"{name} inválido.")
        return int(value)

    async def _stats_any(self, gid: Optional[int], action: str, data: dict) -> dict:
        conn, bot_id = self.db.conn, self.bot.id
        window = data.get("window", "day")
        if action != "top" and window not in st.WINDOWS:   # "top" también admite "todo"
            raise ApiError(400, "Periodo inválido.")
        if action == "overview":
            return {"overview": await st.overview(conn, gid, bot_id)}
        if action == "messages":
            totals = {w: (await st.messages(conn, gid, w))["total"] for w in st.WINDOWS}
            out = {"totals": totals, "selected": await st.messages(conn, gid, window)}
            if gid is None:
                out["top_groups"] = await st.top_groups(conn, window)
            return out
        if action == "admins":
            return {"admins": await st.admins(conn, gid, window, bot_id)}
        if action == "history":
            act = data.get("action")
            if act is not None and act not in (*st.ACTIONS, "other"):
                raise ApiError(400, "Acción inválida.")
            tid = data.get("target_id")
            return await st.history(conn, gid, act, self._int(tid, "Usuario") if tid is not None else None,
                                    self._int(data.get("offset", 0), "Desplazamiento"))
        if action == "top":
            w = data.get("window")
            return {"reporters": await st.top_reporters(conn, gid, w if w in st.WINDOWS else None, bot_id),
                    "warned": await st.top_warned(conn, gid)}
        if action == "search":
            return {"users": await st.search_users(conn, gid, str(data.get("q", "")))}
        if action == "user":
            return await st.user_card(conn, gid, self._int(data.get("uid"), "Usuario"), bot_id)
        raise ApiError(404, "Ruta no encontrada.")

    # ------------------------------------------------------------------ #
    # Panel Global (solo owner). Para cualquier otra persona la ruta "no existe".
    # ------------------------------------------------------------------ #
    async def _global(self, uid: int, parts: list[str], headers: dict, data: dict) -> dict:
        if not is_owner(uid):
            raise ApiError(404, "Ruta no encontrada.")
        conn, secret = self.db.conn, settings.bot_token
        op = "/".join(parts)
        has_pw = await gs.has_password(conn, uid)
        unlocked = has_pw and await gs.check_token(conn, uid, secret, headers.get("x-global-token", ""))
        if op == "status":
            return {"has_password": has_pw, "unlocked": unlocked}
        if op in ("login", "setup"):
            wait = self._limiter.locked_for(uid)
            if wait:
                raise ApiError(429, f"Demasiados intentos. Espera {wait // 60 + 1} min.")
            pw = data.get("password")
            if op == "setup":
                if has_pw:
                    raise ApiError(400, "Ya hay una contraseña global configurada.")
                if not gs.valid_new_password(pw):
                    raise ApiError(400, f"La contraseña debe tener entre {gs.MIN_PASSWORD} y 128 caracteres.")
                await gs.set_password(conn, uid, pw)
            else:
                if not has_pw:
                    raise ApiError(400, "Primero crea tu contraseña global.")
                if not isinstance(pw, str) or not await gs.verify_password(conn, uid, pw):
                    self._limiter.fail(uid)
                    raise ApiError(401, "Contraseña incorrecta.")
            self._limiter.ok(uid)
            return {"token": await gs.make_token(conn, uid, secret)}
        if not unlocked:
            raise ApiError(401, "Sesión global expirada. Inicia sesión de nuevo.")

        if op == "password":
            if not await gs.verify_password(conn, uid, str(data.get("old", ""))):
                raise ApiError(403, "La contraseña actual no es correcta.")
            if not gs.valid_new_password(data.get("new")):
                raise ApiError(400, f"La nueva contraseña debe tener entre {gs.MIN_PASSWORD} y 128 caracteres.")
            await gs.set_password(conn, uid, data["new"])
            return {"token": await gs.make_token(conn, uid, secret)}
        if op == "groups":
            return {"groups": [{"id": g, "title": t or str(g)} for g, t in await self.db.get_known_groups()]}
        if parts[:1] == ["stats"] and len(parts) == 2 and parts[1] in STATS_ACTIONS:
            gid = data.get("gid")
            if gid is not None:
                gid = self._int(gid, "Grupo")
                if gid not in {g for g, _ in await self.db.get_known_groups()}:
                    raise ApiError(404, "Grupo no encontrado.")
            return await self._stats_any(gid, parts[1], data)
        if op == "config":
            return await self._global_config()
        if op == "config/set":
            key, value = data.get("key"), data.get("value")
            if key in gs.BOOL_KEYS:
                if not isinstance(value, bool):
                    raise ApiError(400, "Valor inválido.")
            elif key in gs.TEXT_KEYS:
                if not isinstance(value, str) or len(value) > 4000:
                    raise ApiError(400, "El texto es demasiado largo (máx. 4000).")
                value = value.strip() or gs.DEFAULT_GLOBAL_WELCOME
            elif key in gs.ENUM_KEYS:
                if value not in gs.ENUM_KEYS[key]:
                    raise ApiError(400, "Opción inválida.")
            else:
                raise ApiError(400, "Ajuste no permitido.")
            await gs.set_value(conn, key, value)
            return await self._global_config()
        if op == "config/exclude":
            gid = self._int(data.get("group_id"), "Grupo")
            if gid not in {g for g, _ in await self.db.get_known_groups()} or not isinstance(data.get("excluded"), bool):
                raise ApiError(400, "Datos inválidos.")
            await gs.set_excluded(conn, gid, data["excluded"])
            return await self._global_config()
        raise ApiError(404, "Ruta no encontrada.")

    async def _global_config(self) -> dict:
        import json as _json
        conn = self.db.conn
        cfg = await gs.get_all(conn)
        excluded = await gs.get_excluded(conn)
        public = {k: v for k, v in cfg.items() if k not in gs.INTERNAL_KEYS}
        public["media"] = cfg["g_welcome_content_type"] if cfg["g_welcome_file_id"] else None
        try:
            public["buttons"] = len(_json.loads(cfg["g_welcome_buttons"] or "[]"))
        except ValueError:
            public["buttons"] = 0
        public["groups"] = [{"id": g, "title": t or str(g), "excluded": g in excluded}
                            for g, t in await self.db.get_known_groups()]
        return public
