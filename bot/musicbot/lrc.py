"""Parser de letras sincronizadas en formato LRC y utilidades de ventana."""
from __future__ import annotations

import bisect
import re

_TS = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"^\s*\[offset:\s*([+-]?\d+)\s*\]\s*$", re.I)


def parse_lrc(text: str) -> list[tuple[int, str]]:
    """Devuelve [(milisegundos, línea)] ordenado. Admite varias marcas por línea
    y la etiqueta [offset:±ms]. Ignora etiquetas de metadatos ([ar:], [ti:], ...)."""
    offset = 0
    out: list[tuple[int, str]] = []
    for raw in (text or "").splitlines():
        m = _OFFSET.match(raw)
        if m:
            offset = int(m.group(1))
            continue
        stamps = list(_TS.finditer(raw))
        if not stamps:
            continue
        content = raw[stamps[-1].end():].strip()
        # sólo si las marcas están al principio de la línea
        if raw[:stamps[0].start()].strip():
            continue
        for s in stamps:
            minutes, seconds = int(s.group(1)), int(s.group(2))
            frac = s.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3])
            out.append((minutes * 60_000 + seconds * 1000 + ms, content))
    if offset:
        out = [(max(0, t - offset), line) for t, line in out]  # offset positivo = adelantar
    out.sort(key=lambda x: x[0])
    return out


def current_index(lines: list[tuple[int, str]], position_ms: float) -> int:
    """Índice de la última línea cuyo tiempo <= posición. -1 si aún no empieza la letra."""
    times = [t for t, _ in lines]
    return bisect.bisect_right(times, position_ms) - 1


def window(lines: list[tuple[int, str]], idx: int, before: int = 1, after: int = 2
           ) -> list[tuple[str, bool]]:
    """Ventana de ~4 líneas alrededor de la actual. [(texto, es_actual)].
    Si la letra aún no empieza (idx == -1) se muestran las primeras líneas sin resaltar."""
    n = len(lines)
    if n == 0:
        return []
    size = before + after + 1
    if idx < 0:
        return [(lines[i][1] or "♪", False) for i in range(min(size - 1, n))]
    start = max(0, idx - before)
    end = min(n, start + size)
    start = max(0, end - size)
    return [(lines[i][1] or "♪", i == idx) for i in range(start, end)]
