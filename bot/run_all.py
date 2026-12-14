"""
run_all.py
Arranca TODOS los bots a la vez, cada uno en su propio proceso (así cada uno tiene su
propio polling, token y log, igual que si los corrieras por separado):

    main.py            bot de moderación (BOT_TOKEN)             -> siempre
    cleaner_bot.py     CEO Cleaner (CLEANER_BOT_TOKEN)           -> si hay token
    broadcast_bot.py   bot anunciador (BROADCAST_BOT_TOKEN)      -> si hay token
    ads_bot.py         bot de publicidad (ADS_BOT_TOKEN)         -> si hay token
    python -m musicbot bot de música + reproductor VC (MUSIC_BOT_TOKEN; API_ID/API_HASH/USER_SESSION opcionales)

Uso (desde esta carpeta):   python run_all.py
Si un bot se cae se reinicia solo (con espera creciente). Ctrl+C / SIGTERM detiene todos.
Un bot sin token en el .env se omite con un aviso (no tumba a los demás).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


ENV = {**_read_env_file(ROOT / ".env"), **os.environ}

# nombre, comando, variables obligatorias
BOTS = [
    ("moderacion", [sys.executable, "main.py"], ["BOT_TOKEN"]),
    ("cleaner", [sys.executable, "cleaner_bot.py"], ["CLEANER_BOT_TOKEN", "CLEANER_SHARED_SECRET"]),
    ("anunciador", [sys.executable, "broadcast_bot.py"], ["BROADCAST_BOT_TOKEN"]),
    ("publicidad", [sys.executable, "ads_bot.py"], ["ADS_BOT_TOKEN"]),
    ("musica", [sys.executable, "-m", "musicbot"], ["MUSIC_BOT_TOKEN"]),  # incluye /buscar /next /stop y el reproductor VC
]
# Solo se necesita una de estas por bot si hay alternativas (compatibilidad con el token viejo del musicbot).
ALIASES = {"MUSIC_BOT_TOKEN": ["TELEGRAM_BOT_TOKEN"]}

MIN_UPTIME_OK = 60       # si vivió más que esto, se considera estable y se reinicia la espera
MAX_BACKOFF = 60
stopping = False


def _have(var: str) -> bool:
    return any(ENV.get(v, "").strip() for v in [var, *ALIASES.get(var, [])])


class Bot:
    def __init__(self, name: str, cmd: list[str]) -> None:
        self.name, self.cmd = name, cmd
        self.proc: subprocess.Popen | None = None
        self.started = 0.0
        self.backoff = 3
        self.next_start = 0.0

    def start(self) -> None:
        print(f"[run_all] ▶ iniciando {self.name}", flush=True)
        self.started = time.monotonic()
        self.proc = subprocess.Popen(self.cmd, cwd=ROOT)

    def poll(self) -> None:
        if self.proc is None:
            if time.monotonic() >= self.next_start:
                self.start()
            return
        code = self.proc.poll()
        if code is None:
            return
        alive = time.monotonic() - self.started
        self.backoff = 3 if alive > MIN_UPTIME_OK else min(self.backoff * 2, MAX_BACKOFF)
        print(f"[run_all] ⚠ {self.name} terminó (código {code}); reinicio en {self.backoff}s", flush=True)
        self.proc = None
        self.next_start = time.monotonic() + self.backoff

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def _handle_signal(_sig, _frame) -> None:
    global stopping
    stopping = True


def main() -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    bots: list[Bot] = []
    for name, cmd, required in BOTS:
        missing = [v for v in required if not _have(v)]
        if missing:
            print(f"[run_all] — {name} omitido (falta en .env: {', '.join(missing)})", flush=True)
            continue
        bots.append(Bot(name, cmd))
    if not bots:
        print("[run_all] ❌ No hay ningún bot configurado (falta BOT_TOKEN en .env).", flush=True)
        return 1

    for b in bots:
        b.start()
        time.sleep(1)  # escalonar un poco el arranque

    while not stopping:
        for b in bots:
            b.poll()
        time.sleep(1)

    print("[run_all] deteniendo todos los bots...", flush=True)
    for b in bots:
        b.stop()
    deadline = time.monotonic() + 15
    for b in bots:
        if b.proc:
            try:
                b.proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                b.proc.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
