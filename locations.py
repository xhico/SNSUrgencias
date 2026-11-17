"""Hospital coordinates, for distances from home.

The rota names hospitals but carries no coordinates. The SNS waiting-times
portal (tempos.min-saude.pt) publishes its institution list with latitude and
longitude, so that is the source. The two lists spell names slightly
differently ("SUB - Hospital de Pombal" vs "Hospital de Pombal", "SUB de Moura"
vs "Serviço de Urgência Básica de Moura"), so names are compared in a canonical
form rather than verbatim.

A few basic urgencies the portal does not list are in FALLBACK, geocoded once
from OpenStreetMap. Any hospital found in neither is logged and shown without
a distance.

The list is cached on the volume, so an outage at tempos.min-saude.pt costs
nothing once it has been fetched successfully a single time.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.error
import urllib.request

from briefing import normalize
from config import Config

logger = logging.getLogger(f"snsurgencias.{__name__}")

INSTITUTIONS_URL = "https://tempos.min-saude.pt/institutions.json"
CACHE_NAME = "institutions.json"

# Rota names absent from the portal's list, geocoded from OpenStreetMap.
FALLBACK: dict[str, tuple[float, float]] = {
    "SUB - Hospital São José - Fafe": (41.449607, -8.169639),
    "SUB - Hospital de Sintra": (38.809639, -9.354054),
    "SUB de Arganil": (40.215836, -8.054444),
    "SUB de São Pedro do Sul": (40.759655, -8.061565),
}

_JOINERS = {"de", "do", "da", "dos", "das", "e"}
# Words every other hospital name has too; ignored when one name is matched
# as a subset of another, so "Hospital X" does not match on "hospital".
_GENERIC = _JOINERS | {
    "hospital", "hospitalar", "unidade", "sub", "servico", "urgencia", "basica",
    "centro", "distrital", "proximidade", "dr", "prof", "doutor", "doutora",
}


def _tokens(name: str) -> tuple[str, ...]:
    text = normalize(name)
    text = text.replace("servico de urgencia basica", "sub")
    text = re.sub(r"^sub\s*-\s*", "", text)  # "SUB - Hospital X" is "Hospital X"
    return tuple(t for t in re.split(r"[^a-z0-9]+", text) if t and t not in _JOINERS)


def _significant(tokens: tuple[str, ...]) -> frozenset[str]:
    return frozenset(t for t in tokens if t not in _GENERIC)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class Locator:
    """Finds coordinates for a rota hospital name."""

    def __init__(self, institutions: list[dict]) -> None:
        self._exact: dict[tuple[str, ...], tuple[float, float]] = {}
        self._by_words: list[tuple[frozenset[str], tuple[float, float]]] = []
        self._fallback = {normalize(name): coords for name, coords in FALLBACK.items()}
        self._missing: set[str] = set()

        for item in institutions:
            if item.get("isUls"):
                continue  # a ULS is an administrative group; its pin is one of its hospitals
            try:
                coords = (float(item["latitude"]), float(item["longitude"]))
            except (KeyError, TypeError, ValueError):
                continue
            tokens = _tokens(str(item.get("name") or ""))
            if not tokens:
                continue
            self._exact.setdefault(tokens, coords)
            words = _significant(tokens)
            if len(words) >= 2:
                self._by_words.append((words, coords))

    def find(self, hospital: str) -> tuple[float, float] | None:
        if normalize(hospital) in self._fallback:
            return self._fallback[normalize(hospital)]

        tokens = _tokens(hospital)
        if tokens in self._exact:
            return self._exact[tokens]

        # "Hospital Prof. Doutor Fernando Fonseca - Amadora / Sintra" contains
        # every distinctive word of "Hospital Prof. Doutor Fernando Fonseca".
        # The most specific such name wins; a tie between places is ambiguous.
        words = _significant(tokens)
        candidates = [(len(w), c) for w, c in self._by_words if w <= words]
        if candidates:
            best = max(size for size, _ in candidates)
            places = {c for size, c in candidates if size == best}
            if len(places) == 1:
                return places.pop()

        if hospital not in self._missing:
            self._missing.add(hospital)
            logger.warning("No coordinates for %r — shown without a distance", hospital)
        return None

    def locate(self, hospital: str, home: tuple[float, float]) -> tuple[tuple[float, float], float] | None:
        """Coordinates and straight-line km from home, for briefing.build."""
        coords = self.find(hospital)
        if coords is None:
            return None
        return coords, haversine_km(home[0], home[1], coords[0], coords[1])


def _fetch(cfg: Config) -> list[dict]:
    request = urllib.request.Request(INSTITUTIONS_URL, headers={"User-Agent": cfg.user_agent})
    with urllib.request.urlopen(request, timeout=cfg.http_timeout) as response:
        payload = json.loads(response.read())
    if not isinstance(payload, list) or not payload:
        raise ValueError("institution list is empty or not a list")
    return payload


def load(cfg: Config) -> Locator:
    """A Locator over the freshest institution list available."""
    cache = os.path.join(cfg.state_dir, CACHE_NAME)
    try:
        institutions = _fetch(cfg)
        try:
            os.makedirs(cfg.state_dir, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as handle:
                json.dump(institutions, handle, ensure_ascii=False)
        except OSError as exc:
            logger.warning("Could not cache the institution list: %s", exc)
        return Locator(institutions)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.warning("Institution list unavailable (%s) — trying the cached copy", exc)

    try:
        with open(cache, encoding="utf-8") as handle:
            return Locator(json.load(handle))
    except (OSError, ValueError):
        logger.warning("No cached institution list — distances only for the built-in fallbacks")
        return Locator([])
