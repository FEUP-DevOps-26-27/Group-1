"""Sending email through Mailtrap's API (WP5): the review invitations.

Over HTTPS, not SMTP: Render's free tier blocks outbound SMTP (ports 25, 465 and 587). One API
serves both of Mailtrap's products, and MAILTRAP_SANDBOX_ID picks one:

    POST https://send.api.eu.mailtrap.io/api/send                  Email Sending: delivered
    POST https://sandbox.api.eu.mailtrap.io/api/send/{sandboxId}   Sandbox: kept in that inbox
    Authorization: Bearer <MAILTRAP_API_TOKEN>

    {"from": {"email": "...", "name": "..."}, "to": [{"email": "...", "name": "..."}],
     "subject": "...", "text": "...", "category": "Review invitation"}

    200 {"success": true, "message_ids": ["..."]}
    4xx/5xx {"errors": ["..."]}

A Mailtrap account lives in one region, chosen when it is created (EU is preselected when signing
up from an EU country), and its token only works with that region's hosts: the EU ones above, or
the global ones without `.eu` (MAILTRAP_REGION=global). Any other host rejects the token with 401.

Email Sending only sends from a domain verified in Mailtrap (its demo domain delivers only to the
account's own address); the Sandbox needs no domain. Every failure becomes `EmailUnavailable`, so
the caller handles one exception.

Each email has one deadline for the whole request (MAIL_TIMEOUT_S) and goes through a circuit
breaker (breaker.py, #28). Every failure counts towards opening it (a timeout, a connection error,
a 5xx or 429 answer, the token refused) except a 400 or 422, Mailtrap refusing this one email
(`EmailRefused`): that is an answer from a Mailtrap that works.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from email.utils import parseaddr
from typing import Literal

import httpx

from review_service.clients.breaker import CircuitBreaker, CircuitOpen, ServiceUnavailable

log = logging.getLogger(__name__)

type Region = Literal["eu", "global"]

DOMAINS: dict[Region, str] = {"eu": "eu.mailtrap.io", "global": "mailtrap.io"}

_ADDRESS = re.compile(r"[^\s\"'<>]+@[^\s\"'<>]+")  # kept out of the logs
REFUSED = (400, 422)  # Mailtrap refused this email (e.g. its address): it works, so not a failure


class EmailUnavailable(ServiceUnavailable):
    """Mailtrap didn't accept the email (not configured, circuit open, unreachable, refused it)."""


class EmailRefused(EmailUnavailable):
    """Mailtrap answered that it won't send this one email (400 or 422)."""


@dataclass(frozen=True)
class Email:
    to_name: str
    to_email: str = field(repr=False)  # kept out of logs and tracebacks
    subject: str = ""
    text: str = ""
    category: str | None = None


class MailtrapSender:
    def __init__(
        self,
        token: str | None,
        sender: str | None,
        sandbox_id: str | None = None,
        *,
        region: Region = "eu",
        timeout: float = 10.0,
        breaker: CircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.sender = sender  # the From address, e.g. "DCN Reviews <reviews@example.org>"
        self.region = region
        self.url = send_url(region, sandbox_id)
        self.missing = [  # the settings that must be set before anything can be sent
            name
            for name, value in (("MAILTRAP_API_TOKEN", token), ("MAIL_FROM", sender))
            if not value
        ]
        self.timeout = timeout  # seconds, for the whole request
        self.breaker = breaker or CircuitBreaker("Mailtrap")
        self._http = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {token or ''}"},
        )

    async def send(self, email: Email) -> None:
        """Hand the email to Mailtrap. Raises `EmailUnavailable` unless it accepted it, with
        `attempted=False` if no request was sent (a setting is missing, or the circuit is open)."""
        if self.missing:
            raise EmailUnavailable(f"{' and '.join(self.missing)} not set", attempted=False)
        try:
            await self.breaker.call(lambda: self._send(email), not_failures=(EmailRefused,))
        except CircuitOpen as exc:
            raise EmailUnavailable(str(exc), attempted=False) from exc

    async def _send(self, email: Email) -> None:
        assert self.sender
        name, address = parseaddr(self.sender)
        body = {
            "from": {"email": address, "name": name} if name else {"email": address},
            "to": [
                {"email": email.to_email, "name": email.to_name}
                if email.to_name
                else {"email": email.to_email}
            ],
            "subject": email.subject,
            "text": email.text,
        }
        if email.category:
            body["category"] = email.category
        try:
            async with asyncio.timeout(self.timeout):
                response = await self._http.post(self.url, json=body)
        except TimeoutError as exc:
            raise EmailUnavailable(f"Mailtrap didn't answer within {self.timeout:g} s") from exc
        except httpx.HTTPError as exc:  # timeouts, connection errors, ...
            raise EmailUnavailable(f"Mailtrap request failed: {exc!r}") from exc
        if not response.is_success:
            errors = _ADDRESS.sub("<address>", _errors(response))
            if response.status_code == 401:  # the usual cause of a token that looks right
                errors += f" (is MAILTRAP_REGION={self.region} the account's region?)"
            # 401: a wrong token; 4xx: e.g. a From domain Mailtrap hasn't verified; 5xx/429: retry.
            level = (
                logging.WARNING
                if response.status_code >= 500 or response.status_code == 429
                else logging.ERROR
            )
            log.log(level, "Mailtrap answered %s: %s", response.status_code, errors)
            error = EmailRefused if response.status_code in REFUSED else EmailUnavailable
            raise error(f"Mailtrap answered {response.status_code}: {errors}")

    async def aclose(self) -> None:
        await self._http.aclose()


def send_url(region: Region, sandbox_id: str | None = None) -> str:
    """Email Sending's URL in that region, or the Sandbox's if one is given."""
    if sandbox_id:
        return f"https://sandbox.api.{DOMAINS[region]}/api/send/{sandbox_id}"
    return f"https://send.api.{DOMAINS[region]}/api/send"


def _errors(response: httpx.Response) -> str:
    """Mailtrap's `errors` (a list, or a dict of lists) or `error`, as one line."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200] or response.reason_phrase
    errors = data.get("errors", data.get("error")) if isinstance(data, dict) else data
    if isinstance(errors, dict):
        return "; ".join(f"{key}: {value}" for key, value in errors.items())
    if isinstance(errors, list):
        return "; ".join(str(error) for error in errors)
    return str(errors)
