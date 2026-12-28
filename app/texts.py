"""Textes des SMS, modifiables par l'admin."""
import re

from . import channels, config, core, db, sms

TITLES = {"bienvenue": "Bienvenue", "code": "Code de connexion", "ouverte": "Début de campagne",
          "ajustement": "Début de l'ajustement", "paiement": "Demande d'avance",
          "rappel": "Rappel d'avance", "recu": "Avance reçue", "commandee": "Commande passée",
          "retrait": "Rappel de retrait"}
WHEN = {"bienvenue": "Quand tu ajoutes quelqu'un", "code": "À chaque connexion",
        "ouverte": "À la date de début des commandes, dès 9 h",
        "ajustement": "10 minutes après le début de l'étape, seulement s'il reste des caisses à compléter", "paiement": "10 minutes après le début de l'étape",
        "rappel": "Le lendemain de la demande, à ceux qui n'ont pas payé",
        "recu": "Quand tu coches une avance comme reçue. Désactivé par défaut : c'est déjà affiché sur le site",
        "commandee": "10 minutes après avoir marqué la campagne comme commandée",
        "retrait": "Le lendemain du retrait, à ceux dont la liste n'est pas entièrement cochée"}
VARS = {"prenom": "prénom de la personne", "campagne": "nom de la campagne", "site": "nom du site",
        "lien": "lien vers le site", "code": "code à 6 chiffres", "date": "fin de l'étape",
        "montant": "somme à avancer", "retrait": "date de retrait", "organisateur": "ton prénom"}
ALLOWED = {k: {"prenom", "campagne", "site", "lien", "organisateur"} for k in TITLES}
ALLOWED["code"] |= {"code"}
ALLOWED["ouverte"] |= {"date", "retrait"}
ALLOWED["ajustement"] |= {"date", "retrait"}
ALLOWED["paiement"] |= {"date", "montant", "retrait"}
ALLOWED["rappel"] |= {"date", "montant", "retrait"}
ALLOWED["recu"] |= {"montant", "retrait"}
ALLOWED["commandee"] |= {"retrait"}
ALLOWED["retrait"] |= {"retrait"}
DEFAULTS = {
    "bienvenue": "Bonjour {prenom}, {organisateur} t'invite à ses commandes groupées de fruits ! "
                 "Pas de mot de passe, tu te connectes avec un code.",
    "code": "Bonjour {prenom}, {code} est ton code. {site}, valable 10 min.",
    "ouverte": "Bonjour {prenom}, les commandes sont ouvertes : {campagne}.[ Jusqu'au {date}.]",
    "ajustement": "Bonjour {prenom}, aide-nous à remplir les caisses : {campagne}.[ Jusqu'au {date}.]",
    "paiement": "Bonjour {prenom}, les caisses sont complètes ! Merci d'avancer {montant} à {organisateur}.",
    "rappel": "Bonjour {prenom}, petit rappel : il manque ton avance de {montant} pour passer la commande.",
    "recu": "Merci {prenom}, {organisateur} a bien reçu tes {montant}.[ Retrait prévu le {retrait}.]",
    "commandee": "Bonjour {prenom}, la commande est passée ![ Retrait prévu le {retrait}.]",
    "retrait": "Bonjour {prenom}, tes fruits t'attendent encore ! Vois avec {organisateur} pour les récupérer.",
}
MAX_PARTS = 3


def links_allowed() -> bool:
    """OVH bloque les SMS avec un lien quand ils partent du numéro court."""
    return bool(config.OVH_SENDER) or channels.mode() == "email"


def default(key: str) -> str:
    text = DEFAULTS[key]
    if links_allowed() and key not in ("recu", "commandee", "retrait"):
        text += " Ou ouvre {lien}" if key == "code" else " {lien}"
    return text


def current(key: str) -> str:
    with db.read() as con:
        r = con.execute("SELECT text FROM sms_texts WHERE key=?", (key,)).fetchone()
    return r["text"] if r else default(key)


def fill(text: str, values: dict, gsm: bool = True) -> str:
    def put(part: str) -> str:
        return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], "")), part)

    def optional(m) -> str:                    # [ ... ] disparaît si une information manque
        return put(m[1]) if all(values.get(v) for v in re.findall(r"\{(\w+)\}", m[1])) else ""
    out = put(re.sub(r"\[([^\]]*)\]", optional, text))
    return re.sub(r" {2,}", " ", sms.plain(out) if gsm else out).strip()


def build(key: str, name: str, by_mail: bool = False, **values) -> str:
    values = {"prenom": name.split()[0][:20], "campagne": core.order_name(), "site": core.site_name(),
              "organisateur": config.ORGANIZER, "lien": config.BASE_URL, **values}
    if by_mail:                                # par e-mail, le lien est toujours possible
        text = fill(current(key), values, gsm=False)
        return text if values["lien"] in text else f"{text}\n\n{values['lien']}"
    if not links_allowed():
        values["lien"] = ""
    return fill(current(key), values)


def sample(key: str, name: str, by_mail: bool = False) -> str:
    return build(key, name, by_mail, code="123456", date="09/01/2027", montant="42,80 euros", retrait="16/01/2027",
                 **({"lien": f"{config.BASE_URL}/lien/Xy7kQ2mP9sLw4RtZ"} if key == "code" else {}))


def save(key: str, text: str) -> None:
    if key not in TITLES:
        raise core.Refus("SMS inconnu.")
    text, mode, linked = " ".join(text.split()), channels.mode(), links_allowed()
    with db.write() as con:
        if not text or text == default(key):
            con.execute("DELETE FROM sms_texts WHERE key=?", (key,))
            return
        unknown = set(re.findall(r"\{([^}]*)\}", text)) - ALLOWED[key]
        if unknown:
            raise core.Refus(f"Ce SMS ne connaît pas : {', '.join('{' + u + '}' for u in sorted(unknown))}.")
        bare = re.sub(r"\{\w+\}", "", text)
        if "{" in bare or "}" in bare or re.sub(r"\[[^\[\]]*\]", "", bare).count("[") or \
                re.sub(r"\[[^\[\]]*\]", "", bare).count("]"):
            raise core.Refus("Une accolade ou un crochet n'est pas refermé.")
        if key == "code" and "{code}" not in re.sub(r"\[[^\]]*\]", "", text):
            raise core.Refus("Ce SMS doit contenir {code}, sinon personne ne pourra se connecter.")
        if not linked and ("{lien}" in text or re.search(r"https?://|www\.", text, re.I)):
            raise core.Refus("OVH bloque les liens envoyés depuis le numéro court. "
                             "Fais d'abord valider un nom d'expéditeur, puis remplis OVH_SENDER.")
        con.execute("INSERT INTO sms_texts VALUES(?,?) ON CONFLICT(key) DO UPDATE SET text=excluded.text",
                    (key, text))
        # Lecture dans la même transaction impossible ailleurs : on mesure ici avec des valeurs types.
        size = sms.parts(fill(text, {v: "x" * 24 for v in VARS} | {"lien": config.BASE_URL + "/lien/" + "x" * 16}))
        if size > MAX_PARTS and mode != "email":
            raise core.Refus(f"Trop long : ce texte partirait en {size} SMS par personne.")
