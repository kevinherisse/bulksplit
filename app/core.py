"""Règles métier : phases, caisses, verrouillage, parts de chacun."""
import hashlib
import math
import re
import time
import unicodedata
from datetime import date, datetime
from functools import lru_cache
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import config, db, look

PHASES = ["ouverte", "ajustement", "paiement", "commandee"]
LABELS = {"ouverte": "Commandes", "ajustement": "Ajustement",
          "paiement": "Paiement", "commandee": "Commandée"}


DATES = ("order_start", "order_end", "adjust_start", "adjust_end", "pay_start", "pay_end", "pickup")
WINDOWS = {"ouverte": ("order_start", "order_end"), "ajustement": ("adjust_start", "adjust_end"),
           "paiement": ("pay_start", "pay_end")}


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


RECENT = 60 * 86400     # au-delà, une commande passée dont le retrait n'est pas coché ne s'affiche plus d'office


def latest(con):
    return con.execute("SELECT * FROM campaigns ORDER BY id DESC LIMIT 1").fetchone()


def running(con) -> list:
    """Campagnes à suivre : celles en cours, et les récentes dont il reste des produits à remettre."""
    return [c for c in con.execute("SELECT * FROM campaigns ORDER BY id DESC").fetchall() if c["phase"] != "commandee"
            or c["phase_at"] > time.time() - RECENT and any(not s["delivered"] for s in shares(con, c["id"]))]


def visible(con, uid: int) -> list:
    """Campagnes de cette personne : en cours, ou avec des produits à récupérer. À défaut, sa dernière."""
    rows = [c for c in con.execute("SELECT * FROM campaigns ORDER BY id DESC").fetchall()
            if concerned(con, c["audience_id"], c["id"], uid)]
    return [c for c in rows if c["phase"] != "commandee" or c["phase_at"] > time.time() - RECENT
            and any(s["id"] == uid and not s["delivered"] for s in shares(con, c["id"]))] or rows[:1]


def title(c) -> str:
    return f"Commande «\u00a0{c['name']}\u00a0»" if c else "Commande groupée"


def site_name() -> str:
    """Nom du site : SITE_NAME, sinon celui de la campagne. À plusieurs, un nom neutre : chacune a son audience."""
    if config.SITE_NAME:
        return config.SITE_NAME
    with db.read() as con:
        now = con.execute("SELECT * FROM campaigns WHERE phase<>'commandee'").fetchall()
        return "Commandes groupées" if len(now) > 1 else title(now[0] if now else latest(con))


def members(con, c) -> list:
    """Personnes à qui s'adresse la campagne : son audience, ou tout le monde."""
    return con.execute("SELECT * FROM users WHERE active=1 AND (?=0 OR id IN"
                       " (SELECT user_id FROM audience_members WHERE audience_id=?)) ORDER BY id",
                       (c["audience_id"], c["audience_id"])).fetchall()


def concerned(con, audience_id: int, cid: int, uid: int) -> bool:
    """Peut voir la campagne : son audience, les admins, et qui a déjà commandé."""
    return not audience_id or bool(con.execute(
        "SELECT 1 FROM audience_members WHERE audience_id=:a AND user_id=:u UNION"
        " SELECT 1 FROM users WHERE id=:u AND is_admin=1 UNION"
        " SELECT 1 FROM orders o JOIN products p ON p.id=o.product_id WHERE campaign_id=:c AND user_id=:u AND qty>0",
        {"a": audience_id, "u": uid, "c": cid}).fetchone())


def _audience(con, aid: int) -> int:
    if aid and not con.execute("SELECT 1 FROM audiences WHERE id=?", (aid,)).fetchone():
        raise Refus("Cette audience n'existe plus.")
    return aid


def all_full(con, cid: int) -> bool:
    """Toutes les caisses tombent juste : il n'y a rien à compléter."""
    return all(fill(crates(con, p["id"]), _total(con, p["id"]))["ok"]
               for p in con.execute("SELECT id FROM products WHERE campaign_id=?", (cid,)).fetchall())


def _campaign(con, cid):
    c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
    if not c:
        raise Refus("Commande introuvable.")
    return c


def _product(con, pid):
    p = con.execute(
        "SELECT p.*, c.phase, c.audience_id, " + ", ".join("c." + d for d in DATES) + " FROM products p JOIN campaigns c ON c.id=p.campaign_id"
        " WHERE p.id=?", (pid,)).fetchone()
    if not p:
        raise Refus("Produit introuvable.")
    return p


def formats(con, pid: int) -> dict[int, int]:
    """Tailles de caisse et leur prix, de la plus petite à la plus grande."""
    return {r["size"]: r["price"] for r in con.execute(
        "SELECT * FROM formats WHERE product_id=? ORDER BY size", (pid,))}


WHOLE = (100, 100, "")                 # pas d'une unité entière : (pas, base, sous-unité)
BIG = {"g": "kg", "ml": "L"}
NB = "\u00a0"                          # espace insécable : un nombre reste avec son unité
BIG_NAMES = {"g": ("kg", "kilo", "kilos"), "ml": ("l", "litre", "litres")}
MOST = 99                              # au plus, par personne et par produit : 99 kg, 99 paquets…


def _decimal(n: int, base: int) -> str:
    """n / base à la française, sans zéros inutiles (base : 100 ou 1000)."""
    whole, rest = divmod(n, base)
    return f"{whole},{rest:0{len(str(base)) - 1}d}".rstrip("0") if rest else str(whole)


def measure(n: int, p) -> tuple[str, str]:
    """`n` pas du produit `p`, en nombre et unité lisibles : 1,5 paquet, 450 g, 1,2 kg."""
    n *= p["step"]
    if not p["sub"]:
        return _decimal(n, 100), p["unit"]
    return (_decimal(n, 1000), BIG[p["sub"]]) if n >= 1000 else (str(n), p["sub"])


def amount(n: int, p) -> str:
    return NB.join(measure(n, p))


def scale(p) -> tuple[str, int]:
    """Unité du champ de saisie, toujours la même pour un produit : « kg » (1000 g), « g » (1) ou « pot » (100 centièmes)."""
    if not p["sub"]:
        return p["unit"], 100
    return (BIG[p["sub"]], 1000) if p["unit"].strip().lower() in BIG_NAMES[p["sub"]] else (p["sub"], 1)


def field(n: int, p) -> dict:
    """Ce que montre le champ : le nombre, son unité, et s'il faut une virgule au clavier."""
    unit, per = scale(p)
    return {"n": _decimal(n * p["step"], per) if per > 1 else str(n * p["step"]), "unit": unit, "comma": p["step"] % per > 0}


def parse_qty(typed: str, p) -> tuple[int, bool]:
    """« 1,5 » en nombre de pas, au plus proche et jamais zéro par arrondi. Dit aussi si ça tombait juste."""
    unit, per = scale(p)
    found = re.fullmatch(r"(\d{1,7})(?:[.,](\d{0,3})\d*)?", re.sub(r"\s", "", typed))
    if not found:
        raise Refus(f"{p['name']} : écris juste un nombre, en {unit}." + (" Exemple : 1,5." if p["step"] % per else ""))
    parts = int(found[1] + (found[2] or "").ljust(3, "0")) * per          # en millièmes de g, de ml ou de centième
    if parts > MOST * p["base"] * 1000:
        hint = f"Pour {found[1]}{NB}{p['sub']}, écris {_decimal(int(found[1]), 1000)}." if per == 1000 else f"Au plus {amount(MOST * p['base'] // p['step'], p)}."
        raise Refus(f"{p['name']} : {found[0]}{NB}{unit}, c'est trop. {hint}")
    step = p["step"] * 1000
    n = (2 * parts + step) // (2 * step)
    return (max(1, n) if parts else 0), n * step == parts


def progress(n: int, goal: int, p) -> str:
    """« 5/9 kg », « 300/600 g » ou « 450 g/1,8 kg »."""
    (a, ua), (b, ub) = measure(n, p), measure(goal, p)
    return f"{a}/{b}{NB}{ub}" if ua == ub or not n else f"{a}{NB}{ua}/{b}{NB}{ub}"


def lots(p) -> str:
    """Tailles des lots : « Lots de 2, 6 ou 9 kg », « Lot de 900 g »."""
    sizes = [measure(k * p["base"] // p["step"], p) for k, _ in p["formats"]]
    same = len({u for _, u in sizes}) == 1
    words = [n if same and i < len(sizes) - 1 else f"{n}{NB}{u}" for i, (n, u) in enumerate(sizes)]
    text = " ou ".join(filter(None, [", ".join(words[:-1]), words[-1]]))
    return f"{'Lot' if len(words) == 1 else 'Lots'} de {text}"


def parse_step(unit: str, number: str, sub: str, weight: str) -> tuple[int, int, str]:
    """Le pas tel que saisi : « 150 », « g », pour un lot de « 600 » g. Vide = une unité entière."""
    number, weight = (re.sub(r"\s", "", x).replace(",", ".") for x in (number, weight))
    if not number:
        return WHOLE
    if not sub:
        if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?", number) or not float(number):
            raise Refus("La part minimale n'est pas valide. Exemple : 0,5.")
        return round(float(number) * 100), 100, ""
    if sub not in BIG:
        raise Refus("Choisis une part en g, en ml ou en unités.")
    if not re.fullmatch(r"\d{1,6}", number) or not int(number):
        raise Refus(f"La part minimale doit être un nombre entier de {sub}.")
    if unit.strip().lower() in BIG_NAMES[sub]:
        weight = "1000"
    if not re.fullmatch(r"\d{1,6}", weight) or not int(weight):
        raise Refus(f"Indique combien de {sub} contient 1 {unit.strip()}.")
    return int(number), int(weight), sub


def step_form(p) -> dict:
    """Valeurs du formulaire : ce qui vient d'être saisi, sinon ce qui est enregistré."""
    if not p:
        return {"n": "1", "u": "", "w": ""}
    if "part_n" in p:
        return {"n": p["part_n"], "u": p["part_u"], "w": p["weight"]}
    found = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l)\b", p["name"], re.I)     # « (lot de 600 g) »
    guess = round(float(found[1].replace(",", ".")) * {"kg": 1000, "l": 1000, "cl": 10}.get(found[2].lower(), 1)) if found else ""
    step, base, sub = p.get("step", 100), p.get("base", 100), p.get("sub", "")
    return {"n": str(step), "u": sub, "w": str(base)} if sub else {"n": _decimal(step, 100), "u": "", "w": str(guess)}


def in_steps(sizes: dict[int, int], step: int, base: int) -> dict[int, int]:
    """Les mêmes caisses, comptées en pas. Tous les calculs se font ainsi, en nombres entiers."""
    return {k * base // step: price for k, price in sizes.items()}


def crates(con, pid: int) -> dict[int, int]:
    return in_steps(formats(con, pid), *con.execute("SELECT step, base FROM products WHERE id=?", (pid,)).fetchone())


def fill(sizes: dict[int, int], total: int) -> dict:
    """Cherche les caisses les moins chères qui font exactement `total`.

    Renvoie aussi les totaux réalisables juste en dessous et juste au-dessus.
    """
    return dict(_fill(tuple(sorted(sizes.items())), total))


@lru_cache(maxsize=2048)
def _fill(pairs: tuple[tuple[int, int], ...], total: int) -> dict:
    """Le même calcul revient à chaque affichage : on garde les derniers résultats."""
    sizes = dict(pairs)
    biggest = max(sizes)
    top = max(1, -(-total // biggest)) * biggest       # toujours réalisable
    best = [(0, 0, 0)] + [None] * top                  # (prix, nb de caisses, dernière taille)
    for n in range(1, top + 1):
        best[n] = min(((best[n - k][0] + p, best[n - k][1] + 1, k)
                       for k, p in sizes.items() if k <= n and best[n - k]), default=None)
    up = next(n for n in range(total, top + 1) if best[n])
    down = next(n for n in range(total, -1, -1) if best[n])
    crates, n = {}, up
    while n:
        k = best[n][2]
        crates[k] = crates.get(k, 0) + 1
        n -= k
    # Hors compte rond : estimation au prix du prochain total réalisable.
    cost = (best[up][0] * total + up // 2) // up if up else 0
    return {"ok": up == total, "cost": cost, "crates": sorted(crates.items(), reverse=True),
            "missing": up - total, "excess": total - down, "target": top}


def unit_price(sizes: dict[int, int]) -> int:
    """Prix à l'unité affiché : celui du format le plus cher. La vraie part ne le dépasse jamais."""
    return max(-(-price // size) for size, price in sizes.items())


def _is_full(con, pid: int, total: int) -> bool:
    """Vrai quand le total fait des lots entiers, quel que soit leur format : on peut le commander tel quel."""
    return total > 0 and fill(crates(con, pid), total)["ok"]


def orderable(sizes: dict[int, int], top: int) -> list[bool]:
    """Pour chaque total de 0 à `top` : fait-il des lots entiers ? Zéro ne se commande pas."""
    can = [True] + [False] * top
    for n in range(1, top + 1):
        can[n] = any(k <= n and can[n - k] for k in sizes)
    return [False] + can[1:]


def _total(con, pid):
    return con.execute("SELECT COALESCE(SUM(qty),0) FROM orders WHERE product_id=?",
                       (pid,)).fetchone()[0]


def _move(user_id: int, product_id: int, goal) -> tuple[int, bool]:
    """Passe la quantité à `goal(produit, quantité)`, en pas. Renvoie la nouvelle, et si un lot complet l'a arrêtée.

    En ajustement, dès que le total fait des lots entiers, le produit est complet et se verrouille. Une quantité écrite
    à la main s'arrête au lot complet le plus proche de ce qui est demandé. Un produit que personne n'a pris ne se
    commande plus, sauf par la personne qui vient de le vider : elle peut se raviser.
    """
    with db.write() as con:
        p = _product(con, product_id)
        if p["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Les quantités ne sont plus modifiables.")
        if why := closed_reason(p):
            raise Refus(why)
        if not concerned(con, p["audience_id"], p["campaign_id"], user_id):
            raise Refus("Cette commande ne t'est pas ouverte.")
        if p["locked"]:
            raise Refus(f"{p['name']} : lot déjà complet, ta quantité n'a pas changé.")
        row = con.execute("SELECT qty FROM orders WHERE user_id=? AND product_id=?",
                          (user_id, product_id)).fetchone()
        qty = row["qty"] if row else 0
        new = want = goal(p, qty)
        if want < 0:
            raise Refus("Tu es déjà à zéro.")
        if want == qty:
            return qty, False
        if p["phase"] == "ajustement":
            total = _total(con, product_id)
            if not total and p["lock_user"] != user_id:
                raise Refus(f"{p['name']} : personne n'en a pris, il n'est plus proposé.")
            others, way = total - qty, 1 if want > qty else -1
            can = orderable(crates(con, product_id), others + max(qty, want))
            full = next((n for n in range(want, qty, -way) if can[others + n]), None)
            if full is None and not others + want:
                con.execute("UPDATE products SET lock_user=? WHERE id=?", (user_id, product_id))
            if full is not None:
                new = full
                con.execute("UPDATE products SET locked=1, lock_user=?, lock_at=?, lock_delta=? WHERE id=?",
                            (user_id, time.time(), new - qty, product_id))
        con.execute("INSERT INTO orders(user_id,product_id,qty) VALUES(?,?,?) ON CONFLICT(user_id,product_id)"
                    " DO UPDATE SET qty=excluded.qty", (user_id, product_id, new))
        return new, new != want


def change_qty(user_id: int, product_id: int, delta: int) -> None:
    """Un appui sur + ou − : un pas de plus ou de moins (une unité, un demi-paquet…)."""
    if delta not in (-1, 1):
        raise Refus("On ajuste d'un pas à la fois.")
    _move(user_id, product_id, lambda p, qty: qty + delta)


def set_qty(user_id: int, product_id: int, typed: str) -> str:
    """Quantité écrite à la main, dans l'unité du champ. Renvoie une phrase si elle n'est pas gardée telle quelle."""
    seen = {}

    def goal(p, qty):
        seen["p"] = p
        if not typed.strip():                       # champ vidé puis quitté : rien ne change
            return qty
        n, seen["exact"] = parse_qty(typed, p)
        return n
    new, stopped = _move(user_id, product_id, goal)
    p = seen["p"]
    if stopped:
        return f"{p['name']} : le lot est complet avec {amount(new, p)} pour toi, on s'arrête là."
    if not seen.get("exact", True):
        why = "ça ne se partage pas" if p["step"] == p["base"] else f"ça se prend par {amount(1, p)}"
        return f"{p['name']} : arrondi à {amount(new, p)}, car {why}."
    return ""


UNDO = 10  # secondes pendant lesquelles « Annuler » est proposé


def undo(user_id: int, product_id: int) -> None:
    """Annule l'appui qui vient de remplir la caisse.

    La caisse étant verrouillée, personne n'a pu modifier les quantités entre-temps.
    """
    with db.write() as con:
        p = _product(con, product_id)
        if (p["phase"] != "ajustement" or not p["locked"] or p["lock_user"] != user_id
                or time.time() - p["lock_at"] > UNDO + 4):       # marge pour le réseau
            raise Refus("Trop tard pour annuler. Demande à l'organisateur de déverrouiller.")
        con.execute("UPDATE orders SET qty=qty-? WHERE user_id=? AND product_id=?",
                    (p["lock_delta"], user_id, product_id))
        con.execute("UPDATE products SET locked=0, lock_user=NULL WHERE id=?", (product_id,))


def unlock(product_id: int) -> None:
    with db.write() as con:
        if _product(con, product_id)["phase"] != "ajustement":
            raise Refus("On ne déverrouille que pendant l'ajustement.")
        con.execute("UPDATE products SET locked=0, lock_user=NULL WHERE id=?", (product_id,))


def drop_product(product_id: int) -> None:
    """Retire un produit de la commande (caisse impossible à remplir)."""
    with db.write() as con:
        if _product(con, product_id)["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Trop tard pour retirer un produit.")
        con.execute("DELETE FROM orders WHERE product_id=?", (product_id,))
        con.execute("DELETE FROM products WHERE id=?", (product_id,))  # et ses formats


def _product_fields(name: str, unit: str, sizes: dict[int, int], step: tuple = WHOLE) -> tuple:
    name, unit = name.strip()[:60], unit.strip()[:12]
    if not name or not unit:
        raise Refus("Il faut un nom et une unité.")
    if not 1 <= len(sizes) <= 8 or not all(1 <= k <= 1000 for k in sizes):
        raise Refus("Il faut entre 1 et 8 tailles de lot, avec leur prix.")
    part, base, sub = step
    common = math.gcd(*(k * base for k in sizes))
    if common % part:
        near = [max((d for d in range(1, min(part, common) + 1) if common % d == 0)),
                min((d for d in range(part, common + 1) if common % d == 0), default=0)]
        say = [amount(1, {"step": d, "base": base, "sub": sub, "unit": unit}) for d in near if d]
        raise Refus(f"Avec une part de {amount(1, {'step': part, 'base': base, 'sub': sub, 'unit': unit})}, les lots"
                    f" ne tombent pas juste. Essaie {' ou '.join(say)}.")
    if max(sizes) * base // part > 1000:
        raise Refus("Cette part est trop petite pour la taille des lots.")
    return name, unit, part, base, sub


def parse_formats(sizes: list[str], prices: list[str]) -> dict[int, int]:
    out = {}
    for size, price in zip(sizes, prices):
        size, price = size.strip(), price.strip()
        if not size and not price:
            continue                                   # ligne laissée vide
        if not re.fullmatch(r"\d{1,4}", size):
            raise Refus("La taille du lot doit être un nombre entier.")
        if int(size) in out:
            raise Refus(f"Le format {size} est indiqué deux fois.")
        out[int(size)] = parse_price(price)
    return out


def _save_formats(con, pid: int, sizes: dict[int, int]) -> None:
    con.execute("DELETE FROM formats WHERE product_id=?", (pid,))
    con.executemany("INSERT INTO formats VALUES(?,?,?)", [(pid, k, p) for k, p in sizes.items()])


def _look(name: str, emoji: str | None, color: str | None) -> tuple[str, str]:
    """Ce qui n'est pas précisé est deviné d'après le nom."""
    e, c = look.guess(name)
    try:
        return look.check(e if emoji is None else emoji, color or c)
    except look.BadLook as err:
        raise Refus(str(err)) from None


def _save_photo(con, pid: int, photo: bytes | None) -> None:
    """None : on ne touche à rien. Vide : on retire la photo."""
    if photo is None:
        return
    con.execute("DELETE FROM photos WHERE product_id=?", (pid,))
    if photo:
        con.execute("INSERT INTO photos VALUES(?,?,?)",
                    (pid, photo, hashlib.sha256(photo).hexdigest()[:12]))


def _note(text: str) -> str:
    return " ".join(text.split())[:140]


def _insert_product(con, cid: int, name: str, unit: str, step: int, base: int, sub: str, sizes: dict[int, int],
                    emoji: str, color: str, photo: bytes | None, note: str = "") -> None:
    pid = con.execute("INSERT INTO products(campaign_id,name,unit,step,base,sub,emoji,color,note) VALUES(?,?,?,?,?,?,?,?,?)",
                      (cid, name, unit, step, base, sub, emoji, color, _note(note))).lastrowid
    _save_formats(con, pid, sizes)
    _save_photo(con, pid, photo)


def add_product(cid: int, name: str, unit: str, sizes: dict[int, int], emoji: str | None = None,
                color: str | None = None, photo: bytes | None = None, step: tuple = WHOLE,
                note: str = "") -> None:
    fields, skin = _product_fields(name, unit, sizes, step), _look(name, emoji, color)
    with db.write() as con:
        if _campaign(con, cid)["phase"] != "ouverte":
            raise Refus("On ajoute des produits seulement pendant les commandes.")
        _insert_product(con, cid, *fields, sizes, *skin, photo, note)


def edit_product(pid: int, name: str, unit: str, sizes: dict[int, int], emoji: str | None = None,
                 color: str | None = None, photo: bytes | None = None, step: tuple | None = None,
                 note: str | None = None) -> None:
    """`step` ou `note` absents : ils ne changent pas. Les quantités déjà prises gardent la même valeur."""
    skin = _look(name, emoji, color)
    with db.write() as con:
        p = _product(con, pid)
        fields = _product_fields(name, unit, sizes, step or (p["step"], p["base"], p["sub"]))
        part, base = fields[2:4]
        if p["phase"] not in ("ouverte", "ajustement"):
            raise Refus("Les paiements sont ouverts : le prix ne peut plus changer.")
        if p["phase"] == "ajustement" and set(sizes) != set(formats(con, pid)):
            raise Refus("Les tailles de lot ne changent plus pendant l'ajustement.")
        if part * p["base"] != p["step"] * base:
            if p["phase"] == "ajustement":
                raise Refus("Le pas ne change plus pendant l'ajustement.")
            if con.execute("SELECT 1 FROM orders WHERE product_id=? AND qty*?%?<>0",
                           (pid, p["step"] * base, part * p["base"])).fetchone():
                raise Refus(f"Quelqu'un a déjà pris une quantité qui ne se compte pas par"
                            f" {amount(1, {'step': part, 'base': base, 'sub': fields[4], 'unit': fields[1]})}.")
            con.execute("UPDATE orders SET qty=qty*?/? WHERE product_id=?", (p["step"] * base, part * p["base"], pid))
        con.execute("UPDATE products SET name=?, unit=?, step=?, base=?, sub=?, emoji=?, color=?, note=? WHERE id=?",
                    (*fields, *skin, p["note"] if note is None else _note(note), pid))
        _save_formats(con, pid, sizes)
        _save_photo(con, pid, photo)


def today() -> str:
    return datetime.now(ZoneInfo("Europe/Paris")).date().isoformat()


def fr(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d/%m/%Y") if iso else ""


def window(c) -> tuple[str, str]:
    """Début et fin de l'étape en cours (vides si non fixés)."""
    a, b = WINDOWS.get(c["phase"], ("", ""))
    return (c[a], c[b]) if a else ("", "")


def closed_reason(c) -> str:
    """Pourquoi on ne peut pas modifier les quantités aujourd'hui, ou ''."""
    start, end = window(c)
    if start and today() < start:
        return f"Ça ouvre le {fr(start)}."
    if end and today() > end:
        return f"C'est terminé depuis le {fr(end)}."
    return ""


def _campaign_fields(name: str, dates: dict) -> tuple:
    if not name.strip():
        raise Refus("Donne un nom à la campagne.")
    d = {k: dates.get(k, "") for k in DATES}
    try:
        # Réécrit au format AAAA-MM-JJ : les comparaisons de texte restent justes.
        d = {k: date.fromisoformat(v).isoformat() if v else "" for k, v in d.items()}
    except ValueError:
        raise Refus("Une des dates n'est pas valide.") from None
    last = ""
    for phase, (a, b) in WINDOWS.items():
        if d[a] and d[b] and d[b] < d[a]:
            raise Refus(f"{LABELS[phase]} : la fin est avant le début.")
        first = d[a] or d[b]
        if first and last and first <= last:
            raise Refus(f"{LABELS[phase]} : cette étape doit commencer après la fin de la précédente.")
        last = d[b] or d[a] or last
    if d["pickup"] and d["pickup"] < (d["pay_start"] or d["adjust_end"] or d["order_end"]):
        raise Refus("Le retrait des fruits est prévu trop tôt.")
    return (name.strip()[:60], *d.values())


def _place(raw: str) -> str:
    """Adresse de retrait, sur une ligne : elle va aussi dans les SMS."""
    return " ".join(raw.split())[:120]


def parse_shipping(on: bool, amount: str, mode: str) -> tuple[int, str]:
    if not on:
        return 0, "egal"
    cents = parse_price(amount) if amount.strip() else 0
    if not cents:
        raise Refus("Indique le montant des frais de port.")
    if mode not in ("egal", "montant"):
        raise Refus("Choisis comment répartir les frais de port.")
    return cents, mode


def sources(con) -> list:
    """Campagnes dont on peut reprendre les produits, la plus récente d'abord."""
    return con.execute("SELECT c.id, c.name, COUNT(*) AS n FROM campaigns c JOIN products p ON p.campaign_id=c.id"
                       " GROUP BY c.id ORDER BY c.id DESC").fetchall()


def import_rows(con, cid: int) -> list[dict]:
    """Produits d'une campagne, prêts à être modifiés dans le formulaire de la suivante."""
    return [{**dict(p), "i": i, "src": p["id"], "formats": list(formats(con, p["id"]).items())}
            for i, p in enumerate(con.execute(
                "SELECT p.*, COALESCE(ph.tag, '') AS photo FROM products p LEFT JOIN photos ph ON ph.product_id=p.id"
                " WHERE campaign_id=? ORDER BY p.id", (cid,)).fetchall())]


def new_campaign(name: str, dates: dict | None = None, shipping: tuple[int, str] = (0, "egal"),
                 products: list[dict] = (), audience: int = 0, place: str = "") -> int:
    """Ouvre une campagne avec ses produits : tout est créé, ou rien. Les autres continuent. Renvoie son numéro.

    `src` est le produit d'origine s'il est importé : sa photo est reprise si `photo` vaut None.
    """
    fields = _campaign_fields(name, dates or {})
    ready = [(_product_fields(p["name"], p["unit"], p["sizes"],
                              (p.get("step", 100), p.get("base", 100), p.get("sub", ""))), p["sizes"],
              _look(p["name"], p.get("emoji"), p.get("color")), p.get("photo"), p.get("src"),
              p.get("note", "")) for p in products]
    with db.write() as con:
        new = con.execute(f"INSERT INTO campaigns(name,{','.join(DATES)}) VALUES(?,?,?,?,?,?,?,?)",
                          fields).lastrowid
        con.execute("UPDATE campaigns SET shipping=?, ship_mode=?, phase_at=?, audience_id=?, place=? WHERE id=?",
                    (*shipping, time.time(), _audience(con, audience), _place(place), new))
        for named, sizes, skin, photo, src, note in ready:
            if photo is None and src:
                old = con.execute("SELECT data FROM photos WHERE product_id=?", (src,)).fetchone()
                photo = old and old["data"]
            _insert_product(con, new, *named, sizes, *skin, photo, note)
    return new


def edit_campaign(cid: int, name: str, dates: dict, shipping: tuple[int, str] | None = None,
                  audience: int | None = None, place: str | None = None) -> None:
    fields = _campaign_fields(name, dates)
    with db.write() as con:
        c = _campaign(con, cid)
        if shipping and shipping != (c["shipping"], c["ship_mode"]):
            if c["phase"] not in ("ouverte", "ajustement"):
                raise Refus("Les paiements sont ouverts : les frais de port ne changent plus.")
            con.execute("UPDATE campaigns SET shipping=?, ship_mode=? WHERE id=?", (*shipping, cid))
        if audience is not None:
            con.execute("UPDATE campaigns SET audience_id=? WHERE id=?", (_audience(con, audience), cid))
        if place is not None:
            con.execute("UPDATE campaigns SET place=? WHERE id=?", (_place(place), cid))
        con.execute(f"UPDATE campaigns SET name=?, {', '.join(d + '=?' for d in DATES)} WHERE id=?",
                    (*fields, cid))


def next_start(c) -> str:
    return {"ouverte": c["adjust_start"], "ajustement": c["pay_start"]}.get(c["phase"], "")


def sync() -> None:
    """Passe à l'étape suivante quand sa date de début est arrivée.

    Si une condition manque (caisse incomplète, aucune commande), rien ne bouge :
    l'organisateur tranche.
    """
    with db.read() as con:
        ids = [r["id"] for r in con.execute("SELECT id FROM campaigns WHERE phase IN ('ouverte','ajustement')")]
    for cid in ids:                                    # une campagne bloquée ne retient pas les autres
        for _ in range(2):
            with db.read() as con:
                c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
            if not c or not next_start(c) or today() < next_start(c):
                break
            try:
                move_phase(cid, c["phase"], 1)
            except Refus:
                break


def wipe(con, cid: int) -> None:
    """Supprime une campagne et tout ce qui s'y rattache."""
    con.execute("DELETE FROM orders WHERE product_id IN (SELECT id FROM products WHERE campaign_id=?)", (cid,))
    for table in ("payments", "announcements", "phone_sends", "claims", "products"):
        con.execute(f"DELETE FROM {table} WHERE campaign_id=?", (cid,))
    con.execute("DELETE FROM campaigns WHERE id=?", (cid,))


def delete_campaign(cid: int) -> None:
    with db.write() as con:
        if _campaign(con, cid)["phase"] == "commandee":
            raise Refus("Une commande passée s'efface toute seule, après la durée choisie dans « Données personnelles ».")
        if con.execute("SELECT 1 FROM payments WHERE campaign_id=:c UNION"
                       " SELECT 1 FROM announcements WHERE campaign_id=:c", {"c": cid}).fetchone():
            raise Refus("Des paiements sont déjà annoncés ou cochés : annule-les d'abord.")
        wipe(con, cid)


def move_phase(cid: int, frm: str, step: int) -> None:
    """Avance ou recule d'une phase. `frm` évite un double clic."""
    with db.write() as con:
        c = _campaign(con, cid)
        if c["phase"] != frm or step not in (-1, 1):
            raise Refus("La phase a déjà changé.")
        i = PHASES.index(frm) + step
        if not 0 <= i < len(PHASES) or frm == "commandee":
            raise Refus("Changement de phase impossible.")
        to = PHASES[i]
        if step == -1 and (start := next_start({**dict(c), "phase": to})) and today() >= start:
            raise Refus(f"Repousse d'abord le début de l'étape « {LABELS[frm]} » (prévu le {fr(start)}).")
        products = [(p, _total(con, p["id"])) for p in con.execute(
            "SELECT * FROM products WHERE campaign_id=?", (cid,)).fetchall()]
        if step == 1 and not any(t for _, t in products):
            raise Refus("Personne n'a encore commandé.")
        if to == "paiement":
            bad = [p["name"] for p, t in products if not fill(crates(con, p["id"]), t)["ok"]]
            if bad:
                raise Refus("Lots incomplets : " + ", ".join(bad) + ".")
        if to == "commandee":  # on ne commande que si tout le monde a payé
            due = [s["name"] for s in shares(con, cid) if not s["method"]]
            if due:
                raise Refus("Paiements manquants : " + ", ".join(due) + ".")
        if step == -1 and frm == "paiement" and con.execute(
                "SELECT 1 FROM payments WHERE campaign_id=:c UNION"
                " SELECT 1 FROM announcements WHERE campaign_id=:c", {"c": cid}).fetchone():
            raise Refus("Des paiements sont déjà annoncés ou cochés : annule-les d'abord.")
        for p, t in products:
            lock = to != "ouverte" and _is_full(con, p["id"], t)
            con.execute("UPDATE products SET locked=?, lock_user=NULL WHERE id=?", (int(lock), p["id"]))
        con.execute("UPDATE campaigns SET phase=?, phase_at=? WHERE id=?", (to, time.time(), cid))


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


def _all_formats(con, cid: int) -> dict[int, dict[int, int]]:
    """Les formats de tous les produits d'une campagne, en une seule lecture."""
    out: dict[int, dict[int, int]] = {}
    for r in con.execute("SELECT f.* FROM formats f JOIN products p ON p.id=f.product_id WHERE p.campaign_id=?"
                         " ORDER BY f.size", (cid,)):
        out.setdefault(r["product_id"], {})[r["size"]] = r["price"]
    return out


def _all_orders(con, cid: int) -> dict[int, list]:
    """Ce que chacun a pris, par produit, en une seule lecture."""
    out: dict[int, list] = {}
    for r in con.execute("SELECT o.*, u.name FROM orders o JOIN users u ON u.id=o.user_id JOIN products p ON p.id=o.product_id"
                         " WHERE p.campaign_id=? AND o.qty>0 ORDER BY u.id", (cid,)):
        out.setdefault(r["product_id"], []).append(r)
    return out


def shares(con, cid: int) -> list[dict]:
    """Ce que chacun prend et doit."""
    sizes, orders = _all_formats(con, cid), _all_orders(con, cid)
    people: dict[int, dict] = {}
    for p in con.execute("SELECT * FROM products WHERE campaign_id=? ORDER BY id", (cid,)).fetchall():
        rows = orders.get(p["id"])
        if not rows:
            continue
        qtys = [r["qty"] for r in rows]
        due = fill(in_steps(sizes[p["id"]], p["step"], p["base"]), sum(qtys))["cost"]
        for r, cents in zip(rows, split_cents(due, qtys)):
            s = people.setdefault(r["user_id"], {
                "id": r["user_id"], "name": r["name"], "lines": [], "total": 0,
                "reference": reference(cid, r["user_id"], r["name"]), "method": "",
                "announced": False, "shipping": 0, "delivered": True})
            s["lines"].append({"id": p["id"], "name": p["name"], "emoji": p["emoji"], "qty": r["qty"],
                               "unit": p["unit"], "step": p["step"], "base": p["base"], "sub": p["sub"], "note": p["note"],
                               "cents": cents, "delivered": r["delivered"]})
            s["delivered"] = s["delivered"] and bool(r["delivered"])
            s["total"] += cents
    c = _campaign(con, cid)
    if c["shipping"] and people:
        weights = [s["total"] if c["ship_mode"] == "montant" else 1 for s in people.values()]
        for s, cents in zip(people.values(), split_cents(c["shipping"], weights if sum(weights) else
                                                         [1] * len(weights))):
            s["shipping"] = cents
            s["total"] += cents
    for r in con.execute("SELECT * FROM payments WHERE campaign_id=?", (cid,)):
        if r["user_id"] in people:
            people[r["user_id"]]["method"] = r["method"]
    for r in con.execute("SELECT * FROM announcements WHERE campaign_id=?", (cid,)):
        if r["user_id"] in people:
            people[r["user_id"]]["announced"] = True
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
        con.execute("DELETE FROM announcements WHERE campaign_id=? AND user_id=?", (cid, uid))
        if method:
            con.execute("INSERT INTO payments VALUES(?,?,?)", (cid, uid, method))


def deliver(uid: int, pid: int, done: bool) -> None:
    with db.write() as con:
        if _product(con, pid)["phase"] != "commandee":
            raise Refus("La commande n'est pas encore passée.")
        con.execute("UPDATE orders SET delivered=? WHERE user_id=? AND product_id=?", (int(done), uid, pid))


def announce(uid: int, cid: int, paid: bool) -> None:
    with db.write() as con:
        if _campaign(con, cid)["phase"] not in ("paiement", "commandee"):
            raise Refus("Les paiements ne sont pas ouverts.")
        mine = next((s for s in shares(con, cid) if s["id"] == uid), None)
        if not mine or mine["method"]:
            raise Refus("Rien à payer, ou paiement déjà confirmé.")
        con.execute("DELETE FROM announcements WHERE campaign_id=? AND user_id=?", (cid, uid))
        if paid:
            con.execute("INSERT INTO announcements VALUES(?,?)", (cid, uid))


def pay_filled(cents: int) -> bool:
    """Le lien contient déjà le montant. Lydia compte en centimes, de 1 à 1000 €."""
    return "{montant}" in config.PAY_URL or "{centimes}" in config.PAY_URL and 100 <= cents <= 100_000


def pay_link(cents: int, ref: str) -> str:
    url = config.PAY_URL
    if not pay_filled(cents):           # hors limites, Lydia bloquerait un montant vide : la personne le saisit
        url = re.sub(r"&\w+=\{centimes\}", "", url)
    return (url.replace("{montant}", f"{cents // 100}.{cents % 100:02d}").replace("{centimes}", str(cents))
            .replace("{reference}", quote(ref, safe="")))


def picture(size: int, total: int, mine: int) -> dict:
    """Dessin : une pile de ronds par lot complet (de la plus grande taille), puis le lot en cours.

    Mes unités sont montrées d'abord dans le lot en cours, là où l'on peut encore agir.
    """
    n, rest = divmod(total, size)
    return {"size": size, "full": n, "rest": rest, "rest_mine": min(mine, rest)}


def lay(sizes: list[tuple[int, int]], total: int, mine: int) -> dict:
    """Le même dessin pour l'ajustement : on range le total dans les lots prévus, le dernier entamé est le lot en cours."""
    row = [k for k, n in sizes for _ in range(n)]
    full, rest = 0, total
    while full < len(row) - 1 and rest >= row[full]:
        rest -= row[full]
        full += 1
    return {"size": row[full], "full": full, "rest": rest, "rest_mine": min(mine, rest)}


def of_product(pid: int) -> int:
    """Campagne d'un produit, 0 s'il n'existe plus."""
    with db.read() as con:
        r = con.execute("SELECT campaign_id FROM products WHERE id=?", (pid,)).fetchone()
    return r["campaign_id"] if r else 0


EMPTY = {"c": None, "products": [], "mine": None, "shares": []}


def board(con, uid: int, c=None) -> dict:
    """Tout ce qu'il faut pour afficher une commande : `c`, sinon la première de cette personne."""
    c = c or next(iter(visible(con, uid)), None)
    if not c or not concerned(con, c["audience_id"], c["id"], uid):
        return EMPTY
    products, all_sizes, orders = [], _all_formats(con, c["id"]), _all_orders(con, c["id"])
    for p in con.execute("SELECT p.*, COALESCE(ph.tag, '') AS photo FROM products p"
                         " LEFT JOIN photos ph ON ph.product_id=p.id"
                         " WHERE campaign_id=? ORDER BY p.id", (c["id"],)).fetchall():
        rows, sizes = orders.get(p["id"], []), all_sizes[p["id"]]
        total = sum(r["qty"] for r in rows)
        steps = in_steps(sizes, p["step"], p["base"])
        mine = next((r["qty"] for r in rows if r["user_id"] == uid), 0)
        plan, adjusting = fill(steps, total), c["phase"] == "ajustement"
        full = plan["ok"] and total > 0
        if adjusting:
            # On vise le total commandable le plus proche. Complet, le lot reste affiché plein ; rouvert, on montre le suivant.
            aim = plan if total and (p["locked"] or not full) else fill(steps, total + 1)
            drawing = lay(aim["crates"], total, mine)
            plan["target"] = sum(k * n for k, n in aim["crates"])
        else:
            drawing = picture(max(steps), total, mine)
            if drawing["full"] and not drawing["rest"]:     # lots pleins : le suivant s'affiche déjà, vide, pour continuer
                plan["target"] += max(steps)
        done = total - plan["excess"]                       # ce qui fait déjà des lots entiers
        products.append({**dict(p), **plan, **drawing, "full_lots": full,
                         "done": done, "done_lots": sum(n for _, n in fill(steps, done)["crates"]),
                         "shared": min(steps) > 1, "slots": max(steps),
                         # Personne n'en a pris : plus proposé. Vidé pendant l'ajustement : il reste à sa place.
                         "idle": adjusting and not total and p["lock_user"] is None,
                         "gone": adjusting and not total and p["lock_user"] != uid,
                         "total": total, "formats": list(sizes.items()), "unit_price": unit_price(sizes), "mine": mine,
                         "undo": bool(p["locked"]) and p["lock_user"] == uid and c["phase"] == "ajustement"
                                 and time.time() - p["lock_at"] < UNDO})
    sh = shares(con, c["id"])
    return {"c": c, "products": products, "shares": sh,
            "mine": next((s for s in sh if s["id"] == uid), None)}
