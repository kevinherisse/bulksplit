"""Sauvegarde quotidienne de la base, et restauration.

    python -m app.backup              crée une sauvegarde maintenant
    python -m app.backup liste        affiche les sauvegardes
    python -m app.backup restaurer NOM
"""
import os
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

from . import config, core, db

HOUR = 3                                       # heure de Paris
SECRETS = ("sessions", "logins", "email_codes")


def folder() -> Path:
    path = Path(config.BACKUP_DIR or Path(config.DB_PATH).parent / "backups")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def existing() -> list[Path]:
    """Sauvegardes quotidiennes, la plus récente d'abord."""
    return sorted(folder().glob("bulksplit-????-??-??.db"), reverse=True)


def check(path: Path) -> None:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("fichier abîmé")
        con.execute("SELECT COUNT(*) FROM users").fetchone()
    except sqlite3.DatabaseError as e:
        raise ValueError("ce n'est pas une sauvegarde bulksplit lisible") from e
    finally:
        con.close()


def write(target: Path) -> Path:
    """Copie cohérente, même pendant que le site sert. Le nom final n'apparaît qu'une fois vérifiée."""
    tmp = target.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    source, copy = db.connect(), sqlite3.connect(tmp, isolation_level=None)
    try:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        for table in SECRETS:                  # une copie volée ne doit connecter personne
            copy.execute(f"DELETE FROM {table}")
        copy.execute("VACUUM")
    finally:
        copy.close()
        source.close()
    check(tmp)
    os.replace(tmp, target)
    return target


def prune() -> None:
    for old in existing()[config.BACKUP_KEEP:]:
        old.unlink()
    for path in folder().glob("avant-restauration-*.db"):
        if time.time() - path.stat().st_mtime > config.BACKUP_KEEP * 86400:
            path.unlink()


def make() -> Path:
    path = write(folder() / f"bulksplit-{core.today()}.db")
    prune()
    return path


def daily(hour: int) -> None:
    """Une fois par jour. Si le serveur était arrêté à 3 h, la sauvegarde se fait à son retour."""
    if config.BACKUP_KEEP and hour >= HOUR and not (folder() / f"bulksplit-{core.today()}.db").exists():
        make()


def status() -> dict:
    files = existing()
    last = files[0].stem.removeprefix("bulksplit-") if files else ""
    late = not last or (date.fromisoformat(core.today()) - date.fromisoformat(last)).days > 1
    return {"count": len(files), "last": core.fr(last), "late": late, "keep": config.BACKUP_KEEP}


def restore(name: str) -> Path:
    """Remplace la base par une sauvegarde, après avoir mis l'actuelle de côté."""
    source = folder() / Path(name).name
    if not source.exists():
        raise ValueError(f"sauvegarde introuvable : {source.name}")
    check(source)
    stamp, n = f"avant-restauration-{time.strftime('%Y%m%d-%H%M%S')}", 1
    while (aside := folder() / f"{stamp}-{n}.db").exists():     # ne jamais écraser une copie
        n += 1
    if Path(config.DB_PATH).exists():
        write(aside)
    saved, live = sqlite3.connect(source), db.connect()
    try:
        saved.backup(live)
    finally:
        live.close()
        saved.close()
    db.init()
    return aside


def main(args: list[str]) -> int:
    try:
        if not args:
            print("Sauvegarde créée :", make())
        elif args == ["liste"]:
            names = existing() + sorted(folder().glob("avant-restauration-*.db"), reverse=True)
            print("\n".join(p.name for p in names) or "Aucune sauvegarde.")
        elif len(args) == 2 and args[0] == "restaurer":
            aside = restore(args[1])
            print(f"Base restaurée depuis {args[1]}. L'ancienne est gardée ici : {aside}")
        else:
            print(__doc__)
            return 2
    except (ValueError, OSError, sqlite3.Error) as e:
        print("Échec :", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
