import asyncio
import re
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, config, core, db, jobs, look, mail, privacy, sms, texts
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

    async def every_minute():
        while True:
            await asyncio.sleep(60)
            await asyncio.to_thread(jobs.tick)
    task = asyncio.create_task(every_minute())
    yield
    task.cancel()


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
tpl.env.globals |= {"PHASES": core.PHASES, "LABELS": core.LABELS, "WINDOWS": core.WINDOWS,
                    "window": core.window, "pay_link": core.pay_link, "closed_reason": core.closed_reason, "config": config}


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
        r.headers.setdefault("Cache-Control", "no-store")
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
    return tpl.TemplateResponse(request, name, {"site_name": core.site_name(), "order_name": core.order_name(),
                                            "crate": core.crate_icon(), "mail_on": mail.enabled(), **ctx}, status_code=status)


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
def login_phone(request: Request, tasks: BackgroundTasks, phone: str = Form(...), by_sms: str = Form("")):
    try:
        number = core.normalize_phone(phone)
    except Refus as e:
        return page(request, "login.html", 400, step="phone", error=str(e), phone=phone)
    with db.read() as con:
        u = con.execute("SELECT * FROM users WHERE phone=? AND active=1", (number,)).fetchone()
    to = number if by_sms or not u else privacy.contact(u)
    if msg := auth.create_login(number, "@" in to):
        tasks.add_task(mail.send if "@" in to else sms.send, to, msg)
    # Même réponse pour un numéro inconnu : on ne révèle pas qui est inscrit.
    return page(request, "login.html", step="code", phone=number, by_sms=by_sms)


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


# --- Mon compte ---------------------------------------------------------------

@app.get("/confidentialite", response_class=HTMLResponse)
def privacy_page(request: Request):
    return page(request, "confidentialite.html", user=auth.user_for(request.cookies.get(COOKIE)), tab="aide")


def render_me(request, user, error="", status=200):
    return page(request, "moi.html", status, user=user, error=error, tab="moi",
                pending=privacy.pending_email(user["id"]))


@app.get("/moi", response_class=HTMLResponse)
def my_page(request: Request, user=Depends(me)):
    return render_me(request, user)


@app.post("/moi/sms")
def my_sms(user=Depends(me)):
    privacy.keep_sms(user["id"])
    return RedirectResponse("/", 303)


@app.post("/moi/email")
def my_email(request: Request, tasks: BackgroundTasks, email: str = Form(""), user=Depends(me)):
    try:
        to, text = privacy.ask_email(user["id"], email)
    except Refus as e:
        return render_me(request, user, str(e), 409)
    tasks.add_task(mail.send, to, text)
    return RedirectResponse("/moi", 303, background=tasks)


@app.post("/moi/email/code")
def my_email_code(request: Request, code: str = Form(""), user=Depends(me)):
    try:
        privacy.confirm_email(user["id"], code)
    except Refus as e:
        return render_me(request, user, str(e), 409)
    return RedirectResponse("/moi", 303)


@app.get("/moi/donnees")
def my_data(user=Depends(me)):
    return JSONResponse(privacy.export(user["id"]),
                        headers={"Content-Disposition": 'attachment; filename="mes-donnees.json"'})


@app.post("/moi/effacer")
def my_erase(request: Request, user=Depends(me)):
    try:
        if user["is_admin"]:
            raise Refus("Demande à un autre admin de te retirer.")
        privacy.erase(user["id"])
    except Refus as e:
        return render_me(request, user, str(e), 409)
    r = RedirectResponse("/connexion", 303)
    r.delete_cookie(COOKIE)
    return r


# --- Commande ----------------------------------------------------------------

def render_board(request, user, name="board.html", status=200, error=""):
    core.sync()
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
    core.sync()
    try:
        core.change_qty(user["id"], product, delta)
    except Refus as e:
        return render_board(request, user, name, 409, str(e))
    return render_board(request, user, name)


def uploaded(file: UploadFile | None, icon: bool = False) -> bytes | None:
    raw = file.file.read(look.MAX_UPLOAD + 1) if file else b""
    if not raw:
        return None
    try:
        return look.shrink(raw, icon)
    except look.BadLook as e:
        raise Refus(str(e)) from None


def picture_response(data: bytes) -> Response:
    # L'adresse contient l'empreinte de l'image : elle change quand l'image change.
    return Response(data, media_type="image/webp",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.post("/annuler", response_class=HTMLResponse)
def cancel(request: Request, product: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    try:
        core.undo(user["id"], product)
    except Refus as e:
        return render_board(request, user, name, 409, str(e))
    return render_board(request, user, name)


@app.post("/paye", response_class=HTMLResponse)
def paid(request: Request, cid: int = Form(...), paid: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    try:
        core.announce(user["id"], cid, bool(paid))
    except Refus as e:
        return render_board(request, user, name, 409, str(e))
    return render_board(request, user, name)


@app.get("/caisse")
def crate_file(user=Depends(me)):
    with db.read() as con:
        row = con.execute("SELECT image FROM crate_icon WHERE image IS NOT NULL").fetchone()
    return picture_response(row["image"]) if row else PlainTextResponse("Pas d'image.", 404)


@app.get("/photo/{pid}")
def photo_file(pid: int, user=Depends(me)):
    with db.read() as con:
        row = con.execute("SELECT data FROM photos WHERE product_id=?", (pid,)).fetchone()
    if not row:
        return PlainTextResponse("Pas de photo.", 404)
    return picture_response(row["data"])


# --- Administration ----------------------------------------------------------

TABS = {"campagne": "/admin", "produits": "/admin/produits", "utilisateurs": "/admin/utilisateurs",
        "sms": "/admin/sms"}


def render_admin(request, user, tab="campagne", error="", done="", status=200, **extra):
    core.sync()
    with db.read() as con:
        data = core.board(con, user["id"])
        users = con.execute("SELECT * FROM users WHERE active=1 ORDER BY name").fetchall()
        c = data["c"]
        extra["notified"] = bool(c and con.execute(
            "SELECT 1 FROM notices WHERE campaign_id=? AND key=?", (c["id"], c["phase"])).fetchone())
        extra["auto_soon"] = jobs.auto_notice(con, c)
        extra["welcome"] = jobs.is_auto(con, "bienvenue")
    return page(request, f"admin_{tab}.html", status, user=user, users=users, tab=tab, TABS=TABS,
                error=error, done=done, **data, **extra)


def act(request, user, tab, fn, *args):
    try:
        fn(*args)
    except Refus as e:
        return render_admin(request, user, tab, str(e), status=409)
    return RedirectResponse(TABS[tab], 303)


@app.get("/admin", response_class=HTMLResponse)
def admin_campaign(request: Request, user=Depends(admin)):
    return render_admin(request, user)


@app.get("/admin/produits", response_class=HTMLResponse)
def admin_products(request: Request, user=Depends(admin)):
    return render_admin(request, user, "produits")


@app.get("/admin/utilisateurs", response_class=HTMLResponse)
def admin_users(request: Request, user=Depends(admin)):
    return render_admin(request, user, "utilisateurs")


@app.post("/admin/commande")
def a_campaign(request: Request, cid: int = Form(0), name: str = Form(""),
               order_start: str = Form(""),
               order_end: str = Form(""),
               adjust_start: str = Form(""),
               adjust_end: str = Form(""),
               pay_start: str = Form(""),
               pay_end: str = Form(""),
               pickup: str = Form(""),
               ship_on: str = Form(""), ship_amount: str = Form(""), ship_mode: str = Form("egal"),
               user=Depends(admin)):
    dates = dict(zip(core.DATES, (order_start, order_end, adjust_start, adjust_end,
                                  pay_start, pay_end, pickup)))

    def save():
        shipping = core.parse_shipping(bool(ship_on), ship_amount, ship_mode)
        if cid:
            core.edit_campaign(cid, name, dates, shipping)
        else:
            core.new_campaign(name, dates, shipping)
    return act(request, user, "campagne", save)


@app.get("/admin/retrait", response_class=HTMLResponse)
def admin_pickup(request: Request, user=Depends(admin)):
    with db.read() as con:
        c = core.current(con)
    if not c or c["phase"] != "commandee":
        return RedirectResponse("/admin", 303)
    return render_admin(request, user, "retrait")


@app.post("/admin/retrait")
def a_deliver(request: Request, uid: int = Form(...), pid: int = Form(...), done: int = Form(...),
              user=Depends(admin)):
    try:
        core.deliver(uid, pid, bool(done))
    except Refus as e:
        return render_admin(request, user, error=str(e), status=409)
    return RedirectResponse(f"/admin/retrait#p{uid}", 303)


@app.post("/admin/phase")
def a_phase(request: Request, cid: int = Form(...), frm: str = Form(...), step: int = Form(...),
            user=Depends(admin)):
    return act(request, user, "campagne", core.move_phase, cid, frm, step)


@app.post("/admin/produit")
def a_product(request: Request, cid: int = Form(...), pid: int = Form(0), name: str = Form(""),
              unit: str = Form("kg"), size: list[str] = Form([]), price: list[str] = Form([]),
              emoji: str = Form(""), color: str = Form(""), photo: UploadFile | None = File(None),
              no_photo: str = Form(""), user=Depends(admin)):
    def save():
        sizes = core.parse_formats(size, price)
        image = uploaded(photo) or (b"" if no_photo else None)
        if pid:
            core.edit_product(pid, name, unit, sizes, emoji, color, image)
        else:
            core.add_product(cid, name, unit, sizes, emoji or None, color, image)
    return act(request, user, "produits", save)


@app.post("/admin/caisse")
def a_crate(request: Request, emoji: str = Form(""), image: UploadFile | None = File(None),
            reset: str = Form(""), user=Depends(admin)):
    def save():
        if reset:
            return core.set_crate_icon()
        img = uploaded(image, icon=True)
        if not img and not emoji.strip():
            raise Refus("Choisis un emoji ou une image.")
        core.set_crate_icon(emoji if not img else "", img)
    return act(request, user, "produits", save)


@app.get("/admin/apparence")
def a_look(nom: str = "", user=Depends(admin)):
    emoji, color = look.guess(nom)
    return {"emoji": emoji, "color": color}


@app.post("/admin/produit/{pid}/{action}")
def a_product_action(request: Request, pid: int, action: str, user=Depends(admin)):
    fn = {"deverrouiller": core.unlock, "retirer": core.drop_product}.get(action)
    if not fn:
        return PlainTextResponse("Action inconnue.", 404)
    return act(request, user, "produits", fn, pid)


@app.post("/admin/paiement")
def a_payment(request: Request, tasks: BackgroundTasks, cid: int = Form(...), uid: int = Form(...),
              method: str = Form(""), user=Depends(admin)):
    r = act(request, user, "campagne", core.set_payment, cid, uid, method)
    if r.status_code == 303 and method:
        tasks.add_task(jobs.deliver, jobs.receipt(cid, uid))
        r.background = tasks
    return r


def save_user(name: str, phone: str, is_admin: bool = False) -> None:
    """Autorise un numéro (ou réactive et met à jour un numéro déjà connu)."""
    if not name.strip():
        raise Refus("Il faut un prénom.")
    with db.write() as con:
        con.execute("INSERT INTO users(name,phone,is_admin) VALUES(?,?,?) ON CONFLICT(phone)"
                    " DO UPDATE SET name=excluded.name, is_admin=excluded.is_admin, active=1"
                    " WHERE active=0", (name.strip()[:40], core.normalize_phone(phone), int(is_admin)))
        if not con.execute("SELECT changes()").fetchone()[0]:
            raise Refus("Ce numéro est déjà autorisé.")


def edit_user(uid: int, name: str, phone: str, is_admin: bool, by: int) -> None:
    if not name.strip():
        raise Refus("Il faut un prénom.")
    phone = core.normalize_phone(phone)
    with db.write() as con:
        old = con.execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
        if not old:
            raise Refus("Utilisateur introuvable.")
        if con.execute("SELECT 1 FROM users WHERE phone=? AND id<>?", (phone, uid)).fetchone():
            raise Refus("Ce numéro est déjà pris.")
        # On ne peut pas perdre ses propres droits par erreur.
        con.execute("UPDATE users SET name=?, phone=?, is_admin=? WHERE id=?",
                    (name.strip()[:40], phone, int(is_admin or uid == by), uid))
        if phone != old["phone"]:
            con.execute("UPDATE logins SET used=1 WHERE user_id=?", (uid,))
            if uid != by:
                con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def remove_user(uid: int, by: int) -> None:
    if uid == by:
        raise Refus("Tu ne peux pas te retirer toi-même.")
    privacy.erase(uid)


@app.post("/admin/utilisateur")
def a_user(request: Request, tasks: BackgroundTasks, uid: int = Form(0), name: str = Form(""),
           phone: str = Form(""), is_admin: str = Form(""), welcome: str = Form(""), user=Depends(admin)):
    if uid:
        return act(request, user, "utilisateurs", edit_user, uid, name, phone, bool(is_admin), user["id"])
    r = act(request, user, "utilisateurs", save_user, name, phone, bool(is_admin))
    if r.status_code == 303 and welcome:
        tasks.add_task(sms.send, core.normalize_phone(phone), texts.build("bienvenue", name.strip()))
        r.background = tasks
    return r


@app.post("/admin/utilisateur/{uid}/retirer")
def a_user_remove(request: Request, uid: int, user=Depends(admin)):
    return act(request, user, "utilisateurs", remove_user, uid, user["id"])


def render_sms(request, user, draft=("", ""), **kw):
    messages = []
    with db.read() as con:
        auto = {key: jobs.is_auto(con, key) for key in texts.TITLES}
    for key, title in texts.TITLES.items():
        text, preview = texts.current(key), texts.sample(key, user["name"])
        allowed = [(v, h) for v, h in texts.VARS.items()
                   if v in texts.ALLOWED[key] and (v != "lien" or texts.links_allowed())]
        messages.append({"key": key, "title": title, "text": draft[1] if draft[0] == key else text, "preview": preview, "vars": allowed,
                         "parts": sms.parts(preview), "when": texts.WHEN[key], "auto": auto[key], "custom": text != texts.default(key)})
    return render_admin(request, user, "sms", messages=messages, links=texts.links_allowed(),
                        spent=sms.spent(), **kw)


@app.get("/admin/sms", response_class=HTMLResponse)
def admin_sms(request: Request, user=Depends(admin)):
    return render_sms(request, user)


@app.post("/admin/sms")
def a_sms(request: Request, tasks: BackgroundTasks, key: str = Form(...), text: str = Form(""),
          action: str = Form(""), auto: str = Form(""), user=Depends(admin)):
    try:
        texts.save(key, "" if action == "reset" else text)
        with db.write() as con:
            con.execute("INSERT OR REPLACE INTO sms_auto VALUES(?,?)", (key, int(bool(auto) or key == "code")))
    except Refus as e:
        return render_sms(request, user, error=str(e), status=409, draft=(key, text))
    if action == "test":
        tasks.add_task(sms.send, user["phone"], texts.sample(key, user["name"]))
        return render_sms(request, user, done="Enregistré. L'exemple part vers ton numéro.")
    return RedirectResponse(f"/admin/sms#{key}", 303)


@app.post("/admin/prevenir")
def a_notify(request: Request, tasks: BackgroundTasks, cid: int = Form(...), user=Depends(admin)):
    messages = jobs.phase_messages(cid)
    if not messages:
        return render_admin(request, user, error="Le groupe est déjà prévenu pour cette étape.", status=409)
    tasks.add_task(jobs.deliver, messages)
    return render_admin(request, user, done=f"{len(messages)} SMS en cours d'envoi.")


@app.get("/sante", response_class=PlainTextResponse)
def health():
    with db.read() as con:
        con.execute("SELECT 1 FROM users LIMIT 1")
    return "ok"
