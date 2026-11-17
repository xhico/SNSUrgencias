"""Offline tests for hospital matching, distances and the radius filter.

    python3 -m unittest -v
"""

from __future__ import annotations

import os
import unittest
from datetime import date

os.environ.setdefault("SNS_DRY_RUN", "true")

import briefing  # noqa: E402
import config  # noqa: E402
import locations  # noqa: E402
import sns  # noqa: E402

# Shaped like tempos.min-saude.pt/institutions.json, coordinates real.
INSTITUTIONS = [
    {"name": "ULS Região de Leiria", "isUls": True, "latitude": 39.9169, "longitude": -8.62476},
    {"name": "Hospital de Pombal", "isUls": False, "latitude": 39.9169, "longitude": -8.62476},
    {"name": "Hospital Distrital de Santarém", "isUls": False, "latitude": 39.232503, "longitude": -8.715083},
    {"name": "Hospital Vila Franca Xira", "isUls": False, "latitude": 38.9616, "longitude": -8.9938},
    {"name": "Serviço de Urgência Básica de Moura", "isUls": False, "latitude": 38.1424, "longitude": -7.4511},
    {"name": "Hospital Prof. Doutor Fernando Fonseca", "isUls": False, "latitude": 38.7436, "longitude": -9.2458},
    {"name": "Unidade Hospitalar de São João da Madeira", "isUls": False, "latitude": 40.8937, "longitude": -8.4948},
    {"name": "Hospital Santa Maria", "isUls": False, "latitude": 38.7493, "longitude": -9.1602},
    {"name": "Hospital de Santa Maria Maior", "isUls": False, "latitude": 41.5333, "longitude": -8.6167},
    {"name": "Sem coordenadas", "isUls": False, "latitude": None, "longitude": None},
]


class Matching(unittest.TestCase):
    def setUp(self):
        self.locator = locations.Locator(INSTITUTIONS)

    def test_exact(self):
        self.assertEqual(self.locator.find("Hospital Distrital de Santarém"), (39.232503, -8.715083))

    def test_joiners_and_accents_ignored(self):
        self.assertEqual(self.locator.find("Hospital Vila Franca de Xira"), (38.9616, -8.9938))

    def test_sub_dash_prefix(self):
        self.assertEqual(self.locator.find("SUB - Hospital de Pombal"), (39.9169, -8.62476))

    def test_sub_is_servico_de_urgencia_basica(self):
        self.assertEqual(self.locator.find("SUB de Moura"), (38.1424, -7.4511))

    def test_longer_rota_name_contains_institution(self):
        self.assertEqual(
            self.locator.find("Hospital Prof. Doutor Fernando Fonseca - Amadora / Sintra"), (38.7436, -9.2458)
        )
        self.assertEqual(
            self.locator.find("SUB - Hospital São Francisco da Misericórdia de São João da Madeira"),
            (40.8937, -8.4948),
        )

    def test_most_specific_name_wins(self):
        # Both "Santa Maria" and "Santa Maria Maior" are contained; Maior is more specific.
        self.assertEqual(self.locator.find("SUB - Hospital de Santa Maria Maior"), (41.5333, -8.6167))

    def test_built_in_fallback(self):
        self.assertEqual(self.locator.find("SUB de Arganil"), locations.FALLBACK["SUB de Arganil"])

    def test_uls_entries_never_match(self):
        self.assertIsNone(self.locator.find("ULS Região de Leiria"))

    def test_unknown_is_none(self):
        self.assertIsNone(self.locator.find("Hospital Inexistente de Lugar Nenhum"))

    def test_distance(self):
        coords, km = self.locator.locate("Hospital Distrital de Santarém", (39.336, -8.936))
        self.assertEqual(coords, (39.232503, -8.715083))
        self.assertAlmostEqual(km, 22.0, delta=1.0)


class Haversine(unittest.TestCase):
    def test_lisbon_porto(self):
        self.assertAlmostEqual(locations.haversine_km(38.7223, -9.1393, 41.1579, -8.6291), 274, delta=3)


def _slot(hospital: str, code: str) -> sns.Slot:
    return sns.Slot(
        code=code, region="Centro", uls="ULS", hospital=hospital, kind="Urgência Geral",
        day=date(2026, 11, 17), start=0, end=1440, state="Aberta", state_id=1, note="",
    )


class DistanceBriefing(unittest.TestCase):
    def _build(self, **env):
        keys = ("HOME_CENTER_LAT", "HOME_CENTER_LON", "SNS_MAX_DISTANCE_KM")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            os.environ.update(env)
            cfg = config.load(require_smtp=False)
        finally:
            for k in keys:
                os.environ.pop(k, None)
                if saved[k] is not None:
                    os.environ[k] = saved[k]
        snapshot = sns.Snapshot(
            slots=[_slot("Hospital de Pombal", "P"), _slot("Hospital Distrital de Santarém", "S"),
                   _slot("Hospital Inexistente", "X")],
            fetched_at=None,
        )
        locator = locations.Locator(INSTITUTIONS)
        locate = (lambda h: locator.locate(h, cfg.home)) if cfg.home else None
        return briefing.build(cfg, snapshot, date(2026, 11, 17), None, {}, locate)

    def test_nearest_first_unlocated_last(self):
        b = self._build(HOME_CENTER_LAT="39.336", HOME_CENTER_LON="-8.936")
        self.assertTrue(b.by_distance)
        self.assertEqual([s.code for s in b.services], ["S", "P", "X"])

    def test_radius_drops_far_and_unlocated(self):
        b = self._build(HOME_CENTER_LAT="39.336", HOME_CENTER_LON="-8.936", SNS_MAX_DISTANCE_KM="40")
        self.assertEqual([s.code for s in b.services], ["S"])

    def test_without_home_nothing_changes(self):
        b = self._build()
        self.assertFalse(b.by_distance)
        self.assertTrue(all(s.distance_km is None for s in b.services))


class ConfigValidation(unittest.TestCase):
    def _load(self, **env):
        keys = ("HOME_CENTER_LAT", "HOME_CENTER_LON", "SNS_MAX_DISTANCE_KM")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            os.environ.update(env)
            return config.load(require_smtp=False)
        finally:
            for k in keys:
                os.environ.pop(k, None)
                if saved[k] is not None:
                    os.environ[k] = saved[k]

    def test_half_a_home_is_an_error(self):
        with self.assertRaises(config.ConfigError):
            self._load(HOME_CENTER_LAT="39.3")

    def test_radius_needs_home(self):
        with self.assertRaises(config.ConfigError):
            self._load(SNS_MAX_DISTANCE_KM="50")

    def test_home_parsed(self):
        self.assertEqual(self._load(HOME_CENTER_LAT="39.3", HOME_CENTER_LON="-8.9").home, (39.3, -8.9))


if __name__ == "__main__":
    unittest.main()
