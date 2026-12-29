"""Tâches de fond : étapes qui s'ouvrent à leur date, et ménage quotidien."""
import logging

from . import core, privacy

log = logging.getLogger("uvicorn.error")
_purged = ""


def tick() -> None:
    global _purged
    try:
        core.sync()
        if _purged != (day := core.today()):
            privacy.purge()
            _purged = day
    except Exception:
        log.exception("Tâche de fond interrompue, nouvel essai dans une minute.")
