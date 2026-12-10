"""Entry point: email the briefing at its times, and an update when it changes.

    python3 SNSUrgencias.py            run as a service (the container default)
    python3 SNSUrgencias.py --once     send one briefing now and exit
    python3 SNSUrgencias.py --check    run one change check now: send an update only if something changed
    python3 SNSUrgencias.py --preview  fetch and render to the state directory, no email

Between briefings the service checks every SNS_CHECK_MINUTES (hourly by
default) whether the email would now say anything different from the last
one sent. If it would, the full email goes out at once, marked as an
update, and becomes the new baseline; if not, nothing is sent.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timedelta

import briefing
import config as config_module
import locations
import render
import sns
import state as state_module
from config import VERSION, Config
from mailer import MailError, Mailer

logger = logging.getLogger("snsurgencias")

# A failed fetch is retried this often, for at most GIVE_UP_AFTER. Then a
# short "resumo indisponível" email goes out instead, so a missing briefing
# is never mistaken for a quiet day or a mail problem.
RETRY_EVERY = timedelta(minutes=10)
GIVE_UP_AFTER = timedelta(hours=2)

# How often the idle loop wakes to touch the healthcheck file.
HEARTBEAT_SECONDS = 15 * 60

_shutdown = threading.Event()


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def _handle_signal(signum, _frame) -> None:
    logger.info("Received %s — exiting", signal.Signals(signum).name)
    _shutdown.set()


def _now(cfg: Config) -> datetime:
    return datetime.now(cfg.timezone)


def _slots_on(cfg: Config, day) -> list[datetime]:
    return [datetime.combine(day, t, tzinfo=cfg.timezone) for t in cfg.briefing_times]


def _latest_due(cfg: Config, now: datetime) -> datetime | None:
    """Today's most recent briefing time that has already passed, if any."""
    past = [slot for slot in _slots_on(cfg, now.date()) if slot <= now]
    return past[-1] if past else None


def _next_slot(cfg: Config, now: datetime) -> datetime:
    upcoming = _slots_on(cfg, now.date()) + _slots_on(cfg, now.date() + timedelta(days=1))
    return next(slot for slot in upcoming if slot > now)


def _next_check(cfg: Config, now: datetime) -> datetime | None:
    """The next change check, on the clock: every hour on the hour by default."""
    if not cfg.check_minutes:
        return None
    base = now.replace(second=0, microsecond=0)
    minutes = base.hour * 60 + base.minute
    return base + timedelta(minutes=cfg.check_minutes - minutes % cfg.check_minutes)


def _sleep_until(cfg: Config, target: datetime) -> bool:
    """Wait for target, touching the heartbeat on the way. False on shutdown.

    Sleeps in short chunks and re-reads the clock each time, so a host that
    was suspended, or a DST change, cannot make it oversleep.
    """
    while not _shutdown.is_set():
        try:
            state_module.touch(cfg.heartbeat_file)
        except OSError as exc:
            logger.warning("Could not touch heartbeat file: %s", exc)
        remaining = (target - _now(cfg)).total_seconds()
        if remaining <= 0:
            return True
        if _shutdown.wait(min(remaining, HEARTBEAT_SECONDS)):
            return False
    return False


def _build(cfg: Config) -> briefing.Briefing:
    snapshot = sns.fetch(cfg)
    locate = None
    if cfg.home:
        locator = locations.load(cfg)
        home = cfg.home
        locate = lambda hospital: locator.locate(hospital, home)  # noqa: E731
    now = _now(cfg)
    return briefing.build(cfg, snapshot, now.date(), now, locate)


def _write_preview(cfg: Config, message: render.Message) -> None:
    try:
        state_module.write_preview(cfg.state_dir, message.html_body, message.text_body)
    except OSError as exc:
        logger.warning("Could not write the preview files: %s", exc)


def _record_sent(cfg: Config, st: state_module.State, result: briefing.Briefing, message: render.Message) -> None:
    """After a send: the email just sent becomes the baseline for the next check."""
    st.last_sent_at = int(time.time())
    st.fingerprint = result.fingerprint
    _write_preview(cfg, message)


def _save(cfg: Config, st: state_module.State) -> None:
    try:
        state_module.save(cfg.state_file, st)
    except OSError as exc:
        logger.error("Could not save state to %s: %s", cfg.state_file, exc)


def run_check(cfg: Config, mailer: Mailer) -> bool:
    """Send an update if the email would now differ from the last one sent.

    With a home and SNS_CHECK_NEAREST set, only changes at that many
    hospitals closest to home count; changes elsewhere are logged, wait for
    the next briefing, and ride along in any update sent before it.

    Returns True when an update went out. A failed fetch or send is logged
    and left for the next check: no failure email, since the daily briefing
    already covers that, and an hourly one would be noise.
    """
    st = state_module.load(cfg.state_file)
    try:
        result = _build(cfg)
    except sns.SnsError as exc:
        logger.warning("Change check skipped, rota unavailable: %s", exc)
        return False
    except Exception:  # noqa: BLE001 - a bug must not kill the service
        logger.exception("Change check crashed")
        return False

    if not st.fingerprint:
        # No baseline: a fresh install, or a state file from before checks
        # existed. Take the rota as it stands now, without mailing, so checks
        # work from the next hour instead of waiting for the next briefing.
        st.fingerprint = result.fingerprint
        _save(cfg, st)
        logger.info("Change check: no baseline yet — recorded the current rota, nothing sent")
        return False

    nearest = result.nearest
    changed = briefing.changes_since(st.fingerprint, result.fingerprint, nearest or None)
    scope = f"at the {len(nearest)} nearest ({'; '.join(nearest)})" if nearest else "since the last email"
    if not changed:
        elsewhere = briefing.changes_since(st.fingerprint, result.fingerprint) if nearest else []
        if elsewhere:
            logger.info(
                "Change check: %d change(s) at other hospitals, none %s — nothing sent", len(elsewhere), scope
            )
        else:
            logger.info("Change check: nothing changed %s", scope)
        return False

    logger.info("Change check: %d change(s) %s — sending an update", len(changed), scope)
    for line in changed[:20]:
        logger.info("  %s", line)
    if len(changed) > 20:
        logger.info("  … and %d more", len(changed) - 20)

    message = render.build_message(result, cfg, update=True)
    try:
        mailer.send(message)
    except MailError as exc:
        logger.error("Update not sent (%s) — the next check will try again", exc)
        return False
    _record_sent(cfg, st, result, message)
    _save(cfg, st)
    return True


def run_briefing(cfg: Config, mailer: Mailer, slot: datetime) -> None:
    """Fetch, render and send one briefing, retrying a failing fetch for a while."""
    st = state_module.load(cfg.state_file)
    started = _now(cfg)
    deadline = started + GIVE_UP_AFTER
    logger.info("Building the %s briefing", slot.strftime("%Y-%m-%d %H:%M"))

    while True:
        failure = ""
        fetched = False
        try:
            result = _build(cfg)
            fetched = True
            message = render.build_message(result, cfg)
            mailer.send(message)
            _record_sent(cfg, st, result, message)
            break
        except sns.SnsError as exc:
            failure = f"{exc}"
        except MailError as exc:
            failure = f"{exc}"
        except Exception as exc:  # noqa: BLE001 - a bug must not kill the service
            logger.exception("Briefing crashed")
            failure = f"{type(exc).__name__}: {exc}"

        if _now(cfg) + RETRY_EVERY > deadline:
            logger.error("Giving up on the %s briefing: %s", slot.strftime("%H:%M"), failure)
            if not fetched:
                try:
                    mailer.send(render.build_failure_message(cfg, started.date(), failure, started))
                except MailError as exc:
                    logger.error("Could not send the failure notice either: %s", exc)
            break

        logger.warning("Briefing failed (%s) — retrying in %d min", failure, RETRY_EVERY.seconds // 60)
        if not _sleep_until(cfg, _now(cfg) + RETRY_EVERY):
            return  # shutting down; the slot stays unanswered and is caught up on restart

    st.last_slot = slot.isoformat()
    _save(cfg, st)


def preview(cfg: Config) -> int:
    """Fetch and render without sending or touching state; print the text body."""
    try:
        message = render.build_message(_build(cfg), cfg)
    except sns.SnsError as exc:
        logger.error("Fetch failed: %s", exc)
        return 1
    _write_preview(cfg, message)
    print(message.subject)
    print()
    print(message.text_body)
    logger.info("HTML written to %s/last_briefing.html", cfg.state_dir)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily email briefing of SNS emergency-department status.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="send one briefing now and exit")
    mode.add_argument("--check", action="store_true", help="run one change check now and exit")
    mode.add_argument("--preview", action="store_true", help="fetch and render only; no email, no state change")
    args = parser.parse_args()

    try:
        cfg = config_module.load(require_smtp=not args.preview)
    except config_module.ConfigError as exc:
        _setup_logging("INFO")
        logger.error("Configuration error: %s", exc)
        return 2

    _setup_logging(cfg.log_level)
    logger.info("SNS Urgências v%s", VERSION)
    for line in config_module.describe(cfg):
        logger.info("  %s", line)

    if args.preview:
        return preview(cfg)

    mailer = Mailer(cfg.smtp, dry_run=cfg.dry_run)
    if not mailer.verify():
        logger.error("Refusing to start with a broken SMTP configuration")
        return 3

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        run_briefing(cfg, mailer, _now(cfg))
        return 0
    if args.check:
        run_check(cfg, mailer)
        return 0

    now = _now(cfg)
    if cfg.run_on_start:
        run_briefing(cfg, mailer, now)
    else:
        due = _latest_due(cfg, now)
        if due and not state_module.load(cfg.state_file).slot_done(due):
            logger.info("Today's %s briefing has not been sent — sending it now", due.strftime("%H:%M"))
            run_briefing(cfg, mailer, due)

    announced = None
    while not _shutdown.is_set():
        now = _now(cfg)
        slot, check = _next_slot(cfg, now), _next_check(cfg, now)
        if slot != announced:
            logger.info("Next briefing at %s", slot.strftime("%Y-%m-%d %H:%M %Z"))
            announced = slot
        if check is not None and check < slot:
            if not _sleep_until(cfg, check):
                break
            run_check(cfg, mailer)
        else:
            # A check that falls on a briefing time is the briefing itself.
            if not _sleep_until(cfg, slot):
                break
            run_briefing(cfg, mailer, slot)

    logger.info("Stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
