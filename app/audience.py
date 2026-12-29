"""Audiences : listes de personnes réutilisables, à associer à une campagne."""
from . import core, db, invite

EVERYONE = 0


def all_of(con) -> list[dict]:
    return [{"id": a["id"], "name": a["name"], "people": [r["user_id"] for r in con.execute(
        "SELECT user_id FROM audience_members m JOIN users u ON u.id=m.user_id WHERE audience_id=? AND active=1",
        (a["id"],))]} for a in con.execute("SELECT * FROM audiences ORDER BY name COLLATE NOCASE").fetchall()]


def _line(con, line: str) -> int:
    """« Léa 06 12 34 56 78 » : crée la personne, ou retrouve celle qui a déjà ce numéro."""
    cut = next((i for i, ch in enumerate(line) if ch.isdigit() or ch == "+"), len(line))
    name, phone = invite.clean(line[:cut].strip(" ,;:\t-(")), line[cut:].strip(" ,;")
    if not any(ch.isalpha() for ch in name) or not phone:
        raise core.Refus(f"« {line} » : écris un prénom puis un numéro.")
    try:
        phone = core.normalize_phone(phone)
    except core.Refus:
        raise core.Refus(f"« {line} » : ce numéro n'est pas valide.") from None
    old = con.execute("SELECT id FROM users WHERE phone=? AND active=1", (phone,)).fetchone()
    if old:
        return old["id"]
    if invite.named(con, name):
        raise core.Refus(f"Il y a déjà « {name} » dans le groupe. Si c'est la même personne, ajoute son numéro avec "
                         "« Modifier » puis coche-la ici. Sinon, ajoute l'initiale de son nom.")
    return con.execute("INSERT INTO users(name,phone) VALUES(?,?)", (name, phone)).lastrowid


def save(aid: int, name: str, people: list[int], new: str = "") -> None:
    """Crée ou modifie une audience. `new` : une personne par ligne, prénom puis numéro."""
    name = " ".join(name.split())[:40]
    if not name:
        raise core.Refus("Donne un nom à cette audience.")
    with db.write() as con:
        if con.execute("SELECT 1 FROM audiences WHERE name=? COLLATE NOCASE AND id<>?", (name, aid)).fetchone():
            raise core.Refus(f"L'audience « {name} » existe déjà.")
        if aid:
            if not con.execute("UPDATE audiences SET name=? WHERE id=?", (name, aid)).rowcount:
                raise core.Refus("Audience introuvable.")
            con.execute("DELETE FROM audience_members WHERE audience_id=?", (aid,))
        else:
            aid = con.execute("INSERT INTO audiences(name) VALUES(?)", (name,)).lastrowid
        ids = {*people, *(_line(con, x.strip()) for x in new.splitlines() if x.strip())}
        con.executemany("INSERT INTO audience_members SELECT ?, id FROM users WHERE id=? AND active=1",
                        [(aid, uid) for uid in ids])


def drop(aid: int) -> None:
    with db.write() as con:
        c = con.execute("SELECT name FROM campaigns WHERE audience_id=? AND phase<>'commandee'", (aid,)).fetchone()
        if c:
            raise core.Refus(f"Cette audience sert à la campagne « {c['name']} ». Choisis-en d'abord une autre dans ses réglages.")
        con.execute("DELETE FROM audience_members WHERE audience_id=?", (aid,))
        con.execute("DELETE FROM audiences WHERE id=?", (aid,))
