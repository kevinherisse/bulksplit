"""Envoi d'e-mails par SMTP (par exemple une boîte OVHcloud)."""
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage

from . import config, core

log = logging.getLogger("uvicorn.error")


def enabled() -> bool:
    return config.MAIL_MODE in ("console", "smtp")


def valid(address: str) -> str:
    address = address.strip().lower()
    if len(address) > 254 or not re.fullmatch(r"[^\s@<>,;:\"()]+@[^\s@<>,;:\"()]+\.[^\s@<>,;:\"().]+", address):
        raise core.Refus("Cette adresse e-mail n'est pas valide.")
    return address


def send(to: str, text: str) -> bool:
    body = f"{text}\n\n--\nTu reçois ce message par e-mail à ta demande. Pour changer : {config.BASE_URL}/moi\n"
    if config.MAIL_MODE != "smtp":
        log.warning("E-mail simulé vers %s : %s", to, text)
        return True
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = config.MAIL_FROM, to, " ".join(core.site_name().split())
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20,
                              context=ssl.create_default_context()) as server:
            server.login(config.SMTP_USER, config.SMTP_PASSWORD)
            server.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException) as e:
        log.error("Envoi d'e-mail échoué : %s", type(e).__name__)
        return False
