"""SMS envoyés par le téléphone de l'organisateur : un par un depuis le site, ou avec l'app Raccourcis.

Le raccourci appelle toujours la même adresse. Il demande la campagne, puis le message, envoie,
et signale chaque envoi. Sa clé ne permet rien d'autre : ni changer d'étape, ni voir le reste du site.
"""
import re
import secrets
import time

from . import auth, config, core, db, invite

# clé : (étape, titre, texte). Écrits à la première personne : ils partent du numéro de l'organisateur.
KINDS = {
    "ouverte": ("ouverte", "Commandes : c'est ouvert",
                "Salut {prenom} ! J'ouvre une commande groupée : {campagne}.[ Tu as jusqu'au {date}.] "
                "Choisis ce que tu veux ici, sans mot de passe : {lien}"),
    "relance": ("ouverte", "Commandes : relancer ceux qui n'ont rien pris",
                "Salut {prenom} ! Tu veux quelque chose dans la commande {campagne} ?[ C'est ouvert jusqu'au {date}.] {lien}"),
    "ajustement": ("ajustement", "Ajustement : compléter les lots",
                   "Salut {prenom} ! On complète les lots[ jusqu'au {date}]. "
                   "Regarde ce qui manque et ajuste ta part ici : {lien}"),
    "paiement": ("paiement", "Paiement : demander l'avance",
                 "Salut {prenom} ! Les lots sont complets, ta part est de {montant}. "
                 "Tu peux m'avancer l'argent[ avant le {date}] ? Le détail est ici : {lien}"),
    "rappel": ("paiement", "Paiement : relancer",
               "Salut {prenom}, petit rappel : il me manque ton avance de {montant} pour passer la commande. {lien}"),
    "commandee": ("commandee", "Commande passée",
                  "Salut {prenom} ! La commande est passée.[ Retrait prévu le {retrait}.][ Adresse : {adresse}.] Le détail de ta part : {lien}"),
    "retrait": ("commandee", "Retrait : fruits à récupérer",
                "Salut {prenom}, tes fruits t'attendent encore ![ Adresse : {adresse}.] On s'organise pour que tu les récupères ?")}
AFTER = {"relance": "ouverte", "rappel": "paiement"}     # relance : seulement après le premier message
AGAIN = {"relance", "rappel", "retrait"}                 # peut repartir, une fois par jour au plus
PAUSE = 20 * 3600
VARS = {"prenom": "prénom", "campagne": "nom de la campagne", "lien": "son lien personnel",
        "date": "fin de l'étape", "montant": "somme à avancer", "retrait": "date de retrait",
        "adresse": "adresse de retrait"}
TEST, NOTHING = "Essai : à moi seulement", "Rien à envoyer pour l'instant"


# --- Clé du raccourci ---------------------------------------------------------

def new_key(uid: int) -> str:
    """Crée ou remplace la clé de cet admin. Montrée une fois, seule son empreinte est gardée."""
    key = secrets.token_urlsafe(32)
    with db.write() as con:
        con.execute("INSERT OR REPLACE INTO phone_keys VALUES(?,?)", (uid, auth.h(key)))
    return key


def drop_key(uid: int) -> None:
    with db.write() as con:
        con.execute("DELETE FROM phone_keys WHERE user_id=?", (uid,))


def owner(key: str):
    """L'admin à qui est la clé, ou None. Une personne qui n'est plus admin perd aussi l'accès."""
    with db.read() as con:
        return con.execute("SELECT u.* FROM phone_keys k JOIN users u ON u.id=k.user_id"
                           " WHERE k.key_hash=? AND active=1 AND is_admin=1", (auth.h(key),)).fetchone()


def holders() -> dict[int, str]:
    """Admins qui ont une clé."""
    with db.read() as con:
        return {r["id"]: r["name"] for r in con.execute("SELECT u.id, u.name FROM phone_keys k JOIN users u"
                " ON u.id=k.user_id WHERE active=1 AND is_admin=1 ORDER BY u.name")}


# --- Textes -------------------------------------------------------------------

def text(kind: str) -> str:
    with db.read() as con:
        r = con.execute("SELECT value FROM settings WHERE key=?", (f"tel_{kind}",)).fetchone()
    return r["value"] if r else KINDS[kind][2]


def save_text(kind: str, new: str) -> None:
    if kind not in KINDS:
        raise core.Refus("Message inconnu.")
    new = " ".join(new.split())
    unknown = set(re.findall(r"\{([^}]*)\}", new)) - set(VARS)
    if unknown:
        raise core.Refus(f"Information inconnue : {', '.join('{' + u + '}' for u in sorted(unknown))}.")
    bare = re.sub(r"\[[^\[\]]*\]", "", re.sub(r"\{\w+\}", "", new))
    if any(ch in bare for ch in "{}[]"):
        raise core.Refus("Une accolade ou un crochet n'est pas refermé.")
    if len(new) > 600:
        raise core.Refus("Ce texte est trop long.")
    if new and KINDS[kind][0] != "commandee" and "{lien}" not in re.sub(r"\[[^\]]*\]", "", new):
        raise core.Refus("Garde le lien personnel dans ce message : sans lui, la personne ne peut pas répondre.")
    with db.write() as con:
        con.execute("DELETE FROM settings WHERE key=?", (f"tel_{kind}",))
        if new and new != KINDS[kind][2]:
            con.execute("INSERT INTO settings VALUES(?,?)", (f"tel_{kind}", new))


def fill(text: str, values: dict) -> str:
    def put(part: str) -> str:
        return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], "")), part)

    def optional(m) -> str:                    # [ ... ] disparaît si une information manque
        return put(m[1]) if all(values.get(v) for v in re.findall(r"\{(\w+)\}", m[1])) else ""
    return re.sub(r" {2,}", " ", put(re.sub(r"\[([^\]]*)\]", optional, text))).strip()


def _write(kind: str, c, name: str, link: str, cents: int) -> str:
    return fill(text(kind), {
        "prenom": name.split()[0][:20], "campagne": f"«\u00a0{c['name']}\u00a0»", "lien": link,
        "date": core.fr(core.window(c)[1]), "retrait": core.fr(c["pickup"]), "adresse": c["place"],
        "montant": f"{cents // 100},{cents % 100:02d} €" if cents else ""})


# --- À qui écrire -------------------------------------------------------------

def _open(con, c, kind: str) -> bool:
    """Ce message a-t-il un sens maintenant ?"""
    if c["phase"] != KINDS[kind][0]:
        return False
    if kind == "commandee" and c["phase_at"] < time.time() - 14 * 86400:      # commande passée depuis longtemps
        return False
    if kind in ("ouverte", "relance", "ajustement") and core.closed_reason(c):
        return False
    if kind == "ajustement" and core.all_full(con, c["id"]):
        return False
    return kind != "retrait" or not c["pickup"] or c["pickup"] < core.today()


def _targets(con, c, kind: str, me: int) -> tuple[list, list]:
    """(à prévenir maintenant, personnes concernées sans numéro)."""
    if not _open(con, c, kind):
        return [], []
    parts = {s["id"]: s for s in core.shares(con, c["id"])}
    if kind in ("ouverte", "ajustement"):
        who = {u["id"]: 0 for u in core.members(con, c)}
    elif kind == "relance":
        who = {u["id"]: 0 for u in core.members(con, c) if u["id"] not in parts}
    else:
        keep = {"paiement": lambda s: not s["method"] and not s["announced"], "commandee": lambda s: True,
                "rappel": lambda s: not s["method"] and not s["announced"],
                "retrait": lambda s: not s["delivered"]}[kind]
        who = {i: s["total"] for i, s in parts.items() if keep(s)}
    sent = {(r["kind"], r["user_id"]): r["sent_at"] for r in con.execute(
        "SELECT * FROM phone_sends WHERE campaign_id=?", (c["id"],))}
    old = time.time() - PAUSE
    todo, silent = [], []
    for u in con.execute("SELECT * FROM users WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall():
        if u["id"] not in who or u["id"] == me:
            continue
        if not u["phone"]:
            silent.append(u["name"])
            continue
        last, first = sent.get((kind, u["id"])), sent.get((AFTER.get(kind), u["id"]))
        if last and (kind not in AGAIN or last > old) or kind in AFTER and (not first or first > old):
            continue
        todo.append((u, who[u["id"]]))
    return todo, silent


def _campaigns(con) -> list:
    """Toutes les campagnes à suivre, la plus récente d'abord."""
    return core.running(con)


def _label(c, rows: list) -> str:
    return c["name"] if [x["name"] for x in rows].count(c["name"]) == 1 else f"{c['name']} (n° {c['id']})"


def status(me: int, cid: int) -> list[dict]:
    """Pour la page de la campagne : ce que le raccourci proposerait."""
    with db.read() as con:
        c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
        return [{"kind": k, "title": KINDS[k][1], "todo": [u["name"] for u, _ in todo], "silent": silent,
                 "sent": con.execute("SELECT COUNT(*) FROM phone_sends WHERE campaign_id=? AND kind=?",
                                     (c["id"], k)).fetchone()[0]}
                for k in KINDS if c and _open(con, c, k) for todo, silent in [_targets(con, c, k, me)]]


# --- Dialogue avec le raccourci -----------------------------------------------

def ask(me, campaign: str, step: str) -> dict:
    """Sans campagne : liste des campagnes. Sans étape : liste des messages. Sinon : les SMS à envoyer."""
    core.sync()
    test = campaign == TEST
    with db.read() as con:
        rows = _campaigns(con)
        if not campaign:
            return {"choix": [_label(c, rows) for c in rows] + [TEST]}
        c = next((c for c in rows if _label(c, rows) == campaign), None)
        if not c and not test:
            raise core.Refus("Cette campagne n'est plus proposée. Relance le raccourci.")
        if not step:
            if test:
                return {"choix": [k[1] for k in KINDS.values()]}
            n = {k: len(_targets(con, c, k, me["id"])[0]) for k in KINDS}
            return {"choix": [f"{KINDS[k][1]} ({n[k]} SMS)" for k in KINDS if n[k]] or [NOTHING]}
        title = re.sub(r" \(\d+ SMS\)$", "", step)
        kind = next((k for k, v in KINDS.items() if v[1] == title), None)
        if not kind and title != NOTHING:
            raise core.Refus("Ce message n'est plus proposé. Relance le raccourci.")
        todo, silent = _targets(con, c, kind, me["id"]) if kind and not test else ([], [])
    if test:
        if not kind or not me["phone"]:
            raise core.Refus("Ajoute d'abord ton propre numéro dans « Utilisateurs ».")
        fake = {k: "" for k in core.DATES} | {"name": "Essai", "phase": KINDS[kind][0], "pickup": core.today(), "place": "12 rue de l'Essai"}
        return {"resume": "1 SMS d'essai, à toi seulement.", "messages": [
            {"id": "essai", "numero": me["phone"], "texte": _write(kind, fake, me["name"], config.BASE_URL, 1234)}]}
    out = [{"id": f"{c['id']}-{kind}-{u['id']}", "nom": u["name"], "numero": u["phone"], "texte": _write(
        kind, c, u["name"], f"{config.BASE_URL}/?c={c['id']}" if u["is_admin"]
        else invite.personal_link(u["id"], cid=c["id"]), cents)}
        for u, cents in todo]
    names = ", ".join(u["name"] for u, _ in todo)
    about = f"{len(out)} SMS pour {_label(c, rows)} : {names}." if out else NOTHING + "."
    if silent:
        about += f" Sans numéro : {', '.join(silent)}."
    return {"resume": about, "messages": out}


def sent(ref: str) -> None:
    """Le raccourci vient d'envoyer ce SMS."""
    if ref == "essai":
        return
    m = re.fullmatch(r"(\d{1,9})-([a-z]+)-(\d{1,9})", ref)
    if not m or m[2] not in KINDS:
        raise core.Refus("Message inconnu.")
    with db.write() as con:
        if not con.execute("SELECT 1 FROM campaigns, users WHERE campaigns.id=? AND users.id=? AND active=1",
                           (m[1], m[3])).fetchone():
            raise core.Refus("Message inconnu.")
        con.execute("INSERT OR REPLACE INTO phone_sends VALUES(?,?,?,?)", (int(m[1]), m[2], int(m[3]), time.time()))


def unsent(ref: str) -> None:
    """« Pas envoyé » : la personne revient dans la liste."""
    m = re.fullmatch(r"(\d{1,9})-([a-z]+)-(\d{1,9})", ref)
    if not m:
        raise core.Refus("Message inconnu.")
    with db.write() as con:
        con.execute("DELETE FROM phone_sends WHERE campaign_id=? AND kind=? AND user_id=?", m.groups())


def one_by_one(me, kind: str, cid: int) -> list[dict]:
    """Messages d'une campagne, à envoyer un par un depuis le téléphone qui affiche la page."""
    core.sync()
    with db.read() as con:
        rows = _campaigns(con)
    c = next((c for c in rows if c["id"] == cid), None)
    return ask(me, _label(c, rows), KINDS[kind][1])["messages"] if c and kind in KINDS else []


def forget(cid: int, kind: str) -> None:
    """« Tout renvoyer » : les SMS ne sont pas arrivés."""
    with db.write() as con:
        con.execute("DELETE FROM phone_sends WHERE campaign_id=? AND kind=?", (cid, kind))
