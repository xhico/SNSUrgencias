"""Offline tests for the parts that turn raw rota rows into statements.

    python3 -m unittest -v
"""

from __future__ import annotations

import os
import unittest
from datetime import date

os.environ.setdefault("SNS_DRY_RUN", "true")

import briefing  # noqa: E402
import config  # noqa: E402
import sns  # noqa: E402

DAY = date(2026, 11, 17)


def slot(start: str, end: str, state_id: int = 1, note: str = "", code: str = "X", day: date = DAY) -> sns.Slot:
    hours = sns.parse_hours(f"{start} - {end}", closed=state_id == 2)
    assert hours
    return sns.Slot(
        code=code, region="Lisboa e Vale do Tejo", uls="ULS Teste", hospital="Hospital Teste",
        kind="Urgência Pediátrica", day=day, start=hours[0], end=hours[1],
        state="", state_id=state_id, note=note,
    )


def service(*slots: sns.Slot) -> briefing.ServiceDay:
    return briefing.build_days(list(slots))[DAY]["X"]


class ParseHours(unittest.TestCase):
    def test_range(self):
        self.assertEqual(sns.parse_hours("08:00 - 24:00", closed=False), (480, 1440))

    def test_closed_dash_is_whole_day(self):
        self.assertEqual(sns.parse_hours("-", closed=True), (0, 1440))

    def test_unreadable_open_is_none(self):
        self.assertIsNone(sns.parse_hours("?", closed=False))


class Classification(unittest.TestCase):
    def test_full_day_open(self):
        s = service(slot("00:00", "24:00"))
        self.assertEqual(s.status, briefing.STATUS_OPEN)
        self.assertEqual(s.describe_timeline(), "Aberta · 24h")

    def test_uncovered_hours_are_closed(self):
        s = service(slot("09:00", "22:00", state_id=5))
        self.assertEqual(s.status, briefing.STATUS_PARTIAL)
        self.assertEqual(s.describe_restrictions(), "Aberta só 09:00–22:00")

    def test_explicit_closed_day(self):
        s = service(slot("00:00", "24:00", state_id=2))
        self.assertEqual(s.status, briefing.STATUS_CLOSED)
        self.assertEqual(s.describe_restrictions(), "Fechada todo o dia")

    def test_referred_periods_grouped(self):
        s = service(slot("00:00", "09:00", 4), slot("09:00", "21:00", 5), slot("21:00", "24:00", 4))
        self.assertEqual(s.status, briefing.STATUS_REFERRED)
        self.assertEqual(s.describe_restrictions(), "Só via CODU/INEM 00:00–09:00, 21:00–24:00")

    def test_closed_beats_referred(self):
        s = service(slot("00:00", "08:00", 4), slot("08:00", "20:00", 1))
        self.assertEqual(s.status, briefing.STATUS_PARTIAL)
        self.assertEqual(s.describe_restrictions(), "Só via CODU/INEM 00:00–08:00 · Fechada 20:00–24:00")

    def test_notes_merge_when_back_to_back(self):
        note = "Bloco de partos temporariamente sem vagas"
        s = service(slot("00:00", "01:45", 3), slot("01:45", "08:00", 3, note), slot("08:00", "09:45", 4, note),
                    slot("09:45", "24:00", 4))
        self.assertEqual([(n.start, n.end) for n in s.notes], [(105, 585)])


class Upcoming(unittest.TestCase):
    def test_reports_day_over_day_changes_only(self):
        tomorrow, after = date(2026, 11, 18), date(2026, 11, 19)
        slots = [
            slot("00:00", "24:00", 2, day=DAY),
            slot("00:00", "24:00", 2, day=tomorrow),  # unchanged: not reported
            slot("00:00", "24:00", 1, day=after),  # reopens: reported
        ]
        os.environ["SNS_DAYS_AHEAD"] = "6"
        cfg = config.load(require_smtp=False)
        days = briefing.build_days(slots)
        items = briefing._upcoming(cfg, days, DAY, lambda s: True)
        self.assertEqual([(i.day, i.text) for i in items], [(after, "Sem restrições · Aberta · 24h")])


class DecodeDsr(unittest.TestCase):
    def test_repeats_nulls_and_dictionaries(self):
        payload = {"results": [{"result": {"data": {"dsr": {"DS": [{
            "ValueDicts": {"D0": ["Alfa", "Beta"]},
            "PH": [{"DM0": [
                {"S": [{"N": "G0", "DN": "D0"}, {"N": "G1"}, {"N": "G2"}], "C": [0, 10, 5]},
                {"C": [1], "R": 2, "Ø": 4},
                {"C": [7], "R": 1, "Ø": 0},
            ]}],
        }]}}}}]}
        self.assertEqual(sns.decode_dsr(payload), [["Alfa", 10, 5], ["Beta", 10, None], ["Beta", 7, None]])

    def test_query_error_raises(self):
        payload = {"results": [{"result": {"data": {"dsr": {"DataShapes": [{"odata.error": {"code": "X"}}]}}}}]}
        with self.assertRaises(sns.SnsError):
            sns.decode_dsr(payload)


class Discovery(unittest.TestCase):
    def test_ignores_menu_links_and_reads_iframe(self):
        page = (
            '<a href="https://app.powerbi.com/view?r=eyJrIjoibWVudSJ9">menu</a>'
            '<iframe title="Horários SNS24" src="\nhttps://app.powerbi.com/view?r=eyJrIjoiaWZyYW1lIn0" width="1"></iframe>'
        )
        self.assertEqual(sns._EMBED_RE.search(page).group(1), "eyJrIjoiaWZyYW1lIn0")


if __name__ == "__main__":
    unittest.main()
