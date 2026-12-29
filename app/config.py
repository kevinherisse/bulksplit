"""Réglages lus dans les variables d'environnement."""
import os


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


DB_PATH = env("DB_PATH", "bulksplit.db")
BASE_URL = env("BASE_URL", "http://localhost:8000").rstrip("/")
# AGPL : les visiteurs doivent pouvoir obtenir le code de la version en ligne.
SOURCE_URL = env("SOURCE_URL") or "https://github.com/kevinherisse/bulksplit"
# Vide : le site porte le nom de la campagne en cours.
SITE_NAME = env("SITE_NAME")[:40]
ADMIN_NAME = env("ADMIN_NAME", "Admin")
ADMIN_EMAIL = env("ADMIN_EMAIL").lower()

# Codes de connexion des admins : console (dans les journaux) ou smtp (envoi réel).
MAIL_MODE = env("MAIL_MODE", "console")
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = int(env("SMTP_PORT") or "465")
SMTP_USER = env("SMTP_USER")
SMTP_PASSWORD = env("SMTP_PASSWORD")
MAIL_FROM = env("MAIL_FROM") or SMTP_USER

RETENTION_MONTHS = int(env("RETENTION_MONTHS") or "12")
PRIVACY_CONTACT = env("PRIVACY_CONTACT")

# Lien de paiement (Page Lydia, PayPal.me...). {montant}, {centimes} et {reference} sont remplacés s'ils y figurent.
PAY_URL = env("PAY_URL")
if PAY_URL and not PAY_URL.startswith("https://"):
    raise SystemExit("PAY_URL doit commencer par https://")
# Personne à qui l'on avance l'argent, et message affiché ({nom} est remplacé).
ORGANIZER = env("ORGANIZER") or ADMIN_NAME
PAY_MESSAGE = env("PAY_MESSAGE") or "Merci de faire l'avance à {nom} pour qu'il puisse passer la commande."
PAY_NAME = env("PAY_NAME", "Lydia")
PAY_NOTE = env("PAY_NOTE")      # affichée au-dessus du bouton ; « | » sépare des étapes numérotées
WERO_PHONE = env("WERO_PHONE")
# Adresse contenue dans ton QR code Wero personnel : remplace le QR code de virement.
WERO_LINK = env("WERO_LINK")
IBAN = env("IBAN")
IBAN_HOLDER = env("IBAN_HOLDER")
BIC = env("BIC")                # facultatif : certaines banques le demandent encore
