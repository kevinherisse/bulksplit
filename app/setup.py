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


def create_admin(key: str, name: str, email: str) -> int:
    global _key
    name, email = " ".join(name.split())[:40], mail.valid(email)
    if not name:
        raise core.Refus("Entre ton prénom.")
    with db.write() as con:
        if not valid(key) or con.execute(ADMIN).fetchone():
            raise core.Refus("Ce lien n'est plus valable.")
        if con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise core.Refus("Cette adresse est déjà utilisée.")
        uid = con.execute("INSERT INTO users(name,email,is_admin) VALUES(?,?,1)", (name, email)).lastrowid
    _key = ""
    return uid
