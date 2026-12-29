"""QR codes de paiement, créés ici sans aucun service extérieur : Wero, ou virement européen (EPC069-12, GiroCode)."""
import re
from urllib.parse import parse_qs, urlsplit

import segno
from markupsafe import Markup

from . import config


def iban() -> str:
    """IBAN sans espaces, ou vide si sa clé de contrôle est fausse."""
    raw = re.sub(r"\s", "", config.IBAN).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", raw):
        return ""
    return raw if int("".join(str(int(x, 36)) for x in raw[4:] + raw[:4])) % 97 == 1 else ""


def payload(cents: int, ref: str) -> str:
    """Contenu du QR code, ou vide s'il manque une information."""
    name = " ".join(config.IBAN_HOLDER.split())[:70]
    if not iban() or not name or cents < 1:
        return ""
    return "\n".join(("BCD", "002", "1", "SCT", "", name, iban(), f"EUR{cents // 100}.{cents % 100:02d}",
                      "", "", ref[:140]))


def wero() -> str:
    """Lien Wero personnel, sans la page « choisis ta banque » qui l'entoure quand on le copie d'un navigateur."""
    link = config.WERO_LINK
    link = parse_qs(urlsplit(link).query).get("wero-url", [link])[0]
    return link if re.fullmatch(r"https://share\.(wero-wallet|weropay)\.eu/p/[\w/-]+", link) else ""


def qr(cents: int, ref: str) -> str:
    text = wero() or payload(cents, ref)
    if not text:
        return ""
    code = segno.make(text, error="m", encoding="utf-8", eci=False, micro=False, boost_error=False)
    return Markup(code.svg_inline(scale=4, border=4, dark="#000", light="#fff", omitsize=True,
                                  title="QR code de paiement"))
