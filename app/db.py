import sqlite3
import threading
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE,
  is_admin INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  email TEXT NOT NULL DEFAULT '',              -- admins seulement, pour leur code de connexion
  asked INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) WHERE email<>'';
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS logins(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  code_hash TEXT NOT NULL, link_hash TEXT NOT NULL, created_at REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0,
  device TEXT NOT NULL DEFAULT '');            -- empreinte de l'appareil qui a demandé le code
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  expires_at REAL NOT NULL);
-- « C'est moi » : un appareil demande à rouvrir un compte, l'admin accepte (ok = 1) ou refuse.
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  secret_hash TEXT NOT NULL UNIQUE, code TEXT NOT NULL, created_at REAL NOT NULL,
  ok INTEGER NOT NULL DEFAULT 0, campaign_id INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS campaigns(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, order_start TEXT NOT NULL DEFAULT '',
  order_end TEXT NOT NULL DEFAULT '',
  adjust_start TEXT NOT NULL DEFAULT '',
  adjust_end TEXT NOT NULL DEFAULT '',
  pay_start TEXT NOT NULL DEFAULT '',
  pay_end TEXT NOT NULL DEFAULT '',
  pickup TEXT NOT NULL DEFAULT '',
  place TEXT NOT NULL DEFAULT '',              -- adresse de retrait
  shipping INTEGER NOT NULL DEFAULT 0 CHECK(shipping >= 0),
  ship_mode TEXT NOT NULL DEFAULT 'egal' CHECK(ship_mode IN ('egal','montant')),
  phase TEXT NOT NULL DEFAULT 'ouverte'
    CHECK(phase IN ('ouverte','ajustement','paiement','commandee')),
  phase_at REAL NOT NULL DEFAULT 0,
  join_token TEXT NOT NULL DEFAULT '');        -- lien de groupe de cette campagne, vide = aucun
CREATE TABLE IF NOT EXISTS audiences(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audience_members(
  audience_id INTEGER NOT NULL REFERENCES audiences(id),
  user_id INTEGER NOT NULL REFERENCES users(id), PRIMARY KEY(audience_id, user_id));
-- Clé du raccourci, une par admin : seule son empreinte est gardée.
CREATE TABLE IF NOT EXISTS phone_keys(
  user_id INTEGER PRIMARY KEY REFERENCES users(id), key_hash TEXT NOT NULL UNIQUE);
-- SMS partis du téléphone d'un organisateur.
CREATE TABLE IF NOT EXISTS phone_sends(
  campaign_id INTEGER NOT NULL, kind TEXT NOT NULL, user_id INTEGER NOT NULL,
  sent_at REAL NOT NULL, PRIMARY KEY(campaign_id, kind, user_id));
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  name TEXT NOT NULL, unit TEXT NOT NULL DEFAULT 'kg',
  emoji TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT '#ee7d1a',
  locked INTEGER NOT NULL DEFAULT 0,
  step INTEGER NOT NULL DEFAULT 100 CHECK(step > 0),   -- pas de partage, en sous-unités
  base INTEGER NOT NULL DEFAULT 100 CHECK(base > 0),   -- sous-unités dans une unité : 100, ou son poids
  note TEXT NOT NULL DEFAULT '',                       -- consigne affichée aux participants
  sub TEXT NOT NULL DEFAULT '',                        -- 'g', 'ml', ou '' pour des centièmes d'unité
  -- Dernier appui ayant rempli la caisse, pour pouvoir l'annuler.
  lock_user INTEGER, lock_at REAL NOT NULL DEFAULT 0, lock_delta INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS photos(
  product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
  data BLOB NOT NULL, tag TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS formats(
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  size INTEGER NOT NULL CHECK(size > 0), price INTEGER NOT NULL CHECK(price >= 0),
  PRIMARY KEY(product_id, size));
CREATE TABLE IF NOT EXISTS orders(
  user_id INTEGER NOT NULL REFERENCES users(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  qty INTEGER NOT NULL CHECK(qty >= 0),       -- en nombre de pas, pas en unités
  delivered INTEGER NOT NULL DEFAULT 0,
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


# Chacun son tour. Une page fait beaucoup de petites lectures : menées par trente fils à la fois, elles se coupent
# sans cesse la parole et tout devient dix fois plus lent. L'une après l'autre, chacune est finie en quelques millisecondes.
_turn = threading.RLock()


@contextmanager
def read():
    with _turn:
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
    with _turn:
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
    # Plusieurs campagnes à la fois : le lien de groupe appartient à l'une d'elles.
    if "join_token" not in [r["name"] for r in con.execute("PRAGMA table_info(campaigns)")]:
        con.execute("ALTER TABLE campaigns ADD COLUMN join_token TEXT NOT NULL DEFAULT ''")
    if "device" not in [r["name"] for r in con.execute("PRAGMA table_info(logins)")]:
        con.execute("ALTER TABLE logins ADD COLUMN device TEXT NOT NULL DEFAULT ''")
        con.execute("UPDATE sessions SET expires_at=MIN(expires_at, unixepoch()+30*86400)"
                    " WHERE user_id IN (SELECT id FROM users WHERE is_admin=1)")      # admins : 30 jours au plus
    if "place" not in [r["name"] for r in con.execute("PRAGMA table_info(campaigns)")]:
        con.execute("ALTER TABLE campaigns ADD COLUMN place TEXT NOT NULL DEFAULT ''")
    con.execute("UPDATE campaigns SET join_token=(SELECT value FROM settings WHERE key='join_token')"
                " WHERE id=(SELECT MAX(id) FROM campaigns) AND EXISTS(SELECT 1 FROM settings WHERE key='join_token')")
    con.execute("DELETE FROM settings WHERE key='join_token'")
    if "campaign_id" not in [r["name"] for r in con.execute("PRAGMA table_info(claims)")]:
        con.execute("ALTER TABLE claims ADD COLUMN campaign_id INTEGER NOT NULL DEFAULT 0")
    # Pas de partage : 1 unité jusque-là, les quantités déjà prises restent justes.
    if "step" not in [r["name"] for r in con.execute("PRAGMA table_info(products)")]:
        con.execute("ALTER TABLE products ADD COLUMN step INTEGER NOT NULL DEFAULT 100 CHECK(step > 0)")
    # Pas saisi en grammes ou en millilitres.
    if "base" not in [r["name"] for r in con.execute("PRAGMA table_info(products)")]:
        con.execute("ALTER TABLE products ADD COLUMN base INTEGER NOT NULL DEFAULT 100 CHECK(base > 0)")
        con.execute("ALTER TABLE products ADD COLUMN sub TEXT NOT NULL DEFAULT ''")
    if "note" not in [r["name"] for r in con.execute("PRAGMA table_info(products)")]:
        con.execute("ALTER TABLE products ADD COLUMN note TEXT NOT NULL DEFAULT ''")
    # Fin des SMS par OVH et des e-mails aux membres : ce qui ne sert plus est effacé.
    if "channel" in [r["name"] for r in con.execute("PRAGMA table_info(users)")]:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE users SET email='' WHERE is_admin=0")
        con.execute("ALTER TABLE users DROP COLUMN channel")
        for table in ("email_codes", "sms_texts", "sms_log", "sms_auto", "notices"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute("DELETE FROM settings WHERE key='channels'")
        con.execute("COMMIT")
    # La clé unique du site devient celle de l'admin qui l'avait créée.
    con.execute("BEGIN IMMEDIATE")
    con.execute("INSERT OR IGNORE INTO phone_keys SELECT u.id, k.value FROM settings k JOIN settings o"
                " ON k.key='phone_key' AND o.key='phone_owner' JOIN users u ON u.id=CAST(o.value AS INTEGER)")
    con.execute("DELETE FROM settings WHERE key IN ('phone_key','phone_owner')")
    con.execute("COMMIT")
    con.execute("DROP TABLE IF EXISTS crate_icon")          # un lot complet est dessiné, plus d'icône à choisir
    con.execute("DROP TABLE IF EXISTS shortcut_file")       # le raccourci est livré avec le site
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_key ON users(key_hash) WHERE key_hash<>''")
    con.close()
