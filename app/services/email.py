"""Outgoing email behind one interface (PRODUCT_RULES A4, audit a1 C1).

With SMTP_HOST set, email goes out through that SMTP relay (standard library, STARTTLS or SSL,
a timeout of at most 10 seconds) in every environment. Without it, development and staging write
each message to the log; production refuses to start the site and the worker (config
`startup_problem`), so only a process that never sends email (the bot) can be left without it.

Sending never raises: a failure is logged by its error type only (no address, no link), and the
caller's page or job goes on exactly as if the email had left. Pages hand their email over after
the answer (app/web/auth.py), so a slow server can neither hang a page nor reveal by timing
whether an account exists.
"""

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Literal, Protocol

from app.core.config import get_settings, mailbox_address

log = logging.getLogger(__name__)

# Seconds per socket operation (connect, each SMTP reply). Review Focus 2: a few seconds at most.
SMTP_TIMEOUT = 10.0


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    body: str


class EmailSender(Protocol):
    def send(self, message: OutgoingEmail) -> None: ...


class LogEmailSender:
    """Development and staging without SMTP: the message goes to the log, so the owner can open
    the link during testing."""

    def send(self, message: OutgoingEmail) -> None:
        log.info("email to=%s subject=%r\n%s", message.to, message.subject, message.body)


class UnconfiguredEmailSender:
    """A production process without SMTP. The site and the worker refuse to start that way, so
    this is only a safety net for processes that never send (the bot): nothing is sent, and the
    address and the link are never logged. It does not raise (a 500 would reveal accounts)."""

    def send(self, message: OutgoingEmail) -> None:
        log.error("email not sent: SMTP is not configured in this process")


class SmtpEmailSender:
    """Sends through an SMTP relay (e.g. Brevo, see .env.prod.example)."""

    def __init__(
        self,
        host: str,
        port: int,
        user: str | None,
        password: str | None,
        from_addr: str,
        security: Literal["starttls", "ssl"],
        timeout: float = SMTP_TIMEOUT,
        *,
        reply_to: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.from_addr = from_addr
        self.reply_to = reply_to
        self.security = security
        self.timeout = min(timeout, SMTP_TIMEOUT)

    def _build(self, message: OutgoingEmail) -> EmailMessage | None:
        """The MIME message, or None when a header would not be a single clean value."""
        to = mailbox_address(message.to)
        # Only bare addresses go in To (no display name from user data), and no line breaks
        # anywhere in a header: nothing can add a Bcc or another header.
        if to is None or to != message.to or any(ch in message.subject for ch in "\r\n\0"):
            return None
        sender_addr = mailbox_address(self.from_addr) or ""
        msg = EmailMessage()
        msg["From"] = self.from_addr
        msg["To"] = to
        if self.reply_to:
            msg["Reply-To"] = self.reply_to
        msg["Subject"] = message.subject
        msg["Date"] = formatdate(localtime=False, usegmt=True)
        msg["Message-ID"] = make_msgid(domain=sender_addr.rpartition("@")[2] or None)
        msg.set_content(message.body, charset="utf-8")
        return msg

    def send(self, message: OutgoingEmail) -> None:
        try:
            msg = self._build(message)
        except (ValueError, TypeError):
            msg = None
        if msg is None:
            log.error("email not sent: invalid recipient or subject")
            return
        try:
            context = ssl.create_default_context()
            if self.security == "ssl":
                connection: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout, context=context
                )
            else:
                connection = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with connection as smtp:
                if self.security == "starttls":
                    # Raises if the server does not offer STARTTLS: never send in the clear.
                    smtp.starttls(context=context)
                if self.user:
                    smtp.login(self.user, self.password or "")
                smtp.send_message(msg)
        except Exception as exc:
            # The type only: SMTP error texts can carry the address, the login or the server's
            # echo of the message.
            # smtplib wraps socket errors (a timeout too) in SMTPServerDisconnected; name both.
            cause = exc.__cause__ or exc.__context__
            kind = type(exc).__name__ + (f" ({type(cause).__name__})" if cause else "")
            log.error("email not sent: %s", kind)


def email_configured() -> bool:
    """Whether email really goes out (or, without SMTP outside production, to the log)."""
    return not isinstance(get_email_sender(), UnconfiguredEmailSender)


def get_email_sender() -> EmailSender:
    settings = get_settings()
    if settings.smtp_host is not None and settings.email_from is not None:
        return SmtpEmailSender(
            settings.smtp_host,
            settings.smtp_port_or_default,
            settings.smtp_user,
            settings.smtp_password.get_secret_value() if settings.smtp_password else None,
            settings.email_from,
            settings.smtp_security,
            reply_to=settings.email_reply_to,
        )
    if settings.app_env == "production":
        return UnconfiguredEmailSender()
    return LogEmailSender()
