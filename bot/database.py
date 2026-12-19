"""
database.py
Capa de acceso a datos usando SQLite de forma asíncrona (aiosqlite).
Crea automáticamente las tablas necesarias al iniciar.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_username ON users (username);

CREATE TABLE IF NOT EXISTS bot_admins (
    group_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    granted_by  INTEGER NOT NULL,
    granted_at  INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS mod_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    command     TEXT NOT NULL,
    executor_id INTEGER NOT NULL,
    executor_name TEXT NOT NULL,
    target_id   INTEGER,
    target_name TEXT,
    group_id    INTEGER NOT NULL,
    group_name  TEXT,
    reason      TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mod_logs_group ON mod_logs (group_id);

CREATE TABLE IF NOT EXISTS afk (
    user_id     INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL,
    username    TEXT,
    group_id    INTEGER,
    group_name  TEXT,
    reason      TEXT,
    since       INTEGER NOT NULL
);

-- Tiempo acumulado en BRB (solo periodos FINALIZADOS), por grupo y usuario.
CREATE TABLE IF NOT EXISTS brb_stats (
    group_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    total_seconds INTEGER NOT NULL DEFAULT 0,
    brb_count     INTEGER NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

-- BRB semanal (independiente del histórico brb_stats): se reinicia cada semana
-- junto con week_messages, DESPUÉS de mandar el Top BRB semanal.
CREATE TABLE IF NOT EXISTS brb_weekly_stats (
    group_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    total_seconds INTEGER NOT NULL DEFAULT 0,
    brb_count     INTEGER NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

-- Descripción personal que cada usuario se pone con /descripcion (se muestra en /info).
CREATE TABLE IF NOT EXISTS user_descriptions (
    user_id    INTEGER PRIMARY KEY,
    text       TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS group_settings (
    group_id         INTEGER PRIMARY KEY,
    welcome_enabled  INTEGER NOT NULL DEFAULT 1,
    welcome_text     TEXT,
    goodbye_enabled  INTEGER NOT NULL DEFAULT 1,
    goodbye_text     TEXT,
    rules_text       TEXT,
    clean_welcome    INTEGER NOT NULL DEFAULT 1,
    afk_enabled      INTEGER NOT NULL DEFAULT 1,
    updated_at       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS known_groups (
    group_id    INTEGER PRIMARY KEY,
    title       TEXT,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS recurring_messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id          INTEGER NOT NULL,
    content_type      TEXT NOT NULL,
    text              TEXT,
    entities          TEXT NOT NULL DEFAULT '[]',
    file_id           TEXT,
    buttons           TEXT NOT NULL DEFAULT '[]',
    interval_seconds  INTEGER NOT NULL,
    pin               INTEGER NOT NULL DEFAULT 0,
    delete_previous   INTEGER NOT NULL DEFAULT 0,
    enabled           INTEGER NOT NULL DEFAULT 1,
    last_message_id   INTEGER,
    created_by        INTEGER NOT NULL,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recurring_group ON recurring_messages (group_id);

CREATE TABLE IF NOT EXISTS banned_words (
    group_id  INTEGER NOT NULL,
    word      TEXT NOT NULL,
    added_by  INTEGER,
    added_at  INTEGER NOT NULL,
    PRIMARY KEY (group_id, word)
);

-- Palabras/emojis prohibidos para la "Moderación extrema de usuarios":
-- a diferencia de banned_words (que filtra el TEXTO de los mensajes),
-- esta lista se usa para revisar el nombre, usuario, descripción (bio) y
-- foto de perfil de quien pide entrar al grupo, al momento de aceptar su
-- solicitud de ingreso (ver handlers/xmod.py).
CREATE TABLE IF NOT EXISTS xmod_words (
    group_id  INTEGER NOT NULL,
    word      TEXT NOT NULL,
    added_by  INTEGER,
    added_at  INTEGER NOT NULL,
    PRIMARY KEY (group_id, word)
);

CREATE TABLE IF NOT EXISTS warnings (
    group_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS freed_users (
    group_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    freed_by   INTEGER,
    freed_at   INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS broadcast_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    content_type    TEXT NOT NULL,
    text            TEXT,
    entities        TEXT NOT NULL DEFAULT '[]',
    file_id         TEXT,
    buttons         TEXT NOT NULL DEFAULT '[]',
    status          TEXT NOT NULL DEFAULT 'pending',   -- pending | sent
    created_by      INTEGER,
    created_at      INTEGER NOT NULL,
    sent_at         INTEGER,
    sent_count      INTEGER NOT NULL DEFAULT 0,
    failed_count    INTEGER NOT NULL DEFAULT 0
);

-- Mensajes secretos enviados por modo en línea (@bot @usuario texto),
-- al estilo @mensajesecretobot. `targets` guarda los @usuarios permitidos
-- separados por comas (en minúsculas, sin @). `text` se pone en NULL en
-- cuanto un mensaje autodestructivo es leído por alguien autorizado.
CREATE TABLE IF NOT EXISTS secret_messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    inline_message_id TEXT,
    author_id         INTEGER NOT NULL,
    author_name       TEXT NOT NULL,
    author_username   TEXT,
    targets           TEXT NOT NULL,
    text              TEXT,
    self_destruct     INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL,
    read_at           INTEGER,
    read_by_id        INTEGER,
    read_by_name      TEXT
);

-- Donaciones reales en Telegram Stars (/donar).
CREATE TABLE IF NOT EXISTS donations (
    id                         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                    INTEGER NOT NULL,
    name                       TEXT NOT NULL,
    username                   TEXT,
    chat_id                    INTEGER,
    amount                     INTEGER NOT NULL,
    telegram_payment_charge_id TEXT,
    created_at                 INTEGER NOT NULL
);

-- Solicitudes de ingreso pendientes (grupos con "Aprobar nuevos
-- miembros" activado). Telegram solo avisa una por una en vivo (update
-- chat_join_request) y no deja pedir la lista completa después, así que
-- las vamos guardando acá para poder aprobarlas en lote con /aceptar.
CREATE TABLE IF NOT EXISTS join_requests (
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    name         TEXT NOT NULL,
    username     TEXT,
    requested_at INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_join_requests_pending ON join_requests (chat_id, status, requested_at);

-- Estado del captcha de edad por usuario y grupo. Una fila por (grupo,
-- usuario): se crea en 'pending' apenas se detecta y borra su primer
-- mensaje, y pasa a 'passed' o 'rejected' cuando responde por privado (o
-- se queda en 'pending' para siempre si nunca contesta). Mientras exista
-- una fila para ese (grupo, usuario) no se lo vuelve a interceptar.
CREATE TABLE IF NOT EXISTS captcha_state (
    group_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | passed | rejected
    user_name    TEXT,
    username     TEXT,
    group_title  TEXT,
    age          INTEGER,
    created_at   INTEGER NOT NULL,
    resolved_at  INTEGER,
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_captcha_state_user ON captcha_state (user_id, status);

-- Reportes creados con /reportar o escribiendo "@admin" (con o sin motivo).
-- Cada reporte se notifica por privado a todos los administradores del
-- grupo; "status" se alterna entre 'pending' y 'resolved' con el botón
-- del propio mensaje, y ese cambio se refleja en TODAS las notificaciones
-- ya enviadas (ver tabla report_notifications).
CREATE TABLE IF NOT EXISTS reports (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id       INTEGER NOT NULL,
    group_title    TEXT,
    reporter_id    INTEGER NOT NULL,
    reporter_name  TEXT NOT NULL,
    reported_id    INTEGER,
    reported_name  TEXT,
    message_id     INTEGER,
    message_link   TEXT,
    reason         TEXT,
    source         TEXT NOT NULL DEFAULT 'reportar',
    status         TEXT NOT NULL DEFAULT 'pending',
    created_at     INTEGER NOT NULL,
    resolved_by    INTEGER,
    resolved_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_reports_group ON reports (group_id, status);

-- Un registro por cada administrador al que se le mandó el reporte por
-- privado, guardando el message_id de SU copia para poder editarla
-- cuando alguien marque el reporte como resuelto/pendiente.
CREATE TABLE IF NOT EXISTS report_notifications (
    report_id   INTEGER NOT NULL,
    admin_id    INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    PRIMARY KEY (report_id, admin_id)
);

-- Estadísticas de actividad (mensajes) por grupo, usadas por /top (ver
-- handlers/activity_ranking.py). today_messages/week_messages se
-- reinician con un job programado (ver utils/activity_stats.py), no de
-- forma perezosa por fila, para que el ranking sea correcto también
-- para quienes no escribieron nada en el período nuevo.
CREATE TABLE IF NOT EXISTS activity_stats (
    chat_id            INTEGER NOT NULL,
    user_id            INTEGER NOT NULL,
    username           TEXT,
    first_name         TEXT NOT NULL,
    last_name          TEXT,
    total_messages     INTEGER NOT NULL DEFAULT 0,
    today_messages     INTEGER NOT NULL DEFAULT 0,
    week_messages      INTEGER NOT NULL DEFAULT 0,
    last_message_date  INTEGER NOT NULL DEFAULT 0,
    updated_at         INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_activity_total ON activity_stats (chat_id, total_messages);
CREATE INDEX IF NOT EXISTS idx_activity_today ON activity_stats (chat_id, today_messages);
CREATE INDEX IF NOT EXISTS idx_activity_week  ON activity_stats (chat_id, week_messages);

-- Pequeña tabla clave/valor para recordar cuándo se hizo el último
-- reinicio diario/semanal de activity_stats (para "ponerse al día" si
-- el bot estuvo apagado justo a la hora programada, ver
-- utils/activity_stats.py -> schedule_activity_resets).
CREATE TABLE IF NOT EXISTS activity_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- Contador de miembros nuevos por grupo desde el último reinicio semanal
-- (se incrementa en main.py al detectar NEW_CHAT_MEMBERS y se reinicia
-- junto con week_messages, ver Database.reset_weekly_activity). Usado
-- por el resumen semanal automático de los domingos, ver
-- utils/weekly_summary.py.
CREATE TABLE IF NOT EXISTS weekly_new_members (
    group_id    INTEGER PRIMARY KEY,
    count       INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL
);

-- Paquetes de stickers "kangeados" (robados/copiados) por cada usuario.
-- Un mismo usuario puede tener varios paquetes: uno por cada formato de
-- sticker (estático / animado / video, Telegram no permite mezclarlos en
-- un mismo paquete) y varios "volúmenes" del mismo formato una vez que
-- un paquete llega al límite de figuritas de Telegram y hay que abrir
-- uno nuevo.
CREATE TABLE IF NOT EXISTS kang_packs (
    user_id        INTEGER NOT NULL,
    format         TEXT NOT NULL,   -- 'static' | 'animated' | 'video'
    volume         INTEGER NOT NULL,
    pack_name      TEXT NOT NULL,
    sticker_count  INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (user_id, format, volume)
);

-- Sistema de economía (handlers/economy.py): saldo, banco, XP/nivel,
-- empleo actual, racha del bono diario y escudo anti-robo. Todo por
-- grupo, igual que warnings/freed_users: las monedas de un usuario en un
-- grupo no se comparten con otro grupo.
CREATE TABLE IF NOT EXISTS economy_profiles (
    group_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    balance       INTEGER NOT NULL DEFAULT 0,
    bank          INTEGER NOT NULL DEFAULT 0,
    xp            INTEGER NOT NULL DEFAULT 0,
    job           TEXT,
    last_daily    INTEGER NOT NULL DEFAULT 0,
    daily_streak  INTEGER NOT NULL DEFAULT 0,
    shield_until  INTEGER NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);

-- Enfriamientos (cooldowns) genéricos del sistema de economía: un juego
-- diario, el trabajo, el robo, la inmunidad tras ser robado, etc. Cada
-- "acción" (game:basket, work, steal, robbed_immunity...) tiene su propio
-- cooldown independiente por usuario y por grupo.
CREATE TABLE IF NOT EXISTS economy_cooldowns (
    group_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    action     TEXT NOT NULL,
    last_ts    INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id, action)
);

-- Sistema de Federaciones (handlers/federations.py): ver ese archivo
-- para la documentación completa de cómo se relacionan estas tablas.
CREATE TABLE IF NOT EXISTS feds (
    fed_id      TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    owner_id    INTEGER NOT NULL,
    fchat_id    INTEGER,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fed_admins (
    fed_id      TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    added_at    INTEGER NOT NULL,
    PRIMARY KEY (fed_id, user_id)
);

-- Un grupo pertenece, como mucho, a UNA federación a la vez (igual que
-- en Rose/otros fed-bots conocidos) — por eso group_id es la PRIMARY KEY,
-- no (group_id, fed_id).
CREATE TABLE IF NOT EXISTS fed_groups (
    group_id    INTEGER PRIMARY KEY,
    fed_id      TEXT NOT NULL,
    joined_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fed_groups_fed ON fed_groups (fed_id);

-- Grupos que apagaron el sistema de fed a propósito con /nofed. Mientras
-- un grupo esté acá, /fban ejecutado adentro no hace nada y no contesta
-- nada (ni "no pertenece a ninguna federación" ni ningún otro mensaje).
-- /joinfed lo saca de esta lista y vuelve todo a la normalidad.
CREATE TABLE IF NOT EXISTS fed_disabled_groups (
    group_id     INTEGER PRIMARY KEY,
    disabled_at  INTEGER NOT NULL
);

-- CEO Brain: aprendizaje de patrones de moderación por chat (ver
-- handlers/ceo_brain.py). Memoria totalmente independiente por group_id.
CREATE TABLE IF NOT EXISTS brain_groups (
    group_id     INTEGER PRIMARY KEY,
    enabled_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS brain_patterns (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id         INTEGER NOT NULL,
    action           TEXT NOT NULL,
    situation        TEXT NOT NULL,
    reason           TEXT,
    duration_seconds INTEGER,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_brain_patterns_group ON brain_patterns (group_id);

-- A qué grupo de staff (report_chat_id) le llegan los reportes y los
-- avisos de acciones automáticas de CEO Brain de cada group_id
-- monitoreado (configurado con /ceochat, ver handlers/ceo_brain.py).
CREATE TABLE IF NOT EXISTS brain_report_links (
    group_id        INTEGER PRIMARY KEY,
    report_chat_id  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fed_bans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fed_id      TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    username    TEXT,
    first_name  TEXT,
    reason      TEXT,
    banned_by   INTEGER NOT NULL,
    banned_at   INTEGER NOT NULL,
    imported    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (fed_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_fed_bans_user ON fed_bans (user_id);

CREATE TABLE IF NOT EXISTS fed_promote_invites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fed_id      TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    invited_by  INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  INTEGER NOT NULL,
    resolved_at INTEGER
);

CREATE TABLE IF NOT EXISTS fed_imports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    fed_id       TEXT NOT NULL,
    imported_by  INTEGER NOT NULL,
    total        INTEGER NOT NULL,
    imported_at  INTEGER NOT NULL
);

-- Permisos especiales que el propietario le puede dar a usuarios
-- puntuales para funciones que normalmente son solo-owner (por ahora,
-- "unbrb" — sacarle el BRB a otro a la fuerza — ver handlers/afk.py y
-- /permiso en main.py). Genérica a propósito para poder sumar más
-- permisos en el futuro sin tocar el esquema de nuevo.
CREATE TABLE IF NOT EXISTS bot_permissions (
    user_id      INTEGER NOT NULL,
    permission   TEXT NOT NULL,
    granted_by   INTEGER NOT NULL,
    granted_at   INTEGER NOT NULL,
    PRIMARY KEY (user_id, permission)
);

-- Sistema de confesiones anónimas (handlers/confessions.py): un grupo las
-- activa con /confesion y las corta con /parar.
CREATE TABLE IF NOT EXISTS confession_settings (
    group_id     INTEGER PRIMARY KEY,
    enabled      INTEGER NOT NULL DEFAULT 1,
    enabled_by   INTEGER,
    updated_at   INTEGER NOT NULL
);

-- El autor (user_id) se guarda SOLO para moderación (poder rastrear un
-- abuso si hace falta) y para el límite anti-spam; nunca se muestra en el
-- grupo ni se expone en ningún comando.
CREATE TABLE IF NOT EXISTS confessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id    INTEGER NOT NULL,
    numero      INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    text        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confessions_group ON confessions (group_id);

-- Reacciones a confesiones: una por persona por confesión (si toca otro
-- emoji, se le cambia; si toca el mismo de nuevo, se saca -ver
-- handlers/confessions.py::confession_reaction_callback).
CREATE TABLE IF NOT EXISTS confession_reactions (
    confession_id  INTEGER NOT NULL,
    user_id        INTEGER NOT NULL,
    emoji          TEXT NOT NULL,
    reacted_at     INTEGER NOT NULL,
    PRIMARY KEY (confession_id, user_id)
);

-- Antiraid (handlers/antiraid.py): detección de expulsiones masivas.
CREATE TABLE IF NOT EXISTS antiraid_settings (
    group_id     INTEGER PRIMARY KEY,
    enabled      INTEGER NOT NULL DEFAULT 1,
    threshold    INTEGER NOT NULL DEFAULT 5,
    window_secs  INTEGER NOT NULL DEFAULT 30,
    action       TEXT NOT NULL DEFAULT 'demote',  -- 'alert' | 'demote'
    updated_at   INTEGER NOT NULL
);

-- Registro de CADA expulsión/baneo con su autor. Es lo que permite
-- detectar un "kick all" (muchas bajas del mismo autor en pocos
-- segundos) y, después, saber a quién hay que reinvitar.
CREATE TABLE IF NOT EXISTS raid_removals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      INTEGER NOT NULL,
    actor_id      INTEGER NOT NULL,
    actor_name    TEXT,
    victim_id     INTEGER NOT NULL,
    victim_name   TEXT,
    victim_user   TEXT,
    removed_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raid_removals_group ON raid_removals (group_id, removed_at);

-- Sistema de votaciones (handlers/votaciones.py). status: draft | active | closed.
-- duration_secs = 0 significa "solo cierre manual".
CREATE TABLE IF NOT EXISTS votaciones (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id        INTEGER NOT NULL,
    title           TEXT NOT NULL,
    duration_secs   INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'draft',
    created_by      INTEGER NOT NULL,
    created_at      INTEGER NOT NULL,
    launched_at     INTEGER,
    closes_at       INTEGER,
    closed_at       INTEGER,
    closed_by       INTEGER,
    close_reason    TEXT,
    group_message_id INTEGER,
    results_sent_to INTEGER,
    photo_file_id   TEXT,
    max_choices     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_votaciones_group ON votaciones (group_id, status);

CREATE TABLE IF NOT EXISTS votacion_candidates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    votacion_id   INTEGER NOT NULL,
    username      TEXT NOT NULL,
    position      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (votacion_id, username)
);

-- La PRIMARY KEY (votacion_id, voter_id) es la garantía final de que una
-- persona no puede votar dos veces en la misma votación.
CREATE TABLE IF NOT EXISTS votacion_votes (
    votacion_id   INTEGER NOT NULL,
    voter_id      INTEGER NOT NULL,
    candidate_id  INTEGER NOT NULL,
    voted_at      INTEGER NOT NULL,
    PRIMARY KEY (votacion_id, voter_id)
);

-- Votación abierta: no hay candidatos predefinidos. Cada persona manda uno
-- (o hasta max_choices) @usuario y el bot suma cuántas veces salió cada uno.
-- La PRIMARY KEY de ballots (una papeleta por persona y votación) es la
-- garantía final contra el voto doble.
CREATE TABLE IF NOT EXISTS votacion_ballots (
    votacion_id   INTEGER NOT NULL,
    voter_id      INTEGER NOT NULL,
    voted_at      INTEGER NOT NULL,
    PRIMARY KEY (votacion_id, voter_id)
);
CREATE TABLE IF NOT EXISTS votacion_choices (
    votacion_id   INTEGER NOT NULL,
    voter_id      INTEGER NOT NULL,
    username      TEXT NOT NULL,   -- clave normalizada (minúsculas, sin acentos ni @)
    label         TEXT,            -- texto tal como lo escribió la persona
    PRIMARY KEY (votacion_id, voter_id, username)
);
CREATE INDEX IF NOT EXISTS idx_votacion_choices ON votacion_choices (votacion_id, username);

-- CEO Cleaner (limpieza automática de grupos, ver handlers/auto_cleaner.py y ceo_cleaner/)
CREATE TABLE IF NOT EXISTS cleaner_config (
    group_id          INTEGER PRIMARY KEY,
    enabled           INTEGER NOT NULL DEFAULT 0,
    start_hour        INTEGER NOT NULL DEFAULT 3,
    start_minute      INTEGER NOT NULL DEFAULT 0,
    interval_minutes  INTEGER NOT NULL DEFAULT 1440,
    timezone          TEXT NOT NULL DEFAULT 'America/Managua',
    next_run_at       INTEGER,          -- epoch UTC de la próxima limpieza
    last_run_at       INTEGER,
    last_status       TEXT,
    last_cleaned_id   INTEGER,          -- último message_id ya limpiado
    updated_by        INTEGER,
    updated_at        INTEGER NOT NULL
);
-- Primer message_id visto por hora en cada grupo (solo punto de partida de la primera limpieza).
CREATE TABLE IF NOT EXISTS cleaner_marks (
    chat_id        INTEGER NOT NULL,
    bucket         INTEGER NOT NULL,
    min_message_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, bucket)
);
-- Cola CEO -> CEO Cleaner; también sirve de registro de ejecuciones y errores.
CREATE TABLE IF NOT EXISTS cleaner_jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed | cancelled
    nonce         TEXT NOT NULL,
    signature     TEXT NOT NULL,
    requested_at  INTEGER NOT NULL,
    started_at    INTEGER,
    finished_at   INTEGER,
    error         TEXT
);
-- Una sola limpieza activa por grupo.
CREATE UNIQUE INDEX IF NOT EXISTS idx_cleaner_jobs_active
    ON cleaner_jobs (group_id) WHERE status IN ('pending', 'running');
CREATE INDEX IF NOT EXISTS idx_cleaner_jobs_status ON cleaner_jobs (status, requested_at);

-- ===== Estadísticas del panel (fase 1) =====
-- Mensajes por grupo y por hora (UTC). SOLO contadores, nunca el contenido.
-- Permite sumar por 6 h / 12 h / día / semana / mes / año. Cuenta desde que
-- se activó este registro (no se puede reconstruir el pasado).
CREATE TABLE IF NOT EXISTS activity_hourly (
    chat_id   INTEGER NOT NULL,
    hour_ts   INTEGER NOT NULL,      -- inicio de la hora, epoch UTC
    messages  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, hour_ts)
) WITHOUT ROWID;

-- Estado ACTUAL de baneados/silenciados por grupo. Telegram no deja que un bot
-- liste estos usuarios, así que se mantiene a partir de los eventos chat_member.
-- Al desbanear / quitar el silencio, la fila se borra (el historial queda en
-- member_events y mod_logs).
CREATE TABLE IF NOT EXISTS member_state (
    group_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    status      TEXT NOT NULL,       -- 'banned' | 'muted'
    until_ts    INTEGER,             -- NULL = permanente
    actor_id    INTEGER,
    actor_name  TEXT,
    actor_is_bot INTEGER NOT NULL DEFAULT 0,
    target_name TEXT,
    target_username TEXT,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_member_state_group ON member_state (group_id, status);

-- Acciones de moderación hechas por un ADMIN HUMANO con las opciones nativas
-- de Telegram (lo hecho con comandos del bot ya queda en mod_logs). Telegram
-- no tiene "motivo" para estas acciones.
CREATE TABLE IF NOT EXISTS member_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id    INTEGER NOT NULL,
    group_name  TEXT,
    action      TEXT NOT NULL,       -- ban | unban | mute | unmute | kick
    actor_id    INTEGER NOT NULL,
    actor_name  TEXT,
    target_id   INTEGER NOT NULL,
    target_name TEXT,
    until_ts    INTEGER,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_member_events_group ON member_events (group_id, created_at);
CREATE INDEX IF NOT EXISTS idx_member_events_target ON member_events (group_id, target_id);
CREATE INDEX IF NOT EXISTS idx_member_events_actor ON member_events (group_id, actor_id);

-- Stickers sociales de CEO: cada publicación conserva su sticker y sus votos.
CREATE TABLE IF NOT EXISTS quote_stickers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    author_id INTEGER,
    author_name TEXT NOT NULL,
    source_message_id INTEGER,
    created_at INTEGER NOT NULL,
    likes INTEGER NOT NULL DEFAULT 0,
    dislikes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_quote_stickers_popular ON quote_stickers(group_id, likes DESC, created_at DESC);
CREATE TABLE IF NOT EXISTS quote_sticker_votes (
    sticker_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    vote INTEGER NOT NULL CHECK(vote IN (-1, 1)),
    created_at INTEGER NOT NULL,
    PRIMARY KEY(sticker_id, user_id),
    FOREIGN KEY(sticker_id) REFERENCES quote_stickers(id) ON DELETE CASCADE
);
"""

# Columnas que se añadieron después de la primera versión del esquema.
# Se agregan en caliente con ALTER TABLE para no romper bases de datos
# ya existentes que fueron creadas antes de que estas columnas existieran.
_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    # --- Stickers sociales: quién citó y quiénes aparecen en el diálogo (Mini App) ---
    "quote_stickers": [
        ("quoted_by_id", "INTEGER"),
        ("quoted_by_name", "TEXT"),
        ("participants", "TEXT"),
    ],
    # --- Publicidad por suscripción (ads_store.py): el motor recurrente se reutiliza,
    # solo se enlaza cada fila con su dueño/suscripción/campaña/vencimiento. ---
    "recurring_messages": [
        ("owner_user_id", "INTEGER"),
        ("subscription_id", "INTEGER"),
        ("campaign_id", "INTEGER"),
        ("expires_at", "INTEGER"),
        ("ad_status", "TEXT"),
        ("last_sent_at", "INTEGER"),
    ],
    "votacion_choices": [
        ("label", "TEXT"),
    ],
    "votaciones": [
        ("photo_file_id", "TEXT"),
        ("max_choices", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "group_settings": [
        ("afk_enabled", "INTEGER NOT NULL DEFAULT 1"),
        ("delete_join", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_leave", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_call", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_pin", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_commands", "INTEGER NOT NULL DEFAULT 0"),
        ("filter_punishment", "TEXT NOT NULL DEFAULT 'none'"),
        ("filter_mute_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("filter_delete", "INTEGER NOT NULL DEFAULT 1"),
        ("warn_limit", "INTEGER NOT NULL DEFAULT 3"),
        ("warn_action", "TEXT NOT NULL DEFAULT 'mute'"),
        ("warn_mute_seconds", "INTEGER NOT NULL DEFAULT 3600"),
        # A dónde se manda el mensaje de bienvenida: 'group' | 'private' | 'both'.
        ("welcome_send_to", "TEXT NOT NULL DEFAULT 'group'"),
        # Imagen/adjunto y botones opcionales para el mensaje de bienvenida.
        # welcome_content_type: 'text' | 'photo' | 'video' | 'animation' | 'document'.
        ("welcome_content_type", "TEXT NOT NULL DEFAULT 'text'"),
        ("welcome_file_id", "TEXT"),
        ("welcome_buttons", "TEXT NOT NULL DEFAULT '[]'"),
        # --- Captcha de edad ---
        ("captcha_enabled", "INTEGER NOT NULL DEFAULT 0"),
        # Qué se hace con quien no cumple la edad permitida: 'mute' (se
        # queda silenciado permanentemente) o 'ban' (se lo expulsa).
        ("captcha_action", "TEXT NOT NULL DEFAULT 'mute'"),
        ("captcha_min_age", "INTEGER NOT NULL DEFAULT 18"),
        # 0 = sin límite superior.
        ("captcha_max_age", "INTEGER NOT NULL DEFAULT 0"),
        # Canal de registros del captcha (opcional). Se completa reenviando
        # un mensaje del canal al bot desde el menú de configuración.
        ("captcha_log_chat_id", "INTEGER"),
        ("captcha_log_title", "TEXT"),
        # --- Moderación extrema de usuarios (revisión al aceptar solicitudes) ---
        ("xmod_enabled", "INTEGER NOT NULL DEFAULT 0"),
        ("xmod_punishment", "TEXT NOT NULL DEFAULT 'ban'"),   # ban | mute
        ("xmod_mute_seconds", "INTEGER NOT NULL DEFAULT 0"),  # 0 = mute permanente
        ("xmod_check_name", "INTEGER NOT NULL DEFAULT 1"),
        ("xmod_check_bio", "INTEGER NOT NULL DEFAULT 1"),
        ("xmod_check_photo", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "known_groups": [
        # Grupo "activado" por el propietario mediante /activar. Mientras
        # esté en 0, el bot no responde a ningún comando en ese grupo.
        ("activated", "INTEGER NOT NULL DEFAULT 0"),
        # --- Bloqueo por canal (/canal, ver handlers/channel_lock.py) ---
        # Mientras channel_locked esté en 1, el bot no responde a NADA en
        # ese grupo (excepto al propietario del bot) hasta que el dueño
        # del grupo confirme que se unió al canal de anuncios.
        ("channel_locked", "INTEGER NOT NULL DEFAULT 0"),
        # ID del dueño del grupo detectado al momento de bloquearlo (para
        # verificar su membresía al canal y para saber quién puede tocar
        # el botón "Ya me uní").
        ("channel_owner_id", "INTEGER"),
        # message_id del aviso mandado en el grupo, para poder editarlo
        # cuando se confirme la membresía.
        ("channel_notice_msg_id", "INTEGER"),
    ],
    "users": [
        # 1 = le podemos mandar mensajes privados a este usuario (ya sea
        # porque nos escribió /start, o porque una bienvenida/broadcast le
        # llegó con éxito). Telegram prohíbe que un bot le escriba primero
        # a alguien que nunca abrió un chat con él, así que esta bandera es
        # la única forma confiable de saber a quién sí se le puede escribir.
        ("dm_ok", "INTEGER NOT NULL DEFAULT 0"),
        # Fecha de nacimiento (solo día y mes) para calcular el signo del
        # /horoscopo. NULL hasta que el usuario la indique la primera vez.
        ("birth_day", "INTEGER"),
        ("birth_month", "INTEGER"),
        # Publicidad por suscripción (ads_store.py)
        ("ads_registered_at", "INTEGER"),
        ("ads_suspended", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "broadcast_queue": [
        # A quién se manda el anuncio: 'groups' (todos los grupos),
        # 'users' (privado, solo a quien nos pueda escribir) o
        # 'specific' (solo a los grupos elegidos en target_group_ids).
        ("target", "TEXT NOT NULL DEFAULT 'groups'"),
        # JSON con la lista de group_id elegidos, solo se usa cuando
        # target = 'specific'.
        ("target_group_ids", "TEXT NOT NULL DEFAULT '[]'"),
        # 1 = fijar el mensaje apenas se manda en cada grupo/chat.
        ("pin_enabled", "INTEGER NOT NULL DEFAULT 0"),
        # 1 = fijar SIN notificar (silencioso); 0 = fijar notificando.
        ("pin_silent", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "join_requests": [
        # 1 = ya le mandamos la bienvenida privada apenas mandó la
        # solicitud (para no repetírsela cuando entra de verdad).
        ("welcomed", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "activity_stats": [
        # --- Racha de actividad (días seguidos escribiendo en el grupo) ---
        # streak_days: cuántos días seguidos lleva escribiendo al menos un
        # mensaje por día. streak_last_day: último día ('YYYY-MM-DD') que
        # ya se le contó, para no sumarle la racha dos veces el mismo día
        # aunque mande mil mensajes (ver utils/activity_stats.py).
        ("streak_days", "INTEGER NOT NULL DEFAULT 0"),
        ("streak_last_day", "TEXT"),
    ],
    "captcha_state": [
        # message_id del aviso público que se manda en el GRUPO cuando no
        # se le pudo mandar el DM (ver captcha_gatekeeper). Se guarda para
        # poder borrarlo apenas se resuelva la verificación (aprobada o
        # rechazada) y así no se acumulen menciones viejas en el chat.
        ("notice_message_id", "INTEGER"),
    ],
}


@dataclass(slots=True)
class AfkRecord:
    user_id: int
    first_name: str
    username: Optional[str]
    group_id: Optional[int]
    group_name: Optional[str]
    reason: Optional[str]
    since: int


DEFAULT_WELCOME_TEXT = "👋 ¡Bienvenido/a {mention} a *{group}*! Nos alegra tenerte aquí."
DEFAULT_GOODBYE_TEXT = "👋 {name} ha salido del grupo. ¡Hasta pronto!"
DEFAULT_RULES_TEXT = "Aún no se han configurado reglas para este grupo."


@dataclass(slots=True)
class GroupSettings:
    group_id: int
    welcome_enabled: bool = True
    welcome_text: str = DEFAULT_WELCOME_TEXT
    goodbye_enabled: bool = True
    goodbye_text: str = DEFAULT_GOODBYE_TEXT
    rules_text: str = DEFAULT_RULES_TEXT
    clean_welcome: bool = True
    afk_enabled: bool = True
    delete_join: bool = False
    delete_leave: bool = False
    delete_call: bool = False
    delete_pin: bool = False
    delete_commands: bool = False
    filter_punishment: str = "none"     # none | mute | ban
    filter_mute_seconds: int = 0        # 0 = mute permanente
    filter_delete: bool = True
    warn_limit: int = 3                 # cantidad de advertencias antes de castigar
    warn_action: str = "mute"           # mute | kick | ban
    warn_mute_seconds: int = 3600       # 0 = mute permanente (solo si warn_action == mute)
    welcome_send_to: str = "group"      # group | private | both
    welcome_content_type: str = "text"  # text | photo | video | animation | document
    welcome_file_id: Optional[str] = None
    welcome_buttons: str = "[]"
    captcha_enabled: bool = False
    captcha_action: str = "mute"        # mute | ban
    captcha_min_age: int = 18
    captcha_max_age: int = 0            # 0 = sin límite superior
    captcha_log_chat_id: Optional[int] = None
    captcha_log_title: Optional[str] = None
    xmod_enabled: bool = False
    xmod_punishment: str = "ban"        # ban | mute
    xmod_mute_seconds: int = 0          # 0 = mute permanente
    xmod_check_name: bool = True
    xmod_check_bio: bool = True
    xmod_check_photo: bool = False


@dataclass(slots=True)
class CaptchaState:
    group_id: int
    user_id: int
    status: str  # pending | passed | rejected
    user_name: Optional[str]
    username: Optional[str]
    group_title: Optional[str]
    age: Optional[int]
    created_at: int
    resolved_at: Optional[int]
    notice_message_id: Optional[int] = None


def _row_to_captcha_state(row: aiosqlite.Row) -> CaptchaState:
    return CaptchaState(
        group_id=row["group_id"], user_id=row["user_id"], status=row["status"],
        user_name=row["user_name"], username=row["username"], group_title=row["group_title"],
        age=row["age"], created_at=row["created_at"], resolved_at=row["resolved_at"],
        notice_message_id=row["notice_message_id"],
    )


@dataclass(slots=True)
class RecurringMessage:
    id: int
    group_id: int
    content_type: str
    text: Optional[str]
    entities: str
    file_id: Optional[str]
    buttons: str
    interval_seconds: int
    pin: bool
    delete_previous: bool
    enabled: bool
    last_message_id: Optional[int]
    created_by: int
    created_at: int
    # Publicidad por suscripción (None en los recurrentes normales de moderación)
    owner_user_id: Optional[int] = None
    subscription_id: Optional[int] = None
    campaign_id: Optional[int] = None
    expires_at: Optional[int] = None
    ad_status: Optional[str] = None
    last_sent_at: Optional[int] = None


@dataclass(slots=True)
class ActivityEntry:
    user_id: int
    username: Optional[str]
    first_name: str
    last_name: Optional[str]
    total_messages: int
    today_messages: int
    week_messages: int
    last_message_date: int

    @property
    def display_name(self) -> str:
        if self.last_name:
            return f"{self.first_name} {self.last_name}"
        return self.first_name


@dataclass(slots=True)
class EconomyProfile:
    """Perfil económico de un usuario DENTRO de un grupo puntual (las
    monedas no se comparten entre grupos distintos, igual que warnings o
    freed_users). Si el usuario nunca tuvo actividad económica en ese
    grupo, get_economy() devuelve un perfil "vacío" con estos mismos
    valores por defecto, sin necesidad de crear la fila hasta que haga
    falta escribir algo de verdad."""
    group_id: int
    user_id: int
    balance: int = 0
    bank: int = 0
    xp: int = 0
    job: Optional[str] = None
    last_daily: int = 0
    daily_streak: int = 0
    shield_until: int = 0

    @property
    def level(self) -> int:
        # 100 XP por nivel, nivel 1 desde 0 XP.
        return 1 + self.xp // 100

    @property
    def xp_into_level(self) -> int:
        return self.xp % 100


def _row_to_economy_profile(row: aiosqlite.Row) -> EconomyProfile:
    return EconomyProfile(
        group_id=row["group_id"], user_id=row["user_id"], balance=row["balance"],
        bank=row["bank"], xp=row["xp"], job=row["job"], last_daily=row["last_daily"],
        daily_streak=row["daily_streak"], shield_until=row["shield_until"],
    )


def _row_to_activity_entry(row: aiosqlite.Row) -> ActivityEntry:
    return ActivityEntry(
        user_id=row["user_id"], username=row["username"], first_name=row["first_name"],
        last_name=row["last_name"], total_messages=row["total_messages"],
        today_messages=row["today_messages"], week_messages=row["week_messages"],
        last_message_date=row["last_message_date"],
    )


@dataclass(slots=True)
class BroadcastMessage:
    id: int
    content_type: str
    text: Optional[str]
    entities: str
    file_id: Optional[str]
    buttons: str
    status: str
    created_by: Optional[int]
    created_at: int
    sent_at: Optional[int]
    sent_count: int
    failed_count: int
    target: str = "groups"  # groups | users | specific
    target_group_ids: str = "[]"
    pin_enabled: bool = False
    pin_silent: bool = True


def _row_to_broadcast(row: aiosqlite.Row) -> BroadcastMessage:
    keys = row.keys()
    return BroadcastMessage(
        id=row["id"], content_type=row["content_type"], text=row["text"],
        entities=row["entities"], file_id=row["file_id"], buttons=row["buttons"],
        status=row["status"], created_by=row["created_by"], created_at=row["created_at"],
        sent_at=row["sent_at"], sent_count=row["sent_count"], failed_count=row["failed_count"],
        target=(row["target"] if "target" in keys and row["target"] else "groups"),
        target_group_ids=(row["target_group_ids"] if "target_group_ids" in keys and row["target_group_ids"] else "[]"),
        pin_enabled=bool(row["pin_enabled"]) if "pin_enabled" in keys and row["pin_enabled"] is not None else False,
        pin_silent=bool(row["pin_silent"]) if "pin_silent" in keys and row["pin_silent"] is not None else True,
    )


@dataclass(slots=True)
class SecretMessage:
    id: int
    inline_message_id: Optional[str]
    author_id: int
    author_name: str
    author_username: Optional[str]
    targets: list[str]
    text: Optional[str]
    self_destruct: bool
    created_at: int
    read_at: Optional[int]
    read_by_id: Optional[int]
    read_by_name: Optional[str]

    @property
    def is_read(self) -> bool:
        return self.read_at is not None

    @property
    def is_destroyed(self) -> bool:
        return self.self_destruct and self.is_read


def _row_to_secret_message(row: aiosqlite.Row) -> SecretMessage:
    raw_targets = row["targets"] or ""
    targets = [t for t in raw_targets.split(",") if t]
    return SecretMessage(
        id=row["id"], inline_message_id=row["inline_message_id"],
        author_id=row["author_id"], author_name=row["author_name"],
        author_username=row["author_username"], targets=targets, text=row["text"],
        self_destruct=bool(row["self_destruct"]), created_at=row["created_at"],
        read_at=row["read_at"], read_by_id=row["read_by_id"], read_by_name=row["read_by_name"],
    )


@dataclass(slots=True)
class Report:
    id: int
    group_id: int
    group_title: Optional[str]
    reporter_id: int
    reporter_name: str
    reported_id: Optional[int]
    reported_name: Optional[str]
    message_id: Optional[int]
    message_link: Optional[str]
    reason: Optional[str]
    source: str
    status: str
    created_at: int
    resolved_by: Optional[int]
    resolved_at: Optional[int]


def _row_to_report(row: aiosqlite.Row) -> Report:
    return Report(
        id=row["id"], group_id=row["group_id"], group_title=row["group_title"],
        reporter_id=row["reporter_id"], reporter_name=row["reporter_name"],
        reported_id=row["reported_id"], reported_name=row["reported_name"],
        message_id=row["message_id"], message_link=row["message_link"],
        reason=row["reason"], source=row["source"], status=row["status"],
        created_at=row["created_at"], resolved_by=row["resolved_by"], resolved_at=row["resolved_at"],
    )


@dataclass(slots=True)
class CleanerConfig:
    group_id: int
    enabled: bool = False
    start_hour: int = 3
    start_minute: int = 0
    interval_minutes: int = 1440
    timezone: str = "America/Managua"
    next_run_at: Optional[int] = None
    last_run_at: Optional[int] = None
    last_status: Optional[str] = None
    last_cleaned_id: Optional[int] = None
    updated_by: Optional[int] = None


@dataclass(slots=True)
class CleanerJob:
    id: int
    group_id: int
    nonce: str
    signature: str
    requested_at: int


def _row_to_cleaner_config(row) -> CleanerConfig:
    return CleanerConfig(
        group_id=row["group_id"], enabled=bool(row["enabled"]),
        start_hour=row["start_hour"], start_minute=row["start_minute"],
        interval_minutes=row["interval_minutes"], timezone=row["timezone"] or "America/Managua",
        next_run_at=row["next_run_at"], last_run_at=row["last_run_at"],
        last_status=row["last_status"], last_cleaned_id=row["last_cleaned_id"],
        updated_by=row["updated_by"],
    )


class Database:
    """Wrapper asíncrono sobre aiosqlite con métodos de dominio para el bot."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        await self._run_migrations()
        logger.info("Base de datos inicializada en %s", self._path)

    async def _run_migrations(self) -> None:
        """Añade columnas nuevas a tablas creadas por versiones anteriores del bot."""
        for table, columns in _MIGRATIONS.items():
            cursor = await self.conn.execute(f"PRAGMA table_info({table})")
            existing = {row["name"] for row in await cursor.fetchall()}
            for column, ddl in columns:
                if column not in existing:
                    await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                    logger.info("Migración: añadida columna %s.%s", table, column)
        await self._dedupe_known_groups()
        await self._backfill_missing_group_titles()
        await self.conn.commit()
        await self.purge_old_activity_hourly()

    async def _backfill_missing_group_titles(self) -> None:
        """Si known_groups.title quedó en NULL (el grupo se registró antes
        de que existiera esta lógica, o el bot ya no puede consultarlo en
        vivo porque lo sacaron de ahí), tratamos de recuperar el nombre
        real desde otras tablas donde SÍ quedó guardado en su momento:
        el registro de moderación, los reportes, y las verificaciones de
        captcha. Así, aunque el bot ya no tenga acceso al grupo, /grupos
        puede mostrar el nombre en vez de solo el ID."""
        await self.conn.execute(
            """
            UPDATE known_groups
            SET title = (
                SELECT group_name FROM mod_logs
                WHERE mod_logs.group_id = known_groups.group_id AND group_name IS NOT NULL AND group_name != ''
                ORDER BY created_at DESC LIMIT 1
            )
            WHERE title IS NULL AND EXISTS (
                SELECT 1 FROM mod_logs
                WHERE mod_logs.group_id = known_groups.group_id AND group_name IS NOT NULL AND group_name != ''
            )
            """
        )
        await self.conn.execute(
            """
            UPDATE known_groups
            SET title = (
                SELECT group_title FROM reports
                WHERE reports.group_id = known_groups.group_id AND group_title IS NOT NULL AND group_title != ''
                ORDER BY created_at DESC LIMIT 1
            )
            WHERE title IS NULL AND EXISTS (
                SELECT 1 FROM reports
                WHERE reports.group_id = known_groups.group_id AND group_title IS NOT NULL AND group_title != ''
            )
            """
        )
        await self.conn.execute(
            """
            UPDATE known_groups
            SET title = (
                SELECT group_title FROM captcha_state
                WHERE captcha_state.group_id = known_groups.group_id AND group_title IS NOT NULL AND group_title != ''
                ORDER BY created_at DESC LIMIT 1
            )
            WHERE title IS NULL AND EXISTS (
                SELECT 1 FROM captcha_state
                WHERE captcha_state.group_id = known_groups.group_id AND group_title IS NOT NULL AND group_title != ''
            )
            """
        )

    async def _dedupe_known_groups(self) -> None:
        """group_id ya es PRIMARY KEY en known_groups, así que no debería
        poder haber filas duplicadas por diseño. Esto es una limpieza
        defensiva por si la base viene de una versión muy vieja o de una
        edición manual: si por algún motivo quedaron dos filas para el
        mismo group_id, nos quedamos con la más reciente (updated_at) y
        borramos el resto."""
        await self.conn.execute(
            """
            DELETE FROM known_groups
            WHERE rowid NOT IN (
                SELECT MAX(rowid) FROM known_groups GROUP BY group_id
            )
            """
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            logger.info("Conexión a base de datos cerrada.")

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("La base de datos no ha sido inicializada. Llama a connect() primero.")
        return self._conn

    # ------------------------------------------------------------------ #
    # Usuarios (cache para resolver @username -> user_id)
    # ------------------------------------------------------------------ #
    async def upsert_user(self, user_id: int, username: Optional[str], first_name: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO users (user_id, username, first_name, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                updated_at = excluded.updated_at
            """,
            (user_id, username.lower() if username else None, first_name, int(time.time())),
        )
        await self.conn.commit()

    async def get_user_id_by_username(self, username: str) -> Optional[int]:
        username = username.lstrip("@").lower()
        cursor = await self.conn.execute(
            "SELECT user_id FROM users WHERE username = ?", (username,)
        )
        row = await cursor.fetchone()
        return int(row["user_id"]) if row else None

    async def set_user_birthdate(self, user_id: int, day: int, month: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO users (user_id, birth_day, birth_month, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                birth_day = excluded.birth_day,
                birth_month = excluded.birth_month,
                updated_at = excluded.updated_at
            """,
            (user_id, day, month, int(time.time())),
        )
        await self.conn.commit()

    async def get_user_birthdate(self, user_id: int) -> Optional[tuple[int, int]]:
        cursor = await self.conn.execute(
            "SELECT birth_day, birth_month FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if row is None or row["birth_day"] is None or row["birth_month"] is None:
            return None
        return int(row["birth_day"]), int(row["birth_month"])

    async def set_dm_ok(self, user_id: int, ok: bool) -> None:
        """Marca si le podemos escribir por privado a este usuario o no.
        Se pone en True cuando nos manda /start o cuando le llega bien un
        mensaje privado (bienvenida, broadcast); se pone en False en cuanto
        un envío falla porque nos bloqueó o nunca abrió chat con nosotros."""
        await self.conn.execute(
            """
            INSERT INTO users (user_id, dm_ok, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET dm_ok = excluded.dm_ok, updated_at = excluded.updated_at
            """,
            (user_id, 1 if ok else 0, int(time.time())),
        )
        await self.conn.commit()

    async def get_dm_ok_users(self) -> list[tuple[int, str, Optional[str]]]:
        """Usuarios a los que sí se les puede escribir por privado: (user_id, first_name, username)."""
        cursor = await self.conn.execute(
            "SELECT user_id, first_name, username FROM users WHERE dm_ok = 1"
        )
        rows = await cursor.fetchall()
        return [(row["user_id"], row["first_name"] or "", row["username"]) for row in rows]

    async def count_dm_ok_users(self) -> int:
        cursor = await self.conn.execute("SELECT COUNT(*) AS c FROM users WHERE dm_ok = 1")
        row = await cursor.fetchone()
        return int(row["c"]) if row else 0

    async def get_user_display_name(self, user_id: int) -> Optional[str]:
        cursor = await self.conn.execute(
            "SELECT first_name FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return row["first_name"] if row else None

    # ------------------------------------------------------------------ #
    # Administradores otorgados por el bot
    # ------------------------------------------------------------------ #
    async def add_bot_admin(self, group_id: int, user_id: int, granted_by: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO bot_admins (group_id, user_id, granted_by, granted_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                granted_by = excluded.granted_by,
                granted_at = excluded.granted_at
            """,
            (group_id, user_id, granted_by, int(time.time())),
        )
        await self.conn.commit()

    async def remove_bot_admin(self, group_id: int, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM bot_admins WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        await self.conn.commit()

    async def is_bot_granted_admin(self, group_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM bot_admins WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        return (await cursor.fetchone()) is not None

    # ------------------------------------------------------------------ #
    # Logs de moderación
    # ------------------------------------------------------------------ #
    async def add_log(
        self,
        command: str,
        executor_id: int,
        executor_name: str,
        target_id: Optional[int],
        target_name: Optional[str],
        group_id: int,
        group_name: Optional[str],
        reason: Optional[str],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO mod_logs
                (command, executor_id, executor_name, target_id, target_name,
                 group_id, group_name, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                command,
                executor_id,
                executor_name,
                target_id,
                target_name,
                group_id,
                group_name,
                reason,
                int(time.time()),
            ),
        )
        await self.conn.commit()
        logger.info(
            "CMD=%s executor=%s(%s) target=%s(%s) group=%s(%s) reason=%s",
            command, executor_name, executor_id, target_name, target_id,
            group_name, group_id, reason,
        )

    # ------------------------------------------------------------------ #
    # AFK / BRB
    # ------------------------------------------------------------------ #
    async def set_afk(
        self,
        user_id: int,
        first_name: str,
        username: Optional[str],
        group_id: Optional[int],
        group_name: Optional[str],
        reason: Optional[str],
    ) -> AfkRecord:
        since = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO afk (user_id, first_name, username, group_id, group_name, reason, since)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                first_name = excluded.first_name,
                username = excluded.username,
                group_id = excluded.group_id,
                group_name = excluded.group_name,
                reason = excluded.reason,
                since = excluded.since
            """,
            (user_id, first_name, username, group_id, group_name, reason, since),
        )
        await self.conn.commit()
        return AfkRecord(user_id, first_name, username, group_id, group_name, reason, since)

    async def remove_afk(self, user_id: int) -> None:
        await self.conn.execute("DELETE FROM afk WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    async def add_brb_time(self, group_id: int, user_id: int, seconds: int) -> None:
        """Suma (nunca reemplaza) una ausencia BRB finalizada al acumulado del usuario en el grupo."""
        await self.conn.execute(
            """
            INSERT INTO brb_stats (group_id, user_id, total_seconds, brb_count, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                total_seconds = total_seconds + excluded.total_seconds,
                brb_count = brb_count + 1,
                updated_at = excluded.updated_at
            """,
            (group_id, user_id, int(seconds), int(time.time())),
        )
        await self.conn.execute(
            """
            INSERT INTO brb_weekly_stats (group_id, user_id, total_seconds, brb_count, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                total_seconds = total_seconds + excluded.total_seconds,
                brb_count = brb_count + 1,
                updated_at = excluded.updated_at
            """,
            (group_id, user_id, int(seconds), int(time.time())),
        )
        await self.conn.commit()

    async def get_brb_top(self, group_id: int, limit: int = 10) -> list[tuple[int, Optional[str], Optional[str], int]]:
        """(user_id, username, first_name, total_seconds) de mayor a menor acumulado."""
        cursor = await self.conn.execute(
            """
            SELECT b.user_id, u.username, u.first_name, b.total_seconds
            FROM brb_stats b LEFT JOIN users u ON u.user_id = b.user_id
            WHERE b.group_id = ? AND b.total_seconds > 0
            ORDER BY b.total_seconds DESC, b.user_id ASC LIMIT ?
            """,
            (group_id, limit),
        )
        return [(r["user_id"], r["username"], r["first_name"], r["total_seconds"]) for r in await cursor.fetchall()]

    async def get_brb_top_global(self, limit: int = 10) -> list[tuple[int, Optional[str], Optional[str], int]]:
        """BRB global: suma de todos los grupos registrados, por ID de Telegram."""
        cursor = await self.conn.execute(
            """
            SELECT b.user_id, u.username, u.first_name, SUM(b.total_seconds) AS secs
            FROM brb_stats b LEFT JOIN users u ON u.user_id = b.user_id
            WHERE b.group_id IN (SELECT group_id FROM known_groups)
            GROUP BY b.user_id HAVING secs > 0
            ORDER BY secs DESC, b.user_id ASC LIMIT ?
            """,
            (limit,),
        )
        return [(r["user_id"], r["username"], r["first_name"], r["secs"]) for r in await cursor.fetchall()]

    async def get_brb_totals_global(self, user_ids: list[int]) -> dict[int, int]:
        if not user_ids:
            return {}
        marks = ",".join("?" * len(user_ids))
        cursor = await self.conn.execute(
            f"SELECT user_id, SUM(total_seconds) AS s FROM brb_stats WHERE group_id IN "
            f"(SELECT group_id FROM known_groups) AND user_id IN ({marks}) GROUP BY user_id",
            tuple(user_ids),
        )
        return {r["user_id"]: r["s"] for r in await cursor.fetchall()}

    async def get_brb_weekly_top(self, group_id: int, limit: int = 10) -> list[tuple[int, Optional[str], Optional[str], int]]:
        cursor = await self.conn.execute(
            """
            SELECT b.user_id, u.username, u.first_name, b.total_seconds
            FROM brb_weekly_stats b LEFT JOIN users u ON u.user_id = b.user_id
            WHERE b.group_id = ? AND b.total_seconds > 0
            ORDER BY b.total_seconds DESC, b.user_id ASC LIMIT ?
            """,
            (group_id, limit),
        )
        return [(r["user_id"], r["username"], r["first_name"], r["total_seconds"]) for r in await cursor.fetchall()]

    async def get_brb_totals(self, group_id: int, user_ids: list[int]) -> dict[int, int]:
        if not user_ids:
            return {}
        marks = ",".join("?" * len(user_ids))
        cursor = await self.conn.execute(
            f"SELECT user_id, total_seconds FROM brb_stats WHERE group_id = ? AND user_id IN ({marks})",
            (group_id, *user_ids),
        )
        return {r["user_id"]: r["total_seconds"] for r in await cursor.fetchall()}

    async def get_all_afk(self) -> list[AfkRecord]:
        cursor = await self.conn.execute("SELECT * FROM afk")
        rows = await cursor.fetchall()
        return [
            AfkRecord(
                user_id=row["user_id"],
                first_name=row["first_name"],
                username=row["username"],
                group_id=row["group_id"],
                group_name=row["group_name"],
                reason=row["reason"],
                since=row["since"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # Bienvenida / Despedida / Reglamento
    # ------------------------------------------------------------------ #
    _SETTINGS_COLUMNS = {
        "welcome_enabled", "welcome_text", "goodbye_enabled",
        "goodbye_text", "rules_text", "clean_welcome", "afk_enabled",
        "delete_join", "delete_leave", "delete_call", "delete_pin", "delete_commands",
        "filter_punishment", "filter_mute_seconds", "filter_delete",
        "warn_limit", "warn_action", "warn_mute_seconds", "welcome_send_to",
        "welcome_content_type", "welcome_file_id", "welcome_buttons",
        "captcha_enabled", "captcha_action", "captcha_min_age", "captcha_max_age",
        "captcha_log_chat_id", "captcha_log_title",
        "xmod_enabled", "xmod_punishment", "xmod_mute_seconds",
        "xmod_check_name", "xmod_check_bio", "xmod_check_photo",
    }

    async def get_group_settings(self, group_id: int) -> GroupSettings:
        cursor = await self.conn.execute(
            "SELECT * FROM group_settings WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return GroupSettings(group_id=group_id)
        keys = row.keys()
        return GroupSettings(
            group_id=row["group_id"],
            welcome_enabled=bool(row["welcome_enabled"]),
            welcome_text=row["welcome_text"] or DEFAULT_WELCOME_TEXT,
            goodbye_enabled=bool(row["goodbye_enabled"]),
            goodbye_text=row["goodbye_text"] or DEFAULT_GOODBYE_TEXT,
            rules_text=row["rules_text"] or DEFAULT_RULES_TEXT,
            clean_welcome=bool(row["clean_welcome"]),
            afk_enabled=bool(row["afk_enabled"]) if row["afk_enabled"] is not None else True,
            delete_join=bool(row["delete_join"]) if "delete_join" in keys and row["delete_join"] is not None else False,
            delete_leave=bool(row["delete_leave"]) if "delete_leave" in keys and row["delete_leave"] is not None else False,
            delete_call=bool(row["delete_call"]) if "delete_call" in keys and row["delete_call"] is not None else False,
            delete_pin=bool(row["delete_pin"]) if "delete_pin" in keys and row["delete_pin"] is not None else False,
            delete_commands=bool(row["delete_commands"]) if "delete_commands" in keys and row["delete_commands"] is not None else False,
            filter_punishment=(row["filter_punishment"] if "filter_punishment" in keys and row["filter_punishment"] else "none"),
            filter_mute_seconds=(row["filter_mute_seconds"] if "filter_mute_seconds" in keys and row["filter_mute_seconds"] is not None else 0),
            filter_delete=bool(row["filter_delete"]) if "filter_delete" in keys and row["filter_delete"] is not None else True,
            warn_limit=(row["warn_limit"] if "warn_limit" in keys and row["warn_limit"] is not None else 3),
            warn_action=(row["warn_action"] if "warn_action" in keys and row["warn_action"] else "mute"),
            warn_mute_seconds=(row["warn_mute_seconds"] if "warn_mute_seconds" in keys and row["warn_mute_seconds"] is not None else 3600),
            welcome_send_to=(row["welcome_send_to"] if "welcome_send_to" in keys and row["welcome_send_to"] else "group"),
            welcome_content_type=(
                row["welcome_content_type"] if "welcome_content_type" in keys and row["welcome_content_type"] else "text"
            ),
            welcome_file_id=(row["welcome_file_id"] if "welcome_file_id" in keys else None),
            welcome_buttons=(row["welcome_buttons"] if "welcome_buttons" in keys and row["welcome_buttons"] else "[]"),
            captcha_enabled=bool(row["captcha_enabled"]) if "captcha_enabled" in keys and row["captcha_enabled"] is not None else False,
            captcha_action=(row["captcha_action"] if "captcha_action" in keys and row["captcha_action"] else "mute"),
            captcha_min_age=(row["captcha_min_age"] if "captcha_min_age" in keys and row["captcha_min_age"] is not None else 18),
            captcha_max_age=(row["captcha_max_age"] if "captcha_max_age" in keys and row["captcha_max_age"] is not None else 0),
            captcha_log_chat_id=(row["captcha_log_chat_id"] if "captcha_log_chat_id" in keys else None),
            captcha_log_title=(row["captcha_log_title"] if "captcha_log_title" in keys else None),
            xmod_enabled=bool(row["xmod_enabled"]) if "xmod_enabled" in keys and row["xmod_enabled"] is not None else False,
            xmod_punishment=(row["xmod_punishment"] if "xmod_punishment" in keys and row["xmod_punishment"] else "ban"),
            xmod_mute_seconds=(row["xmod_mute_seconds"] if "xmod_mute_seconds" in keys and row["xmod_mute_seconds"] is not None else 0),
            xmod_check_name=bool(row["xmod_check_name"]) if "xmod_check_name" in keys and row["xmod_check_name"] is not None else True,
            xmod_check_bio=bool(row["xmod_check_bio"]) if "xmod_check_bio" in keys and row["xmod_check_bio"] is not None else True,
            xmod_check_photo=bool(row["xmod_check_photo"]) if "xmod_check_photo" in keys and row["xmod_check_photo"] is not None else False,
        )

    async def set_group_setting(self, group_id: int, column: str, value) -> None:
        if column not in self._SETTINGS_COLUMNS:
            raise ValueError(f"Columna de configuración no permitida: {column}")

        # Aseguramos que exista una fila para el grupo antes de actualizar.
        await self.conn.execute(
            """
            INSERT INTO group_settings (group_id, updated_at)
            VALUES (?, ?)
            ON CONFLICT(group_id) DO NOTHING
            """,
            (group_id, int(time.time())),
        )
        await self.conn.execute(
            f"UPDATE group_settings SET {column} = ?, updated_at = ? WHERE group_id = ?",
            (value, int(time.time()), group_id),
        )
        await self.conn.commit()

    async def reset_group_setting(self, group_id: int, text_column: str) -> None:
        """Restablece un campo de texto (welcome_text/goodbye_text/rules_text) a NULL (usa el valor por defecto)."""
        await self.set_group_setting(group_id, text_column, None)

    # ------------------------------------------------------------------ #
    # Grupos conocidos (usado por el menú de botones para saber en qué
    # grupos está el bot y poder ofrecerlos desde el chat privado).
    # ------------------------------------------------------------------ #
    async def upsert_group(self, group_id: int, title: Optional[str]) -> None:
        await self.conn.execute(
            """
            INSERT INTO known_groups (group_id, title, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                title = excluded.title,
                updated_at = excluded.updated_at
            """,
            (group_id, title, int(time.time())),
        )
        await self.conn.commit()

    async def get_known_groups(self) -> list[tuple[int, str]]:
        cursor = await self.conn.execute("SELECT group_id, title FROM known_groups ORDER BY title")
        rows = await cursor.fetchall()
        return [(row["group_id"], row["title"] or str(row["group_id"])) for row in rows]

    async def remove_group(self, group_id: int) -> None:
        """Saca un grupo de known_groups (el bot ya no está ahí: lo sacaron,
        borraron el grupo, o migró a supergrupo y quedó un id viejo)."""
        await self.conn.execute("DELETE FROM known_groups WHERE group_id = ?", (group_id,))
        await self.conn.commit()

    async def get_group_title(self, group_id: int) -> Optional[str]:
        cursor = await self.conn.execute(
            "SELECT title FROM known_groups WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return row["title"] if row else None

    async def is_group_activated(self, group_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT activated FROM known_groups WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return bool(row["activated"]) if row else False

    async def set_group_activated(self, group_id: int, title: Optional[str], activated: bool) -> None:
        """Activa/desactiva el uso del bot en un grupo. Usa upsert por si el
        grupo aún no tenía fila en known_groups (por ejemplo, el owner activa
        el grupo antes de que cualquier otro handler lo haya registrado)."""
        await self.conn.execute(
            """
            INSERT INTO known_groups (group_id, title, activated, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                activated = excluded.activated,
                title = COALESCE(excluded.title, known_groups.title),
                updated_at = excluded.updated_at
            """,
            (group_id, title, int(activated), int(time.time())),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Bloqueo por canal (/canal, ver handlers/channel_lock.py)
    # ------------------------------------------------------------------ #
    async def is_channel_locked(self, group_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT channel_locked FROM known_groups WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return bool(row["channel_locked"]) if row else False

    async def get_channel_lock(self, group_id: int) -> tuple[bool, Optional[int], Optional[int]]:
        """Devuelve (locked, owner_id, notice_message_id) para ese grupo."""
        cursor = await self.conn.execute(
            "SELECT channel_locked, channel_owner_id, channel_notice_msg_id "
            "FROM known_groups WHERE group_id = ?",
            (group_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return False, None, None
        return bool(row["channel_locked"]), row["channel_owner_id"], row["channel_notice_msg_id"]

    async def lock_group_channel(
        self, group_id: int, title: Optional[str], owner_id: int, notice_message_id: int
    ) -> None:
        """Bloquea el grupo hasta que su dueño confirme que se unió al canal.
        Usa upsert por si el grupo aún no tenía fila en known_groups."""
        await self.conn.execute(
            """
            INSERT INTO known_groups
                (group_id, title, channel_locked, channel_owner_id, channel_notice_msg_id, updated_at)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                channel_locked = 1,
                channel_owner_id = excluded.channel_owner_id,
                channel_notice_msg_id = excluded.channel_notice_msg_id,
                title = COALESCE(excluded.title, known_groups.title),
                updated_at = excluded.updated_at
            """,
            (group_id, title, owner_id, notice_message_id, int(time.time())),
        )
        await self.conn.commit()

    async def unlock_group_channel(self, group_id: int) -> None:
        await self.conn.execute(
            """
            UPDATE known_groups
            SET channel_locked = 0, channel_owner_id = NULL, channel_notice_msg_id = NULL, updated_at = ?
            WHERE group_id = ?
            """,
            (int(time.time()), group_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Mensajes recurrentes
    # ------------------------------------------------------------------ #
    @staticmethod
    def _row_to_recurring(row: aiosqlite.Row) -> RecurringMessage:
        return RecurringMessage(
            id=row["id"],
            group_id=row["group_id"],
            content_type=row["content_type"],
            text=row["text"],
            entities=row["entities"] or "[]",
            file_id=row["file_id"],
            buttons=row["buttons"] or "[]",
            interval_seconds=row["interval_seconds"],
            pin=bool(row["pin"]),
            delete_previous=bool(row["delete_previous"]),
            enabled=bool(row["enabled"]),
            last_message_id=row["last_message_id"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            owner_user_id=row["owner_user_id"],
            subscription_id=row["subscription_id"],
            campaign_id=row["campaign_id"],
            expires_at=row["expires_at"],
            ad_status=row["ad_status"],
            last_sent_at=row["last_sent_at"],
        )

    async def add_recurring_message(
        self,
        group_id: int,
        content_type: str,
        text: Optional[str],
        entities: str,
        file_id: Optional[str],
        buttons: str,
        interval_seconds: int,
        pin: bool,
        delete_previous: bool,
        created_by: int,
    ) -> int:
        cursor = await self.conn.execute(
            """
            INSERT INTO recurring_messages
                (group_id, content_type, text, entities, file_id, buttons,
                 interval_seconds, pin, delete_previous, enabled, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                group_id, content_type, text, entities, file_id, buttons,
                interval_seconds, int(pin), int(delete_previous), created_by, int(time.time()),
            ),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_recurring_message(self, rec_id: int) -> Optional[RecurringMessage]:
        cursor = await self.conn.execute("SELECT * FROM recurring_messages WHERE id = ?", (rec_id,))
        row = await cursor.fetchone()
        return self._row_to_recurring(row) if row else None

    async def get_recurring_messages(self, group_id: int) -> list[RecurringMessage]:
        cursor = await self.conn.execute(
            "SELECT * FROM recurring_messages WHERE group_id = ? AND subscription_id IS NULL ORDER BY id",
            (group_id,),
        )
        rows = await cursor.fetchall()
        return [self._row_to_recurring(r) for r in rows]

    async def get_all_enabled_recurring_messages(self) -> list[RecurringMessage]:
        cursor = await self.conn.execute("SELECT * FROM recurring_messages WHERE enabled = 1")
        rows = await cursor.fetchall()
        return [self._row_to_recurring(r) for r in rows]

    async def set_recurring_enabled(self, rec_id: int, enabled: bool) -> None:
        await self.conn.execute(
            "UPDATE recurring_messages SET enabled = ? WHERE id = ?", (int(enabled), rec_id)
        )
        await self.conn.commit()

    async def set_recurring_pin(self, rec_id: int, pin: bool) -> None:
        await self.conn.execute(
            "UPDATE recurring_messages SET pin = ? WHERE id = ?", (int(pin), rec_id)
        )
        await self.conn.commit()

    async def set_recurring_delete_previous(self, rec_id: int, delete_previous: bool) -> None:
        await self.conn.execute(
            "UPDATE recurring_messages SET delete_previous = ? WHERE id = ?", (int(delete_previous), rec_id)
        )
        await self.conn.commit()

    async def set_recurring_last_message(self, rec_id: int, message_id: Optional[int]) -> None:
        await self.conn.execute(
            "UPDATE recurring_messages SET last_message_id = ?, last_sent_at = ? WHERE id = ?",
            (message_id, int(time.time()), rec_id),
        )
        await self.conn.commit()

    async def clear_recurring_last_message(self, rec_id: int) -> None:
        """Olvida el último message_id publicado SIN alterar last_sent_at (que marca el ritmo de publicación)."""
        await self.conn.execute("UPDATE recurring_messages SET last_message_id = NULL WHERE id = ?", (rec_id,))
        await self.conn.commit()

    async def delete_recurring_message(self, rec_id: int) -> None:
        await self.conn.execute("DELETE FROM recurring_messages WHERE id = ?", (rec_id,))
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Palabras prohibidas
    # ------------------------------------------------------------------ #
    async def add_banned_word(self, group_id: int, word: str, added_by: int) -> bool:
        word = word.strip().lower()
        if not word:
            return False
        await self.conn.execute(
            """
            INSERT INTO banned_words (group_id, word, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, word) DO NOTHING
            """,
            (group_id, word, added_by, int(time.time())),
        )
        await self.conn.commit()
        return True

    async def remove_banned_word(self, group_id: int, word: str) -> bool:
        word = word.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM banned_words WHERE group_id = ? AND word = ?", (group_id, word)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_banned_words(self, group_id: int) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT word FROM banned_words WHERE group_id = ? ORDER BY word", (group_id,)
        )
        rows = await cursor.fetchall()
        return [row["word"] for row in rows]

    # ------------------------------------------------------------------ #
    # Palabras/emojis prohibidos — Moderación extrema de usuarios
    # ------------------------------------------------------------------ #
    async def add_xmod_word(self, group_id: int, word: str, added_by: int) -> bool:
        word = word.strip().lower()
        if not word:
            return False
        await self.conn.execute(
            """
            INSERT INTO xmod_words (group_id, word, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, word) DO NOTHING
            """,
            (group_id, word, added_by, int(time.time())),
        )
        await self.conn.commit()
        return True

    async def remove_xmod_word(self, group_id: int, word: str) -> bool:
        word = word.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM xmod_words WHERE group_id = ? AND word = ?", (group_id, word)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_xmod_words(self, group_id: int) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT word FROM xmod_words WHERE group_id = ? ORDER BY word", (group_id,)
        )
        rows = await cursor.fetchall()
        return [row["word"] for row in rows]

    # ------------------------------------------------------------------ #
    # Advertencias (warnings)
    # ------------------------------------------------------------------ #
    async def add_warning(self, group_id: int, user_id: int) -> int:
        """Suma 1 advertencia y devuelve el nuevo total."""
        await self.conn.execute(
            """
            INSERT INTO warnings (group_id, user_id, count, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                count = count + 1,
                updated_at = excluded.updated_at
            """,
            (group_id, user_id, int(time.time())),
        )
        await self.conn.commit()
        return await self.get_warning_count(group_id, user_id)

    async def remove_warning(self, group_id: int, user_id: int) -> int:
        """Resta 1 advertencia (sin bajar de 0) y devuelve el nuevo total."""
        current = await self.get_warning_count(group_id, user_id)
        new_count = max(0, current - 1)
        await self.conn.execute(
            """
            INSERT INTO warnings (group_id, user_id, count, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                count = excluded.count,
                updated_at = excluded.updated_at
            """,
            (group_id, user_id, new_count, int(time.time())),
        )
        await self.conn.commit()
        return new_count

    async def get_warning_count(self, group_id: int, user_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT count FROM warnings WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        row = await cursor.fetchone()
        return int(row["count"]) if row else 0

    async def reset_warnings(self, group_id: int, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM warnings WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # /free — usuarios exentos del filtro de palabras (y de futuros
    # filtros automáticos) en un grupo puntual.
    # ------------------------------------------------------------------ #
    async def add_freed_user(self, group_id: int, user_id: int, freed_by: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO freed_users (group_id, user_id, freed_by, freed_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                freed_by = excluded.freed_by,
                freed_at = excluded.freed_at
            """,
            (group_id, user_id, freed_by, int(time.time())),
        )
        await self.conn.commit()

    async def remove_freed_user(self, group_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM freed_users WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def is_user_freed(self, group_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM freed_users WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def get_freed_users(self, group_id: int) -> list[int]:
        cursor = await self.conn.execute(
            "SELECT user_id FROM freed_users WHERE group_id = ? ORDER BY freed_at", (group_id,)
        )
        rows = await cursor.fetchall()
        return [int(row["user_id"]) for row in rows]

    # ------------------------------------------------------------------ #
    # Actividad de mensajes por grupo (/top, ver handlers/activity_ranking.py)
    # ------------------------------------------------------------------ #
    _ACTIVITY_PERIOD_COLUMNS = {"today": "today_messages", "week": "week_messages", "all": "total_messages"}

    async def record_message_activity(
        self, chat_id: int, user_id: int, username: Optional[str], first_name: str, last_name: Optional[str],
    ) -> None:
        """Registra un mensaje nuevo: crea la fila si no existía o suma 1 a
        total/hoy/semana, y refresca el nombre/usuario por si cambiaron."""
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO activity_stats (
                chat_id, user_id, username, first_name, last_name,
                total_messages, today_messages, week_messages, last_message_date, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                total_messages = total_messages + 1,
                today_messages = today_messages + 1,
                week_messages = week_messages + 1,
                last_message_date = excluded.last_message_date,
                updated_at = excluded.updated_at
            """,
            (chat_id, user_id, username.lower() if username else None, first_name, last_name, now, now),
        )
        # Contador por hora para las estadísticas del panel (una fila por grupo y hora).
        await self.conn.execute(
            """
            INSERT INTO activity_hourly (chat_id, hour_ts, messages) VALUES (?, ?, 1)
            ON CONFLICT(chat_id, hour_ts) DO UPDATE SET messages = messages + 1
            """,
            (chat_id, now - now % 3600),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Estadísticas del panel: lectura/escritura (fase 1)
    # ------------------------------------------------------------------ #
    _HOURLY_RETENTION_DAYS = 400

    async def purge_old_activity_hourly(self) -> int:
        """Borra contadores por hora de más de ~400 días para que la base no crezca sin límite."""
        cutoff = int(time.time()) - self._HOURLY_RETENTION_DAYS * 86400
        cursor = await self.conn.execute("DELETE FROM activity_hourly WHERE hour_ts < ?", (cutoff,))
        await self.conn.commit()
        return cursor.rowcount or 0

    async def get_hourly_messages(self, chat_id: int, since_ts: int, until_ts: Optional[int] = None) -> list[tuple[int, int]]:
        """[(hour_ts, mensajes), ...] ordenado por hora, dentro del rango [since_ts, until_ts)."""
        until_ts = until_ts if until_ts is not None else int(time.time()) + 3600
        cursor = await self.conn.execute(
            "SELECT hour_ts, messages FROM activity_hourly WHERE chat_id = ? AND hour_ts >= ? AND hour_ts < ? ORDER BY hour_ts",
            (chat_id, since_ts - since_ts % 3600, until_ts),
        )
        return [(r["hour_ts"], r["messages"]) for r in await cursor.fetchall()]

    async def set_member_state(
        self, group_id: int, user_id: int, status: str, until_ts: Optional[int],
        actor_id: Optional[int], actor_name: Optional[str], actor_is_bot: bool,
        target_name: Optional[str], target_username: Optional[str],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO member_state (group_id, user_id, status, until_ts, actor_id, actor_name,
                                      actor_is_bot, target_name, target_username, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                status = excluded.status, until_ts = excluded.until_ts, actor_id = excluded.actor_id,
                actor_name = excluded.actor_name, actor_is_bot = excluded.actor_is_bot,
                target_name = excluded.target_name, target_username = excluded.target_username,
                updated_at = excluded.updated_at
            """,
            (group_id, user_id, status, until_ts, actor_id, actor_name, 1 if actor_is_bot else 0,
             target_name, target_username.lower() if target_username else None, int(time.time())),
        )
        await self.conn.commit()

    async def clear_member_state(self, group_id: int, user_id: int) -> None:
        await self.conn.execute("DELETE FROM member_state WHERE group_id = ? AND user_id = ?", (group_id, user_id))
        await self.conn.commit()

    async def list_member_state(self, group_id: int, status: Optional[str] = None) -> list[aiosqlite.Row]:
        """Baneados/silenciados actuales. Los silencios con fecha ya vencida se ignoran."""
        now = int(time.time())
        sql = "SELECT * FROM member_state WHERE group_id = ? AND (until_ts IS NULL OR until_ts > ?)"
        params: list = [group_id, now]
        if status:
            sql += " AND status = ?"
            params.append(status)
        cursor = await self.conn.execute(sql + " ORDER BY updated_at DESC", params)
        return list(await cursor.fetchall())

    async def add_member_event(
        self, group_id: int, group_name: Optional[str], action: str, actor_id: int, actor_name: Optional[str],
        target_id: int, target_name: Optional[str], until_ts: Optional[int],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO member_events (group_id, group_name, action, actor_id, actor_name,
                                       target_id, target_name, until_ts, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (group_id, group_name, action, actor_id, actor_name, target_id, target_name, until_ts, int(time.time())),
        )
        await self.conn.commit()

    async def list_member_events(self, group_id: int, limit: int = 100, target_id: Optional[int] = None) -> list[aiosqlite.Row]:
        sql = "SELECT * FROM member_events WHERE group_id = ?"
        params: list = [group_id]
        if target_id is not None:
            sql += " AND target_id = ?"
            params.append(target_id)
        cursor = await self.conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*params, limit))
        return list(await cursor.fetchall())

    async def get_activity_ranking(self, chat_id: int, period: str, limit: int = 10) -> list[ActivityEntry]:
        """Top `limit` usuarios del grupo para el período pedido
        ('today' | 'week' | 'all'), de mayor a menor."""
        column = self._ACTIVITY_PERIOD_COLUMNS.get(period, "total_messages")
        cursor = await self.conn.execute(
            f"""
            SELECT user_id, username, first_name, last_name,
                   total_messages, today_messages, week_messages, last_message_date
            FROM activity_stats
            WHERE chat_id = ? AND {column} > 0
            ORDER BY {column} DESC, user_id ASC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        rows = await cursor.fetchall()
        return [_row_to_activity_entry(r) for r in rows]

    async def get_activity_ranking_global(self, period: str, limit: int = 10) -> list[ActivityEntry]:
        """Ranking GLOBAL: suma por ID de Telegram en todos los grupos registrados."""
        col = self._ACTIVITY_PERIOD_COLUMNS.get(period, "total_messages")
        cursor = await self.conn.execute(
            f"""
            SELECT a.user_id,
                   (SELECT username FROM activity_stats x WHERE x.user_id = a.user_id ORDER BY updated_at DESC LIMIT 1) AS username,
                   (SELECT first_name FROM activity_stats x WHERE x.user_id = a.user_id ORDER BY updated_at DESC LIMIT 1) AS first_name,
                   (SELECT last_name FROM activity_stats x WHERE x.user_id = a.user_id ORDER BY updated_at DESC LIMIT 1) AS last_name,
                   SUM(total_messages) AS total_messages, SUM(today_messages) AS today_messages,
                   SUM(week_messages) AS week_messages, MAX(last_message_date) AS last_message_date
            FROM activity_stats a
            WHERE a.chat_id IN (SELECT group_id FROM known_groups)
            GROUP BY a.user_id HAVING SUM({col}) > 0
            ORDER BY SUM({col}) DESC, a.user_id ASC LIMIT ?
            """,
            (limit,),
        )
        return [_row_to_activity_entry(r) for r in await cursor.fetchall()]

    async def get_activity_total_global(self, period: str) -> int:
        col = self._ACTIVITY_PERIOD_COLUMNS.get(period, "total_messages")
        cursor = await self.conn.execute(
            f"SELECT COALESCE(SUM({col}), 0) AS t FROM activity_stats WHERE chat_id IN (SELECT group_id FROM known_groups)"
        )
        return int((await cursor.fetchone())["t"])

    async def get_user_group_activity(self, user_id: int) -> list[tuple[int, str, int, int, int]]:
        """(chat_id, título, mensajes, posición, usuarios activos) por grupo, de mayor a menor actividad."""
        cursor = await self.conn.execute(
            """
            SELECT a.chat_id, COALESCE(k.title, CAST(a.chat_id AS TEXT)) AS title, a.total_messages AS msgs,
                   1 + (SELECT COUNT(*) FROM activity_stats b WHERE b.chat_id = a.chat_id AND b.total_messages > a.total_messages) AS pos,
                   (SELECT COUNT(*) FROM activity_stats b WHERE b.chat_id = a.chat_id AND b.total_messages > 0) AS members
            FROM activity_stats a JOIN known_groups k ON k.group_id = a.chat_id
            WHERE a.user_id = ? AND a.total_messages > 0
            ORDER BY a.total_messages DESC, a.chat_id ASC
            """,
            (user_id,),
        )
        return [(r["chat_id"], r["title"], r["msgs"], r["pos"], r["members"]) for r in await cursor.fetchall()]

    async def count_user_groups(self, user_id: int) -> int:
        """En cuántos grupos registrados del bot se ha visto a este usuario."""
        cursor = await self.conn.execute(
            "SELECT COUNT(DISTINCT chat_id) AS n FROM activity_stats "
            "WHERE user_id = ? AND chat_id IN (SELECT group_id FROM known_groups)", (user_id,))
        return int((await cursor.fetchone())["n"])

    async def get_user_description(self, user_id: int) -> Optional[str]:
        cursor = await self.conn.execute("SELECT text FROM user_descriptions WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return row["text"] if row else None

    async def set_user_description(self, user_id: int, text: str) -> None:
        await self.conn.execute(
            "INSERT INTO user_descriptions (user_id, text, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET text = excluded.text, updated_at = excluded.updated_at",
            (user_id, text, int(time.time())))
        await self.conn.commit()

    async def delete_user_description(self, user_id: int) -> bool:
        cursor = await self.conn.execute("DELETE FROM user_descriptions WHERE user_id = ?", (user_id,))
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_activity_entry(self, chat_id: int, user_id: int) -> Optional[ActivityEntry]:
        """Fila de actividad de un usuario puntual en un grupo (usado por
        /info), sin tener que traer todo el ranking."""
        cursor = await self.conn.execute(
            """
            SELECT user_id, username, first_name, last_name,
                   total_messages, today_messages, week_messages, last_message_date
            FROM activity_stats
            WHERE chat_id = ? AND user_id = ?
            """,
            (chat_id, user_id),
        )
        row = await cursor.fetchone()
        return _row_to_activity_entry(row) if row else None

    async def get_activity_group_totals(self, chat_id: int) -> tuple[int, int]:
        """(usuarios con actividad registrada, total de mensajes registrados) del grupo."""
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS users, COALESCE(SUM(total_messages), 0) AS total "
            "FROM activity_stats WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cursor.fetchone()
        return int(row["users"]), int(row["total"])

    async def reset_daily_activity(self) -> int:
        cursor = await self.conn.execute("UPDATE activity_stats SET today_messages = 0 WHERE today_messages != 0")
        await self.conn.commit()
        return cursor.rowcount

    async def reset_weekly_activity(self) -> int:
        cursor = await self.conn.execute("UPDATE activity_stats SET week_messages = 0 WHERE week_messages != 0")
        await self.conn.execute("UPDATE weekly_new_members SET count = 0, updated_at = ? WHERE count != 0", (int(time.time()),))
        await self.conn.execute("DELETE FROM brb_weekly_stats")
        await self.conn.commit()
        return cursor.rowcount

    async def get_activity_week_total(self, chat_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COALESCE(SUM(week_messages), 0) AS total FROM activity_stats WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    # ------------------------------------------------------------------ #
    # Miembros nuevos por semana (resumen semanal, ver
    # utils/weekly_summary.py).
    # ------------------------------------------------------------------ #
    async def increment_weekly_new_members(self, group_id: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO weekly_new_members (group_id, count, updated_at)
            VALUES (?, 1, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                count = count + 1,
                updated_at = excluded.updated_at
            """,
            (group_id, int(time.time())),
        )
        await self.conn.commit()

    async def get_weekly_new_members(self, group_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT count FROM weekly_new_members WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return int(row["count"]) if row else 0

    async def get_meta(self, key: str) -> Optional[str]:
        cursor = await self.conn.execute("SELECT value FROM activity_meta WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO activity_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Paquetes de stickers "kangeados" (/kang, /steal)
    # ------------------------------------------------------------------ #
    async def get_latest_kang_pack(self, user_id: int, fmt: str) -> Optional[aiosqlite.Row]:
        """Devuelve la fila del volumen más alto que tiene el usuario para
        ese formato (estático/animado/video), o None si todavía no tiene
        ningún paquete de ese tipo."""
        cursor = await self.conn.execute(
            "SELECT * FROM kang_packs WHERE user_id = ? AND format = ? "
            "ORDER BY volume DESC LIMIT 1",
            (user_id, fmt),
        )
        return await cursor.fetchone()

    async def create_kang_pack(self, user_id: int, fmt: str, volume: int, pack_name: str) -> None:
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO kang_packs (user_id, format, volume, pack_name, sticker_count, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?)",
            (user_id, fmt, volume, pack_name, now, now),
        )
        await self.conn.commit()

    async def bump_kang_pack_count(self, user_id: int, fmt: str, volume: int) -> None:
        await self.conn.execute(
            "UPDATE kang_packs SET sticker_count = sticker_count + 1, updated_at = ? "
            "WHERE user_id = ? AND format = ? AND volume = ?",
            (int(time.time()), user_id, fmt, volume),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Economía (handlers/economy.py): saldo, banco, XP, empleo, bono
    # diario, escudo anti-robo. Todo por (group_id, user_id).
    # ------------------------------------------------------------------ #
    async def _ensure_economy_row(self, group_id: int, user_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO economy_profiles (group_id, user_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(group_id, user_id) DO NOTHING",
            (group_id, user_id, int(time.time())),
        )

    async def get_economy(self, group_id: int, user_id: int) -> EconomyProfile:
        cursor = await self.conn.execute(
            "SELECT * FROM economy_profiles WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return EconomyProfile(group_id=group_id, user_id=user_id)
        return _row_to_economy_profile(row)

    async def add_balance(self, group_id: int, user_id: int, delta: int) -> None:
        await self._ensure_economy_row(group_id, user_id)
        # El efectivo nunca queda negativo (una multa/robo/compra más
        # grande que el saldo simplemente lo deja en 0), así no hace
        # falta que cada llamador valide el resultado a mano.
        await self.conn.execute(
            "UPDATE economy_profiles SET balance = MAX(0, balance + ?), updated_at = ? "
            "WHERE group_id = ? AND user_id = ?",
            (delta, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def add_xp(self, group_id: int, user_id: int, amount: int) -> None:
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET xp = MAX(0, xp + ?), updated_at = ? "
            "WHERE group_id = ? AND user_id = ?",
            (amount, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def get_cooldown(self, group_id: int, user_id: int, action: str) -> int:
        cursor = await self.conn.execute(
            "SELECT last_ts FROM economy_cooldowns WHERE group_id = ? AND user_id = ? AND action = ?",
            (group_id, user_id, action),
        )
        row = await cursor.fetchone()
        return row["last_ts"] if row else 0

    async def set_cooldown(self, group_id: int, user_id: int, action: str, ts: Optional[int] = None) -> None:
        if ts is None:
            ts = int(time.time())
        await self.conn.execute(
            "INSERT INTO economy_cooldowns (group_id, user_id, action, last_ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(group_id, user_id, action) DO UPDATE SET last_ts = excluded.last_ts",
            (group_id, user_id, action, ts),
        )
        await self.conn.commit()

    async def set_daily(self, group_id: int, user_id: int, streak: int, ts: int) -> None:
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET daily_streak = ?, last_daily = ?, updated_at = ? "
            "WHERE group_id = ? AND user_id = ?",
            (streak, ts, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def set_job(self, group_id: int, user_id: int, job: Optional[str]) -> None:
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET job = ?, updated_at = ? WHERE group_id = ? AND user_id = ?",
            (job, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def set_shield(self, group_id: int, user_id: int, until_ts: int) -> None:
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET shield_until = ?, updated_at = ? WHERE group_id = ? AND user_id = ?",
            (until_ts, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def bank_deposit(self, group_id: int, user_id: int, amount: int) -> Optional[EconomyProfile]:
        profile = await self.get_economy(group_id, user_id)
        if amount <= 0 or profile.balance < amount:
            return None
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET balance = balance - ?, bank = bank + ?, updated_at = ? "
            "WHERE group_id = ? AND user_id = ?",
            (amount, amount, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()
        return await self.get_economy(group_id, user_id)

    async def bank_withdraw(self, group_id: int, user_id: int, amount: int) -> Optional[EconomyProfile]:
        profile = await self.get_economy(group_id, user_id)
        if amount <= 0 or profile.bank < amount:
            return None
        await self._ensure_economy_row(group_id, user_id)
        await self.conn.execute(
            "UPDATE economy_profiles SET bank = bank - ?, balance = balance + ?, updated_at = ? "
            "WHERE group_id = ? AND user_id = ?",
            (amount, amount, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()
        return await self.get_economy(group_id, user_id)

    async def get_leaderboard(self, group_id: int, limit: int = 10) -> list[EconomyProfile]:
        cursor = await self.conn.execute(
            "SELECT * FROM economy_profiles WHERE group_id = ? "
            "ORDER BY (balance + bank) DESC LIMIT ?",
            (group_id, limit),
        )
        rows = await cursor.fetchall()
        return [_row_to_economy_profile(row) for row in rows]

    # ------------------------------------------------------------------ #
    # Federaciones (handlers/federations.py)
    # ------------------------------------------------------------------ #
    async def create_fed(self, name: str, owner_id: int) -> str:
        """Genera un IDFed único (FED-XXXXXX) y crea la federación.
        El creador queda registrado como owner_id en la tabla feds (no
        hace falta una fila aparte en fed_admins para él)."""
        import random
        import string

        for _ in range(20):  # margen amplísimo; una colisión real es casi imposible
            fed_id = "FED-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
            existing = await self.get_fed(fed_id)
            if existing is None:
                break
        else:
            raise RuntimeError("No se pudo generar un IDFed único, algo muy raro está pasando.")

        await self.conn.execute(
            "INSERT INTO feds (fed_id, name, owner_id, created_at) VALUES (?, ?, ?, ?)",
            (fed_id, name, owner_id, int(time.time())),
        )
        await self.conn.commit()
        return fed_id

    async def get_fed(self, fed_id: str) -> Optional[aiosqlite.Row]:
        cursor = await self.conn.execute("SELECT * FROM feds WHERE fed_id = ?", (fed_id,))
        return await cursor.fetchone()

    async def set_fed_chat(self, fed_id: str, chat_id: int) -> None:
        await self.conn.execute("UPDATE feds SET fchat_id = ? WHERE fed_id = ?", (chat_id, fed_id))
        await self.conn.commit()

    async def is_fed_admin(self, fed_id: str, user_id: int) -> bool:
        """True si es el creador O un administrador aceptado de la federación."""
        fed = await self.get_fed(fed_id)
        if fed is not None and fed["owner_id"] == user_id:
            return True
        cursor = await self.conn.execute(
            "SELECT 1 FROM fed_admins WHERE fed_id = ? AND user_id = ?", (fed_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def add_fed_admin(self, fed_id: str, user_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO fed_admins (fed_id, user_id, added_at) VALUES (?, ?, ?) "
            "ON CONFLICT(fed_id, user_id) DO NOTHING",
            (fed_id, user_id, int(time.time())),
        )
        await self.conn.commit()

    async def remove_fed_admin(self, fed_id: str, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM fed_admins WHERE fed_id = ? AND user_id = ?", (fed_id, user_id)
        )
        await self.conn.commit()

    async def join_group_to_fed(self, group_id: int, fed_id: str) -> None:
        await self.conn.execute(
            "INSERT INTO fed_groups (group_id, fed_id, joined_at) VALUES (?, ?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET fed_id = excluded.fed_id, joined_at = excluded.joined_at",
            (group_id, fed_id, int(time.time())),
        )
        await self.conn.commit()

    async def leave_group_fed(self, group_id: int) -> bool:
        """Saca a este grupo de la federación a la que pertenezca (si alguna).
        Devuelve True si el grupo pertenecía a una y se lo quitó."""
        cursor = await self.conn.execute(
            "DELETE FROM fed_groups WHERE group_id = ?", (group_id,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_group_fed(self, group_id: int) -> Optional[str]:
        cursor = await self.conn.execute("SELECT fed_id FROM fed_groups WHERE group_id = ?", (group_id,))
        row = await cursor.fetchone()
        return row["fed_id"] if row else None

    async def set_fed_disabled(self, group_id: int) -> None:
        """Marca este grupo como apagado para el sistema de fed (/nofed)."""
        await self.conn.execute(
            "INSERT INTO fed_disabled_groups (group_id, disabled_at) VALUES (?, ?) "
            "ON CONFLICT(group_id) DO NOTHING",
            (group_id, int(time.time())),
        )
        await self.conn.commit()

    async def clear_fed_disabled(self, group_id: int) -> None:
        """Saca a este grupo de la lista de apagados (/joinfed vuelve todo a la normalidad)."""
        await self.conn.execute(
            "DELETE FROM fed_disabled_groups WHERE group_id = ?", (group_id,)
        )
        await self.conn.commit()

    async def is_fed_disabled(self, group_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM fed_disabled_groups WHERE group_id = ?", (group_id,)
        )
        return await cursor.fetchone() is not None

    # ------------------------------------------------------------------ #
    # CEO Brain (ver handlers/ceo_brain.py) — aprendizaje de moderación
    # independiente por chat.
    # ------------------------------------------------------------------ #
    async def enable_brain(self, group_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO brain_groups (group_id, enabled_at) VALUES (?, ?) "
            "ON CONFLICT(group_id) DO NOTHING",
            (group_id, int(time.time())),
        )
        await self.conn.commit()

    async def disable_brain(self, group_id: int) -> None:
        await self.conn.execute("DELETE FROM brain_groups WHERE group_id = ?", (group_id,))
        await self.conn.commit()

    async def is_brain_enabled(self, group_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM brain_groups WHERE group_id = ?", (group_id,)
        )
        return await cursor.fetchone() is not None

    async def add_brain_pattern(
        self, group_id: int, action: str, situation: str,
        reason: Optional[str] = None, duration_seconds: Optional[int] = None,
    ) -> None:
        await self.conn.execute(
            "INSERT INTO brain_patterns (group_id, action, situation, reason, duration_seconds, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (group_id, action, situation[:500], reason, duration_seconds, int(time.time())),
        )
        # Se guardan como máximo los 60 patrones más recientes por chat,
        # para no hacer crecer el prompt de clasificación sin límite.
        await self.conn.execute(
            "DELETE FROM brain_patterns WHERE group_id = ? AND id NOT IN ("
            "  SELECT id FROM brain_patterns WHERE group_id = ? ORDER BY id DESC LIMIT 60"
            ")",
            (group_id, group_id),
        )
        await self.conn.commit()

    async def get_brain_patterns(self, group_id: int, limit: int = 40) -> list[dict]:
        cursor = await self.conn.execute(
            "SELECT action, situation, reason, duration_seconds FROM brain_patterns "
            "WHERE group_id = ? ORDER BY id DESC LIMIT ?",
            (group_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def set_brain_report_chat(self, group_id: int, report_chat_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO brain_report_links (group_id, report_chat_id) VALUES (?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET report_chat_id = excluded.report_chat_id",
            (group_id, report_chat_id),
        )
        await self.conn.commit()

    async def get_brain_report_chat(self, group_id: int) -> Optional[int]:
        cursor = await self.conn.execute(
            "SELECT report_chat_id FROM brain_report_links WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return int(row["report_chat_id"]) if row else None

    async def get_fed_groups(self, fed_id: str) -> list[int]:
        cursor = await self.conn.execute("SELECT group_id FROM fed_groups WHERE fed_id = ?", (fed_id,))
        rows = await cursor.fetchall()
        return [row["group_id"] for row in rows]

    async def add_fed_ban(
        self, fed_id: str, user_id: int, username: Optional[str], first_name: Optional[str],
        reason: Optional[str], banned_by: int, imported: bool = False,
    ) -> bool:
        """Devuelve False si ese usuario ya estaba baneado en esta
        federación (registro duplicado, no se pisa el existente)."""
        try:
            await self.conn.execute(
                "INSERT INTO fed_bans (fed_id, user_id, username, first_name, reason, banned_by, "
                "banned_at, imported) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (fed_id, user_id, username, first_name, reason, banned_by, int(time.time()), int(imported)),
            )
            await self.conn.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def is_fed_banned(self, fed_id: str, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM fed_bans WHERE fed_id = ? AND user_id = ?", (fed_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def get_fed_ban(self, fed_id: str, user_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT fed_bans.*, feds.name AS fed_name FROM fed_bans "
            "JOIN feds ON feds.fed_id = fed_bans.fed_id "
            "WHERE fed_bans.fed_id = ? AND fed_bans.user_id = ?",
            (fed_id, user_id),
        )
        return await cursor.fetchone()

    async def get_fed_bans(self, fed_id: str) -> list[aiosqlite.Row]:
        cursor = await self.conn.execute("SELECT * FROM fed_bans WHERE fed_id = ?", (fed_id,))
        return await cursor.fetchall()

    async def get_fed_bans_for_user(self, user_id: int) -> list[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT fed_bans.*, feds.name AS fed_name FROM fed_bans "
            "JOIN feds ON feds.fed_id = fed_bans.fed_id "
            "WHERE fed_bans.user_id = ? ORDER BY fed_bans.banned_at DESC",
            (user_id,),
        )
        return await cursor.fetchall()

    async def create_promote_invite(self, fed_id: str, user_id: int, invited_by: int) -> int:
        cursor = await self.conn.execute(
            "INSERT INTO fed_promote_invites (fed_id, user_id, invited_by, status, created_at) "
            "VALUES (?, ?, ?, 'pending', ?)",
            (fed_id, user_id, invited_by, int(time.time())),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_pending_invite(self, fed_id: str, user_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT * FROM fed_promote_invites WHERE fed_id = ? AND user_id = ? AND status = 'pending'",
            (fed_id, user_id),
        )
        return await cursor.fetchone()

    async def get_promote_invite(self, invite_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT * FROM fed_promote_invites WHERE id = ?", (invite_id,)
        )
        return await cursor.fetchone()

    async def resolve_invite(self, invite_id: int, status: str) -> None:
        await self.conn.execute(
            "UPDATE fed_promote_invites SET status = ?, resolved_at = ? WHERE id = ?",
            (status, int(time.time()), invite_id),
        )
        await self.conn.commit()

    async def record_fed_import(self, fed_id: str, imported_by: int, total: int) -> None:
        await self.conn.execute(
            "INSERT INTO fed_imports (fed_id, imported_by, total, imported_at) VALUES (?, ?, ?, ?)",
            (fed_id, imported_by, total, int(time.time())),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Permisos especiales (/permiso, /quitarpermiso)
    # ------------------------------------------------------------------ #
    async def grant_permission(self, user_id: int, permission: str, granted_by: int) -> None:
        await self.conn.execute(
            "INSERT INTO bot_permissions (user_id, permission, granted_by, granted_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, permission) DO UPDATE SET granted_by = excluded.granted_by, granted_at = excluded.granted_at",
            (user_id, permission, granted_by, int(time.time())),
        )
        await self.conn.commit()

    async def revoke_permission(self, user_id: int, permission: str) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM bot_permissions WHERE user_id = ? AND permission = ?", (user_id, permission)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def has_permission(self, user_id: int, permission: str) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM bot_permissions WHERE user_id = ? AND permission = ?", (user_id, permission)
        )
        return await cursor.fetchone() is not None

    async def get_users_with_permission(self, permission: str) -> list[int]:
        cursor = await self.conn.execute(
            "SELECT user_id FROM bot_permissions WHERE permission = ?", (permission,)
        )
        rows = await cursor.fetchall()
        return [row["user_id"] for row in rows]

    # ------------------------------------------------------------------ #
    # Confesiones anónimas (/confesion, /parar)
    # ------------------------------------------------------------------ #
    async def set_confessions_enabled(self, group_id: int, enabled: bool, enabled_by: int) -> None:
        await self.conn.execute(
            "INSERT INTO confession_settings (group_id, enabled, enabled_by, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET enabled = excluded.enabled, "
            "enabled_by = excluded.enabled_by, updated_at = excluded.updated_at",
            (group_id, int(enabled), enabled_by, int(time.time())),
        )
        await self.conn.commit()

    async def are_confessions_enabled(self, group_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT enabled FROM confession_settings WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        return bool(row["enabled"]) if row else False

    async def add_confession(self, group_id: int, user_id: int, text: str) -> tuple[int, int]:
        """Guarda la confesión y devuelve (id interno, número correlativo
        dentro de ese grupo). El número (#1, #2, ...) es lo que se muestra
        en la tarjeta; el id interno es el que usan las reacciones."""
        cursor = await self.conn.execute(
            "SELECT COALESCE(MAX(numero), 0) AS last FROM confessions WHERE group_id = ?", (group_id,)
        )
        row = await cursor.fetchone()
        numero = (row["last"] if row else 0) + 1
        cursor = await self.conn.execute(
            "INSERT INTO confessions (group_id, numero, user_id, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (group_id, numero, user_id, text, int(time.time())),
        )
        await self.conn.commit()
        return cursor.lastrowid, numero

    async def get_confession(self, confession_id: int) -> aiosqlite.Row | None:
        cursor = await self.conn.execute("SELECT * FROM confessions WHERE id = ?", (confession_id,))
        return await cursor.fetchone()

    # --- Reacciones a confesiones --- #
    async def set_confession_reaction(self, confession_id: int, user_id: int, emoji: str) -> None:
        await self.conn.execute(
            "INSERT INTO confession_reactions (confession_id, user_id, emoji, reacted_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(confession_id, user_id) DO UPDATE SET emoji = excluded.emoji, reacted_at = excluded.reacted_at",
            (confession_id, user_id, emoji, int(time.time())),
        )
        await self.conn.commit()

    async def remove_confession_reaction(self, confession_id: int, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM confession_reactions WHERE confession_id = ? AND user_id = ?",
            (confession_id, user_id),
        )
        await self.conn.commit()

    async def get_confession_reaction(self, confession_id: int, user_id: int) -> str | None:
        cursor = await self.conn.execute(
            "SELECT emoji FROM confession_reactions WHERE confession_id = ? AND user_id = ?",
            (confession_id, user_id),
        )
        row = await cursor.fetchone()
        return row["emoji"] if row else None

    async def get_confession_reaction_counts(self, confession_id: int) -> dict[str, int]:
        cursor = await self.conn.execute(
            "SELECT emoji, COUNT(*) AS c FROM confession_reactions WHERE confession_id = ? GROUP BY emoji",
            (confession_id,),
        )
        rows = await cursor.fetchall()
        return {row["emoji"]: row["c"] for row in rows}

    async def count_recent_confessions(self, group_id: int, user_id: int, since_ts: int) -> int:
        """Cuántas confesiones mandó esta persona a este grupo desde
        `since_ts` (para el límite anti-spam)."""
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM confessions WHERE group_id = ? AND user_id = ? AND created_at >= ?",
            (group_id, user_id, since_ts),
        )
        row = await cursor.fetchone()
        return row["c"] if row else 0

    # ------------------------------------------------------------------ #
    # Antiraid (/antiraid, /recuperar)
    # ------------------------------------------------------------------ #
    async def get_antiraid_settings(self, group_id: int) -> aiosqlite.Row | None:
        cursor = await self.conn.execute(
            "SELECT * FROM antiraid_settings WHERE group_id = ?", (group_id,)
        )
        return await cursor.fetchone()

    async def set_antiraid(
        self, group_id: int, *, enabled: bool | None = None, threshold: int | None = None,
        window_secs: int | None = None, action: str | None = None,
    ) -> None:
        current = await self.get_antiraid_settings(group_id)
        base = {
            "enabled": int(current["enabled"]) if current else 1,
            "threshold": current["threshold"] if current else 5,
            "window_secs": current["window_secs"] if current else 30,
            "action": current["action"] if current else "demote",
        }
        if enabled is not None:
            base["enabled"] = int(enabled)
        if threshold is not None:
            base["threshold"] = threshold
        if window_secs is not None:
            base["window_secs"] = window_secs
        if action is not None:
            base["action"] = action
        await self.conn.execute(
            "INSERT INTO antiraid_settings (group_id, enabled, threshold, window_secs, action, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET enabled = excluded.enabled, threshold = excluded.threshold, "
            "window_secs = excluded.window_secs, action = excluded.action, updated_at = excluded.updated_at",
            (group_id, base["enabled"], base["threshold"], base["window_secs"], base["action"], int(time.time())),
        )
        await self.conn.commit()

    async def record_removal(
        self, group_id: int, actor_id: int, actor_name: str | None,
        victim_id: int, victim_name: str | None, victim_user: str | None,
    ) -> None:
        await self.conn.execute(
            "INSERT INTO raid_removals (group_id, actor_id, actor_name, victim_id, victim_name, victim_user, removed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (group_id, actor_id, actor_name, victim_id, victim_name, victim_user, int(time.time())),
        )
        await self.conn.commit()

    async def count_removals_by_actor(self, group_id: int, actor_id: int, since_ts: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM raid_removals WHERE group_id = ? AND actor_id = ? AND removed_at >= ?",
            (group_id, actor_id, since_ts),
        )
        row = await cursor.fetchone()
        return row["c"] if row else 0

    async def get_recent_removals(self, group_id: int, since_ts: int) -> list[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT * FROM raid_removals WHERE group_id = ? AND removed_at >= ? ORDER BY removed_at",
            (group_id, since_ts),
        )
        return await cursor.fetchall()

    # ------------------------------------------------------------------ #
    # Actualización completa de un mensaje recurrente ya existente
    # (usado por el editor de un solo menú: foto/texto/botones/intervalo).
    # ------------------------------------------------------------------ #
    async def update_recurring_message(self, rec_id: int, **fields) -> None:
        allowed = {
            "content_type", "text", "entities", "file_id", "buttons",
            "interval_seconds", "pin", "delete_previous",
            "owner_user_id", "subscription_id", "campaign_id", "expires_at", "ad_status",
        }
        set_fields = {k: v for k, v in fields.items() if k in allowed}
        if not set_fields:
            return
        for bool_field in ("pin", "delete_previous"):
            if bool_field in set_fields:
                set_fields[bool_field] = int(set_fields[bool_field])
        columns = ", ".join(f"{k} = ?" for k in set_fields)
        values = list(set_fields.values()) + [rec_id]
        await self.conn.execute(
            f"UPDATE recurring_messages SET {columns} WHERE id = ?", values
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Cola de anuncios (usada por el bot anunciador -> bot de moderación)
    # ------------------------------------------------------------------ #
    async def create_broadcast(
        self, content_type: str, text: Optional[str], entities: str,
        file_id: Optional[str], buttons: str, created_by: int, target: str = "groups",
        target_group_ids: str = "[]", pin_enabled: bool = False, pin_silent: bool = True,
    ) -> int:
        cursor = await self.conn.execute(
            """
            INSERT INTO broadcast_queue
                (content_type, text, entities, file_id, buttons, status, created_by, created_at,
                 target, target_group_ids, pin_enabled, pin_silent)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
            """,
            (
                content_type, text, entities, file_id, buttons, created_by, int(time.time()),
                target, target_group_ids, int(pin_enabled), int(pin_silent),
            ),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_pending_broadcasts(self) -> list["BroadcastMessage"]:
        cursor = await self.conn.execute(
            "SELECT * FROM broadcast_queue WHERE status = 'pending' ORDER BY id"
        )
        rows = await cursor.fetchall()
        return [_row_to_broadcast(row) for row in rows]

    async def mark_broadcast_sent(self, broadcast_id: int, sent_count: int, failed_count: int) -> None:
        await self.conn.execute(
            """
            UPDATE broadcast_queue
            SET status = 'sent', sent_at = ?, sent_count = ?, failed_count = ?
            WHERE id = ?
            """,
            (int(time.time()), sent_count, failed_count, broadcast_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # CEO Cleaner: limpieza automática (handlers/auto_cleaner.py y ceo_cleaner/)
    # ------------------------------------------------------------------ #
    _CLEANER_COLUMNS = {
        "enabled", "start_hour", "start_minute", "interval_minutes", "timezone",
        "next_run_at", "last_run_at", "last_status", "last_cleaned_id", "updated_by",
    }

    async def get_cleaner_config(self, group_id: int, default_tz: str = "America/Managua") -> CleanerConfig:
        cursor = await self.conn.execute("SELECT * FROM cleaner_config WHERE group_id = ?", (group_id,))
        row = await cursor.fetchone()
        if row is None:
            return CleanerConfig(group_id=group_id, timezone=default_tz)
        return _row_to_cleaner_config(row)

    async def update_cleaner_config(self, group_id: int, default_tz: str = "America/Managua", **fields) -> None:
        bad = set(fields) - self._CLEANER_COLUMNS
        if bad:
            raise ValueError(f"Columnas de cleaner_config no permitidas: {sorted(bad)}")
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO cleaner_config (group_id, timezone, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(group_id) DO NOTHING",
            (group_id, default_tz, now),
        )
        if fields:
            sets = ", ".join(f"{col} = ?" for col in fields)
            await self.conn.execute(
                f"UPDATE cleaner_config SET {sets}, updated_at = ? WHERE group_id = ?",
                (*fields.values(), now, group_id),
            )
        await self.conn.commit()

    async def get_enabled_cleaner_configs(self) -> list[CleanerConfig]:
        cursor = await self.conn.execute("SELECT * FROM cleaner_config WHERE enabled = 1")
        return [_row_to_cleaner_config(r) for r in await cursor.fetchall()]

    async def get_due_cleaner_configs(self, now: int) -> list[CleanerConfig]:
        cursor = await self.conn.execute(
            "SELECT * FROM cleaner_config WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "ORDER BY next_run_at",
            (now,),
        )
        return [_row_to_cleaner_config(r) for r in await cursor.fetchall()]

    async def touch_cleaner_mark(self, chat_id: int, bucket: int, message_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO cleaner_marks (chat_id, bucket, min_message_id) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id, bucket) DO UPDATE SET "
            "min_message_id = MIN(min_message_id, excluded.min_message_id)",
            (chat_id, bucket, message_id),
        )
        await self.conn.commit()

    async def get_cleaner_min_mark(self, chat_id: int) -> Optional[int]:
        cursor = await self.conn.execute(
            "SELECT MIN(min_message_id) AS m FROM cleaner_marks WHERE chat_id = ?", (chat_id,)
        )
        row = await cursor.fetchone()
        return row["m"] if row and row["m"] is not None else None

    async def clear_cleaner_marks(self, chat_id: int) -> None:
        await self.conn.execute("DELETE FROM cleaner_marks WHERE chat_id = ?", (chat_id,))
        await self.conn.commit()

    async def create_cleaner_job(self, group_id: int, nonce: str, signature: str, requested_at: int) -> Optional[int]:
        """None si ya hay una limpieza pendiente/en curso en ese grupo."""
        try:
            cursor = await self.conn.execute(
                "INSERT INTO cleaner_jobs (group_id, status, nonce, signature, requested_at) "
                "VALUES (?, 'pending', ?, ?, ?)",
                (group_id, nonce, signature, requested_at),
            )
            await self.conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            await self.conn.rollback()
            return None

    async def claim_cleaner_job(self) -> Optional[CleanerJob]:
        cursor = await self.conn.execute(
            "SELECT * FROM cleaner_jobs WHERE status = 'pending' ORDER BY id LIMIT 1"
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        cursor = await self.conn.execute(
            "UPDATE cleaner_jobs SET status = 'running', started_at = ? WHERE id = ? AND status = 'pending'",
            (int(time.time()), row["id"]),
        )
        await self.conn.commit()
        if cursor.rowcount != 1:
            return None
        return CleanerJob(
            id=row["id"], group_id=row["group_id"], nonce=row["nonce"],
            signature=row["signature"], requested_at=row["requested_at"],
        )

    async def finish_cleaner_job(self, job_id: int, status: str, error: Optional[str] = None) -> None:
        await self.conn.execute(
            "UPDATE cleaner_jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
            (status, int(time.time()), (error or None), job_id),
        )
        await self.conn.commit()

    async def expire_cleaner_jobs(self, pending_ttl: int, running_ttl: int) -> int:
        """Cancela trabajos que nadie tomó a tiempo, marca como fallidos los
        interrumpidos y borra el registro de trabajos terminados hace más de 90 días."""
        now = int(time.time())
        c1 = await self.conn.execute(
            "UPDATE cleaner_jobs SET status = 'cancelled', finished_at = ?, "
            "error = 'expirada: CEO Cleaner no la tomó a tiempo' "
            "WHERE status = 'pending' AND requested_at <= ?",
            (now, now - pending_ttl),
        )
        c2 = await self.conn.execute(
            "UPDATE cleaner_jobs SET status = 'failed', finished_at = ?, error = 'interrumpida' "
            "WHERE status = 'running' AND started_at <= ?",
            (now, now - running_ttl),
        )
        await self.conn.execute(
            "DELETE FROM cleaner_jobs WHERE status NOT IN ('pending', 'running') AND finished_at < ?",
            (now - 90 * 86400,),
        )
        await self.conn.commit()
        return (c1.rowcount or 0) + (c2.rowcount or 0)

    # ------------------------------------------------------------------ #
    # Mensajes secretos (modo en línea, estilo @mensajesecretobot)
    # ------------------------------------------------------------------ #
    async def create_secret_message(
        self, author_id: int, author_name: str, author_username: Optional[str],
        targets: list[str], text: str, self_destruct: bool,
    ) -> int:
        clean_targets = ",".join(sorted({t.lstrip("@").lower() for t in targets if t}))
        cursor = await self.conn.execute(
            """
            INSERT INTO secret_messages
                (inline_message_id, author_id, author_name, author_username,
                 targets, text, self_destruct, created_at)
            VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                author_id, author_name, author_username.lower() if author_username else None,
                clean_targets, text, int(self_destruct), int(time.time()),
            ),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_secret_message(self, secret_id: int) -> Optional[SecretMessage]:
        cursor = await self.conn.execute(
            "SELECT * FROM secret_messages WHERE id = ?", (secret_id,)
        )
        row = await cursor.fetchone()
        return _row_to_secret_message(row) if row else None

    async def save_inline_message_id(self, secret_id: int, inline_message_id: str) -> None:
        """El modo en línea no nos dice dónde quedó el mensaje al enviarse;
        recién lo sabemos cuando llega el primer callback (botón tocado),
        así que lo guardamos ahí para poder editarlo más adelante (ej. desde
        el chat privado, al usar '✏️ Editar mensaje')."""
        await self.conn.execute(
            "UPDATE secret_messages SET inline_message_id = COALESCE(inline_message_id, ?) WHERE id = ?",
            (inline_message_id, secret_id),
        )
        await self.conn.commit()

    async def mark_secret_read(
        self, secret_id: int, reader_id: int, reader_name: str, wipe_text: bool,
    ) -> None:
        if wipe_text:
            await self.conn.execute(
                """
                UPDATE secret_messages
                SET read_at = ?, read_by_id = ?, read_by_name = ?, text = NULL
                WHERE id = ?
                """,
                (int(time.time()), reader_id, reader_name, secret_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE secret_messages
                SET read_at = ?, read_by_id = ?, read_by_name = ?
                WHERE id = ?
                """,
                (int(time.time()), reader_id, reader_name, secret_id),
            )
        await self.conn.commit()

    async def update_secret_text(self, secret_id: int, text: str) -> None:
        await self.conn.execute(
            "UPDATE secret_messages SET text = ? WHERE id = ?", (text, secret_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Donaciones en Telegram Stars (/donar)
    # ------------------------------------------------------------------ #
    async def log_donation(
        self, user_id: int, name: str, username: Optional[str],
        chat_id: Optional[int], amount: int, charge_id: Optional[str],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO donations (user_id, name, username, chat_id, amount, telegram_payment_charge_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, name, username, chat_id, amount, charge_id, int(time.time())),
        )
        await self.conn.commit()

    async def get_total_donated_by(self, user_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM donations WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    # ------------------------------------------------------------------ #
    # Solicitudes de ingreso pendientes (/aceptar)
    # ------------------------------------------------------------------ #
    async def record_join_request(
        self, chat_id: int, user_id: int, name: str, username: Optional[str],
        requested_at: Optional[int] = None,
    ) -> None:
        # `welcomed` vale por solicitud: se conserva solo si es la misma
        # (misma fecha); una solicitud nueva vuelve a recibir bienvenida.
        await self.conn.execute(
            """
            INSERT INTO join_requests (chat_id, user_id, name, username, requested_at, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                name = excluded.name,
                username = excluded.username,
                welcomed = CASE WHEN join_requests.requested_at = excluded.requested_at
                                THEN join_requests.welcomed ELSE 0 END,
                requested_at = excluded.requested_at,
                status = 'pending'
            """,
            (chat_id, user_id, name, username, requested_at or int(time.time())),
        )
        await self.conn.commit()

    async def mark_join_request_welcomed(self, chat_id: int, user_id: int) -> None:
        await self.conn.execute(
            "UPDATE join_requests SET welcomed = 1 WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        await self.conn.commit()

    async def was_join_request_welcomed(self, chat_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT welcomed FROM join_requests WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cursor.fetchone()
        return bool(row["welcomed"]) if row else False

    async def count_pending_join_requests(self, chat_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM join_requests WHERE chat_id = ? AND status = 'pending'", (chat_id,)
        )
        row = await cursor.fetchone()
        return int(row["c"]) if row else 0

    async def get_pending_join_requests(
        self, chat_id: int, limit: Optional[int] = None
    ) -> list[tuple[int, str, Optional[str]]]:
        query = (
            "SELECT user_id, name, username FROM join_requests "
            "WHERE chat_id = ? AND status = 'pending' ORDER BY requested_at ASC"
        )
        params: list = [chat_id]
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        cursor = await self.conn.execute(query, params)
        rows = await cursor.fetchall()
        return [(row["user_id"], row["name"], row["username"]) for row in rows]

    async def set_join_requests_status_bulk(self, chat_id: int, user_ids: list[int], status: str) -> None:
        if not user_ids:
            return
        await self.conn.executemany(
            "UPDATE join_requests SET status = ? WHERE chat_id = ? AND user_id = ?",
            [(status, chat_id, uid) for uid in user_ids],
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Reportes (/reportar y "@admin")
    # ------------------------------------------------------------------ #
    async def add_report(
        self,
        group_id: int,
        group_title: Optional[str],
        reporter_id: int,
        reporter_name: str,
        reported_id: Optional[int],
        reported_name: Optional[str],
        message_id: Optional[int],
        message_link: Optional[str],
        reason: Optional[str],
        source: str,
    ) -> int:
        cursor = await self.conn.execute(
            """
            INSERT INTO reports
                (group_id, group_title, reporter_id, reporter_name, reported_id, reported_name,
                 message_id, message_link, reason, source, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                group_id, group_title, reporter_id, reporter_name, reported_id, reported_name,
                message_id, message_link, reason, source, int(time.time()),
            ),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_report(self, report_id: int) -> Optional[Report]:
        cursor = await self.conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,))
        row = await cursor.fetchone()
        return _row_to_report(row) if row else None

    async def set_report_status(self, report_id: int, status: str, resolved_by: Optional[int]) -> None:
        await self.conn.execute(
            "UPDATE reports SET status = ?, resolved_by = ?, resolved_at = ? WHERE id = ?",
            (status, resolved_by, int(time.time()) if status == "resolved" else None, report_id),
        )
        await self.conn.commit()

    async def add_report_notification(self, report_id: int, admin_id: int, message_id: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO report_notifications (report_id, admin_id, message_id)
            VALUES (?, ?, ?)
            ON CONFLICT(report_id, admin_id) DO UPDATE SET message_id = excluded.message_id
            """,
            (report_id, admin_id, message_id),
        )
        await self.conn.commit()

    async def get_report_notifications(self, report_id: int) -> list[tuple[int, int]]:
        cursor = await self.conn.execute(
            "SELECT admin_id, message_id FROM report_notifications WHERE report_id = ?", (report_id,)
        )
        rows = await cursor.fetchall()
        return [(row["admin_id"], row["message_id"]) for row in rows]

    # ------------------------------------------------------------------ #
    # Captcha de edad
    # ------------------------------------------------------------------ #
    async def get_captcha_state(self, group_id: int, user_id: int) -> Optional[CaptchaState]:
        cursor = await self.conn.execute(
            "SELECT * FROM captcha_state WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        row = await cursor.fetchone()
        return _row_to_captcha_state(row) if row else None

    async def start_captcha(
        self, group_id: int, user_id: int, user_name: Optional[str],
        username: Optional[str], group_title: Optional[str],
    ) -> None:
        """Crea la fila 'pending' para este (grupo, usuario). Si ya existe
        una fila (pending/passed/rejected) no hace nada, para no pisar un
        estado ya resuelto."""
        await self.conn.execute(
            """
            INSERT INTO captcha_state (group_id, user_id, status, user_name, username, group_title, created_at)
            VALUES (?, ?, 'pending', ?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO NOTHING
            """,
            (group_id, user_id, user_name, username, group_title, int(time.time())),
        )
        await self.conn.commit()

    async def set_captcha_notice(self, group_id: int, user_id: int, message_id: int) -> None:
        """Guarda el message_id del aviso público mandado en el GRUPO (cuando
        no se le pudo mandar el DM), para poder borrarlo apenas se resuelva
        la verificación."""
        await self.conn.execute(
            "UPDATE captcha_state SET notice_message_id = ? WHERE group_id = ? AND user_id = ?",
            (message_id, group_id, user_id),
        )
        await self.conn.commit()

    async def get_pending_captcha_for_user(self, user_id: int) -> Optional[CaptchaState]:
        """Busca la verificación de edad pendiente más reciente de este
        usuario (en cualquier grupo), para poder resolverla apenas
        responda por privado."""
        cursor = await self.conn.execute(
            "SELECT * FROM captcha_state WHERE user_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        row = await cursor.fetchone()
        return _row_to_captcha_state(row) if row else None

    async def resolve_captcha(self, group_id: int, user_id: int, status: str, age: Optional[int]) -> None:
        await self.conn.execute(
            "UPDATE captcha_state SET status = ?, age = ?, resolved_at = ? WHERE group_id = ? AND user_id = ?",
            (status, age, int(time.time()), group_id, user_id),
        )
        await self.conn.commit()

    async def clear_captcha_state(self, group_id: int, user_id: int) -> None:
        """Permite volver a captarlo (ej. si un admin quiere reintentar)."""
        await self.conn.execute(
            "DELETE FROM captcha_state WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Votaciones (handlers/votaciones.py) — votación abierta con @usuario
    # ------------------------------------------------------------------ #
    async def create_votacion(
        self, group_id: int, title: str, photo_file_id: str | None, duration_secs: int, created_by: int,
    ) -> int:
        cursor = await self.conn.execute(
            "INSERT INTO votaciones (group_id, title, photo_file_id, duration_secs, status, created_by, created_at) "
            "VALUES (?, ?, ?, ?, 'draft', ?, ?)",
            (group_id, title, photo_file_id, duration_secs, created_by, int(time.time())),
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_votacion(self, vid: int) -> aiosqlite.Row | None:
        cursor = await self.conn.execute("SELECT * FROM votaciones WHERE id = ?", (vid,))
        return await cursor.fetchone()

    async def list_votaciones(self, group_id: int) -> list[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT * FROM votaciones WHERE group_id = ? ORDER BY id", (group_id,)
        )
        return list(await cursor.fetchall())

    async def get_active_votaciones(self, group_id: int | None = None) -> list[aiosqlite.Row]:
        if group_id is None:
            cursor = await self.conn.execute("SELECT * FROM votaciones WHERE status = 'active' ORDER BY id")
        else:
            cursor = await self.conn.execute(
                "SELECT * FROM votaciones WHERE status = 'active' AND group_id = ? ORDER BY id", (group_id,)
            )
        return list(await cursor.fetchall())

    async def update_votacion(
        self, vid: int, *, title: str | None = None, duration_secs: int | None = None,
        max_choices: int | None = None, photo_file_id: str | None = None, clear_photo: bool = False,
    ) -> None:
        if title is not None:
            await self.conn.execute("UPDATE votaciones SET title = ? WHERE id = ?", (title, vid))
        if max_choices is not None:
            await self.conn.execute("UPDATE votaciones SET max_choices = ? WHERE id = ?", (max_choices, vid))
        if photo_file_id is not None:
            await self.conn.execute("UPDATE votaciones SET photo_file_id = ? WHERE id = ?", (photo_file_id, vid))
        if clear_photo:
            await self.conn.execute("UPDATE votaciones SET photo_file_id = NULL WHERE id = ?", (vid,))
        if duration_secs is not None:
            # Si ya está activa, el cierre automático se recalcula desde el lanzamiento.
            await self.conn.execute(
                "UPDATE votaciones SET duration_secs = ?, "
                "closes_at = CASE WHEN status = 'active' AND ? > 0 THEN launched_at + ? "
                "WHEN status = 'active' THEN NULL ELSE closes_at END WHERE id = ?",
                (duration_secs, duration_secs, duration_secs, vid),
            )
        await self.conn.commit()

    async def delete_votacion(self, vid: int) -> None:
        await self.conn.execute("DELETE FROM votacion_choices WHERE votacion_id = ?", (vid,))
        await self.conn.execute("DELETE FROM votacion_ballots WHERE votacion_id = ?", (vid,))
        await self.conn.execute("DELETE FROM votaciones WHERE id = ?", (vid,))
        await self.conn.commit()

    async def launch_votacion(self, vid: int) -> bool:
        """draft -> active. False si no estaba en borrador (evita doble lanzamiento)."""
        now = int(time.time())
        cursor = await self.conn.execute(
            "UPDATE votaciones SET status = 'active', launched_at = ?, "
            "closes_at = CASE WHEN duration_secs > 0 THEN ? + duration_secs ELSE NULL END "
            "WHERE id = ? AND status = 'draft'",
            (now, now, vid),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def revert_votacion_to_draft(self, vid: int) -> None:
        await self.conn.execute(
            "UPDATE votaciones SET status = 'draft', launched_at = NULL, closes_at = NULL "
            "WHERE id = ? AND status = 'active'", (vid,),
        )
        await self.conn.commit()

    async def set_votacion_group_message(self, vid: int, message_id: int) -> None:
        await self.conn.execute("UPDATE votaciones SET group_message_id = ? WHERE id = ?", (message_id, vid))
        await self.conn.commit()

    async def close_votacion(self, vid: int, closed_by: int | None, reason: str) -> bool:
        """active -> closed de forma atómica. False si ya estaba cerrada
        (así el cierre manual y el automático nunca se pisan)."""
        cursor = await self.conn.execute(
            "UPDATE votaciones SET status = 'closed', closed_at = ?, closed_by = ?, close_reason = ? "
            "WHERE id = ? AND status = 'active'",
            (int(time.time()), closed_by, reason, vid),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def set_votacion_results_sent_to(self, vid: int, user_id: int) -> None:
        await self.conn.execute("UPDATE votaciones SET results_sent_to = ? WHERE id = ?", (user_id, vid))
        await self.conn.commit()

    async def get_expired_votaciones(self) -> list[aiosqlite.Row]:
        cursor = await self.conn.execute(
            "SELECT * FROM votaciones WHERE status = 'active' AND closes_at IS NOT NULL AND closes_at <= ?",
            (int(time.time()),),
        )
        return list(await cursor.fetchall())

    async def has_voted(self, vid: int, voter_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM votacion_ballots WHERE votacion_id = ? AND voter_id = ?", (vid, voter_id)
        )
        return await cursor.fetchone() is not None

    async def cast_ballot(self, vid: int, voter_id: int, options: list[tuple[str, str]]) -> bool:
        """Guarda la papeleta completa. options = [(clave_normalizada, texto)].
        Puede ser un @usuario o cualquier texto (ej. "mejor pelea"). False si
        esa persona ya había votado en esta votación."""
        try:
            await self.conn.execute(
                "INSERT INTO votacion_ballots (votacion_id, voter_id, voted_at) VALUES (?, ?, ?)",
                (vid, voter_id, int(time.time())),
            )
            for key, label in options:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO votacion_choices (votacion_id, voter_id, username, label) "
                    "VALUES (?, ?, ?, ?)",
                    (vid, voter_id, key, label),
                )
            await self.conn.commit()
            return True
        except aiosqlite.IntegrityError:
            await self.conn.rollback()
            return False

    async def get_votacion_counts(self, vid: int) -> list[tuple[str, int]]:
        """(texto a mostrar, veces que se votó), de mayor a menor. Los votos
        iguales (sin importar mayúsculas/acentos/@) se suman juntos."""
        cursor = await self.conn.execute(
            "SELECT COALESCE(MIN(label), '@' || username) AS shown, COUNT(*) AS votes "
            "FROM votacion_choices WHERE votacion_id = ? "
            "GROUP BY username ORDER BY votes DESC, username", (vid,),
        )
        return [(r["shown"], r["votes"]) for r in await cursor.fetchall()]

    async def count_votacion_voters(self, vid: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM votacion_ballots WHERE votacion_id = ?", (vid,)
        )
        return (await cursor.fetchone())["c"]
