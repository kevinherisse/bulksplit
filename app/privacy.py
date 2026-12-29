"""Données personnelles : préférence de contact, export, effacement, durée de conservation."""
import hmac
import secrets
import time
from datetime import date

from . import auth, channels, core, db, mail, policy


def keep_sms(uid: int) -> None:
    """Reste au SMS : l'adresse e-mail n'a plus de raison d'être gardée."""
    if channels.mode() == "email":
        raise core.Refus("Les SMS sont désactivés sur ce site.")
    with db.write() as con:
        if not con.execute("SELECT phone FROM users WHERE id=?", (uid,)).fetchone()["phone"]:
            raise core.Refus("Donne d'abord ton numéro à l'organisateur.")
        con.execute("UPDATE users SET channel='sms', email='', asked=1 WHERE id=?", (uid,))
        con.execute("DELETE FROM email_codes WHERE user_id=?", (uid,))


def ask_email(uid: int, address: str) -> tuple[str, str]:
    """Prépare la vérification ; rien ne change tant que le code n'est pas saisi."""
    if channels.mode() == "sms":
        raise core.Refus("L'e-mail n'est pas disponible.")
    address, code = mail.valid(address), f"{secrets.randbelow(10**6):06d}"
    with db.write() as con:
        old = con.execute("SELECT created_at FROM email_codes WHERE user_id=?", (uid,)).fetchone()
        if old and time.time() - old["created_at"] < 45:
            raise core.Refus("Un code vient de partir. Attends un peu avant d'en redemander un.")
        con.execute("INSERT OR REPLACE INTO email_codes VALUES(?,?,?,?,0)",
                    (uid, address, auth.h(code), time.time()))
    return address, f"{code} est ton code pour recevoir les messages par e-mail. Il est valable 10 min."


def confirm_email(uid: int, code: str) -> None:
    with db.write() as con:
        r = con.execute("SELECT * FROM email_codes WHERE user_id=? AND attempts<5 AND created_at>?",
                        (uid, time.time() - auth.CODE_TTL)).fetchone()
        ok = bool(r) and hmac.compare_digest(r["code_hash"], auth.h(code.replace(" ", "")))
        if ok and con.execute("SELECT 1 FROM users WHERE email=? AND id<>?", (r["email"], uid)).fetchone():
            raise core.Refus("Cette adresse sert déjà à un autre compte.")
        if ok:
            con.execute("UPDATE users SET channel='email', email=?, asked=1 WHERE id=?", (r["email"], uid))
            con.execute("DELETE FROM email_codes WHERE user_id=?", (uid,))
        else:
            con.execute("UPDATE email_codes SET attempts=attempts+1 WHERE user_id=?", (uid,))
    if not ok:
        raise core.Refus("Code incorrect ou expiré.")


def pending_email(uid: int) -> str:
    with db.read() as con:
        r = con.execute("SELECT email FROM email_codes WHERE user_id=? AND created_at>?",
                        (uid, time.time() - auth.CODE_TTL)).fetchone()
    return r["email"] if r else ""


def export(uid: int) -> dict:
    with db.read() as con:
        u = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        campaigns = []
        for c in con.execute("SELECT * FROM campaigns ORDER BY id").fetchall():
            s = next((s for s in core.shares(con, c["id"]) if s["id"] == uid), None)
            if s:
                campaigns.append({
                    "campagne": c["name"], "total_euros": s["total"] / 100, "frais_de_port_euros": s["shipping"] / 100,
                    "paiement": s["method"] or ("annoncé" if s["announced"] else "non reçu"),
                    "reference": s["reference"],
                    "produits": [{"nom": x["name"], "quantite": x["qty"], "unite": x["unit"],
                                  "euros": x["cents"] / 100, "remis": bool(x["delivered"])} for x in s["lines"]]})
        groups = [r["name"] for r in con.execute("SELECT name FROM audiences a JOIN audience_members m"
                                                    " ON m.audience_id=a.id WHERE user_id=? ORDER BY name", (uid,))]
    return {"prenom": u["name"], "telephone": u["phone"], "email": u["email"] or None,
            "messages_par": ("email" if "@" in to else "sms") if (to := channels.contact(u)) else None, "administrateur": bool(u["is_admin"]), "audiences": groups, "commandes": campaigns}


def erase(uid: int) -> None:
    """Efface l'identité. Les quantités passées restent, sans nom, pour garder des totaux justes."""
    with db.write() as con:
        c = core.current(con)
        mine = next((s for s in core.shares(con, c["id"]) if s["id"] == uid), None) if c else None
        if mine and c["phase"] != "commandee":
            raise core.Refus("Une commande est en cours. Remets d'abord toutes les quantités à zéro, "
                             "ou attends qu'elle soit terminée.")
        if mine and not mine["delivered"] and (
                not c["pickup"] or (date.fromisoformat(core.today()) - date.fromisoformat(c["pickup"])).days <= 7):
            raise core.Refus("Il reste des fruits à récupérer. L'effacement sera possible une fois la liste "
                             "de retrait cochée, ou 7 jours après la date de retrait.")
        con.execute("UPDATE users SET name='Ancien membre', phone=NULL, email='', channel='sms',"
                    " key_hash='', link_key='', is_admin=0, active=0 WHERE id=?", (uid,))
        for table in ("sessions", "logins", "email_codes", "claims", "audience_members", "phone_sends"):
            con.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))


def purge() -> None:
    """Supprime ce qui n'est plus utile. La campagne la plus récente est toujours gardée."""
    now, months = time.time(), policy.months()
    with db.write() as con:
        con.execute("DELETE FROM logins WHERE created_at<?", (now - 86400,))
        con.execute("DELETE FROM email_codes WHERE created_at<?", (now - 86400,))
        con.execute("DELETE FROM claims WHERE created_at<?", (now - 86400,))
        con.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
        con.execute("DELETE FROM sms_log WHERE created_at<?", (now - 40 * 86400,))
        last = core.current(con)
        for c in con.execute("SELECT id FROM campaigns WHERE phase_at<? AND id<>?",
                             (now - months * 30.5 * 86400, last["id"] if last else 0)).fetchall():
            con.execute("DELETE FROM orders WHERE product_id IN (SELECT id FROM products WHERE campaign_id=?)", (c["id"],))
            for table in ("payments", "announcements", "notices", "phone_sends", "products"):
                con.execute(f"DELETE FROM {table} WHERE campaign_id=?", (c["id"],))
            con.execute("DELETE FROM campaigns WHERE id=?", (c["id"],))
