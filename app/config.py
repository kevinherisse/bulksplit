"""Réglages lus dans les variables d'environnement."""
import os


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


DB_PATH = env("DB_PATH", "bulksplit.db")
BACKUP_DIR = env("BACKUP_DIR")                    # vide : dossier « backups » à côté de la base
BACKUP_KEEP = int(env("BACKUP_KEEP") or "14")     # nombre de jours gardés, 0 pour désactiver
BASE_URL = env("BASE_URL", "http://localhost:8000").rstrip("/")
# AGPL : les visiteurs doivent pouvoir obtenir le code de la version en ligne.
SOURCE_URL = env("SOURCE_URL") or "https://github.com/kevinherisse/bulksplit"
# Vide : le site porte le nom de la campagne en cours.
SITE_NAME = env("SITE_NAME")[:40]
ADMIN_NAME = env("ADMIN_NAME", "Admin")
ADMIN_PHONE = env("ADMIN_PHONE")
ADMIN_EMAIL = env("ADMIN_EMAIL").lower()

SMS_MODE = env("SMS_MODE", "console")  # console | ovh
OVH_APP_KEY = env("OVH_APP_KEY")
OVH_APP_SECRET = env("OVH_APP_SECRET")
OVH_CONSUMER_KEY = env("OVH_CONSUMER_KEY")
OVH_SMS_SERVICE = env("OVH_SMS_SERVICE")
# Vide : numéro court OVH (code seul). Rempli : nom validé par OVH (code + lien).
OVH_SENDER = env("OVH_SENDER")
SMS_DAILY_LIMIT = int(env("SMS_DAILY_LIMIT", "150"))
SMS_PRICE = float(env("SMS_PRICE", "0.072"))  # euros TTC par SMS, pour l'estimation affichée

MAIL_MODE = env("MAIL_MODE", "off")  # off | console | smtp
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = int(env("SMTP_PORT") or "465")
SMTP_USER = env("SMTP_USER")
SMTP_PASSWORD = env("SMTP_PASSWORD")
MAIL_FROM = env("MAIL_FROM") or SMTP_USER

RETENTION_MONTHS = int(env("RETENTION_MONTHS") or "12")
PRIVACY_CONTACT = env("PRIVACY_CONTACT")

# Lien de paiement (Page Lydia, PayPal.me...). {montant} et {reference} sont remplacés s'ils y figurent.
PAY_URL = env("PAY_URL")
if PAY_URL and not PAY_URL.startswith("https://"):
    raise SystemExit("PAY_URL doit commencer par https://")
# Personne à qui l'on avance l'argent, et message affiché ({nom} est remplacé).
ORGANIZER = env("ORGANIZER") or ADMIN_NAME
PAY_MESSAGE = env("PAY_MESSAGE") or "Merci de faire l'avance à {nom} pour qu'il puisse passer la commande."
PAY_NAME = env("PAY_NAME", "Lydia")
PAY_NOTE = env("PAY_NOTE")
WERO_PHONE = env("WERO_PHONE")
IBAN = env("IBAN")
IBAN_HOLDER = env("IBAN_HOLDER")
