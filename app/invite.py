"""Accès sans e-mail, téléphone ni mot de passe.

Un lien de groupe, propre à une campagne, permet d'entrer avec un simple prénom. Chacun peut ensuite
créer son lien personnel pour revenir depuis un autre appareil. Il reste le même jusqu'à son remplacement.
Sans ce lien, « C'est moi » demande à l'admin de rouvrir le compte sur le nouvel appareil.
"""
import hmac
import secrets
import time
import unicodedata
from collections import deque

from . import auth, config, core, db

MAX_PEOPLE, MAX_PER_HOUR = 300, 40      # limite les dégâts si le lien circule trop
CLAIM_TTL, MAX_CLAIMS = 86400, 5        # demandes « C'est moi » : durée, nombre par personne
_recent: deque = deque()


class Taken(core.Refus):
    """Prénom déjà pris : c'est peut-être la même personne sur un autre appareil."""


def by_token(con, given: str):
    """La campagne à laquelle mène ce lien, ou None."""
    return next((c for c in con.execute("SELECT * FROM campaigns WHERE join_token<>''").fetchall()
                 if hmac.compare_digest(given.encode(), c["join_token"].encode())), None)


def campaign(given: str):
    with db.read() as con:
        return by_token(con, given)


def token(cid: int) -> str:
    with db.read() as con:
        r = con.execute("SELECT join_token FROM campaigns WHERE id=?", (cid,)).fetchone()
    return r["join_token"] if r else ""


def url(cid: int) -> str:
    return f"{config.BASE_URL}/rejoindre/{t}" if (t := token(cid)) else ""


def renew(cid: int) -> None:
    """Crée le lien de groupe de cette campagne, ou le remplace : l'ancien cesse de marcher aussitôt."""
    with db.write() as con:
        con.execute("UPDATE campaigns SET join_token=? WHERE id=?", (secrets.token_urlsafe(16), cid))


def disable(cid: int) -> None:
    with db.write() as con:
        con.execute("UPDATE campaigns SET join_token='' WHERE id=?", (cid,))


def _same(name: str) -> str:
    """« Léa », « lea » et « LEA  » se ressemblent trop pour être deux personnes."""
    flat = unicodedata.normalize("NFKD", name).casefold()
    return "".join(ch for ch in flat if ch.isalnum())


def clean(name: str) -> str:
    return " ".join("".join(ch for ch in name if ch.isprintable()).split())[:40]


def _check(con, given: str):
    if not (c := by_token(con, given)):
        raise core.Refus("Ce lien d'invitation n'est plus valable.")
    return c


def _admit(con, c, uid: int) -> None:
    if c["audience_id"]:
        con.execute("INSERT OR IGNORE INTO audience_members VALUES(?,?)", (c["audience_id"], uid))


def _still_open(c) -> None:
    if c["phase"] not in ("ouverte", "ajustement"):
        raise core.Refus(f"Cette commande est déjà bouclée. Demande le lien de la prochaine à {config.ORGANIZER}.")


def knows(c, uid: int) -> bool:
    with db.read() as con:
        return core.concerned(con, c["audience_id"], c["id"], uid)


def enter(given: str, uid: int) -> None:
    """Une personne déjà connectée rejoint une campagne de plus."""
    with db.write() as con:
        c = _check(con, given)
        _still_open(c)
        _admit(con, c, uid)


def named(con, name: str) -> list:
    return [u for u in con.execute("SELECT * FROM users WHERE active=1") if _same(u["name"]) == _same(name)]


def join(given: str, name: str, phone: str = "") -> int:
    """Crée la personne et l'ajoute à l'audience de la campagne du lien. Le numéro est facultatif."""
    name = clean(name)
    if not any(ch.isalpha() for ch in name):
        raise core.Refus("Entre ton prénom.")
    phone = core.normalize_phone(phone) if phone.strip() else None
    now = time.time()
    while _recent and _recent[0] < now - 3600:
        _recent.popleft()
    if len(_recent) >= MAX_PER_HOUR:
        raise core.Refus("Beaucoup de monde arrive en même temps. Réessaie dans une heure.")
    with db.write() as con:
        c = _check(con, given)
        # Avant l'étape : qui a déjà commandé peut revenir même quand la commande est bouclée.
        if same := named(con, name):
            if len(same) == 1 and not same[0]["is_admin"]:
                raise Taken(same[0]["name"])
            raise core.Refus(f"Il y a déjà « {name} » dans le groupe. Ajoute l'initiale de ton nom, "
                             f"ou demande ton lien personnel à {config.ORGANIZER}.")
        _still_open(c)
        if con.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0] >= MAX_PEOPLE:
            raise core.Refus("Le groupe est complet.")
        if phone and con.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone():
            _recent.append(now)                       # compté : on ne teste pas des numéros à la chaîne
            raise core.Refus(f"Ce numéro est déjà dans le groupe. Ouvre le lien reçu par SMS, ou vois avec {config.ORGANIZER}.")
        uid = con.execute("INSERT INTO users(name, phone) VALUES(?,?)", (name, phone)).lastrowid
        _admit(con, c, uid)
    _recent.append(now)
    return uid


# --- « C'est moi » : retrouver son compte avec l'accord de l'admin -------------

def ask_back(given: str, name: str) -> str:
    """Enregistre la demande et renvoie le secret gardé par l'appareil. N'ouvre rien."""
    secret, now = secrets.token_urlsafe(32), time.time()
    with db.write() as con:
        c = _check(con, given)
        same = named(con, clean(name))
        if len(same) != 1 or same[0]["is_admin"]:
            raise core.Refus(f"Demande ton lien personnel à {config.ORGANIZER}.")
        con.execute("DELETE FROM claims WHERE created_at<?", (now - CLAIM_TTL,))
        if con.execute("SELECT COUNT(*) FROM claims WHERE user_id=?", (same[0]["id"],)).fetchone()[0] >= MAX_CLAIMS:
            raise core.Refus(f"Trop de demandes pour ce prénom. Vois directement avec {config.ORGANIZER}.")
        used = {r["code"] for r in con.execute("SELECT code FROM claims")}
        while (code := f"{secrets.randbelow(10**4):04d}") in used:
            pass
        con.execute("INSERT INTO claims(user_id,secret_hash,code,created_at,campaign_id) VALUES(?,?,?,?,?)",
                    (same[0]["id"], auth.h(secret), code, now, c["id"]))
    return secret


_LIVE = ("SELECT c.*, u.name FROM claims c JOIN users u ON u.id=c.user_id"
         " WHERE u.active=1 AND u.is_admin=0 AND c.created_at>?")


def asking(secret: str | None):
    """La demande de cet appareil, ou None (refusée, expirée, déjà utilisée)."""
    if not secret:
        return None
    with db.read() as con:
        return con.execute(f"{_LIVE} AND c.secret_hash=?", (time.time() - CLAIM_TTL, auth.h(secret))).fetchone()


def waiting() -> list:
    """Demandes auxquelles l'admin n'a pas encore répondu."""
    with db.read() as con:
        return con.execute(f"{_LIVE} AND c.ok=0 ORDER BY c.id", (time.time() - CLAIM_TTL,)).fetchall()


def answer(claim: int, yes: bool) -> None:
    with db.write() as con:
        if yes:
            n = con.execute("UPDATE claims SET ok=1 WHERE id=? AND created_at>?",
                            (claim, time.time() - CLAIM_TTL)).rowcount
        else:
            n = con.execute("DELETE FROM claims WHERE id=? AND ok=0", (claim,)).rowcount
    if not n:
        raise core.Refus("Cette demande n'existe plus.")


def come_back(secret: str) -> int | None:
    """Compte à ouvrir si la demande est acceptée. Ne sert qu'une fois."""
    with db.write() as con:
        r = con.execute(f"{_LIVE} AND c.ok=1 AND c.secret_hash=?",
                        (time.time() - CLAIM_TTL, auth.h(secret))).fetchone()
        if r:
            con.execute("DELETE FROM claims WHERE id=?", (r["id"],))
            if c := con.execute("SELECT * FROM campaigns WHERE id=?", (r["campaign_id"],)).fetchone():
                _admit(con, c, r["user_id"])
    return r["user_id"] if r else None


def cancel(secret: str | None) -> None:
    with db.write() as con:
        con.execute("DELETE FROM claims WHERE secret_hash=?", (auth.h(secret or ""),))


def personal_link(uid: int, new: bool = False, cid: int = 0, keep: str = "") -> str:
    """Lien personnel, créé au besoin. `cid` : la campagne à ouvrir en arrivant. `new` le remplace : le précédent ne marche
    plus, et les appareils déjà connectés sont déconnectés (téléphone perdu, lien partagé), sauf `keep`."""
    with db.write() as con:
        u = con.execute("SELECT is_admin, link_key FROM users WHERE id=? AND active=1", (uid,)).fetchone()
        if not u:
            raise core.Refus("Utilisateur introuvable.")
        if u["is_admin"]:
            raise core.Refus("Un admin se connecte toujours avec un code, jamais avec un lien.")
        key = u["link_key"]
        if new or not key:
            key = secrets.token_urlsafe(24)
            con.execute("UPDATE users SET key_hash=?, link_key=?, asked=1 WHERE id=?", (auth.h(key), key, uid))
        if new:
            con.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (uid, auth.h(keep)))
    return f"{config.BASE_URL}/acces/{key}" + (f"?c={cid}" if cid else "")


def owner(key: str):
    with db.read() as con:
        return con.execute("SELECT * FROM users WHERE key_hash=? AND active=1 AND is_admin=0",
                           (auth.h(key),)).fetchone()


def share_text(c) -> str:
    """Message prêt à coller dans la discussion du groupe."""
    if not c:
        return ""
    home = f"{config.BASE_URL}/?c={c['id']}"
    end, link = core.window(c)[1], url(c["id"]) or home
    until = f" jusqu'au {core.fr(end)}" if end else ""
    pickup = (f" Retrait prévu le {core.fr(c['pickup'])}." if c["pickup"] else "") + (f" Adresse : {c['place']}." if c["place"] else "")
    return {
        "ouverte": f"Salut ! Les commandes sont ouvertes{until} : {c['name']}. Choisis ce que tu veux ici : {link}",
        "ajustement": f"On complète les lots{until} ! Regarde ce qui manque et ajuste ta part : {link}",
        "paiement": f"Les lots sont complets ! Regarde ta part et avance l'argent à {config.ORGANIZER} : {home}",
        "commandee": f"La commande est passée !{pickup} Le détail de ta part : {home}"}[c["phase"]]
