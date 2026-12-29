"""QR code de virement européen (norme EPC069-12, dit GiroCode), créé ici sans aucun service extérieur."""
import re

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


def qr(cents: int, ref: str) -> str:
    text = payload(cents, ref)
    if not text:
        return ""
    code = segno.make(text, error="m", encoding="utf-8", eci=False, micro=False, boost_error=False)
    return Markup(code.svg_inline(scale=4, border=4, dark="#000", light="#fff", omitsize=True,
                                  title="QR code de virement"))
