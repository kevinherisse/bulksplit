import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE,
  is_admin INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  email TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT 'sms' CHECK(channel IN ('sms','email')),
  asked INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) WHERE email<>'';
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS email_codes(
  user_id INTEGER PRIMARY KEY REFERENCES users(id), email TEXT NOT NULL, code_hash TEXT NOT NULL,
  created_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS logins(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  code_hash TEXT NOT NULL, link_hash TEXT NOT NULL, created_at REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  expires_at REAL NOT NULL);
-- « C'est moi » : un appareil demande à rouvrir un compte, l'admin accepte (ok = 1) ou refuse.
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  secret_hash TEXT NOT NULL UNIQUE, code TEXT NOT NULL, created_at REAL NOT NULL,
  ok INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sms_texts(key TEXT PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sms_log(
  id INTEGER PRIMARY KEY, created_at REAL NOT NULL, parts INTEGER NOT NULL DEFAULT 1,
  is_real INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sms_auto(key TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
-- Un SMS déjà parti ne repart pas. user_id = 0 : envoi à tout le groupe.
CREATE TABLE IF NOT EXISTS notices(
  campaign_id INTEGER NOT NULL, key TEXT NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
  sent_at REAL NOT NULL, PRIMARY KEY(campaign_id, key, user_id));
CREATE TABLE IF NOT EXISTS campaigns(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, order_start TEXT NOT NULL DEFAULT '',
  order_end TEXT NOT NULL DEFAULT '',
  adjust_start TEXT NOT NULL DEFAULT '',
  adjust_end TEXT NOT NULL DEFAULT '',
  pay_start TEXT NOT NULL DEFAULT '',
  pay_end TEXT NOT NULL DEFAULT '',
  pickup TEXT NOT NULL DEFAULT '',
  shipping INTEGER NOT NULL DEFAULT 0 CHECK(shipping >= 0),
  ship_mode TEXT NOT NULL DEFAULT 'egal' CHECK(ship_mode IN ('egal','montant')),
  phase TEXT NOT NULL DEFAULT 'ouverte'
    CHECK(phase IN ('ouverte','ajustement','paiement','commandee')),
  phase_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audiences(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audience_members(
  audience_id INTEGER NOT NULL REFERENCES audiences(id),
  user_id INTEGER NOT NULL REFERENCES users(id), PRIMARY KEY(audience_id, user_id));
-- SMS partis de l'iPhone de l'organisateur.
CREATE TABLE IF NOT EXISTS phone_sends(
  campaign_id INTEGER NOT NULL, kind TEXT NOT NULL, user_id INTEGER NOT NULL,
  sent_at REAL NOT NULL, PRIMARY KEY(campaign_id, kind, user_id));
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  name TEXT NOT NULL, unit TEXT NOT NULL DEFAULT 'kg',
  emoji TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT '#ee7d1a',
  locked INTEGER NOT NULL DEFAULT 0,
  -- Dernier appui ayant rempli la caisse, pour pouvoir l'annuler.
  lock_user INTEGER, lock_at REAL NOT NULL DEFAULT 0, lock_delta INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS photos(
  product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
  data BLOB NOT NULL, tag TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS formats(
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  size INTEGER NOT NULL CHECK(size > 0), price INTEGER NOT NULL CHECK(price >= 0),
  PRIMARY KEY(product_id, size));
-- Icône de caisse choisie par l'admin ; aucune ligne = la caisse en bois d'origine.
CREATE TABLE IF NOT EXISTS crate_icon(
  id INTEGER PRIMARY KEY CHECK(id = 1), emoji TEXT NOT NULL DEFAULT '',
  image BLOB, tag TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS orders(
  user_id INTEGER NOT NULL REFERENCES users(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  qty INTEGER NOT NULL CHECK(qty >= 0), delivered INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(user_id, product_id));
-- « J'ai payé » : déclaré par la personne, à confirmer par l'organisateur.
CREATE TABLE IF NOT EXISTS announcements(
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  user_id INTEGER NOT NULL REFERENCES users(id), PRIMARY KEY(campaign_id, user_id));
CREATE TABLE IF NOT EXISTS payments(
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  method TEXT NOT NULL CHECK(method IN ('virement','cash')),
  PRIMARY KEY(campaign_id, user_id));
"""


def connect() -> sqlite3.Connection:
    # isolation_level=None : les transactions sont ouvertes explicitement.
    con = sqlite3.connect(config.DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


@contextmanager
def read():
    con = connect()
    try:
        yield con
    finally:
        con.close()


@contextmanager
def write():
    """Transaction d'écriture exclusive.

    BEGIN IMMEDIATE prend le verrou AVANT la première lecture : deux ajustements
    simultanés passent l'un après l'autre, et le second relit le total à jour.
    """
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()


def init() -> None:
    con = connect()
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    # Base créée avant les liens personnels.
    if "key_hash" not in [r["name"] for r in con.execute("PRAGMA table_info(users)")]:
        con.execute("ALTER TABLE users ADD COLUMN key_hash TEXT NOT NULL DEFAULT ''")
    # Lien personnel relisible : le même peut être renvoyé à chaque étape.
    if "link_key" not in [r["name"] for r in con.execute("PRAGMA table_info(users)")]:
        con.execute("ALTER TABLE users ADD COLUMN link_key TEXT NOT NULL DEFAULT ''")
    # 0 = tout le monde.
    if "audience_id" not in [r["name"] for r in con.execute("PRAGMA table_info(campaigns)")]:
        con.execute("ALTER TABLE campaigns ADD COLUMN audience_id INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_key ON users(key_hash) WHERE key_hash<>''")
    con.close()
