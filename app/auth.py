"""Connexion des admins par code e-mail, et sessions de tout le monde."""
import hashlib
import hmac
import logging
import secrets
import time

from . import config, core, db, policy

CODE_TTL, LINK_TTL = 600, 3600                  # secondes : le code, et le lien du même e-mail
MAX_ATTEMPTS, MAX_PER_DAY = 5, 20              # essais ratés : par code, et par compte sur 24 h
ADMIN_DAYS = 30                                # un admin inactif plus longtemps redemande un code
log = logging.getLogger("uvicorn.error")
WHO = "email<>'' AND email=? AND is_admin=1 AND active=1"


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_login(email: str, device: str) -> str | None:
    """Prépare un code et renvoie le message, ou None (adresse inconnue ou trop de demandes).

    Le code ne marche que sur l'appareil qui l'a demandé : personne d'autre ne peut l'essayer, ni bloquer l'admin.
    Les demandes d'un inconnu n'annulent rien : le lien du dernier e-mail reste valable une heure.
    """
    now = time.time()
    with db.write() as con:
        u = con.execute(f"SELECT * FROM users WHERE {WHO}", (email,)).fetchone()
        if not u:
            return None
        recent = [r[0] for r in con.execute(
            "SELECT created_at FROM logins WHERE user_id=? AND created_at>?", (u["id"], now - 3600))]
        if len(recent) >= 5 or (recent and now - max(recent) < 45):
            return None
        code, link = f"{secrets.randbelow(10**6):06d}", secrets.token_urlsafe(24)
        con.execute("INSERT INTO logins(user_id,code_hash,link_hash,created_at,device) VALUES(?,?,?,?,?)",
                    (u["id"], h(code), h(link), now, h(device)))
    return (f"Bonjour {u['name']}, {code} est ton code pour {core.site_name()}. Il est valable 10 min.\n\n"
            f"Ou ouvre ce lien, valable 1 h : {config.BASE_URL}/lien/{link}\n\n"
            "Tu n'as rien demandé ? Ignore cet e-mail et ne le transfère à personne : sans lui, on ne peut pas entrer.")


def _days(con, user_id: int, days: int) -> int:
    return min(days, ADMIN_DAYS) if con.execute("SELECT is_admin FROM users WHERE id=?", (user_id,)).fetchone()[0] else days


def _session(con, user_id: int, days: int) -> str:
    token, days = secrets.token_urlsafe(32), _days(con, user_id, days)
    con.execute("DELETE FROM sessions WHERE expires_at<?", (time.time(),))
    con.execute("INSERT INTO sessions VALUES(?,?,?)", (h(token), user_id, time.time() + days * 86400))
    return token


def open_session(user_id: int) -> str:
    days = policy.session_days()
    with db.write() as con:
        return _session(con, user_id, days)


def check_code(email: str, code: str, device: str) -> str | None:
    days = policy.session_days()
    with db.write() as con:
        r = con.execute(
            f"SELECT l.* FROM logins l JOIN users u ON u.id=l.user_id WHERE {WHO}"
            " AND used=0 AND attempts<? AND created_at>? AND device=? ORDER BY l.id DESC LIMIT 1",
            (email, MAX_ATTEMPTS, time.time() - CODE_TTL, h(device))).fetchone()
        if not r:
            return None
        if con.execute("SELECT SUM(attempts) FROM logins WHERE user_id=? AND created_at>?",
                       (r["user_id"], time.time() - 86400)).fetchone()[0] >= MAX_PER_DAY:
            log.warning("Connexion : trop de codes faux en 24 h, seul le lien de l'e-mail marche encore.")
            return None
        if not hmac.compare_digest(r["code_hash"], h(code.replace(" ", ""))):
            con.execute("UPDATE logins SET attempts=attempts+1 WHERE id=?", (r["id"],))
            log.warning("Connexion : code faux pour le compte %s.", r["user_id"])
            return None
        con.execute("UPDATE logins SET used=1 WHERE user_id=?", (r["user_id"],))
        log.info("Connexion : compte %s, par code.", r["user_id"])
        return _session(con, r["user_id"], days)


def check_link(link: str) -> str | None:
    days = policy.session_days()
    with db.write() as con:
        r = con.execute(
            "SELECT l.* FROM logins l JOIN users u ON u.id=l.user_id WHERE link_hash=? AND u.active=1 AND u.is_admin=1"
            " AND used=0 AND created_at>?", (h(link), time.time() - LINK_TTL)).fetchone()
        if not r:
            return None
        con.execute("UPDATE logins SET used=1 WHERE user_id=?", (r["user_id"],))
        log.info("Connexion : compte %s, par lien.", r["user_id"])
        return _session(con, r["user_id"], days)


def user_for(token: str | None):
    if not token:
        return None
    with db.read() as con:
        return con.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
                           " WHERE token_hash=? AND expires_at>? AND active=1",
                           (h(token), time.time())).fetchone()


def renew(token: str | None) -> bool:
    """Prolonge la connexion de quelqu'un qui revient ; vrai si le cookie est à renouveler."""
    days, now = policy.session_days(), time.time()
    with db.write() as con:
        s = con.execute("SELECT user_id FROM sessions WHERE token_hash=?", (h(token or ""),)).fetchone()
        days = _days(con, s["user_id"], days) if s else days
        return con.execute("UPDATE sessions SET expires_at=? WHERE token_hash=? AND expires_at>? AND expires_at<?",
                           (now + days * 86400, h(token or ""), now, now + days * 43200)).rowcount == 1


def logout_all(user_id: int) -> None:
    with db.write() as con:
        con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def logout(token: str | None) -> None:
    if token:
        with db.write() as con:
            con.execute("DELETE FROM sessions WHERE token_hash=?", (h(token),))
