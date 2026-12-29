"""Page « Tes données » : texte, contact et durées, modifiables par l'admin."""
import re
import time

from . import channels, config, core, db, invite

VARS = {"organisateur": "ton prénom", "contact": "contact", "coordonnees": "numéro ou e-mail",
        "envoi": "moyens d'envoi", "mois": "durée des campagnes", "jours": "durée de connexion",
        "paiement": "phrase sur Lydia"}
DEFAULT = """Ce site sert à passer des commandes groupées entre amis. Il ne contient ni publicité, ni mesure d'audience, et tes données ne sont pas revendues.

# Qui s'en occupe
{organisateur}{contact}.

# Ce qui est gardé
- Ton prénom et {coordonnees}, donnés par toi ou par l'organisateur, pour te connecter et te prévenir.
- Tes quantités, le montant de ta part et si elle est réglée, pour passer et distribuer la commande. Le site ne voit jamais ta carte ni ton compte bancaire.
- Un cookie de connexion, indispensable pour rester connecté {jours}. Si tu demandes à retrouver ton compte, un second cookie garde ta demande 24 heures au plus.

# Qui peut les voir
Les organisateurs seulement. Les autres participants voient le total du groupe, jamais ton nom ni ta part.
Le site fait appel à OVHcloud pour l'hébergement et l'envoi {envoi}. {paiement}

# Combien de temps
- Ton compte : jusqu'à ce que tu l'effaces ou que l'organisateur te retire.
- Les anciennes campagnes : {mois}. La plus récente est gardée jusqu'à la suivante.
- Les codes de connexion : 24 heures.

Quand un compte est effacé, ses quantités passées restent sans nom jusqu'à la suppression de la campagne, pour garder des totaux justes.

# Tes droits
Dans « Compte », tu peux télécharger tes données ou les effacer. Pour corriger tes informations, ou t'opposer à leur utilisation, demande à {organisateur}. Tu peux aussi écrire à la CNIL (cnil.fr)."""


def _get(key: str, default: str) -> str:
    with db.read() as con:
        r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def months() -> int:
    return int(_get("months", str(config.RETENTION_MONTHS)))


def session_days() -> int:
    return int(_get("session_days", "90"))


def contact() -> str:
    return _get("privacy_contact", config.PRIVACY_CONTACT)


def text() -> str:
    return _get("privacy_text", DEFAULT)


def _s(n: int, word: str, plural: str) -> str:
    return f"{n} {word if n == 1 else plural}"


def blocks(source: str | None = None) -> list[tuple[str, object]]:
    """Découpe le texte en titres, paragraphes et listes. L'échappement HTML est fait au rendu."""
    m, who = channels.mode(), contact()
    values = {
        "organisateur": config.ORGANIZER, "contact": f", joignable à {who}" if who else "",
        "coordonnees": {"sms": "ton numéro", "email": "ton adresse e-mail",
                        "both": "ton numéro ou ton adresse e-mail"}[m],
        "envoi": {"sms": "des SMS", "email": "des e-mails", "both": "des SMS et des e-mails"}[m],
        "mois": _s(months(), "mois", "mois"), "jours": _s(session_days(), "jour", "jours"),
        "paiement": f"Si tu règles avec {config.PAY_NAME}, tu quittes ce site et ses propres règles "
                    "s'appliquent." if config.PAY_URL else ""}
    if channels.by_phone():
        values["coordonnees"] = "ton numéro ou ton adresse e-mail"
        values["envoi"] += f". Les SMS peuvent aussi partir du téléphone de {config.ORGANIZER}"
    if invite.token():
        values["coordonnees"] += " si tu l'as donné" + ("e" if m == "email" else "")
    out: list[tuple[str, object]] = []
    for line in re.sub(r"\{(\w+)\}", lambda x: values.get(x[1], ""), source or text()).splitlines():
        line = line.strip()
        if line.startswith("# "):
            out.append(("h", line[2:]))
        elif line.startswith("- "):
            if out and out[-1][0] == "ul":
                out[-1][1].append(line[2:])
            else:
                out.append(("ul", [line[2:]]))
        elif line:
            out.append(("p", line))
        else:
            out.append(("", ""))
    return [b for b in out if b[0]]


def _set(con, key: str, value: str) -> None:
    con.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))


def save_text(new: str) -> None:
    new = new.replace("\r\n", "\n").strip()
    if len(new) > 8000:
        raise core.Refus("Ce texte est trop long (8 000 caractères maximum).")
    unknown = set(re.findall(r"\{([^}]*)\}", new)) - set(VARS)
    if unknown:
        raise core.Refus(f"Information inconnue : {', '.join('{' + u + '}' for u in sorted(unknown))}.")
    with db.write() as con:
        if not new or new == DEFAULT:
            con.execute("DELETE FROM settings WHERE key='privacy_text'")
        else:
            _set(con, "privacy_text", new)


def save_settings(who: str, keep_months: int, days: int) -> None:
    if not 1 <= keep_months <= 60:
        raise core.Refus("Garde les campagnes entre 1 et 60 mois.")
    if not 1 <= days <= 365:
        raise core.Refus("La connexion doit durer entre 1 et 365 jours.")
    with db.write() as con:
        _set(con, "privacy_contact", " ".join(who.split())[:120])
        _set(con, "months", str(keep_months))
        _set(con, "session_days", str(days))
        # Une durée raccourcie vaut aussi pour les personnes déjà connectées.
        con.execute("UPDATE sessions SET expires_at=MIN(expires_at, ?)", (time.time() + days * 86400,))
