"""Premier démarrage : création du compte admin depuis le navigateur."""
import hmac
import logging
import secrets

from . import config, core, db, mail

log = logging.getLogger("uvicorn.error")
ADMIN = "SELECT 1 FROM users WHERE is_admin=1 AND active=1"
_key = ""   # en mémoire seulement : change à chaque démarrage


def needed() -> bool:
    with db.read() as con:
        return con.execute(ADMIN).fetchone() is None


def announce() -> None:
    """Affiche le lien privé dans les journaux. Sans lui, le premier visiteur pourrait devenir admin."""
    global _key
    _key = secrets.token_urlsafe(24) if needed() else ""
    if _key:
        log.warning("Première installation, ouvre ce lien : %s/installation?cle=%s", config.BASE_URL, _key)


def valid(key: str) -> bool:
    return bool(_key) and hmac.compare_digest(key.encode(), _key.encode())


def create_admin(key: str, name: str, email: str, phone: str) -> int:
    global _key
    name, email = " ".join(name.split())[:40], mail.valid(email)
    if not name:
        raise core.Refus("Entre ton prénom.")
    # Sans e-mail configuré sur le serveur, les codes de connexion partent par SMS.
    if not phone.strip() and not mail.enabled():
        raise core.Refus("Entre ton numéro : l'envoi d'e-mails n'est pas encore configuré.")
    number = core.normalize_phone(phone) if phone.strip() else None
    with db.write() as con:
        if not valid(key) or con.execute(ADMIN).fetchone():
            raise core.Refus("Ce lien n'est plus valable.")
        if con.execute("SELECT 1 FROM users WHERE email=? OR phone=?", (email, number)).fetchone():
            raise core.Refus("Cette adresse ou ce numéro est déjà utilisé.")
        uid = con.execute("INSERT INTO users(name,phone,email,is_admin) VALUES(?,?,?,1)",
                          (name, number, email)).lastrowid
    _key = ""
    return uid
