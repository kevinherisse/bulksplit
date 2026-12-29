"""Apparence d'un produit : couleur et emoji proposés, photo réduite."""
import io
import re
import threading
import unicodedata

from PIL import Image, ImageOps

MAX_UPLOAD = 15_000_000
_one = threading.Lock()      # une photo à la fois : la mémoire du serveur reste bornée
DEFAULT = ("🧺", "#ee7d1a")
# Le premier mot-clé trouvé gagne : du plus précis au plus général.
GUESSES = [
    ("citron vert", "🍋‍🟩", "#7cb342"), ("lime", "🍋‍🟩", "#7cb342"), ("citron", "🍋", "#f4cf2b"),
    ("orange sanguine", "🍊", "#d9482b"), ("orange", "🍊", "#f28c1b"), ("mandarine", "🍊", "#f57614"),
    ("clementine", "🍊", "#f57614"), ("pamplemousse", "🍊", "#ee6f5b"), ("avocat", "🥑", "#5f8a3a"),
    ("papaye", "🥭", "#f08a3c"), ("mangue", "🥭", "#f2a02c"), ("passion", "🟣", "#7a3f8c"),
    ("patate douce", "🍠", "#c4623a"), ("pomme de terre", "🥔", "#c9a063"),
    ("confiture", "🍯", "#a8325a"), ("miel", "🍯", "#e0a020"), ("creme", "🥜", "#c79a63"),
    ("huile", "🫒", "#b5a62e"), ("olive noire", "🫒", "#4a3a48"), ("olive", "🫒", "#8a9a3b"),
    ("amande", "🌰", "#b98352"), ("pistache", "🥜", "#93b35a"), ("noix", "🌰", "#9c6b3f"),
    ("noisette", "🌰", "#a8703a"), ("turron", "🍬", "#d9b27c"), ("figue", "🟣", "#6f4766"),
    ("tomate", "🍅", "#dd3b2a"), ("poivron", "🫑", "#3f9142"), ("carotte", "🥕", "#ef7d22"),
    ("courgette", "🥒", "#4f8a3c"), ("concombre", "🥒", "#4f8a3c"), ("aubergine", "🍆", "#5e3a78"),
    ("brocoli", "🥦", "#3f8a3f"), ("salade", "🥬", "#6fae45"), ("chou", "🥬", "#6fae45"),
    ("oignon", "🧅", "#b9783c"), ("ail", "🧄", "#cfc3a8"), ("champignon", "🍄‍🟫", "#a98563"),
    ("mais", "🌽", "#f2c531"), ("fraise", "🍓", "#df2f3d"), ("cerise", "🍒", "#b81f35"),
    ("framboise", "🍓", "#d63763"), ("myrtille", "🫐", "#4557a3"), ("raisin", "🍇", "#74448f"),
    ("poire", "🍐", "#b5c144"), ("pomme", "🍎", "#cf3034"), ("peche", "🍑", "#f39a6b"),
    ("abricot", "🍑", "#f4a043"), ("kiwi", "🥝", "#86a83a"), ("banane", "🍌", "#f3d23c"),
    ("ananas", "🍍", "#e5b52f"), ("melon", "🍈", "#f0a85a"), ("pasteque", "🍉", "#e0474c"),
    ("grenade", "🔴", "#b3263a"), ("kaki", "🟠", "#ee6b1f"),
]


class BadLook(ValueError):
    pass


def guess(name: str) -> tuple[str, str]:
    text = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    words = " " + " ".join(w.rstrip("s") for w in re.findall("[a-z]+", text)) + " "
    for key, emoji, color in GUESSES:
        if f" {' '.join(w.rstrip('s') for w in key.split())} " in words:
            return emoji, color
    return DEFAULT


def check(emoji: str, color: str) -> tuple[str, str]:
    emoji, color = emoji.strip(), color.strip().lower()
    if emoji and (len(emoji) > 12 or not any(ord(c) > 0x2100 for c in emoji)
                  or any(c.isascii() and c.isalpha() for c in emoji)):
        raise BadLook("Mets un seul emoji, sans texte.")
    if not re.fullmatch(r"#[0-9a-f]{6}", color):
        raise BadLook("Cette couleur n'est pas valide.")
    return emoji, color


def shrink(raw: bytes) -> bytes:
    """Photo carrée de 320 px. Réencoder en WebP efface aussi la position GPS de la photo.
    """
    if len(raw) > MAX_UPLOAD:
        raise BadLook("Photo trop lourde (15 Mo maximum).")
    try:
        with _one, Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as im:
            # Un JPEG se lit directement en petit ; les autres doivent être ouverts en entier.
            if im.width * im.height > (60_000_000 if im.format == "JPEG" else 25_000_000):
                raise BadLook("Photo trop grande.")
            im.draft("RGB", (640, 640))
            im = ImageOps.exif_transpose(im).convert("RGBA")
        im = ImageOps.fit(im, (320, 320))
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.getchannel("A"))
        out = io.BytesIO()
        flat.save(out, "WEBP", quality=82)
        return out.getvalue()
    except BadLook:
        raise
    except Exception:
        raise BadLook("Photo illisible : essaie en JPEG ou PNG.") from None
