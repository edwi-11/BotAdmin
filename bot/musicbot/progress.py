"""Estimación (aproximada) del progreso de reproducción.

Last.fm NO informa la posición real. Se estima así, por orden de fiabilidad:
 1. «scrobble_previo»: marca de tiempo de la pista anterior + su duración
    (válido si el usuario escucha de forma continua).
 2. «deteccion_previa»: el inicio estimado guardado en una consulta anterior de la misma pista.
 3. «ahora»: sin información; se asume que la pista acaba de empezar.
El resultado es siempre una estimación y así se presenta al usuario.
"""
from __future__ import annotations

TOLERANCE_S = 30
DEFAULT_LIMIT_S = 600

SOURCE_LABELS = {
    "scrobble_previo": "calculada a partir de la pista anterior",
    "deteccion_previa": "calculada desde la primera vez que se detectó",
    "ahora": "sin datos suficientes; se asume que acaba de empezar",
}


def estimate_start(now: float, *, cur_duration_ms: int | None, prev_uts: int | None,
                   prev_duration_ms: int | None, stored_start: float | None
                   ) -> tuple[float, str]:
    dur = cur_duration_ms / 1000 if cur_duration_ms else None
    limit = dur + TOLERANCE_S if dur else DEFAULT_LIMIT_S

    if prev_uts and prev_duration_ms:
        cand = prev_uts + prev_duration_ms / 1000
        elapsed = now - cand
        if -5 <= elapsed <= limit:
            return min(cand, now), "scrobble_previo"

    if stored_start is not None:
        elapsed = now - stored_start
        if 0 <= elapsed <= limit:
            return stored_start, "deteccion_previa"

    return now, "ahora"


def elapsed_seconds(now: float, start: float, duration_ms: int | None) -> float:
    e = max(0.0, now - start)
    if duration_ms:
        e = min(e, duration_ms / 1000)
    return e
