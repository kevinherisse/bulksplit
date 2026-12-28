"""Envoi de SMS : dans le journal (développement) ou par l'API OVHcloud."""
import hashlib
import json
import logging
import re
import time
import unicodedata

import httpx

from . import config, db

log = logging.getLogger("uvicorn.error")
API = "https://eu.api.ovh.com/1.0"


def parts(message: str) -> int:
    size = sum(2 if c in "[]{}\\~^|€" else 1 for c in message)
    return 1 if size <= 160 else -(-size // 153)


def spent(days: int = 30) -> int:
    """SMS réellement facturés sur la période."""
    with db.read() as con:
        return con.execute("SELECT COALESCE(SUM(parts),0) FROM sms_log WHERE is_real=1 AND created_at>?",
                           (time.time() - days * 86400,)).fetchone()[0]


def _budget_ok(size: int, reserve: int) -> bool:
    now = time.time()
    with db.write() as con:
        n = con.execute("SELECT COALESCE(SUM(parts),0) FROM sms_log WHERE created_at>?", (now - 86400,)).fetchone()[0]
        if n + size > config.SMS_DAILY_LIMIT - reserve:
            return False
        con.execute("INSERT INTO sms_log(created_at,parts,is_real) VALUES(?,?,?)",
                    (now, size, int(config.SMS_MODE == "ovh")))
    return True


def signature(method: str, url: str, body: str, ts: str) -> str:
    raw = "+".join([config.OVH_APP_SECRET, config.OVH_CONSUMER_KEY, method, url, body, ts])
    return "$1$" + hashlib.sha1(raw.encode()).hexdigest()


GSM = set("@£$¥èéùìòÇØøÅåÆæßÉ !\"#%&'()*+,-./:;<=>?¡¿ÄÖÑÜ§äöñüà\n"
          "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")


def plain(text: str) -> str:
    """Ne garde que l'alphabet SMS standard, sinon le message coûte plus cher."""
    text = text.replace("\u00a0", " ").replace("« ", '"').replace(" »", '"').replace("’", "'")
    text = re.sub(r"\s*€", " euros", text)
    return "".join(c if c in GSM else unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode()
                   for c in text)


def payload(phone: str, message: str) -> dict:
    data = {"charset": "UTF-8", "coding": "7bit", "message": plain(message), "noStopClause": True,
            "priority": "high", "receivers": [phone], "validityPeriod": 10}
    data |= {"sender": config.OVH_SENDER} if config.OVH_SENDER else {"senderForResponse": True}
    return data


def send(phone: str, message: str, reserve: int = 0) -> bool:
    if not _budget_ok(parts(plain(message)), reserve):
        log.error("Plafond quotidien de SMS atteint, envoi annulé.")
        return False
    if config.SMS_MODE != "ovh":
        log.warning("SMS simulé vers %s : %s", phone, plain(message))
        return True
    url = f"{API}/sms/{config.OVH_SMS_SERVICE}/jobs"
    body = json.dumps(payload(phone, message))
    try:
        with httpx.Client(timeout=15) as http:
            ts = http.get(f"{API}/auth/time").raise_for_status().text
            r = http.post(url, content=body, headers={
                "Content-Type": "application/json", "X-Ovh-Application": config.OVH_APP_KEY,
                "X-Ovh-Consumer": config.OVH_CONSUMER_KEY, "X-Ovh-Timestamp": ts,
                "X-Ovh-Signature": signature("POST", url, body, ts)})
            r.raise_for_status()
            if r.json().get("invalidReceivers"):
                log.error("OVH a refusé le numéro destinataire.")
                return False
            return True
    except (httpx.HTTPError, ValueError) as e:
        log.error("Envoi SMS échoué : %s", type(e).__name__)
        return False
