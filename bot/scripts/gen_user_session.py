"""Genera USER_SESSION (cadena de sesión de Pyrogram) para el userbot de voz.
Uso (desde la raíz del proyecto):  python scripts/gen_user_session.py
Pide tu número y el código de Telegram. Copia la cadena impresa al .env como USER_SESSION=...
Trátala como una contraseña: da acceso total a esa cuenta."""
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from pyrogram import Client

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


async def main() -> None:
    async with Client("gen", api_id=int(os.environ["API_ID"]), api_hash=os.environ["API_HASH"], in_memory=True) as app:
        print("\nUSER_SESSION=" + await app.export_session_string())


asyncio.run(main())
