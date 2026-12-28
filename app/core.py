"""Règles métier : phases, caisses, verrouillage, parts de chacun."""
import re
import unicodedata
from datetime import date

from . import db

PHASES = ["ouverte", "ajustement", "paiement", "commandee"]
LABELS = {"ouverte": "Commandes", "ajustement": "Ajustement",
          "paiement": "Paiement", "commandee": "Commandée"}


class Refus(Exception):
    """Action refusée, avec un message destiné à l'utilisateur."""


def normalize_phone(raw: str) -> str:
    p = re.sub(r"[\s.\-()]", "", raw)
    if p.startswith("00"):
        p = "+" + p[2:]
    elif re.fullmatch(r"0[1-9]\d{8}", p):
        p = "+33" + p[1:]
    if not re.fullmatch(r"\+[1-9]\d{7,14}", p):
        raise Refus("Ce numéro n'est pas valide.")
    return p


def parse_price(raw: str) -> int:
    raw = raw.replace("€", "").replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", raw):
        raise Refus("Ce prix n'est pas valide.")
    euros, _, cents = raw.partition(".")
    return int(euros) * 100 + int(cents.ljust(2, "0") or 0)


def current(con):
    return con.execute("SELECT * FROM campaigns ORDER BY id DESC LIMIT 1").fetchone()


def _campaign(con, cid):
    c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
    if not c:
        raise Refus("Commande introuvable.")
    return c


def _product(con, pid):
    p = con.execute(
        "SELECT p.*, c.phase FROM products p JOIN campaigns c ON c.id=p.campaign_id"
        " WHERE p.id=?", (pid,)).fetchone()
    if not p:
        raise Refus("Produit introuvable.")
    return p


def _total(con, pid):
    return con.execute("SELECT COALESCE(SUM(qty),0) FROM orders WHERE product_id=?",
                       (pid,)).fetchone()[0]


def change_qty(user_id: int, product_id: int, delta: int) -> None:
    """Ajoute ou retire une unité. En ajustement, une caisse pleine se verrouille."""
    if delta not in (-1, 1):
        raise Refus("On ajuste d'une unité à la fois.")
    with db.write() as con:
        p = _product(con, product_id)
        if p["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Les quantités ne sont plus modifiables.")
        if p["locked"]:
            raise Refus(f"{p['name']} : caisse déjà complète, ta quantité n'a pas changé.")
        row = con.execute("SELECT qty FROM orders WHERE user_id=? AND product_id=?",
                          (user_id, product_id)).fetchone()
        qty = (row["qty"] if row else 0) + delta
        if qty < 0:
            raise Refus("Tu es déjà à zéro.")
        con.execute("INSERT INTO orders VALUES(?,?,?) ON CONFLICT(user_id,product_id)"
                    " DO UPDATE SET qty=excluded.qty", (user_id, product_id, qty))
        total = _total(con, product_id)
        if p["phase"] == "ajustement" and total and total % p["crate_size"] == 0:
            con.execute("UPDATE products SET locked=1 WHERE id=?", (product_id,))


def unlock(product_id: int) -> None:
    with db.write() as con:
        if _product(con, product_id)["phase"] != "ajustement":
            raise Refus("On ne déverrouille que pendant l'ajustement.")
        con.execute("UPDATE products SET locked=0 WHERE id=?", (product_id,))


def drop_product(product_id: int) -> None:
    """Retire un produit de la commande (caisse impossible à remplir)."""
    with db.write() as con:
        if _product(con, product_id)["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Trop tard pour retirer un produit.")
        con.execute("DELETE FROM orders WHERE product_id=?", (product_id,))
        con.execute("DELETE FROM products WHERE id=?", (product_id,))


def _product_fields(name: str, unit: str, crate_size: int, price: int) -> tuple:
    name, unit = name.strip()[:60], unit.strip()[:12]
    if not name or not unit or not 1 <= crate_size <= 1000:
        raise Refus("Il faut un nom, une unité et une taille de caisse.")
    return name, unit, crate_size, price


def add_product(cid: int, name: str, unit: str, crate_size: int, price: int) -> None:
    fields = _product_fields(name, unit, crate_size, price)
    with db.write() as con:
        if _campaign(con, cid)["phase"] != "ouverte":
            raise Refus("On ajoute des produits seulement pendant les commandes.")
        con.execute("INSERT INTO products(campaign_id,name,unit,crate_size,crate_price)"
                    " VALUES(?,?,?,?,?)", (cid, *fields))


def edit_product(pid: int, name: str, unit: str, crate_size: int, price: int) -> None:
    fields = _product_fields(name, unit, crate_size, price)
    with db.write() as con:
        p = _product(con, pid)
        if p["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Les paiements sont ouverts : le prix ne peut plus changer.")
        if p["phase"] == "ajustement" and crate_size != p["crate_size"]:
            raise Refus("La taille de caisse ne change plus pendant l'ajustement.")
        con.execute("UPDATE products SET name=?, unit=?, crate_size=?, crate_price=? WHERE id=?",
                    (*fields, pid))


def _campaign_fields(name: str, *dates: str) -> tuple:
    if not name.strip():
        raise Refus("Donne un nom à la commande.")
    try:
        known = [date.fromisoformat(d) for d in dates if d]
    except ValueError:
        raise Refus("Une des dates n'est pas valide.") from None
    if known != sorted(known):
        raise Refus("Les dates doivent se suivre : commandes, ajustement, puis retrait.")
    return (name.strip()[:60], *dates)


def new_campaign(name: str, order_end: str = "", adjust_end: str = "", pickup: str = "") -> None:
    fields = _campaign_fields(name, order_end, adjust_end, pickup)
    with db.write() as con:
        c = current(con)
        if c and c["phase"] != "commandee":
            raise Refus("Termine d'abord la commande en cours.")
        con.execute("INSERT INTO campaigns(name,order_end,adjust_end,pickup) VALUES(?,?,?,?)", fields)


def edit_campaign(cid: int, name: str, order_end: str, adjust_end: str, pickup: str) -> None:
    fields = _campaign_fields(name, order_end, adjust_end, pickup)
    with db.write() as con:
        _campaign(con, cid)
        con.execute("UPDATE campaigns SET name=?, order_end=?, adjust_end=?, pickup=? WHERE id=?",
                    (*fields, cid))


def end_date(c) -> str:
    """Date limite de l'étape en cours."""
    return {"ouverte": c["order_end"], "ajustement": c["adjust_end"]}.get(c["phase"], "")


def move_phase(cid: int, frm: str, step: int, force: bool = False) -> None:
    """Avance ou recule d'une phase. `frm` évite un double clic."""
    with db.write() as con:
        c = _campaign(con, cid)
        if c["phase"] != frm or step not in (-1, 1):
            raise Refus("La phase a déjà changé.")
        i = PHASES.index(frm) + step
        if not 0 <= i < len(PHASES) or frm == "commandee":
            raise Refus("Changement de phase impossible.")
        to = PHASES[i]
        products = [(p, _total(con, p["id"])) for p in con.execute(
            "SELECT * FROM products WHERE campaign_id=?", (cid,)).fetchall()]
        if step == 1 and not any(t for _, t in products):
            raise Refus("Personne n'a encore commandé.")
        if to == "paiement":
            bad = [p["name"] for p, t in products if t % p["crate_size"]]
            if bad:
                raise Refus("Caisses incomplètes : " + ", ".join(bad) + ".")
        if to == "commandee" and not force:
            due = [s["name"] for s in shares(con, cid) if not s["method"]]
            if due:
                raise Refus("Paiements manquants : " + ", ".join(due) + ".")
        if step == -1 and frm == "paiement" and con.execute(
                "SELECT 1 FROM payments WHERE campaign_id=?", (cid,)).fetchone():
            raise Refus("Des paiements sont déjà cochés : décoche-les d'abord.")
        for p, t in products:
            lock = to != "ouverte" and t > 0 and t % p["crate_size"] == 0
            con.execute("UPDATE products SET locked=? WHERE id=?", (int(lock), p["id"]))
        con.execute("UPDATE campaigns SET phase=? WHERE id=?", (to, cid))


def split_cents(total: int, qtys: list[int]) -> list[int]:
    """Répartit `total` centimes au prorata, sans perdre un centime."""
    s = sum(qtys)
    if not s:
        return [0] * len(qtys)
    out = [total * q // s for q in qtys]
    order = sorted(range(len(qtys)), key=lambda i: -(total * qtys[i] % s))
    for i in order[:total - sum(out)]:
        out[i] += 1
    return out


def reference(cid: int, uid: int, name: str) -> str:
    a = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return f"FRUITS{cid}-{re.sub('[^A-Z]', '', a.upper())[:8]}{uid}"


def shares(con, cid: int) -> list[dict]:
    """Ce que chacun prend et doit."""
    people: dict[int, dict] = {}
    for p in con.execute("SELECT * FROM products WHERE campaign_id=? ORDER BY id", (cid,)).fetchall():
        rows = con.execute(
            "SELECT o.*, u.name FROM orders o JOIN users u ON u.id=o.user_id"
            " WHERE product_id=? AND qty>0 ORDER BY u.id", (p["id"],)).fetchall()
        qtys = [r["qty"] for r in rows]
        # Prix exact quand les caisses sont pleines, estimation arrondie avant.
        due = (sum(qtys) * p["crate_price"] + p["crate_size"] // 2) // p["crate_size"]
        for r, cents in zip(rows, split_cents(due, qtys)):
            s = people.setdefault(r["user_id"], {
                "id": r["user_id"], "name": r["name"], "lines": [], "total": 0,
                "reference": reference(cid, r["user_id"], r["name"]), "method": ""})
            s["lines"].append({"name": p["name"], "qty": r["qty"], "unit": p["unit"], "cents": cents})
            s["total"] += cents
    for r in con.execute("SELECT * FROM payments WHERE campaign_id=?", (cid,)):
        if r["user_id"] in people:
            people[r["user_id"]]["method"] = r["method"]
    return sorted(people.values(), key=lambda s: s["name"].lower())


def set_payment(cid: int, uid: int, method: str) -> None:
    if method not in ("", "virement", "cash"):
        raise Refus("Moyen de paiement inconnu.")
    with db.write() as con:
        if _campaign(con, cid)["phase"] not in ("paiement", "commandee"):
            raise Refus("Les paiements ne sont pas ouverts.")
        if uid not in [s["id"] for s in shares(con, cid)]:
            raise Refus("Cette personne n'a rien commandé.")
        con.execute("DELETE FROM payments WHERE campaign_id=? AND user_id=?", (cid, uid))
        if method:
            con.execute("INSERT INTO payments VALUES(?,?,?)", (cid, uid, method))


def board(con, uid: int) -> dict:
    """Tout ce qu'il faut pour afficher la commande en cours."""
    c = current(con)
    if not c:
        return {"c": None, "products": [], "mine": None, "shares": []}
    products = []
    for p in con.execute("SELECT * FROM products WHERE campaign_id=? ORDER BY id", (c["id"],)).fetchall():
        rows = con.execute("SELECT u.id, u.name, qty FROM orders JOIN users u ON u.id=user_id"
                           " WHERE product_id=? AND qty>0 ORDER BY u.name", (p["id"],)).fetchall()
        total, size = sum(r["qty"] for r in rows), p["crate_size"]
        crates = -(-total // size)
        products.append({**dict(p), "total": total, "crates": crates, "rest": total % size,
                         "target": max(crates, 1) * size, "missing": max(crates, 1) * size - total,
                         "mine": next((r["qty"] for r in rows if r["id"] == uid), 0),
                         "people": [{"name": r["name"], "qty": r["qty"]} for r in rows]})
    sh = shares(con, c["id"])
    return {"c": c, "products": products, "shares": sh,
            "mine": next((s for s in sh if s["id"] == uid), None)}
