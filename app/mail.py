"""Envoi par SMTP des codes de connexion, aux admins seulement."""
import logging
import re
import smtplib
import socket
import ssl
from email.message import EmailMessage

from . import config, core

log = logging.getLogger("uvicorn.error")


def valid(address: str) -> str:
    address = address.strip().lower()
    if len(address) > 254 or not re.fullmatch(r"[^\s@<>,;:\"()]+@[^\s@<>,;:\"()]+\.[^\s@<>,;:\"().]+", address):
        raise core.Refus("Cette adresse e-mail n'est pas valide.")
    return address


class Smtp(smtplib.SMTP_SSL):
    """Passe par SMTP_VIA s'il est donné. Le certificat vérifié reste celui de SMTP_HOST, de bout en bout."""

    def _get_socket(self, host, port, timeout):
        via, _, gate = config.SMTP_VIA.rpartition(":")
        raw = socket.create_connection((via, int(gate)) if via else (host, port), timeout)
        return self.context.wrap_socket(raw, server_hostname=host)


def send(to: str, text: str) -> bool:
    if config.MAIL_MODE != "smtp":
        log.warning("E-mail simulé vers %s : %s", to, text)
        return True
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = config.MAIL_FROM, to, " ".join(core.site_name().split())
    msg.set_content(text)
    try:
        with Smtp(config.SMTP_HOST, config.SMTP_PORT, timeout=20, context=ssl.create_default_context()) as server:
            server.login(config.SMTP_USER, config.SMTP_PASSWORD)
            server.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException) as e:
        log.error("Envoi d'e-mail échoué : %s", type(e).__name__)
        return False
