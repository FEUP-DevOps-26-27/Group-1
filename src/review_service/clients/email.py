"""Sending email over SMTP (WP5): the review invitations.

G4's platform has no notification service (its Gateway, Users service and broker are all of it),
so we send the invitations ourselves, through any SMTP server: Mailpit locally (compose.yaml; its
inbox is at http://localhost:8025), an email provider's SMTP relay in production (SMTP_* in Render).

smtplib blocks, so each email is sent in a worker thread, with SMTP_TIMEOUT_S on every step. Every
failure becomes `EmailUnavailable`, so the caller handles one exception.
"""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

log = logging.getLogger(__name__)


class EmailUnavailable(Exception):
    """The SMTP server didn't accept the email (not configured, unreachable, refused it)."""


class SmtpSender:
    def __init__(
        self,
        host: str | None,
        port: int = 587,
        *,
        username: str | None = None,
        password: str | None = None,
        sender: str | None = None,
        starttls: bool = True,
        timeout: float = 10.0,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.sender = sender  # the From address, e.g. "DCN Reviews <reviews@example.org>"
        self.starttls = starttls
        self.timeout = timeout

    @property
    def missing(self) -> list[str]:
        """The settings that must be set before anything can be sent."""
        required = (("SMTP_HOST", self.host), ("SMTP_FROM", self.sender))
        return [name for name, value in required if not value]

    async def send(self, message: EmailMessage) -> None:
        """Hand the email to the SMTP server. Raises `EmailUnavailable` unless it accepted it."""
        if self.missing:
            raise EmailUnavailable(f"{' and '.join(self.missing)} not set")
        try:
            await asyncio.to_thread(self._send, message)
        except (smtplib.SMTPException, OSError) as exc:  # refused, unreachable, timed out, TLS
            raise EmailUnavailable(f"SMTP {self.host}:{self.port} failed: {exc!r}") from exc

    def _send(self, message: EmailMessage) -> None:
        assert self.host
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
            if self.starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self.username and self.password:
                smtp.login(self.username, self.password)
            smtp.send_message(message)
