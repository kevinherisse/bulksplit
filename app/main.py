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

from . import audience, auth, channels, config, core, db, invite, iphone, jobs, look, mail, policy, privacy, setup, sms, texts
from .core import Refus

HERE = Path(__file__).parent
COOKIE = "bulksplit"
ASK = "bulksplit_retour"      # appareil qui attend la réponse à « C'est moi »


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    phone = core.normalize_phone(config.ADMIN_PHONE) if config.ADMIN_PHONE else None
    if phone or config.ADMIN_EMAIL:
        with db.write() as con:
            u = con.execute(f"SELECT id FROM users WHERE {auth.WHO}", (phone, config.ADMIN_EMAIL)).fetchone()
            if u:
                con.execute("UPDATE users SET is_admin=1, active=1, email=CASE WHEN email='' THEN ? ELSE email END"
                            " WHERE id=?", (config.ADMIN_EMAIL, u["id"]))
            else:
                con.execute("INSERT INTO users(name,phone,email,is_admin) VALUES(?,?,?,1)",
                            (config.ADMIN_NAME, phone, config.ADMIN_EMAIL))
    setup.announce()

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
                    "window": core.window, "pay_link": core.pay_link, "closed_reason": core.closed_reason, "config": config,
                    "waiting": invite.waiting, "by_phone": channels.by_phone}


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
                                            "crate": core.crate_icon(), "mode": channels.mode(), **ctx}, status_code=status)


def signed_in(token: str):
    return keep_cookie(RedirectResponse("/", 303), token)


def keep_cookie(r, token: str):
    r.set_cookie(COOKIE, token, max_age=policy.session_days() * 86400, httponly=True, samesite="lax",
                 secure=config.BASE_URL.startswith("https"))
    return r


# --- Connexion ---------------------------------------------------------------

def setup_page(request, key="", status=200, **ctx):
    return page(request, "installation.html", status, key=key, by_mail=mail.enabled(), **ctx)


@app.get("/installation", response_class=HTMLResponse)
def setup_form(request: Request, cle: str = ""):
    if not setup.needed():
        return RedirectResponse("/connexion", 303)
    if cle and not setup.valid(cle):
        return setup_page(request, status=403, error="Ce lien n'est plus valable : il change à chaque démarrage.")
    return setup_page(request, cle)


@app.post("/installation", response_class=HTMLResponse)
def setup_create(request: Request, cle: str = Form(""), name: str = Form(""), email: str = Form(""),
                 phone: str = Form("")):
    if not setup.needed():
        return RedirectResponse("/connexion", 303)
    if not setup.valid(cle):
        return setup_page(request, status=403, error="Ce lien n'est plus valable : il change à chaque démarrage.")
    try:
        uid = setup.create_admin(cle, name, email, phone)
    except Refus as e:
        return setup_page(request, cle, 400, error=str(e), first_name=name, email=email, phone=phone)
    return signed_in(auth.open_session(uid))


@app.get("/connexion", response_class=HTMLResponse)
def login_page(request: Request):
    if setup.needed():
        return setup_page(request)
    return page(request, "login.html", step="phone")


@app.post("/connexion", response_class=HTMLResponse)
def login_phone(request: Request, tasks: BackgroundTasks, phone: str = Form(...), by_sms: str = Form("")):
    mode = channels.mode()
    try:
        if "@" in phone and mode != "sms":
            who = mail.valid(phone)
        elif mode == "email":
            raise Refus("Entre ton adresse e-mail.")
        else:
            who = core.normalize_phone(phone)
    except Refus as e:
        return page(request, "login.html", 400, step="phone", error=str(e), phone=phone)
    with db.read() as con:
        u = con.execute(f"SELECT * FROM users WHERE {auth.WHO} AND active=1", (who, who)).fetchone()
    if u:
        to = who if "@" in who or by_sms else channels.contact(u)
        if to and (msg := auth.create_login(who, "@" in to)):
            tasks.add_task(mail.send if "@" in to else sms.send, to, msg)
    # Même réponse pour un inconnu : on ne révèle pas qui est inscrit.
    return page(request, "login.html", step="code", phone=who, by_sms=by_sms)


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


# --- Accès par lien, sans e-mail ni numéro ------------------------------------

@app.get("/rejoindre/{token}", response_class=HTMLResponse)
def join_page(request: Request, token: str):
    if auth.user_for(request.cookies.get(COOKIE)):
        return RedirectResponse("/", 303)
    if invite.asking(request.cookies.get(ASK)):
        return RedirectResponse("/retour", 303)
    ok = invite.valid(token)
    return page(request, "rejoindre.html", 200 if ok else 404, step="join" if ok else "dead")


@app.post("/rejoindre/{token}", response_class=HTMLResponse)
def join(request: Request, token: str, name: str = Form("")):
    if auth.user_for(request.cookies.get(COOKIE)):
        return RedirectResponse("/", 303)
    if not invite.valid(token):
        return page(request, "rejoindre.html", 404, step="dead")
    try:
        uid = invite.join(token, name)
    except invite.Taken as e:
        return page(request, "rejoindre.html", 409, step="taken", known=str(e), token=token)
    except Refus as e:
        return page(request, "rejoindre.html", 409, step="join", error=str(e), first_name=name)
    return signed_in(auth.open_session(uid))


@app.post("/rejoindre/{token}/moi", response_class=HTMLResponse)
def ask_back(request: Request, token: str, name: str = Form("")):
    if auth.user_for(request.cookies.get(COOKIE)):
        return RedirectResponse("/", 303)
    r = RedirectResponse("/retour", 303)
    if invite.asking(request.cookies.get(ASK)):          # double appui : une seule demande
        return r
    if not invite.valid(token):
        return page(request, "rejoindre.html", 404, step="dead")
    try:
        secret = invite.ask_back(token, name)
    except Refus as e:
        return page(request, "rejoindre.html", 409, step="join", error=str(e), first_name=name)
    r.set_cookie(ASK, secret, max_age=invite.CLAIM_TTL, httponly=True, samesite="lax",
                 secure=config.BASE_URL.startswith("https"))
    return r


@app.get("/retour", response_class=HTMLResponse)
def back_page(request: Request):
    """Attente de la réponse ; la page se recharge seule et ouvre la commande une fois acceptée."""
    if auth.user_for(request.cookies.get(COOKIE)):
        return RedirectResponse("/", 303)
    secret = request.cookies.get(ASK)
    claim = invite.asking(secret)
    if claim and not claim["ok"]:
        return page(request, "rejoindre.html", step="wait", claim=claim)
    if claim and (uid := invite.come_back(secret)):
        r = signed_in(auth.open_session(uid))
    else:
        r = page(request, "rejoindre.html", 404, step="refused")
    r.delete_cookie(ASK)
    return r


@app.post("/retour/annuler")
def back_cancel(request: Request):
    invite.cancel(request.cookies.get(ASK))
    r = RedirectResponse(invite.url() or "/connexion", 303)
    r.delete_cookie(ASK)
    return r


@app.get("/acces/{key}", response_class=HTMLResponse)
def access_page(request: Request, key: str):
    # Un appui reste nécessaire : l'aperçu d'une messagerie n'ouvre pas de session.
    u = invite.owner(key)
    return page(request, "rejoindre.html", 200 if u else 404, step="back" if u else "dead", owner=u)


@app.post("/acces/{key}", response_class=HTMLResponse)
def access(request: Request, key: str):
    if u := invite.owner(key):
        return signed_in(auth.open_session(u["id"]))
    return page(request, "rejoindre.html", 404, step="dead")


@app.post("/deconnexion")
def logout(request: Request):
    auth.logout(request.cookies.get(COOKIE))
    r = RedirectResponse("/connexion", 303)
    r.delete_cookie(COOKIE)
    return r


# --- Mon compte ---------------------------------------------------------------

@app.get("/confidentialite", response_class=HTMLResponse)
def privacy_page(request: Request):
    return page(request, "confidentialite.html", user=auth.user_for(request.cookies.get(COOKIE)), tab="aide",
                policy=policy.blocks())


def render_me(request, user, error="", status=200, link=""):
    return page(request, "moi.html", status, user=user, error=error, tab="moi", link=link,
                pending=privacy.pending_email(user["id"]))


@app.get("/moi", response_class=HTMLResponse)
def my_page(request: Request, user=Depends(me)):
    return render_me(request, user)


@app.post("/moi/lien")
def my_link(request: Request, later: str = Form(""), new: str = Form(""), user=Depends(me)):
    if later:
        with db.write() as con:
            con.execute("UPDATE users SET asked=1 WHERE id=?", (user["id"],))
        return RedirectResponse("/", 303)
    try:
        return render_me(request, user, link=invite.personal_link(user["id"], bool(new)))
    except Refus as e:
        return render_me(request, user, str(e), 409)


@app.post("/moi/sms")
def my_sms(request: Request, user=Depends(me)):
    try:
        privacy.keep_sms(user["id"])
    except Refus as e:
        return render_me(request, user, str(e), 409)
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
    r, token = render_board(request, user), request.cookies.get(COOKIE)
    return keep_cookie(r, token) if auth.renew(token) else r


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

TABS = {"campagne": "/admin", "utilisateurs": "/admin/utilisateurs",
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
        extra["silent"] = [u["name"] for u in (core.members(con, c) if c else users)
                           if not channels.contact(u) and not (u["phone"] and channels.by_phone())]
        extra["audiences"] = audience.all_of(con)
        if tab == "campagne" and (not c or c["phase"] == "commandee"):
            extra["sources"] = core.sources(con)
            extra.setdefault("draft", {"rows": [BLANK]})
        else:
            extra.pop("draft", None)
    if tab == "campagne" and channels.by_phone():
        extra["phone"] = iphone.status(user["id"])
    extra.update(invite_url=invite.url(), share=invite.share_text(c))
    return page(request, f"admin_{tab}.html", status, user=user, users=users, tab=tab, TABS=TABS,
                error=error, done=done, **data, **extra)


BLANK = {"i": 0, "src": "", "name": "", "unit": "kg", "emoji": "", "color": "", "formats": []}


async def raw_form(request: Request):
    return await request.form()


def product_rows(form) -> list[dict]:
    """Lignes « produit » du formulaire, telles que saisies. Une ligne laissée vide est ignorée."""
    rows = []
    for i in dict.fromkeys(form.getlist("row")):
        if not re.fullmatch(r"\d{1,3}", i):
            continue
        r = {k: str(form.get(f"p{i}_{k}", "")).strip() for k in ("name", "unit", "emoji", "color", "src", "no_photo")}
        r["formats"] = [(str(a), str(b)) for a, b in zip(form.getlist(f"p{i}_size"), form.getlist(f"p{i}_price"))]
        r["file"] = form.get(f"p{i}_photo")
        if r["name"] or any(a.strip() or b.strip() for a, b in r["formats"]):
            rows.append({**r, "i": int(i), "src": int(r["src"]) if re.fullmatch(r"\d{1,9}", r["src"]) else ""})
    return rows


def read_product(r: dict) -> dict:
    """Vérifie une ligne ; le message d'erreur dit de quel produit il s'agit."""
    try:
        sizes = core.parse_formats(*zip(*r["formats"])) if r["formats"] else {}
        core._product_fields(r["name"], r["unit"], sizes)
        image = uploaded(r["file"]) if hasattr(r["file"], "file") else None
    except Refus as e:
        raise Refus(f"{r['name'] or 'Produit sans nom'} : {e}") from None
    return {"name": r["name"], "unit": r["unit"], "sizes": sizes, "emoji": r["emoji"], "color": r["color"],
            "photo": image or (b"" if r["no_photo"] else None), "src": r["src"]}


def with_photos(rows: list[dict]) -> list[dict]:
    with db.read() as con:
        return [{**r, "photo": bool(r["src"] and con.execute("SELECT 1 FROM photos WHERE product_id=?",
                                                              (r["src"],)).fetchone())} for r in rows]


def act(request, user, tab, fn, *args):
    try:
        fn(*args)
    except Refus as e:
        return render_admin(request, user, tab, str(e), status=409)
    return RedirectResponse(TABS[tab], 303)


@app.get("/admin", response_class=HTMLResponse)
def admin_campaign(request: Request, depuis: int = 0, user=Depends(admin)):
    if not depuis:
        return render_admin(request, user)
    with db.read() as con:
        rows = core.import_rows(con, depuis)
    return render_admin(request, user, draft={"depuis": depuis if rows else 0, "rows": rows or [BLANK]})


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
               audience_id: int = Form(0),
               user=Depends(admin), form=Depends(raw_form)):
    dates = dict(zip(core.DATES, (order_start, order_end, adjust_start, adjust_end,
                                  pay_start, pay_end, pickup)))

    def save():
        shipping = core.parse_shipping(bool(ship_on), ship_amount, ship_mode)
        if cid:
            return core.edit_campaign(cid, name, dates, shipping, audience_id)
        if not rows:
            raise Refus("Ajoute au moins un produit.")
        core.new_campaign(name, dates, shipping, [read_product(r) for r in rows], audience_id)

    rows = [] if cid else product_rows(form)
    try:
        save()
    except Refus as e:
        # On rend la saisie telle quelle : seules les photos choisies sont à remettre.
        draft = {**dates, "name": name, "shipping": bool(ship_on), "ship_amount": ship_amount,
                 "ship_mode": ship_mode, "audience_id": audience_id, "rows": with_photos(rows) or [BLANK]}
        return render_admin(request, user, error=str(e), status=409, draft=draft)
    return RedirectResponse("/admin", 303)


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
    return act(request, user, "campagne", save)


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
    return act(request, user, "campagne", save)


@app.get("/admin/apparence")
def a_look(nom: str = "", user=Depends(admin)):
    emoji, color = look.guess(nom)
    return {"emoji": emoji, "color": color}


@app.post("/admin/produit/{pid}/{action}")
def a_product_action(request: Request, pid: int, action: str, user=Depends(admin)):
    fn = {"deverrouiller": core.unlock, "retirer": core.drop_product}.get(action)
    if not fn:
        return PlainTextResponse("Action inconnue.", 404)
    return act(request, user, "campagne", fn, pid)


@app.post("/admin/paiement")
def a_payment(request: Request, tasks: BackgroundTasks, cid: int = Form(...), uid: int = Form(...),
              method: str = Form(""), user=Depends(admin)):
    r = act(request, user, "campagne", core.set_payment, cid, uid, method)
    if r.status_code == 303 and method:
        tasks.add_task(jobs.deliver, jobs.receipt(cid, uid))
        r.background = tasks
    return r


def render_privacy(request, user, draft=None, **kw):
    return render_admin(request, user, "donnees", months=policy.months(), days=policy.session_days(),
                        who=policy.contact(), text=policy.text() if draft is None else draft, vars=policy.VARS,
                        custom=policy.text() != policy.DEFAULT, policy=policy.blocks(), **kw)


@app.get("/admin/donnees", response_class=HTMLResponse)
def admin_privacy(request: Request, user=Depends(admin)):
    return render_privacy(request, user)


@app.post("/admin/donnees")
def a_privacy(request: Request, contact: str = Form(""), months: int = Form(...), days: int = Form(...),
              user=Depends(admin)):
    try:
        policy.save_settings(contact, months, days)
    except Refus as e:
        return render_privacy(request, user, error=str(e), status=409)
    return RedirectResponse("/admin/donnees", 303)


@app.post("/admin/donnees/texte")
def a_privacy_text(request: Request, text: str = Form(""), action: str = Form(""), user=Depends(admin)):
    try:
        policy.save_text("" if action == "reset" else text)
    except Refus as e:
        return render_privacy(request, user, draft=text, error=str(e), status=409)
    return RedirectResponse("/admin/donnees", 303)


def user_fields(con, uid: int, name: str, phone: str, email: str, by_link: bool = False,
                is_admin: bool = False, phone_ok: bool = False) -> tuple:
    """Vérifie les coordonnées selon les moyens d'envoi autorisés."""
    if not name.strip():
        raise Refus("Il faut un prénom.")
    phone = core.normalize_phone(phone) if phone.strip() else None
    email = mail.valid(email) if email.strip() else ""
    mode = channels.mode()
    if by_link and not phone and not email:
        return name.strip()[:40], None, ""             # entre avec un lien, sans contact
    if mode == "sms" and not phone:
        raise Refus("Il faut un numéro de téléphone.")
    if mode == "email" and not email and (
            is_admin or not phone or not (channels.by_phone() or phone_ok)):
        raise Refus("Il faut une adresse e-mail.")
    if not phone and not email:
        raise Refus("Il faut un numéro ou une adresse e-mail.")
    if phone and con.execute("SELECT 1 FROM users WHERE phone=? AND id<>?", (phone, uid)).fetchone():
        raise Refus("Ce numéro est déjà utilisé.")
    if email and con.execute("SELECT 1 FROM users WHERE email=? AND id<>?", (email, uid)).fetchone():
        raise Refus("Cette adresse e-mail est déjà utilisée.")
    return name.strip()[:40], phone, email


def save_user(name: str, phone: str = "", is_admin: bool = False, email: str = "") -> None:
    with db.write() as con:
        fields = user_fields(con, 0, name, phone, email, is_admin=is_admin)
        con.execute("INSERT INTO users(name,phone,email,is_admin) VALUES(?,?,?,?)", (*fields, int(is_admin)))


def edit_user(uid: int, name: str, phone: str, is_admin: bool, by: int, email: str | None = None) -> None:
    with db.write() as con:
        old = con.execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
        if not old:
            raise Refus("Utilisateur introuvable.")
        # Un champ masqué par le mode d'envoi garde sa valeur.
        mode = channels.mode()
        email = old["email"] if mode == "sms" or email is None else email
        by_link = not old["phone"] and not old["email"] and not is_admin
        name, phone, email = user_fields(con, uid, name, phone, email, by_link, is_admin or uid == by,
                                         phone_ok=not old["email"])
        # On ne peut pas perdre ses propres droits par erreur.
        con.execute("UPDATE users SET name=?, phone=?, email=?, is_admin=? WHERE id=?",
                    (name, phone, email, int(is_admin or uid == by), uid))
        if is_admin and not old["is_admin"]:           # un admin n'entre plus par lien, ni par une session ouverte ainsi
            con.execute("UPDATE users SET key_hash='', link_key='' WHERE id=?", (uid,))
            con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        if (phone, email) != (old["phone"], old["email"]):
            con.execute("UPDATE logins SET used=1 WHERE user_id=?", (uid,))
            # Ajouter un premier contact ne déconnecte pas ; en changer, si.
            if uid != by and any(was and was != now for was, now in
                                 ((old["phone"], phone), (old["email"], email))):
                con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def remove_user(uid: int, by: int) -> None:
    if uid == by:
        raise Refus("Tu ne peux pas te retirer toi-même.")
    privacy.erase(uid)


@app.post("/admin/utilisateur")
def a_user(request: Request, tasks: BackgroundTasks, uid: int = Form(0), name: str = Form(""),
           phone: str = Form(""), email: str = Form(""), is_admin: str = Form(""), welcome: str = Form(""),
           user=Depends(admin)):
    if uid:
        return act(request, user, "utilisateurs", edit_user, uid, name, phone, bool(is_admin), user["id"], email)
    r = act(request, user, "utilisateurs", save_user, name, phone, bool(is_admin), email)
    if r.status_code == 303 and welcome:
        with db.read() as con:
            new = con.execute("SELECT * FROM users ORDER BY id DESC LIMIT 1").fetchone()
        to = channels.auto(new)
        tasks.add_task(jobs.deliver, [(to, texts.build("bienvenue", new["name"], "@" in to))])
        r.background = tasks
    return r


@app.post("/admin/utilisateur/{uid}/lien")
def a_user_link(request: Request, uid: int, new: str = Form(""), user=Depends(admin)):
    try:
        link = invite.personal_link(uid, bool(new))
    except Refus as e:
        return render_admin(request, user, "utilisateurs", str(e), status=409)
    return render_admin(request, user, "utilisateurs", link_for=uid, link=link)


@app.post("/admin/audience")
def a_audience(request: Request, aid: int = Form(0), name: str = Form(""), who: list[int] = Form([]),
               new: str = Form(""), action: str = Form(""), user=Depends(admin)):
    try:
        audience.drop(aid) if action == "drop" else audience.save(aid, name, who, new)
    except Refus as e:
        return render_admin(request, user, "utilisateurs", str(e), status=409,
                            adraft={"id": aid, "name": name, "people": who, "new": new})
    return RedirectResponse("/admin/utilisateurs#audiences", 303)


# --- SMS depuis l'iPhone ------------------------------------------------------

def render_iphone(request, user, status=200, draft=("", ""), **kw):
    kinds = [{"key": k, "title": title, "text": draft[1] if draft[0] == k else iphone.text(k),
              "custom": iphone.text(k) != text} for k, (_, title, text) in iphone.KINDS.items()]
    return render_admin(request, user, "iphone", status=status, kinds=kinds, vars=iphone.VARS,
                        holder=iphone.owner(check=False), api=f"{config.BASE_URL}/api/sms", test=iphone.TEST, **kw)


@app.get("/admin/iphone", response_class=HTMLResponse)
def admin_iphone(request: Request, user=Depends(admin)):
    return render_iphone(request, user)


@app.post("/admin/iphone/cle", response_class=HTMLResponse)
def a_iphone_key(request: Request, action: str = Form(""), user=Depends(admin)):
    if action == "off":
        iphone.drop_key()
        return RedirectResponse("/admin/iphone", 303)
    return render_iphone(request, user, key=iphone.new_key(user["id"]))


@app.post("/admin/iphone/texte")
def a_iphone_text(request: Request, kind: str = Form(""), text: str = Form(""), action: str = Form(""),
                  user=Depends(admin)):
    try:
        iphone.save_text(kind, "" if action == "reset" else text)
    except Refus as e:
        return render_iphone(request, user, 409, (kind, text), error=str(e))
    return RedirectResponse(f"/admin/iphone#{kind}", 303)


@app.post("/admin/iphone/renvoyer")
def a_iphone_again(request: Request, cid: int = Form(...), kind: str = Form(...), user=Depends(admin)):
    return act(request, user, "campagne", iphone.forget, cid, kind)


async def json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except ValueError:
        return {}
    return {k: str(v).strip() for k, v in data.items()} if isinstance(data, dict) else {}


@app.post("/api/sms")
def api_sms(request: Request, body=Depends(json_body)):
    who = iphone.owner(request.headers.get("authorization", "").removeprefix("Bearer ").strip())
    if not who:
        return JSONResponse({"erreur": "Clé refusée."}, 401)
    try:
        if ref := body.get("envoye"):
            iphone.sent(ref)
            return {"ok": True}
        return iphone.ask(who, body.get("campagne", ""), body.get("etape", ""))
    except Refus as e:
        # Réponse lisible par le raccourci, qui affiche « resume » et n'a alors rien à envoyer.
        return {"choix": [str(e)], "resume": str(e), "messages": []}


@app.post("/admin/invitation")
def a_invite(request: Request, action: str = Form(""), user=Depends(admin)):
    return act(request, user, "utilisateurs", invite.disable if action == "off" else invite.renew)


@app.post("/admin/retour/{claim}")
def a_back(request: Request, claim: int, action: str = Form(""), user=Depends(admin)):
    return act(request, user, "utilisateurs", invite.answer, claim, action == "oui")


@app.post("/admin/utilisateur/{uid}/retirer")
def a_user_remove(request: Request, uid: int, user=Depends(admin)):
    return act(request, user, "utilisateurs", remove_user, uid, user["id"])


def render_sms(request, user, draft=("", ""), **kw):
    messages = []
    with db.read() as con:
        auto = {key: jobs.is_auto(con, key) for key in texts.TITLES}
    for key, title in texts.TITLES.items():
        text, preview = texts.current(key), texts.sample(key, user["name"], "@" in channels.contact(user))
        allowed = [(v, h) for v, h in texts.VARS.items()
                   if v in texts.ALLOWED[key] and (v != "lien" or texts.links_allowed())]
        messages.append({"key": key, "title": title, "text": draft[1] if draft[0] == key else text, "preview": preview, "vars": allowed,
                         "parts": sms.parts(preview), "when": texts.WHEN[key], "auto": auto[key], "custom": text != texts.default(key)})
    return render_admin(request, user, "sms", messages=messages, links=texts.links_allowed(),
                        spent=sms.spent(), MODES=channels.MODES,
                        mail_ready=mail.enabled(), **kw)


@app.get("/admin/sms", response_class=HTMLResponse)
def admin_sms(request: Request, user=Depends(admin)):
    return render_sms(request, user)


@app.post("/admin/envoi")
def a_channels(request: Request, mode: str = Form(""), user=Depends(admin)):
    try:
        channels.set_mode(mode)
    except Refus as e:
        return render_sms(request, user, error=str(e), status=409)
    return RedirectResponse("/admin/sms", 303)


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
        to = channels.contact(user)
        tasks.add_task(jobs.deliver, [(to, texts.sample(key, user["name"], "@" in to))])
        return render_sms(request, user, done=f"Enregistré. L'exemple part vers {to}.")
    return RedirectResponse(f"/admin/sms#{key}", 303)


@app.post("/admin/prevenir")
def a_notify(request: Request, tasks: BackgroundTasks, cid: int = Form(...), user=Depends(admin)):
    messages = jobs.phase_messages(cid)
    if not messages:
        return render_admin(request, user, error="Le groupe est déjà prévenu pour cette étape.", status=409)
    tasks.add_task(jobs.deliver, messages)
    sent = sum(1 for to, _ in messages if to)
    done = f"{sent} message{'s' if sent > 1 else ''} en cours d'envoi."
    if sent < len(messages):
        done += " Partage aussi le message dans votre discussion : certains n'ont pas donné de contact."
    return render_admin(request, user, done=done)


@app.get("/sante", response_class=PlainTextResponse)
def health():
    with db.read() as con:
        con.execute("SELECT 1 FROM users LIMIT 1")
    return "ok"
