import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage
from typing import Protocol

from paysplit_api.config import Settings, get_settings


class EmailDeliveryError(Exception):
    pass


class EmailSender(Protocol):
    def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        headers: Mapping[str, str] | None = None,
        html_body: str | None = None,
    ) -> None: ...


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        headers: Mapping[str, str] | None = None,
        html_body: str | None = None,
    ) -> None:
        message = EmailMessage()
        message["From"] = self.settings.email_from_address
        message["To"] = recipient
        message["Subject"] = subject
        for name, value in (headers or {}).items():
            message[name] = value
        message.set_content(body)
        if html_body is not None:
            message.add_alternative(html_body, subtype="html")

        try:
            if self.settings.smtp_use_ssl:
                smtp_connection = smtplib.SMTP_SSL(
                    self.settings.smtp_host,
                    self.settings.smtp_port,
                    timeout=10,
                    context=ssl.create_default_context(),
                )
            else:
                smtp_connection = smtplib.SMTP(
                    self.settings.smtp_host,
                    self.settings.smtp_port,
                    timeout=10,
                )
            with smtp_connection as smtp:
                if self.settings.smtp_starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if self.settings.smtp_username and self.settings.smtp_password:
                    smtp.login(
                        self.settings.smtp_username,
                        self.settings.smtp_password.get_secret_value(),
                    )
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException) as exc:
            raise EmailDeliveryError("Email delivery failed") from exc


def get_email_sender() -> EmailSender:
    return SmtpEmailSender(get_settings())
