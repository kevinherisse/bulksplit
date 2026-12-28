"""Moyens d'envoi : SMS et e-mail, SMS seulement ou e-mail seulement."""
from . import config, core, db, mail

MODES = {"both": "SMS et e-mail", "sms": "SMS seulement", "email": "E-mail seulement"}


def mode() -> str:
    if not mail.enabled():
        return "sms"
    with db.read() as con:
        r = con.execute("SELECT value FROM settings WHERE key='channels'").fetchone()
    return r["value"] if r else "both" if config.ADMIN_PHONE else "email"


def contact(user) -> str:
    """Où écrire à cette personne ; vide si aucun moyen ne convient."""
    m, phone, email = mode(), user["phone"] or "", user["email"]
    if m == "sms":
        return phone
    if m == "email":
        return email
    return email if email and (user["channel"] == "email" or not phone) else phone


def set_mode(new: str) -> None:
    if new not in MODES:
        raise core.Refus("Réglage inconnu.")
    if new != "sms" and not mail.enabled():
        raise core.Refus("L'e-mail n'est pas encore configuré sur le serveur (MAIL_MODE dans .env).")
    field, label = {"sms": ("COALESCE(phone,'')", "le numéro"), "email": ("email", "l'e-mail"),
                    "both": ("COALESCE(phone,'')||email", "un contact")}[new]
    with db.write() as con:
        # Sans ce contrôle, ces personnes (ou toi) ne pourraient plus se connecter.
        missing = [r["name"] for r in con.execute(
            f"SELECT name FROM users WHERE active=1 AND {field}='' AND (phone IS NOT NULL OR email<>'')"
            " ORDER BY name")]      # sans aucun contact : la personne entre par un lien
        if missing:
            raise core.Refus(f"Il manque {label} de : {', '.join(missing)}. "
                             "Complète d'abord l'onglet Utilisateurs.")
        con.execute("INSERT OR REPLACE INTO settings VALUES('channels',?)", (new,))
