"""Connexion par code SMS (ou lien, si un expéditeur OVH est validé)."""
import hashlib
import hmac
import secrets
import time

from . import config, core, db

CODE_TTL, MAX_ATTEMPTS, SESSION_TTL = 600, 5, 90 * 86400


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_login(phone: str) -> str | None:
    """Prépare un code et renvoie le SMS, ou None (numéro inconnu ou trop de demandes)."""
    now = time.time()
    with db.write() as con:
        u = con.execute("SELECT * FROM users WHERE phone=? AND active=1", (phone,)).fetchone()
        if not u:
            return None
        recent = [r[0] for r in con.execute(
            "SELECT created_at FROM logins WHERE user_id=? AND created_at>?", (u["id"], now - 3600))]
        if len(recent) >= 5 or (recent and now - max(recent) < 45):
            return None
        code, link = f"{secrets.randbelow(10**6):06d}", secrets.token_urlsafe(24)
        con.execute("UPDATE logins SET used=1 WHERE user_id=?", (u["id"],))
        con.execute("INSERT INTO logins(user_id,code_hash,link_hash,created_at) VALUES(?,?,?,?)",
                    (u["id"], h(code), h(link), now))
    first = u["name"].split()[0][:20]
    msg = f"Bonjour {first}, {code} est ton code. {core.site_name()[:45]}, valable 10 min."
    if config.OVH_SENDER:
        msg += f" Ou ouvre {config.BASE_URL}/lien/{link}"
    return msg


def _session(con, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    con.execute("DELETE FROM sessions WHERE expires_at<?", (time.time(),))
    con.execute("INSERT INTO sessions VALUES(?,?,?)", (h(token), user_id, time.time() + SESSION_TTL))
    return token


def check_code(phone: str, code: str) -> str | None:
    with db.write() as con:
        r = con.execute(
            "SELECT l.* FROM logins l JOIN users u ON u.id=l.user_id WHERE u.phone=? AND u.active=1"
            " AND used=0 AND attempts<? AND created_at>? ORDER BY l.id DESC LIMIT 1",
            (phone, MAX_ATTEMPTS, time.time() - CODE_TTL)).fetchone()
        if not r:
            return None
        if not hmac.compare_digest(r["code_hash"], h(code.replace(" ", ""))):
            con.execute("UPDATE logins SET attempts=attempts+1 WHERE id=?", (r["id"],))
            return None
        con.execute("UPDATE logins SET used=1 WHERE id=?", (r["id"],))
        return _session(con, r["user_id"])


def check_link(link: str) -> str | None:
    with db.write() as con:
        r = con.execute(
            "SELECT l.* FROM logins l JOIN users u ON u.id=l.user_id WHERE link_hash=? AND u.active=1"
            " AND used=0 AND created_at>?", (h(link), time.time() - CODE_TTL)).fetchone()
        if not r:
            return None
        con.execute("UPDATE logins SET used=1 WHERE id=?", (r["id"],))
        return _session(con, r["user_id"])


def user_for(token: str | None):
    if not token:
        return None
    with db.read() as con:
        return con.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
                           " WHERE token_hash=? AND expires_at>? AND active=1",
                           (h(token), time.time())).fetchone()


def logout(token: str | None) -> None:
    if token:
        with db.write() as con:
            con.execute("DELETE FROM sessions WHERE token_hash=?", (h(token),))
