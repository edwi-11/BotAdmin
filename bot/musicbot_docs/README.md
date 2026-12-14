# Bot de Telegram: CUR · LY · buscador de YouTube

Bot en Python (python-telegram-bot 21.x, SQLite, yt-dlp, FFmpeg) con:

- **`cur`** – muestra la canción que cada usuario está escuchando en Last.fm, con imagen/GIF, enlaces reales y botón `🔥 N` persistente.
- **`ly`** – letra de LRCLIB; si es sincronizada (LRC) resalta la línea aproximada y muestra ~4 líneas.
- **Vinculación por usuario** con la autorización web de Last.fm (nunca se piden contraseñas).
- **Buscador inline de YouTube**: `@TuBot nombre de canción o artista`.

## 1. Cómo funciona

| Función | Detalle |
|---|---|
| Disparadores | `cur` y `ly` escritos sin `/` (también `/cur` y `/ly`), en grupos y en privado. |
| Fuente de «qué suena» | **Solo Last.fm** (`user.getRecentTracks`, pista con `nowplaying=true`). Sin Spotify/Apple Music API ni app Android. |
| Letras | **Solo LRCLIB**. Prioriza `syncedLyrics`; si solo hay `plainLyrics`, las muestra *sin* simular sincronización. |
| Respuesta de CUR | Responde al mensaje original (`reply_parameters` → `reply_to_message_id`), nombre del usuario enlazado a su perfil de Telegram (`tg://user?id=`), título/artista/álbum con enlaces devueltos por la API de Last.fm (no se construye ninguna URL a mano). |
| Imagen de CUR | 1) GIF relacionado con el artista vía Giphy **si defines `GIPHY_API_KEY`** (solo se acepta si el artista aparece en el título/slug del GIF); 2) portada oficial del álbum (Last.fm); 3) solo texto. |
| 🔥 | Tabla `fires` con clave `(publicación, usuario)` y `track_id`: un usuario no puede sumar dos veces en la misma publicación. El botón se actualiza con el total guardado en SQLite. |
| Duplicados | Tabla `handled_commands`: cada mensaje se procesa una sola vez, incluso tras reinicios. |
| Desvincular | Borra la clave de sesión, **conserva** historial, publicaciones y 🔥. |

### Sobre la sincronización de `ly` (es una estimación)

Last.fm **no** informa la posición real. El bot estima el inicio de la pista así: (1) marca de tiempo del scrobble anterior + su duración; (2) inicio estimado guardado de una consulta previa de la misma pista; (3) si no hay datos, asume que acaba de empezar. Si pausas, saltas o escuchas de forma discontinua, la línea resaltada puede desviarse. Cada mensaje lo indica como «estimado» y nunca lo presenta como dato exacto.

## 2. Requisitos previos

1. **Bot de Telegram** con [@BotFather](https://t.me/BotFather):
   - `/newbot` → guarda el token.
   - `/setprivacy` → **Disable** (imprescindible para que el bot lea `cur` y `ly` sin `/` en grupos).
   - `/setinline` → activa el modo inline y pon un texto de ayuda (p. ej. «canción o artista»).
   - `/setinlinefeedback` → **Enabled / 100 %** (necesario para entregar el MP3 tras elegir un resultado).
2. **API de Last.fm**: crea una cuenta de API en <https://www.last.fm/api/account/create> y copia *API key* y *Shared secret*. Para el campo «Callback URL» puedes dejarlo vacío: el flujo usa el botón «Ya autoricé».
3. (Opcional) clave de Giphy para GIFs.

## 3. Instalación en Ubuntu 22.04 / 24.04

### Automática

```bash
sudo bash scripts/install_ubuntu.sh
sudo nano /opt/musicbot/.env          # rellena TELEGRAM_BOT_TOKEN, LASTFM_API_KEY, LASTFM_API_SECRET
sudo systemctl enable --now musicbot
journalctl -u musicbot -f
```

### Manual

```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip ffmpeg sqlite3
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env
python -m musicbot
```

## 4. Uso

1. En privado con el bot: `/vincular` → **Autorizar en Last.fm** → «Permitir» → **Ya autoricé**.
   `/cuenta` muestra la cuenta; **Cambiar cuenta** repite el proceso; `/desvincular` la desvincula.
2. En cualquier chat: escribe `cur` o `ly`.
3. Inline: `@TuBot daft punk one more time`.

Cada usuario consulta **su propia** cuenta: el bot usa la cuenta vinculada al `user.id` de quien escribe.

## 5. Buscador de YouTube y MP3

- La búsqueda usa **solo YouTube** (vía `yt-dlp`, sin API key) y muestra miniatura, título, canal y duración. Resultados cacheados 10 min en memoria.
- Al elegir un resultado, si la descarga está permitida, el mensaje se edita con el audio (`InputMediaAudio`) mostrando título y artista/canal. Flujo: yt-dlp descarga el mejor audio → **FFmpeg** convierte a MP3 → el bot lo sube a `STORAGE_CHAT_ID` (o al privado del usuario) para obtener su `file_id` (Telegram `sendAudio`) → se guarda en `audio_cache` → se reutiliza sin reprocesar.
- Límites: `AUDIO_MAX_MB` (≤ 50, límite de Telegram), `AUDIO_MAX_SECONDS`, rechazo de directos, control de errores de descarga/FFmpeg/subida y mensajes claros al usuario.

### Aviso sobre derechos

Por defecto **`AUDIO_DOWNLOAD_ENABLED=false`**: el buscador solo devuelve el enlace del video. La descarga y conversión únicamente se ejecutan cuando el operador la activa, y puede limitarse con:

- `AUDIO_ALLOWED_USER_IDS` — solo esos usuarios.
- `AUDIO_REQUIRE_CC_LICENSE=true` — solo videos con licencia Creative Commons declarada en YouTube.

Descargar contenido de YouTube puede incumplir sus condiciones de servicio o los derechos de autor del material. Activarlo es responsabilidad exclusiva de quien opera el bot, que debe contar con autorización para los contenidos que procese.

### Notas operativas de yt-dlp

YouTube cambia con frecuencia. Mantén `yt-dlp` actualizado (`scripts/update_ytdlp.sh`, por ejemplo en un cron semanal). Según la versión y la región, yt-dlp puede requerir componentes adicionales (p. ej. un entorno JavaScript); consulta su documentación si las búsquedas o descargas empiezan a fallar.

## 6. Estructura

```
musicbot/
  main.py            registro de handlers y polling
  config.py          variables de entorno
  db.py              SQLite (usuarios, cuentas, historial, fuegos, cachés, progreso)
  lastfm.py          cliente Last.fm (firma md5, auth web, now playing, track.getInfo)
  lrclib.py / lrc.py cliente LRCLIB y parser LRC
  progress.py        estimación del progreso
  images.py          GIF (Giphy opcional)
  youtube.py         búsqueda en YouTube
  audio.py           descarga + FFmpeg + caché
  formatting.py      mensajes HTML
  handlers/          account · cur · ly · inline
tests/               pruebas unitarias
deploy/ scripts/     systemd, instalación, backup, actualización de yt-dlp
```

## 7. Base de datos

SQLite en `DATABASE_PATH` (modo WAL). Tablas: `users`, `lastfm_accounts`, `pending_links`, `tracks` (caché de canciones), `listens` (historial), `track_state` (progreso), `lyrics_cache`, `posts`, `fires`, `handled_commands`, `audio_cache`. Copia de seguridad: `scripts/backup_db.sh`.

## 8. Pruebas

```bash
pip install pytest
python -m pytest tests
```

Las pruebas cubren parser LRC, estimación de progreso, firma de Last.fm, análisis de respuestas, base de datos (🔥 únicos y persistentes, desvinculación sin pérdida de historial, deduplicación), formato de mensajes, configuración y el flujo de los handlers con un Telegram simulado.

## 9. Solución de problemas

| Síntoma | Causa probable |
|---|---|
| `cur` no responde en grupos | Privacidad del bot activa: `/setprivacy` → Disable en BotFather (y vuelve a añadir el bot al grupo). |
| «Aún no has autorizado…» | Pulsaste «Ya autoricé» antes de aceptar en Last.fm. |
| «No encontré música reproduciéndose» | Tu reproductor no hace scrobble en tiempo real o el perfil oculta la actividad. |
| El audio inline no llega | Falta `/setinlinefeedback`, o el usuario no abrió el bot en privado y no hay `STORAGE_CHAT_ID`. |
| Búsquedas/descargas fallan de golpe | Actualiza `yt-dlp`. |
