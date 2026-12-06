"""
ads_config.py
Configuración del sistema de publicidad por suscripción (todo viene del .env;
ninguna credencial vive en el código). Ver .env.example y README_PUBLICIDAD.md.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from config import BASE_DIR, settings


def _ids(raw: str) -> frozenset[int]:
    out: set[int] = set()
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            out.add(int(chunk))
    return frozenset(out)


def _int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class AdsConfig:
    # Quién administra el negocio de publicidad (si no se define, se usan los OWNER_IDS del bot).
    bot_token: str            # token propio del bot de publicidad (ADS_BOT_TOKEN)
    admin_ids: frozenset[int]
    # Grupo/canal donde se publican los anuncios (el bot debe estar dentro con permiso de enviar).
    target_chat_id: int
    group_name: str
    tz: ZoneInfo
    receipts_dir: Path
    backups_dir: Path
    backup_keep: int
    # --- PayPal (Orders API) ---
    paypal_client_id: str
    paypal_secret: str
    paypal_env: str           # "live" | "sandbox"
    # --- TON / USDT (verificación on-chain vía TonAPI) ---
    ton_wallet: str           # dirección que recibe TON y USDT
    tonapi_key: str           # opcional (sube el límite de peticiones)
    usdt_jetton_master: str   # master del USDT en TON (por defecto el oficial)
    order_ttl_minutes: int    # vigencia de un pedido sin pagar

    @property
    def paypal_enabled(self) -> bool:
        return bool(self.paypal_client_id and self.paypal_secret)

    @property
    def ton_enabled(self) -> bool:
        return bool(self.ton_wallet)

    @property
    def paypal_base(self) -> str:
        return "https://api-m.paypal.com" if self.paypal_env == "live" else "https://api-m.sandbox.paypal.com"


# Master oficial de USDT en TON (Tether). Se puede sobrescribir con USDT_JETTON_MASTER.
DEFAULT_USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"


def load_ads_config() -> AdsConfig:
    admin_ids = _ids(os.getenv("ADMIN_IDS", "")) or frozenset(settings.owner_ids)
    try:
        tz = ZoneInfo((os.getenv("ADS_TZ") or "America/Managua").strip())
    except Exception:
        tz = ZoneInfo("UTC")
    return AdsConfig(
        bot_token=(os.getenv("ADS_BOT_TOKEN") or "").strip(),
        admin_ids=admin_ids,
        target_chat_id=int((os.getenv("ADS_TARGET_CHAT_ID") or "0").strip() or 0),
        group_name=(os.getenv("ADS_GROUP_NAME") or "nuestro grupo").strip(),
        tz=tz,
        receipts_dir=BASE_DIR / "receipts",
        backups_dir=BASE_DIR / "backups",
        backup_keep=_int("ADS_BACKUP_KEEP", 7),
        paypal_client_id=(os.getenv("PAYPAL_CLIENT_ID") or "").strip(),
        paypal_secret=(os.getenv("PAYPAL_SECRET") or "").strip(),
        paypal_env=((os.getenv("PAYPAL_ENV") or "live").strip().lower()),
        ton_wallet=(os.getenv("TON_WALLET_ADDRESS") or "").strip(),
        tonapi_key=(os.getenv("TONAPI_KEY") or "").strip(),
        usdt_jetton_master=(os.getenv("USDT_JETTON_MASTER") or DEFAULT_USDT_MASTER).strip(),
        order_ttl_minutes=_int("ADS_ORDER_TTL_MINUTES", 60),
    )


ads_cfg = load_ads_config()
