"""Données personnelles : export, effacement, durée de conservation."""
import time
from datetime import date

from . import core, db, policy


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
            "administrateur": bool(u["is_admin"]), "audiences": groups, "commandes": campaigns}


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
        con.execute("UPDATE users SET name='Ancien membre', phone=NULL, email='',"
                    " key_hash='', link_key='', is_admin=0, active=0 WHERE id=?", (uid,))
        for table in ("sessions", "logins", "claims", "phone_keys", "audience_members", "phone_sends"):
            con.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))


def purge() -> None:
    """Supprime ce qui n'est plus utile. La campagne la plus récente est toujours gardée."""
    now, months = time.time(), policy.months()
    with db.write() as con:
        con.execute("DELETE FROM logins WHERE created_at<?", (now - 86400,))
        con.execute("DELETE FROM claims WHERE created_at<?", (now - 86400,))
        con.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
        last = core.current(con)
        for c in con.execute("SELECT id FROM campaigns WHERE phase_at<? AND id<>?",
                             (now - months * 30.5 * 86400, last["id"] if last else 0)).fetchall():
            con.execute("DELETE FROM orders WHERE product_id IN (SELECT id FROM products WHERE campaign_id=?)", (c["id"],))
            for table in ("payments", "announcements", "phone_sends", "products"):
                con.execute(f"DELETE FROM {table} WHERE campaign_id=?", (c["id"],))
            con.execute("DELETE FROM campaigns WHERE id=?", (c["id"],))
