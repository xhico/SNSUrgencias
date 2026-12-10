"""Offline tests for the hourly change check and the update email.

    python3 -m unittest -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ.setdefault("SNS_DRY_RUN", "true")

import briefing  # noqa: E402
import config  # noqa: E402
import SNSUrgencias as app  # noqa: E402
import sns  # noqa: E402
import state as state_module  # noqa: E402
from mailer import MailError  # noqa: E402

LISBON = ZoneInfo("Europe/Lisbon")
D = date(2026, 12, 9)


def svc(code: str, kind: str, day: date, state_id: int = 1, start: int = 0, end: int = 1440, note: str = "",
        hospital: str = "Hospital Teste") -> sns.Slot:
    return sns.Slot(
        code=code, region="Centro", uls="ULS Teste", hospital=hospital, kind=f"Urgência {kind}",
        day=day, start=start, end=end, state="", state_id=state_id, note=note,
    )


def snapshot(slots, updated_hour: int = 9) -> sns.Snapshot:
    return sns.Snapshot(slots=slots, fetched_at=None, updated_at=datetime(2026, 12, 9, updated_hour, 50))


def fingerprint(slots, today: date = D, updated_hour: int = 9) -> briefing.Fingerprint:
    cfg = config.load(require_smtp=False)
    return briefing.build(cfg, snapshot(slots, updated_hour), today, None).fingerprint


class Fingerprints(unittest.TestCase):
    def test_data_timestamp_is_not_a_change(self):
        slots = [svc("P", "Pediátrica", D), svc("P", "Pediátrica", D + timedelta(1))]
        self.assertEqual(briefing.changes_since(fingerprint(slots, updated_hour=9),
                                                fingerprint(slots, updated_hour=13)), [])

    def test_status_change_is_a_change(self):
        before = fingerprint([svc("P", "Pediátrica", D)])
        after = fingerprint([svc("P", "Pediátrica", D, end=1260)])
        [line] = briefing.changes_since(before, after)
        self.assertIn("Hospital Teste — Pediátrica", line)
        self.assertIn("Aberta · 24h → Aberta só 00:00–21:00", line)

    def test_new_remark_is_a_change(self):
        before = fingerprint([svc("O", "Obstétrica", D, state_id=3)])
        after = fingerprint([svc("O", "Obstétrica", D, state_id=3, note="Bloco de partos sem vagas")])
        self.assertEqual(len(briefing.changes_since(before, after)), 1)

    def test_service_appearing_is_a_change(self):
        before = fingerprint([svc("G", "Geral", D)])
        after = fingerprint([svc("G", "Geral", D), svc("P", "Pediátrica", D)])
        self.assertEqual(len(briefing.changes_since(before, after)), 1)

    def test_midnight_rollover_alone_is_not_a_change(self):
        tomorrow, after = D + timedelta(1), D + timedelta(2)
        sent = fingerprint([svc("P", "Pediátrica", D), svc("P", "Pediátrica", tomorrow, end=1260)])
        now = fingerprint([svc("P", "Pediátrica", tomorrow, end=1260), svc("P", "Pediátrica", after, state_id=2)],
                          today=tomorrow)
        self.assertEqual(briefing.changes_since(sent, now), [])

    def test_change_to_the_shared_day_after_midnight_counts(self):
        tomorrow = D + timedelta(1)
        sent = fingerprint([svc("P", "Pediátrica", D), svc("P", "Pediátrica", tomorrow)])
        now = fingerprint([svc("P", "Pediátrica", tomorrow, state_id=2)], today=tomorrow)
        self.assertEqual(len(briefing.changes_since(sent, now)), 1)


class CheckTimes(unittest.TestCase):
    def _cfg(self, minutes: str) -> config.Config:
        saved = os.environ.get("SNS_CHECK_MINUTES")
        os.environ["SNS_CHECK_MINUTES"] = minutes
        try:
            return config.load(require_smtp=False)
        finally:
            if saved is None:
                os.environ.pop("SNS_CHECK_MINUTES", None)
            else:
                os.environ["SNS_CHECK_MINUTES"] = saved

    def test_hourly_on_the_hour(self):
        cfg = self._cfg("60")
        self.assertEqual(app._next_check(cfg, datetime(2026, 12, 9, 9, 0, 30, tzinfo=LISBON)).hour, 10)
        self.assertEqual(app._next_check(cfg, datetime(2026, 12, 9, 9, 59, tzinfo=LISBON)),
                         datetime(2026, 12, 9, 10, 0, tzinfo=LISBON))

    def test_other_intervals(self):
        cfg = self._cfg("30")
        self.assertEqual(app._next_check(cfg, datetime(2026, 12, 9, 9, 10, tzinfo=LISBON)).minute, 30)

    def test_disabled(self):
        self.assertIsNone(app._next_check(self._cfg("0"), datetime(2026, 12, 9, 9, 10, tzinfo=LISBON)))

    def test_too_frequent_is_refused(self):
        with self.assertRaises(config.ConfigError):
            self._cfg("5")


class FakeMailer:
    def __init__(self) -> None:
        self.sent = []
        self.fail = False

    def send(self, message) -> None:
        if self.fail:
            raise MailError("SMTP down")
        self.sent.append(message)


class EndToEnd(unittest.TestCase):
    """A briefing, then hourly checks against a rota that changes once."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved_env = os.environ.get("SNS_STATE_DIR")
        os.environ["SNS_STATE_DIR"] = self.dir
        self.cfg = config.load(require_smtp=False)
        self.today = app._now(self.cfg).date()
        self.slots = self._rota(end=1440)
        self.saved_fetch = app.sns.fetch
        app.sns.fetch = lambda cfg: snapshot(self.slots)
        self.mailer = FakeMailer()

    def tearDown(self):
        app.sns.fetch = self.saved_fetch
        if self.saved_env is None:
            os.environ.pop("SNS_STATE_DIR", None)
        else:
            os.environ["SNS_STATE_DIR"] = self.saved_env
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rota(self, end: int) -> list[sns.Slot]:
        return [svc("P", "Pediátrica", self.today, end=end), svc("P", "Pediátrica", self.today + timedelta(1))]

    def test_first_check_without_baseline_records_it_silently(self):
        # e.g. right after upgrading from a version without checks
        self.assertFalse(app.run_check(self.cfg, self.mailer))
        self.assertEqual(self.mailer.sent, [])
        self.assertTrue(state_module.load(self.cfg.state_file).fingerprint)

        self.slots = self._rota(end=1260)  # a change after that is sent
        self.assertTrue(app.run_check(self.cfg, self.mailer))
        self.assertEqual(len(self.mailer.sent), 1)

    def test_resends_once_per_change(self):
        app.run_briefing(self.cfg, self.mailer, app._now(self.cfg))
        self.assertEqual(len(self.mailer.sent), 1)
        self.assertNotIn("atualização", self.mailer.sent[0].subject)

        self.assertFalse(app.run_check(self.cfg, self.mailer))  # nothing new
        self.assertEqual(len(self.mailer.sent), 1)

        self.slots = self._rota(end=1260)  # paediatrics now closes at 21:00
        self.assertTrue(app.run_check(self.cfg, self.mailer))
        update = self.mailer.sent[-1]
        self.assertIn("atualização", update.subject)
        self.assertIn("Atualização das", update.text_body)
        self.assertIn("Aberta só 00:00–21:00", update.text_body)

        self.assertFalse(app.run_check(self.cfg, self.mailer))  # same change: not sent twice
        self.assertEqual(len(self.mailer.sent), 2)

    def test_failed_update_is_retried_next_check(self):
        app.run_briefing(self.cfg, self.mailer, app._now(self.cfg))
        self.slots = self._rota(end=1260)
        self.mailer.fail = True
        self.assertFalse(app.run_check(self.cfg, self.mailer))
        self.mailer.fail = False
        self.assertTrue(app.run_check(self.cfg, self.mailer))
        self.assertEqual(len(self.mailer.sent), 2)

    def test_baseline_survives_a_restart(self):
        app.run_briefing(self.cfg, self.mailer, app._now(self.cfg))
        stored = state_module.load(self.cfg.state_file).fingerprint
        self.assertIn(self.today.isoformat(), stored)
        self.assertEqual(stored[self.today.isoformat()], {"Hospital Teste — Pediátrica": "Aberta · 24h"})


class NearestFilter(unittest.TestCase):
    def test_nearest_ranked_and_unlocated_left_out(self):
        def at(hospital: str, km: float | None) -> briefing.ServiceDay:
            return briefing.ServiceDay(code=hospital, region="", uls="", hospital=hospital, kind="Urgência Geral",
                                       day=D, segments=[], distance_km=km)

        services = [at("C", 30.0), at("A", 5.0), at("X", None), at("B", 12.0), at("D", 40.0), at("A", 5.0)]
        self.assertEqual(briefing.nearest_hospitals(services, 3), ["A", "B", "C"])

    def test_changes_limited_to_given_hospitals(self):
        before = {"d": {"Perto — Geral": "x", "Longe — Geral": "x"}}
        after = {"d": {"Perto — Geral": "x", "Longe — Geral": "y"}}
        self.assertEqual(briefing.changes_since(before, after, {"Perto"}), [])
        self.assertEqual(len(briefing.changes_since(before, after)), 1)


DISTANCES = {"Hospital Perto": 5.0, "Hospital Médio": 10.0, "Hospital Terceiro": 15.0, "Hospital Longe": 40.0}


class StubLocator:
    def locate(self, hospital: str, home):
        km = DISTANCES.get(hospital)
        return None if km is None else ((39.0, -9.0), km)


class NearestEndToEnd(unittest.TestCase):
    """Four hospitals in the email; only the three closest may trigger an update."""

    KEYS = ("SNS_STATE_DIR", "HOME_CENTER_LAT", "HOME_CENTER_LON", "SNS_CHECK_NEAREST")

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved_env = {k: os.environ.get(k) for k in self.KEYS}
        os.environ.update(SNS_STATE_DIR=self.dir, HOME_CENTER_LAT="39.3", HOME_CENTER_LON="-8.9")
        os.environ.pop("SNS_CHECK_NEAREST", None)  # the default: 3
        self.cfg = config.load(require_smtp=False)
        self.today = app._now(self.cfg).date()
        self.closing: dict[str, int] = {}  # hospital -> minute it closes today
        self.saved_fetch, self.saved_load = app.sns.fetch, app.locations.load
        app.sns.fetch = lambda cfg: snapshot(self._rota())
        app.locations.load = lambda cfg: StubLocator()
        self.mailer = FakeMailer()

    def tearDown(self):
        app.sns.fetch, app.locations.load = self.saved_fetch, self.saved_load
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rota(self) -> list[sns.Slot]:
        slots = []
        for i, name in enumerate(DISTANCES):
            slots.append(svc(f"H{i}", "Geral", self.today, end=self.closing.get(name, 1440), hospital=name))
            slots.append(svc(f"H{i}", "Geral", self.today + timedelta(1), hospital=name))
        return slots

    def test_only_the_three_nearest_trigger_an_update(self):
        app.run_briefing(self.cfg, self.mailer, app._now(self.cfg))
        self.assertIn("Hospital Longe", self.mailer.sent[0].text_body)  # the briefing lists all four

        self.closing["Hospital Longe"] = 1260  # 4th nearest: logged, nothing sent
        self.assertFalse(app.run_check(self.cfg, self.mailer))
        self.assertEqual(len(self.mailer.sent), 1)

        self.closing["Hospital Terceiro"] = 1260  # 3rd nearest: update
        self.assertTrue(app.run_check(self.cfg, self.mailer))
        update = self.mailer.sent[-1]
        self.assertIn("atualização", update.subject)
        # The update is the full email, so the earlier change rides along.
        self.assertEqual(update.text_body.count("Aberta só 00:00–21:00"), 2)

    def test_zero_means_any_hospital(self):
        os.environ["SNS_CHECK_NEAREST"] = "0"
        cfg = config.load(require_smtp=False)
        app.run_briefing(cfg, self.mailer, app._now(cfg))
        self.closing["Hospital Longe"] = 1260
        self.assertTrue(app.run_check(cfg, self.mailer))

    def test_negative_is_refused(self):
        os.environ["SNS_CHECK_NEAREST"] = "-1"
        with self.assertRaises(config.ConfigError):
            config.load(require_smtp=False)


if __name__ == "__main__":
    unittest.main()
