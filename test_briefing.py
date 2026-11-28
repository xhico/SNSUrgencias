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

    def test_repeated_note_named_once(self):
        note = "Bloco de partos temporariamente sem vagas"
        s = service(slot("00:00", "03:00", 3, note), slot("03:00", "03:15", 3), slot("03:15", "11:15", 3, note),
                    slot("11:15", "24:00", 3))
        self.assertEqual(s.describe_notes(), f"{note} 00:00–03:00, 03:15–11:15")

    def test_describe_reads_closures_as_what_is_left(self):
        self.assertEqual(service(slot("09:00", "24:00", 3)).describe(), "Aberta só 09:00–24:00")
        self.assertEqual(service(slot("00:00", "24:00", 3)).describe(), "Contacto prévio (SNS 24) · 24h")


TOMORROW, AFTER = date(2026, 11, 18), date(2026, 11, 19)


def svc(code: str, kind: str, day: date, state_id: int = 1, start: int = 0, end: int = 1440,
        hospital: str = "Hospital Teste") -> sns.Slot:
    return sns.Slot(
        code=code, region="Centro", uls="ULS Teste", hospital=hospital, kind=f"Urgência {kind}",
        day=day, start=start, end=end, state="", state_id=state_id, note="",
    )


def build(slots: list[sns.Slot], **env: str) -> briefing.Briefing:
    keys = ("SNS_WATCH",)
    saved = {k: os.environ.pop(k, None) for k in keys}
    try:
        os.environ.update(env)
        cfg = config.load(require_smtp=False)
    finally:
        for k in keys:
            os.environ.pop(k, None)
            if saved[k] is not None:
                os.environ[k] = saved[k]
    return briefing.build(cfg, sns.Snapshot(slots=slots, fetched_at=None), DAY, None)


def kinds(hospital: briefing.Hospital) -> list[str]:
    return [row.kind for row in hospital.rows]


class TodayAndTomorrow(unittest.TestCase):
    def test_later_days_are_left_out(self):
        b = build([svc("P", "Pediátrica", AFTER, state_id=2)])
        self.assertEqual(b.others, [])  # only scheduled the day after tomorrow

    def test_every_service_listed_open_or_not(self):
        b = build([
            svc("G", "Geral", DAY), svc("G", "Geral", TOMORROW),
            svc("P", "Pediátrica", DAY), svc("P", "Pediátrica", TOMORROW, start=540, end=1260),
        ])
        [hospital] = b.others
        self.assertEqual(kinds(hospital), ["Geral", "Pediátrica"])
        geral, pediatrica = hospital.rows
        self.assertEqual((geral.today.describe(), geral.tomorrow.describe()), ("Aberta · 24h", "Aberta · 24h"))
        self.assertEqual(pediatrica.tomorrow.describe(), "Aberta só 09:00–21:00")

    def test_hospital_open_both_days_is_still_listed(self):
        b = build([
            svc(code, "Geral", day, hospital=f"Hospital {code}")
            for code in ("A", "B") for day in (DAY, TOMORROW)
        ])
        self.assertEqual([h.name for h in b.others], ["Hospital A", "Hospital B"])
        self.assertTrue(all(h.rows[0].same for h in b.others))

    def test_watched_hospital_kept_apart_from_the_rest(self):
        b = build([
            svc("W1", "Geral", DAY, hospital="Hospital Vigiado"),
            svc("W2", "Ginecológica", DAY, state_id=4, hospital="Hospital Vigiado"),
            svc("O", "Pediátrica", DAY),
        ], SNS_WATCH="Vigiado")
        self.assertEqual([h.name for h in b.watched], ["Hospital Vigiado"])
        self.assertEqual(kinds(b.watched[0]), ["Geral", "Ginecológica"])
        self.assertEqual([h.name for h in b.others], ["Hospital Teste"])

    def test_same_reading_both_days_merges(self):
        b = build([svc("P", "Pediátrica", d, start=540, end=1260) for d in (DAY, TOMORROW)])
        self.assertTrue(b.others[0].rows[0].same)

    def test_missing_day_is_none(self):
        b = build([svc("P", "Pediátrica", DAY, state_id=2)])
        row = b.others[0].rows[0]
        self.assertIsNotNone(row.today)
        self.assertIsNone(row.tomorrow)


class SplitServices(unittest.TestCase):
    def test_combined_today_pairs_with_halves_tomorrow(self):
        b = build([
            svc("C", "Obstétrica e Ginecológica", DAY, start=540),
            svc("O", "Obstétrica", TOMORROW, end=480),
            svc("G", "Ginecológica", TOMORROW, end=420),
        ])
        [hospital] = b.others
        self.assertEqual(kinds(hospital), ["Ginecológica", "Obstétrica"])
        for row in hospital.rows:
            self.assertEqual(row.today.code, "C")
        self.assertEqual([r.tomorrow.code for r in hospital.rows], ["G", "O"])

    def test_halves_today_pair_with_combined_tomorrow(self):
        b = build([
            svc("O", "Obstétrica", DAY, state_id=4), svc("G", "Ginecológica", DAY, state_id=4),
            svc("C", "Obstétrica e Ginecológica", TOMORROW, state_id=4),
        ], SNS_WATCH="Teste")
        rows = b.watched[0].rows
        self.assertEqual([r.kind for r in rows], ["Ginecológica", "Obstétrica"])
        self.assertTrue(all(r.same for r in rows))

    def test_mid_day_handover_fills_halves_and_keeps_combined(self):
        # Braga: halves until 20:00 and the combined service after, today;
        # only the combined one tomorrow.
        b = build([
            svc("O", "Obstétrica", DAY, end=1200), svc("G", "Ginecológica", DAY, end=1200),
            svc("C", "Obstétrica e Ginecológica", DAY, start=1200),
            svc("C", "Obstétrica e Ginecológica", TOMORROW),
        ], SNS_WATCH="Teste")
        rows = {r.kind: r for r in b.watched[0].rows}
        self.assertEqual(set(rows), {"Ginecológica", "Obstétrica", "Obstétrica e Ginecológica"})
        self.assertEqual(rows["Obstétrica"].tomorrow.code, "C")  # not "Sem escala"
        self.assertEqual(rows["Ginecológica"].tomorrow.code, "C")
        self.assertEqual(rows["Obstétrica e Ginecológica"].today.describe(), "Aberta só 20:00–24:00")

    def test_combined_kept_when_only_one_half_matches(self):
        b = build([
            svc("C", "Obstétrica e Ginecológica", DAY, state_id=2),
            svc("O", "Obstétrica", TOMORROW),
        ], SNS_WATCH="Teste")
        rows = {r.kind: r for r in b.watched[0].rows}
        self.assertEqual(set(rows), {"Obstétrica", "Obstétrica e Ginecológica"})
        self.assertEqual(rows["Obstétrica"].today.code, "C")
        self.assertIsNone(rows["Obstétrica e Ginecológica"].tomorrow)


class Subject(unittest.TestCase):
    def test_counts_for_both_days(self):
        import render

        b = build([
            svc("A", "Geral", DAY, state_id=2), svc("A", "Geral", TOMORROW),
            svc("B", "Pediátrica", DAY), svc("B", "Pediátrica", TOMORROW, end=1260),
        ])
        self.assertEqual(
            render.build_subject(b),
            "🔴 Urgências SNS 17/11 · hoje: 1 fechada · amanhã: 1 c/ horário reduzido",
        )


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
