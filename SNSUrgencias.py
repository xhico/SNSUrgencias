"""Entry point: wait for the briefing time, fetch the rota, email the briefing.

    python3 SNSUrgencias.py            run as a service (the container default)
    python3 SNSUrgencias.py --once     send one briefing now and exit
    python3 SNSUrgencias.py --preview  fetch and render to the state directory, no email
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


def _compose(cfg: Config, previous: dict[str, dict]) -> tuple[briefing.Briefing, render.Message]:
    snapshot = sns.fetch(cfg)
    locate = None
    if cfg.home:
        locator = locations.load(cfg)
        home = cfg.home
        locate = lambda hospital: locator.locate(hospital, home)  # noqa: E731
    now = _now(cfg)
    result = briefing.build(cfg, snapshot, now.date(), now, previous, locate)
    message = render.build_message(result, cfg)
    try:
        state_module.write_preview(cfg.state_dir, message.html_body, message.text_body)
    except OSError as exc:
        logger.warning("Could not write the preview files: %s", exc)
    return result, message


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
            result, message = _compose(cfg, st.services)
            fetched = True
            mailer.send(message)
            st.services = briefing.remember(result)
            st.last_sent_at = int(time.time())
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
    try:
        state_module.save(cfg.state_file, st)
    except OSError as exc:
        logger.error("Could not save state to %s: %s", cfg.state_file, exc)


def preview(cfg: Config) -> int:
    """Fetch and render without sending or touching state; print the text body."""
    st = state_module.load(cfg.state_file)
    try:
        _, message = _compose(cfg, st.services)
    except sns.SnsError as exc:
        logger.error("Fetch failed: %s", exc)
        return 1
    print(message.subject)
    print()
    print(message.text_body)
    logger.info("HTML written to %s/last_briefing.html", cfg.state_dir)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily email briefing of SNS emergency-department status.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="send one briefing now and exit")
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

    now = _now(cfg)
    if cfg.run_on_start:
        run_briefing(cfg, mailer, now)
    else:
        due = _latest_due(cfg, now)
        if due and not state_module.load(cfg.state_file).slot_done(due):
            logger.info("Today's %s briefing has not been sent — sending it now", due.strftime("%H:%M"))
            run_briefing(cfg, mailer, due)

    while not _shutdown.is_set():
        target = _next_slot(cfg, _now(cfg))
        logger.info("Next briefing at %s", target.strftime("%Y-%m-%d %H:%M %Z"))
        if not _sleep_until(cfg, target):
            break
        run_briefing(cfg, mailer, target)

    logger.info("Stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
