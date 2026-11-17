"""SMTP delivery, standard library only."""

from __future__ import annotations

import logging
import smtplib
import ssl
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Iterator

from config import SmtpConfig
from render import Message

logger = logging.getLogger(f"snsurgencias.{__name__}")


class MailError(Exception):
    """Delivery failed. The caller decides whether to retry."""


class Mailer:
    def __init__(self, config: SmtpConfig, dry_run: bool = False) -> None:
        self.config = config
        self.dry_run = dry_run

    @property
    def domain(self) -> str:
        _, _, domain = self.config.sender.rpartition("@")
        return domain.strip("> ").strip() or "snsurgencias.local"

    @contextmanager
    def _connect(self) -> Iterator[smtplib.SMTP]:
        cfg = self.config
        context = ssl.create_default_context()

        if cfg.use_ssl:
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=context)
        else:
            server = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)

        with server:
            server.ehlo()
            if not cfg.use_ssl and cfg.use_starttls:
                server.starttls(context=context)
                server.ehlo()
            if cfg.username:
                server.login(cfg.username, cfg.password)
            yield server

    def send(self, message: Message) -> None:
        mail = EmailMessage()
        mail["Subject"] = message.subject
        mail["From"] = self.config.sender
        # Recipients go in Bcc, which send_message() strips before transmitting,
        # so nobody on the list learns who else is on it. Delivery is driven by
        # the explicit envelope below.
        mail["To"] = self.config.sender
        mail["Bcc"] = ", ".join(self.config.recipients)
        mail["Date"] = formatdate(localtime=True)
        mail["Message-ID"] = make_msgid(domain=self.domain)
        mail["Auto-Submitted"] = "auto-generated"
        mail["X-Mailer"] = "SNSUrgencias"

        mail.set_content(message.text_body)
        mail.add_alternative(message.html_body, subtype="html")

        if self.dry_run:
            logger.info("[dry-run] would send %r to %s", message.subject, ", ".join(self.config.recipients) or "—")
            return

        try:
            with self._connect() as server:
                # Explicit envelope: left to itself send_message() derives it
                # from To + Bcc and delivers twice to a sender who is also a
                # recipient.
                server.send_message(mail, to_addrs=self.config.recipients)
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise MailError(f"SMTP delivery failed: {exc}") from exc

        logger.info("Sent %r to %d recipient(s)", message.subject, len(self.config.recipients))

    def verify(self) -> bool:
        """Probe the server at startup.

        A once-a-day service would otherwise reveal wrong credentials only at
        the first briefing, possibly a day after deploying.
        """
        if self.dry_run:
            logger.info("Dry run enabled — skipping SMTP check")
            return True
        try:
            with self._connect():
                pass
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            logger.error("SMTP check failed for %s:%s — %s", self.config.host, self.config.port, exc)
            return False
        logger.info("SMTP check OK (%s:%s)", self.config.host, self.config.port)
        return True
