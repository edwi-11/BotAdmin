"""
payments/ton_client.py — lectura on-chain de TON/USDT vía TonAPI (solo httpx, sin dependencias nuevas).

Se consultan los eventos de la wallet receptora (`/v2/accounts/{wallet}/events`) y se extraen las
transferencias entrantes de TON (TonTransfer) y de USDT (JettonTransfer). Cada transferencia trae un
identificador único (`event_id:índice`) que se guarda en payments.provider_ref (índice único):
esa es la barrera contra transacciones duplicadas.
"""
from __future__ import annotations

import base64
import binascii
import logging
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .base import PaymentError

logger = logging.getLogger(__name__)

TONAPI = "https://tonapi.io"
_CACHE_TTL = 8.0
_events_cache: dict[str, tuple[float, list]] = {}


def normalize_address(addr: str) -> str:
    """Devuelve la forma cruda 'workchain:hex' de una dirección (cruda o amigable base64)."""
    addr = (addr or "").strip()
    if not addr:
        return ""
    if ":" in addr:
        wc, _, h = addr.partition(":")
        return f"{int(wc)}:{h.lower()}"
    try:
        raw = base64.urlsafe_b64decode(addr + "=" * (-len(addr) % 4))
    except (binascii.Error, ValueError):
        return addr.lower()
    if len(raw) != 36:
        return addr.lower()
    wc = raw[1] if raw[1] < 128 else raw[1] - 256
    return f"{wc}:{raw[2:34].hex()}"


@dataclass
class Incoming:
    ref: str                  # identificador único de la transferencia
    amount: int               # nanoTON o micro-USDT
    comment: str
    timestamp: int
    sender: str


def _headers(cfg) -> dict:
    return {"Authorization": f"Bearer {cfg.tonapi_key}"} if cfg.tonapi_key else {}


async def fetch_events(cfg) -> list[dict]:
    key = cfg.ton_wallet
    cached = _events_cache.get(key)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return cached[1]
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{TONAPI}/v2/accounts/{key}/events", params={"limit": 100}, headers=_headers(cfg))
    if r.status_code != 200:
        raise PaymentError(f"TonAPI respondió {r.status_code}")
    events = r.json().get("events", [])
    _events_cache[key] = (time.time(), events)
    return events


async def fetch_ton_usd_rate(cfg) -> float:
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(f"{TONAPI}/v2/rates", params={"tokens": "ton", "currencies": "usd"},
                             headers=_headers(cfg))
    if r.status_code != 200:
        raise PaymentError("No pude obtener la cotización de TON. Intenta de nuevo en unos minutos.")
    try:
        rate = float(r.json()["rates"]["TON"]["prices"]["USD"])
    except (KeyError, ValueError, TypeError):
        raise PaymentError("Cotización de TON no disponible.")
    if rate <= 0:
        raise PaymentError("Cotización de TON no válida.")
    return rate


def incoming_ton(events: list[dict], wallet: str) -> list[Incoming]:
    wallet_raw, out = normalize_address(wallet), []
    for ev in events:
        if ev.get("in_progress"):
            continue
        for i, act in enumerate(ev.get("actions", [])):
            if act.get("type") != "TonTransfer" or act.get("status") != "ok":
                continue
            t = act.get("TonTransfer") or {}
            if normalize_address((t.get("recipient") or {}).get("address", "")) != wallet_raw:
                continue
            out.append(Incoming(f"{ev['event_id']}:{i}", int(t.get("amount", 0)), (t.get("comment") or "").strip(),
                                int(ev.get("timestamp", 0)), (t.get("sender") or {}).get("address", "")))
    return out


def incoming_usdt(events: list[dict], wallet: str, jetton_master: str) -> list[Incoming]:
    wallet_raw, master_raw, out = normalize_address(wallet), normalize_address(jetton_master), []
    for ev in events:
        if ev.get("in_progress"):
            continue
        for i, act in enumerate(ev.get("actions", [])):
            if act.get("type") != "JettonTransfer" or act.get("status") != "ok":
                continue
            t = act.get("JettonTransfer") or {}
            if normalize_address((t.get("recipient") or {}).get("address", "")) != wallet_raw:
                continue
            if normalize_address((t.get("jetton") or {}).get("address", "")) != master_raw:
                continue
            out.append(Incoming(f"{ev['event_id']}:{i}", int(t.get("amount", 0)), (t.get("comment") or "").strip(),
                                int(ev.get("timestamp", 0)), (t.get("sender") or {}).get("address", "")))
    return out


def match_order(order: dict, incoming: list[Incoming]) -> Optional[Incoming]:
    """Una transferencia corresponde al pedido si: es posterior a su creación, el importe es EXACTO
    y el comentario es el código del pedido (o viene vacío, caso en que el importe único lo identifica;
    el jitter por pedido evita colisiones entre pedidos abiertos)."""
    code = order["order_code"]
    for inc in incoming:
        if inc.timestamp < order["created_at"] - 120:
            continue
        if inc.amount != int(order["amount_native"]):
            continue
        if inc.comment and inc.comment != code:
            continue
        return inc
    return None
