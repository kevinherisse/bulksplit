"""Protections communes à toutes les pages : origine des formulaires, taille des envois, en-têtes, pannes."""
import logging
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser

from . import auth, config

log = logging.getLogger("uvicorn.error")
SMALL, PHOTOS = 200_000, 60_000_000       # octets : un formulaire, et un envoi de photos par un admin
HEADERS = {
    # Aucun script, style ou contenu venu d'ailleurs, même si quelqu'un arrivait à en glisser un dans une page.
    "Content-Security-Policy": "; ".join((
        "default-src 'none'", "script-src 'self'", "style-src 'self'", "style-src-attr 'unsafe-inline'",
        "img-src 'self' data:", "connect-src 'self'", "form-action 'self'", "base-uri 'none'", "frame-ancestors 'none'")),
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=(), payment=(), usb=()",
    "X-Robots-Tag": "noindex, nofollow"}
if config.BASE_URL.startswith("https"):
    HEADERS["Strict-Transport-Security"] = "max-age=31536000"


class TooBig(Exception):
    pass


def foreign(headers: Headers) -> bool:
    """Un formulaire ne peut venir que de notre propre site (anti-CSRF)."""
    origin = headers.get("origin")
    return bool(origin and urlsplit(origin).netloc != headers.get("host")
                or headers.get("sec-fetch-site") in ("cross-site", "same-site"))


def sends_photos(path: str, headers: Headers, cookie: str) -> bool:
    user = auth.user_for(cookie_parser(headers.get("cookie", "")).get(cookie)) if path.startswith("/admin/") else None
    return bool(user and user["is_admin"])


class Guard:
    """`refuse(scope, code)` fabrique la page d'erreur, `cookie` est le nom du cookie de connexion."""

    def __init__(self, app, refuse, cookie: str):
        self.app, self.refuse, self.cookie = app, refuse, cookie

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers, path, started, seen = Headers(scope=scope), scope["path"], False, 0
        limit = SMALL

        async def out(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                h = MutableHeaders(scope=message)
                for k, v in HEADERS.items():
                    h[k] = v
                if not path.startswith("/static"):
                    h.setdefault("Cache-Control", "no-store")
            await send(message)

        async def counted():
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > limit:
                raise TooBig
            return message

        async def stop(code: int):
            await (await run_in_threadpool(self.refuse, scope, code))(scope, receive, out)

        if scope["method"] not in ("GET", "HEAD"):
            if foreign(headers):
                return await stop(403)
            # Sans taille annoncée, on compte en lisant. Seul un admin connecté peut envoyer plus qu'un formulaire.
            size = headers.get("content-length", "")
            size = int(size) if size.isascii() and size.isdigit() else SMALL + 1
            if size > SMALL and await run_in_threadpool(sends_photos, path, headers, self.cookie):
                limit = PHOTOS
            if "content-length" in headers and size > limit:
                return await stop(413)
        try:
            await self.app(scope, counted, out)
        except Exception as e:
            if not isinstance(e, TooBig):
                log.exception("Erreur sur une page.")            # sans l'adresse : elle peut contenir un lien personnel
            if started:
                raise
            await stop(413 if isinstance(e, TooBig) else 500)
