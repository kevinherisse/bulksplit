import re
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, config, core, db, sms
from .core import Refus

HERE = Path(__file__).parent
COOKIE = "bulksplit"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    if config.ADMIN_PHONE:
        with db.write() as con:
            con.execute("INSERT INTO users(name,phone,is_admin) VALUES(?,?,1)"
                        " ON CONFLICT(phone) DO UPDATE SET is_admin=1, active=1",
                        (config.ADMIN_NAME, core.normalize_phone(config.ADMIN_PHONE)))
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
tpl = Jinja2Templates(directory=HERE / "templates")


def euros(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d} €"


def jour(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return ""


tpl.env.filters |= {"euros": euros, "jour": jour,
                    "iban": lambda s: " ".join(re.findall(".{1,4}", s.replace(" ", "")))}
tpl.env.globals |= {"PHASES": core.PHASES, "LABELS": core.LABELS, "end_date": core.end_date, "config": config}


class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _login(request, exc):
    return RedirectResponse("/connexion", 303)


@app.middleware("http")
async def guard(request: Request, call_next):
    # Un formulaire ne peut venir que de notre propre site (anti-CSRF).
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Origine refusée.", 403)
    r = await call_next(request)
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith("/static"):
        r.headers["Cache-Control"] = "no-store"
    return r


def me(request: Request):
    u = auth.user_for(request.cookies.get(COOKIE))
    if not u:
        raise NeedLogin
    return u


def admin(user=Depends(me)):
    if not user["is_admin"]:
        raise NeedLogin
    return user


def page(request, name, status=200, **ctx):
    return tpl.TemplateResponse(request, name, ctx, status_code=status)


def signed_in(token: str):
    r = RedirectResponse("/", 303)
    r.set_cookie(COOKIE, token, max_age=auth.SESSION_TTL, httponly=True, samesite="lax",
                 secure=config.BASE_URL.startswith("https"))
    return r


# --- Connexion ---------------------------------------------------------------

@app.get("/connexion", response_class=HTMLResponse)
def login_page(request: Request):
    return page(request, "login.html", step="phone")


@app.post("/connexion", response_class=HTMLResponse)
def login_phone(request: Request, tasks: BackgroundTasks, phone: str = Form(...)):
    try:
        number = core.normalize_phone(phone)
    except Refus as e:
        return page(request, "login.html", 400, step="phone", error=str(e), phone=phone)
    if msg := auth.create_login(number):
        tasks.add_task(sms.send, number, msg)
    # Même réponse pour un numéro inconnu : on ne révèle pas qui est inscrit.
    return page(request, "login.html", step="code", phone=number)


@app.post("/connexion/code", response_class=HTMLResponse)
def login_code(request: Request, phone: str = Form(...), code: str = Form(...)):
    if token := auth.check_code(phone, code):
        return signed_in(token)
    return page(request, "login.html", 400, step="code", phone=phone,
                error="Code incorrect ou expiré.")


@app.get("/lien/{link}", response_class=HTMLResponse)
def link_page(request: Request, link: str):
    # Un clic reste nécessaire : l'aperçu automatique des SMS ne consomme pas le lien.
    return page(request, "login.html", step="link", link=link)


@app.post("/lien/{link}", response_class=HTMLResponse)
def link_use(request: Request, link: str):
    if token := auth.check_link(link):
        return signed_in(token)
    return page(request, "login.html", 400, step="phone", error="Ce lien a expiré. Redemande un code.")


@app.post("/deconnexion")
def logout(request: Request):
    auth.logout(request.cookies.get(COOKIE))
    r = RedirectResponse("/connexion", 303)
    r.delete_cookie(COOKIE)
    return r


# --- Commande ----------------------------------------------------------------

def render_board(request, user, name="board.html", status=200, error=""):
    with db.read() as con:
        data = core.board(con, user["id"])
    return page(request, name, status, user=user, error=error, **data)


@app.get("/", response_class=HTMLResponse)
def home(request: Request, user=Depends(me)):
    return render_board(request, user)


@app.get("/vue", response_class=HTMLResponse)
def live(request: Request, user=Depends(me)):
    return render_board(request, user, "_live.html")


@app.post("/ajuster", response_class=HTMLResponse)
def adjust(request: Request, product: int = Form(...), delta: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    try:
        core.change_qty(user["id"], product, delta)
    except Refus as e:
        return render_board(request, user, name, 409, str(e))
    return render_board(request, user, name)


# --- Administration ----------------------------------------------------------

def render_admin(request, user, error="", done="", status=200):
    with db.read() as con:
        data = core.board(con, user["id"])
        users = con.execute("SELECT * FROM users WHERE active=1 ORDER BY name").fetchall()
    return page(request, "admin.html", status, user=user, users=users, error=error, done=done, **data)


def act(request, user, fn, *args):
    try:
        fn(*args)
    except Refus as e:
        return render_admin(request, user, str(e), status=409)
    return RedirectResponse("/admin", 303)


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user=Depends(admin)):
    return render_admin(request, user)


@app.post("/admin/commande")
def a_campaign(request: Request, cid: int = Form(0), name: str = Form(""), order_end: str = Form(""),
               adjust_end: str = Form(""), pickup: str = Form(""), user=Depends(admin)):
    fields = (name, order_end, adjust_end, pickup)
    if cid:
        return act(request, user, core.edit_campaign, cid, *fields)
    return act(request, user, core.new_campaign, *fields)


@app.post("/admin/phase")
def a_phase(request: Request, cid: int = Form(...), frm: str = Form(...), step: int = Form(...),
            force: str = Form(""), user=Depends(admin)):
    return act(request, user, core.move_phase, cid, frm, step, bool(force))


@app.post("/admin/produit")
def a_product(request: Request, cid: int = Form(...), pid: int = Form(0), name: str = Form(""), unit: str = Form("kg"),
              size: int = Form(...), price: str = Form(...), user=Depends(admin)):
    if pid:
        return act(request, user, lambda: core.edit_product(pid, name, unit, size, core.parse_price(price)))
    return act(request, user, lambda: core.add_product(cid, name, unit, size, core.parse_price(price)))


@app.post("/admin/produit/{pid}/{action}")
def a_product_action(request: Request, pid: int, action: str, user=Depends(admin)):
    fn = {"deverrouiller": core.unlock, "retirer": core.drop_product}.get(action)
    if not fn:
        return PlainTextResponse("Action inconnue.", 404)
    return act(request, user, fn, pid)


@app.post("/admin/paiement")
def a_payment(request: Request, cid: int = Form(...), uid: int = Form(...), method: str = Form(""),
              user=Depends(admin)):
    return act(request, user, core.set_payment, cid, uid, method)


def save_user(name: str, phone: str) -> None:
    if not name.strip():
        raise Refus("Il faut un prénom.")
    with db.write() as con:
        con.execute("INSERT INTO users(name,phone) VALUES(?,?) ON CONFLICT(phone)"
                    " DO UPDATE SET name=excluded.name, active=1",
                    (name.strip()[:40], core.normalize_phone(phone)))


def remove_user(uid: int, by: int) -> None:
    if uid == by:
        raise Refus("Tu ne peux pas te retirer toi-même.")
    with db.write() as con:
        c = core.current(con)
        if c and c["phase"] != "commandee" and uid in [s["id"] for s in core.shares(con, c["id"])]:
            raise Refus("Cette personne participe à la commande en cours.")
        con.execute("UPDATE users SET active=0 WHERE id=?", (uid,))
        con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


@app.post("/admin/ami")
def a_user(request: Request, name: str = Form(""), phone: str = Form(""), user=Depends(admin)):
    return act(request, user, save_user, name, phone)


@app.post("/admin/ami/{uid}/retirer")
def a_user_remove(request: Request, uid: int, user=Depends(admin)):
    return act(request, user, remove_user, uid, user["id"])


TEXTS = {
    "ouverte": "les commandes de fruits sont ouvertes",
    "ajustement": "place aux ajustements pour remplir les caisses",
    "paiement": "les caisses sont bouclées, tu peux payer ta part",
    "commandee": "la commande de fruits est passée",
}


@app.post("/admin/prevenir")
def a_notify(request: Request, tasks: BackgroundTasks, cid: int = Form(...), user=Depends(admin)):
    with db.write() as con:
        c = core.current(con)
        if not c or c["id"] != cid or c["notified_phase"] == c["phase"]:
            targets = []
        else:
            con.execute("UPDATE campaigns SET notified_phase=phase WHERE id=?", (cid,))
            # Au début on invite tout le monde, ensuite seulement les participants.
            ids = {s["id"] for s in core.shares(con, cid)}
            targets = [u for u in con.execute("SELECT * FROM users WHERE active=1").fetchall()
                       if c["phase"] in ("ouverte", "ajustement") or u["id"] in ids]
    if not targets:
        return render_admin(request, user, "Le groupe est déjà prévenu pour cette phase.", status=409)
    for u in targets:
        msg = f"Bonjour {u['name'].split()[0][:20]}, {TEXTS[c['phase']]} ({c['name'][:30]})."
        if end := jour(core.end_date(c)):
            msg += f" Jusqu'au {end}."
        tasks.add_task(sms.send, u["phone"], msg)
    return render_admin(request, user, done=f"{len(targets)} SMS en cours d'envoi.")


@app.get("/sante", response_class=PlainTextResponse)
def health():
    with db.read() as con:
        con.execute("SELECT 1 FROM users LIMIT 1")
    return "ok"
