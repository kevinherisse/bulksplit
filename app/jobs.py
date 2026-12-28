"""Envois automatiques : début d'étape et rappel du lendemain."""
import logging
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import backup, channels, core, db, mail, privacy, sms, texts

log = logging.getLogger("uvicorn.error")
PARIS = ZoneInfo("Europe/Paris")
DELAY = 600            # 10 min pour corriger un changement d'étape fait par erreur
OFF_BY_DEFAULT = {"recu"}   # déjà visible sur le site, chaque SMS coûte
OPEN, CLOSE = 9, 20    # aucun envoi automatique la nuit


def now() -> datetime:
    return datetime.fromtimestamp(time.time(), PARIS)


def is_auto(con, key: str) -> bool:
    r = con.execute("SELECT enabled FROM sms_auto WHERE key=?", (key,)).fetchone()
    return bool(r["enabled"]) if r else key not in OFF_BY_DEFAULT


def claim(con, cid: int, key: str, uid: int = 0) -> bool:
    """Réserve un envoi : vrai une seule fois, même si deux envois se croisent."""
    return con.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?)",
                       (cid, key, uid, time.time())).rowcount == 1


def _message(c, key: str, user, cents: int = 0) -> tuple[str, str]:
    """(destinataire, texte), par SMS ou e-mail ; destinataire vide si injoignable."""
    to = channels.contact(user)
    return to, texts.build(key, user["name"], "@" in to, date=core.fr(core.window(c)[1]), retrait=core.fr(c["pickup"]),
                       montant=f"{cents // 100},{cents % 100:02d} euros" if cents else "")


def phase_messages(cid: int) -> list[tuple[str, str]]:
    """SMS de début d'étape, à tous (ou aux seuls participants après l'ajustement)."""
    with db.write() as con:
        c = core.current(con)
        if not c or c["id"] != cid or not claim(con, cid, c["phase"]):
            return []
        due = {s["id"]: s["total"] for s in core.shares(con, cid)}
        users = [u for u in con.execute("SELECT * FROM users WHERE active=1").fetchall()
                 if c["phase"] in ("ouverte", "ajustement") or u["id"] in due]
    return [_message(c, c["phase"], u, due.get(u["id"], 0)) for u in users]


def receipt(cid: int, uid: int) -> list[tuple[str, str]]:
    """Confirmation de paiement, une seule fois par personne et par campagne."""
    with db.write() as con:
        s = next((s for s in core.shares(con, cid) if s["id"] == uid and s["method"]), None)
        if not s or not is_auto(con, "recu") or not claim(con, cid, "recu", uid):
            return []
        c = core.current(con)
        u = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return [_message(c, "recu", u, s["total"])]


def _reminders(c) -> list[tuple[str, str]]:
    out = []
    with db.write() as con:
        asked = con.execute("SELECT sent_at FROM notices WHERE campaign_id=? AND key='paiement'",
                            (c["id"],)).fetchone()
        if not asked or not is_auto(con, "rappel"):
            return []
        if now().date() < datetime.fromtimestamp(asked["sent_at"], PARIS).date() + timedelta(days=1):
            return []
        for s in core.shares(con, c["id"]):
            if s["method"] or s["announced"] or not claim(con, c["id"], "rappel", s["id"]):
                continue
            u = con.execute("SELECT * FROM users WHERE id=?", (s["id"],)).fetchone()
            out.append((u, s["total"]))
    return [_message(c, "rappel", u, cents) for u, cents in out]


def _pickup_reminders(c) -> list[tuple[str, str]]:
    """Le lendemain du retrait, à ceux qui n'ont pas tout récupéré."""
    if not c["pickup"]:
        return []
    late = (now().date() - date.fromisoformat(c["pickup"])).days
    if not 1 <= late <= 3:                     # serveur arrêté ? pas de rappel une semaine après
        return []
    with db.write() as con:
        if not is_auto(con, "retrait"):
            return []
        users = [con.execute("SELECT * FROM users WHERE id=?", (s["id"],)).fetchone()
                 for s in core.shares(con, c["id"])
                 if not s["delivered"] and claim(con, c["id"], "retrait", s["id"])]
    return [_message(c, "retrait", u) for u in users]


def auto_notice(con, c) -> str:
    """'' si rien n'est prévu, 'now' si c'est l'heure, 'soon' si l'envoi est en attente."""
    if not c or not is_auto(con, c["phase"]) or con.execute(
            "SELECT 1 FROM notices WHERE campaign_id=? AND key=?", (c["id"], c["phase"])).fetchone():
        return ""
    since = datetime.fromtimestamp(c["phase_at"], PARIS)
    if c["phase"] == "ouverte":
        # Automatique seulement si l'ouverture a été programmée à l'avance.
        if not c["order_start"] or since.date().isoformat() >= c["order_start"]:
            return ""
        if now().date().isoformat() < c["order_start"]:
            return "soon"
        if not con.execute("SELECT 1 FROM products WHERE campaign_id=?", (c["id"],)).fetchone():
            return ""
    if c["phase"] == "ajustement" and all(
            core.fill(core.formats(con, p["id"]), core._total(con, p["id"]))["ok"]
            for p in con.execute("SELECT id FROM products WHERE campaign_id=?", (c["id"],)).fetchall()):
        return ""                              # toutes les caisses tombent juste : rien à demander
    return "now" if time.time() - c["phase_at"] >= DELAY and OPEN <= now().hour < CLOSE else "soon"


def due_messages() -> list[tuple[str, str]]:
    core.sync()
    with db.read() as con:
        c = core.current(con)
        ready = auto_notice(con, c)
    if not c or not OPEN <= now().hour < CLOSE:
        return []
    out = phase_messages(c["id"]) if ready == "now" else []
    if c["phase"] == "paiement":
        out += _reminders(c)
    if c["phase"] == "commandee":
        out += _pickup_reminders(c)
    return out


def deliver(messages: list[tuple[str, str]]) -> None:
    for to, text in messages:
        if not to:
            continue
        if "@" in to:
            mail.send(to, text)
        else:
            sms.send(to, text, reserve=20)     # garde de quoi envoyer les codes de connexion


_purged = ""


def tick() -> None:
    global _purged
    try:
        backup.daily(now().hour)
    except Exception:
        log.exception("Sauvegarde échouée, nouvel essai dans une minute.")
    try:
        if _purged != (day := now().date().isoformat()):
            privacy.purge()
            _purged = day
        deliver(due_messages())
    except Exception:
        log.exception("Envois automatiques interrompus, nouvel essai dans une minute.")
