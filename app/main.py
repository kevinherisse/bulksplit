import asyncio
import hashlib
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import quote

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException

from . import audience, auth, config, core, db, guard, invite, iphone, jobs, look, mail, policy, privacy, setup
from .core import Refus

HERE = Path(__file__).parent
COOKIE = "bulksplit"
CODE = "bulksplit_code"        # appareil qui a demandé un code de connexion
ASK = "bulksplit_retour"      # appareil qui attend la réponse à « C'est moi »


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    if config.ADMIN_EMAIL:
        with db.write() as con:
            u = con.execute("SELECT id FROM users WHERE email=?", (config.ADMIN_EMAIL,)).fetchone()
            if u:
                con.execute("UPDATE users SET is_admin=1, active=1 WHERE id=?", (u["id"],))
            else:
                con.execute("INSERT INTO users(name,email,is_admin) VALUES(?,?,1)",
                            (config.ADMIN_NAME, config.ADMIN_EMAIL))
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


# Dans l'adresse des fichiers statiques : après une mise à jour, le téléphone recharge les nouveaux.
VERSION = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((HERE / "static").iterdir()))).hexdigest()[:10]


def colle(text: str) -> str:
    """Le même texte, avec un espace insécable entre un nombre et son unité : « (300 g) » ne se coupe plus."""
    return re.sub(r"(?<=\d) (?=(?:kg|g|mg|ml|cl|l|€|pièces?|pots?|lots?)\b|€)", core.NB, text or "", flags=re.I)


def nombre(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def euros(cents: int) -> str:
    return f"{nombre(cents)}{core.NB}€"


def jour(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return ""


tpl.env.filters |= {"euros": euros, "nombre": nombre, "colle": colle, "qte": core.amount, "champ": core.field, "jour": jour,
                    "iban": lambda s: " ".join(re.findall(".{1,4}", s.replace(" ", "")))}
tpl.env.globals |= {"VERSION": VERSION, "PHASES": core.PHASES, "titre": core.title, "step_form": core.step_form, "progress": core.progress, "lots": core.lots, "LABELS": core.LABELS, "WINDOWS": core.WINDOWS,
                    "window": core.window, "pay_link": core.pay_link, "pay_filled": core.pay_filled, "closed_reason": core.closed_reason, "config": config,
                    "waiting": invite.waiting}


class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _login(request, exc):
    return RedirectResponse("/connexion", 303)


# Ce qu'on dit quand ça coince : pas de jargon, et toujours une sortie.
ERRORS = {
    400: ("Il manque quelque chose", "Reviens en arrière et recommence."),
    403: ("Action refusée", "Elle ne venait pas de ce site. Rouvre ta commande, puis recommence."),
    404: ("Cette page n'existe pas", "Le lien est peut-être coupé. Rouvre celui que {nom} t'a envoyé, en entier."),
    413: ("Envoi trop lourd", "Ajoute moins de photos à la fois, ou des photos plus légères."),
    500: ("Petite panne", "Ce n'est pas toi. Ce qui était déjà enregistré l'est toujours. Réessaie dans un instant, et préviens {nom} si ça continue.")}


def refuse(scope, code: int) -> Response:
    title, text = ERRORS.get({405: 404, 422: 400}.get(code, code), ERRORS[400 if code < 500 else 500])
    text = text.replace("{nom}", config.ORGANIZER)
    if scope["path"].startswith("/api/"):
        return JSONResponse({"erreur": title}, code)
    try:
        return page(Request(scope), "erreur.html", code, title=title, text=text)
    except Exception:                                 # même la page d'erreur ne s'affiche pas : texte simple
        return PlainTextResponse(f"{title}. {text}", code)


@app.exception_handler(HTTPException)
@app.exception_handler(RequestValidationError)
def _refused(request, exc):
    code = getattr(exc, "status_code", 400)
    return refuse(request.scope, 413 if isinstance(exc.__cause__, guard.TooBig) else code)


app.add_middleware(guard.Guard, refuse=refuse, cookie=COOKIE)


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
    return tpl.TemplateResponse(request, name, {"site_name": core.site_name(), **ctx}, status_code=status)


def order_url(cid: int) -> str:
    return f"/?c={cid}" if cid else "/"


def signed_in(token: str, cid: int = 0):
    return keep_cookie(RedirectResponse(order_url(cid), 303), token)


def keep_cookie(r, token: str):
    r.set_cookie(COOKIE, token, max_age=policy.session_days() * 86400, httponly=True, samesite="lax",
                 secure=config.BASE_URL.startswith("https"))
    return r


# --- Connexion ---------------------------------------------------------------

def setup_page(request, key="", status=200, **ctx):
    return page(request, "installation.html", status, key=key, **ctx)


@app.get("/installation", response_class=HTMLResponse)
def setup_form(request: Request, cle: str = ""):
    if not setup.needed():
        return RedirectResponse("/connexion", 303)
    if cle and not setup.valid(cle):
        return setup_page(request, status=403, error="Ce lien n'est plus valable : il change à chaque démarrage.")
    return setup_page(request, cle)


@app.post("/installation", response_class=HTMLResponse)
def setup_create(request: Request, cle: str = Form(""), name: str = Form(""), email: str = Form("")):
    if not setup.needed():
        return RedirectResponse("/connexion", 303)
    if not setup.valid(cle):
        return setup_page(request, status=403, error="Ce lien n'est plus valable : il change à chaque démarrage.")
    try:
        uid = setup.create_admin(cle, name, email)
    except Refus as e:
        return setup_page(request, cle, 400, error=str(e), first_name=name, email=email)
    return signed_in(auth.open_session(uid))


@app.get("/connexion", response_class=HTMLResponse)
def login_page(request: Request):
    if setup.needed():
        return setup_page(request)
    return page(request, "login.html", step="email")


@app.post("/connexion", response_class=HTMLResponse)
def login_email(request: Request, tasks: BackgroundTasks, email: str = Form(...)):
    try:
        to = mail.valid(email)
    except Refus as e:
        return page(request, "login.html", 400, step="email", error=str(e), email=email)
    device = request.cookies.get(CODE) or secrets.token_urlsafe(24)
    if msg := auth.create_login(to, device):
        tasks.add_task(mail.send, to, msg)
    # Même réponse pour un inconnu : on ne révèle pas qui est inscrit.
    r = page(request, "login.html", step="code", email=to)
    r.set_cookie(CODE, device, max_age=3600, path="/connexion", httponly=True, samesite="lax",
                 secure=config.BASE_URL.startswith("https"))
    return r


@app.post("/connexion/code", response_class=HTMLResponse)
def login_code(request: Request, email: str = Form(...), code: str = Form(...)):
    if token := auth.check_code(email.strip().lower(), code, request.cookies.get(CODE, "")):
        return signed_in(token)
    return page(request, "login.html", 400, step="code", email=email, error="Code incorrect ou expiré. Tu peux aussi ouvrir le lien reçu dans le même e-mail.")


@app.get("/lien/{link}", response_class=HTMLResponse)
def link_page(request: Request, link: str):
    # Un clic reste nécessaire : l'aperçu automatique des SMS ne consomme pas le lien.
    return page(request, "login.html", step="link", link=link)


@app.post("/lien/{link}", response_class=HTMLResponse)
def link_use(request: Request, link: str):
    if token := auth.check_link(link):
        return signed_in(token)
    return page(request, "login.html", 400, step="email", error="Ce lien a expiré. Redemande un code.")


# --- Accès par lien, sans e-mail ni numéro ------------------------------------

@app.get("/rejoindre/{token}", response_class=HTMLResponse)
def join_page(request: Request, token: str):
    c, user = invite.campaign(token), auth.user_for(request.cookies.get(COOKIE))
    if user:
        if not c or invite.knows(c, user["id"]):
            return RedirectResponse(order_url(c["id"] if c else 0), 303)
        return page(request, "rejoindre.html", step="add", user=user, c=c)
    if invite.asking(request.cookies.get(ASK)):
        return RedirectResponse("/retour", 303)
    return page(request, "rejoindre.html", 200 if c else 404, step="join" if c else "dead", c=c)


@app.post("/rejoindre/{token}", response_class=HTMLResponse)
def join(request: Request, token: str, name: str = Form(""), phone: str = Form("")):
    c, user = invite.campaign(token), auth.user_for(request.cookies.get(COOKIE))
    if not c:
        return page(request, "rejoindre.html", 404, step="dead")
    if user:                                              # déjà connu : une campagne de plus
        try:
            if not invite.knows(c, user["id"]):
                invite.enter(token, user["id"])
        except Refus as e:
            return page(request, "rejoindre.html", 409, step="add", user=user, c=c, error=str(e))
        return RedirectResponse(order_url(c["id"]), 303)
    try:
        uid = invite.join(token, name, phone)
    except invite.Taken as e:
        return page(request, "rejoindre.html", 409, step="taken", known=str(e), token=token, phone=phone, c=c)
    except Refus as e:
        return page(request, "rejoindre.html", 409, step="join", error=str(e), first_name=name, phone=phone, c=c)
    return signed_in(auth.open_session(uid), c["id"])


@app.post("/rejoindre/{token}/moi", response_class=HTMLResponse)
def ask_back(request: Request, token: str, name: str = Form("")):
    if auth.user_for(request.cookies.get(COOKIE)):
        return RedirectResponse("/", 303)
    r = RedirectResponse("/retour", 303)
    if invite.asking(request.cookies.get(ASK)):          # double appui : une seule demande
        return r
    if not (c := invite.campaign(token)):
        return page(request, "rejoindre.html", 404, step="dead")
    try:
        secret = invite.ask_back(token, name)
    except Refus as e:
        return page(request, "rejoindre.html", 409, step="join", error=str(e), first_name=name, c=c)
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
        r = signed_in(auth.open_session(uid), claim["campaign_id"])
    else:
        r = page(request, "rejoindre.html", 404, step="refused")
    r.delete_cookie(ASK)
    return r


@app.post("/retour/annuler")
def back_cancel(request: Request):
    claim = invite.asking(request.cookies.get(ASK))
    invite.cancel(request.cookies.get(ASK))
    r = RedirectResponse(claim and invite.url(claim["campaign_id"]) or "/connexion", 303)
    r.delete_cookie(ASK)
    return r


@app.get("/acces/{key}", response_class=HTMLResponse)
def access_page(request: Request, key: str, c: int = 0):
    # Un appui reste nécessaire : l'aperçu d'une messagerie n'ouvre pas de session.
    u, now = invite.owner(key), auth.user_for(request.cookies.get(COOKIE))
    if u and now and u["id"] == now["id"]:               # déjà connecté ici : droit à la commande
        return RedirectResponse(order_url(c), 303)
    return page(request, "rejoindre.html", 200 if u else 404, step="back" if u else "dead", owner=u)


@app.post("/acces/{key}", response_class=HTMLResponse)
def access(request: Request, key: str, c: int = 0):
    if u := invite.owner(key):
        return signed_in(auth.open_session(u["id"]), c)
    return page(request, "rejoindre.html", 404, step="dead")


@app.post("/deconnexion")
def logout(request: Request):
    auth.logout(request.cookies.get(COOKIE))
    r = RedirectResponse("/connexion", 303)
    r.delete_cookie(COOKIE)
    return r


@app.post("/deconnexion/partout")
def logout_everywhere(user=Depends(me)):
    auth.logout_all(user["id"])
    r = RedirectResponse("/connexion", 303)
    r.delete_cookie(COOKIE)
    return r


# --- Mon compte ---------------------------------------------------------------

@app.get("/confidentialite", response_class=HTMLResponse)
def privacy_page(request: Request):
    return page(request, "confidentialite.html", user=auth.user_for(request.cookies.get(COOKIE)), nav="",
                policy=policy.blocks())


def render_me(request, user, error="", status=200, link=""):
    return page(request, "moi.html", status, user=user, error=error, nav="compte", link=link)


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
        return render_me(request, user, link=invite.personal_link(user["id"], bool(new), keep=request.cookies.get(COOKIE, "")))
    except Refus as e:
        return render_me(request, user, str(e), 409)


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

def render_board(request, user, name="board.html", status=200, error="", cid=0, notice=""):
    """La commande `cid`. Sans numéro : la seule qui concerne la personne, ou la liste s'il y en a plusieurs."""
    core.sync()
    with db.read() as con:
        rows = core.visible(con, user["id"])
        c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone() if cid else None
        if c and not core.concerned(con, c["audience_id"], c["id"], user["id"]):
            c = None
        if not c and not cid and (len(rows) == 1 or name == "_live.html"):
            c = next(iter(rows), None)
        if not c and rows and name == "board.html":
            return page(request, "commandes.html", status, user=user, error=error, nav="commandes",
                        orders=[core.board(con, user["id"], x) for x in rows])
        data = core.board(con, user["id"], c) if c else core.EMPTY
    return page(request, name, status, user=user, error=error, notice=notice, nav="commandes",
                several=any(x["id"] != c["id"] for x in rows) if c else False, **data)


@app.get("/", response_class=HTMLResponse)
def home(request: Request, c: int = 0, user=Depends(me)):
    r, token = render_board(request, user, cid=c), request.cookies.get(COOKIE)
    return keep_cookie(r, token) if auth.renew(token) else r


@app.get("/vue", response_class=HTMLResponse)
def live(request: Request, c: int = 0, user=Depends(me)):
    return render_board(request, user, "_live.html", cid=c)


@app.post("/ajuster", response_class=HTMLResponse)
def adjust(request: Request, product: int = Form(...), delta: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    core.sync()
    cid = core.of_product(product)
    try:
        core.change_qty(user["id"], product, delta)
    except Refus as e:
        return render_board(request, user, name, 409, str(e), cid)
    return render_board(request, user, name, cid=cid)


@app.post("/quantite", response_class=HTMLResponse)
def typed(request: Request, product: int = Form(...), qty: str = Form(""), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    core.sync()
    cid = core.of_product(product)
    try:
        notice = core.set_qty(user["id"], product, qty)
    except Refus as e:
        return render_board(request, user, name, 409, str(e), cid)
    return render_board(request, user, name, cid=cid, notice=notice)


def uploaded(file: UploadFile | None) -> bytes | None:
    raw = file.file.read(look.MAX_UPLOAD + 1) if file else b""
    if not raw:
        return None
    try:
        return look.shrink(raw)
    except look.BadLook as e:
        raise Refus(str(e)) from None


def picture_response(data: bytes) -> Response:
    # L'adresse contient l'empreinte de l'image : elle change quand l'image change.
    return Response(data, media_type="image/webp",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.post("/annuler", response_class=HTMLResponse)
def cancel(request: Request, product: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    cid = core.of_product(product)
    try:
        core.undo(user["id"], product)
    except Refus as e:
        return render_board(request, user, name, 409, str(e), cid)
    return render_board(request, user, name, cid=cid)


@app.post("/paye", response_class=HTMLResponse)
def paid(request: Request, cid: int = Form(...), paid: int = Form(...), user=Depends(me)):
    name = "_live.html" if request.headers.get("x-live") else "board.html"
    try:
        core.announce(user["id"], cid, bool(paid))
    except Refus as e:
        return render_board(request, user, name, 409, str(e), cid)
    return render_board(request, user, name, cid=cid)


@app.get("/photo/{pid}")
def photo_file(pid: int, user=Depends(me)):
    with db.read() as con:
        row = con.execute("SELECT data, c.id, audience_id FROM photos ph JOIN products p ON p.id=ph.product_id"
                          " JOIN campaigns c ON c.id=p.campaign_id WHERE product_id=?", (pid,)).fetchone()
        if row and not core.concerned(con, row["audience_id"], row["id"], user["id"]):
            row = None
    if not row:
        return PlainTextResponse("Pas de photo.", 404)
    return picture_response(row["data"])


# --- Administration ----------------------------------------------------------

NAV = {"utilisateurs": "utilisateurs", "donnees": "utilisateurs", "iphone": "sms"}      # sinon : « Gérer »


def admin_url(cid: int = 0, part: str = "", anchor: str = "", done: bool = False) -> str:
    """Page d'une campagne, sur la partie qu'on vient de modifier."""
    q = [f"c={cid}"] * bool(cid) + [f"ouvert={part}"] * bool(part) + ["fait=1"] * done
    return "/admin" + ("?" + "&".join(q) if q else "") + (f"#{anchor}" if anchor else "")


def render_admin(request, user, tab="campagne", error="", status=200, cid=0, **extra):
    """`cid` : la campagne affichée, pour les pages « campagne », « retrait » et « envoyer »."""
    core.sync()
    done = "C'est enregistré." if request.query_params.get("fait") and not error else ""
    extra.setdefault("part", request.query_params.get("ouvert", ""))
    with db.read() as con:
        c = con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone() if cid else None
        if cid and not c:
            tab, error = "campagnes", error or "Cette campagne n'existe plus."
        data = core.board(con, user["id"], c) if c else core.EMPTY
        users = con.execute("SELECT * FROM users WHERE active=1 ORDER BY name").fetchall()
        extra["audiences"] = audience.all_of(con)
        if tab == "nouvelle":
            extra["sources"] = core.sources(con)
        if tab == "campagnes":
            now = {x["id"] for x in core.running(con)}
            boards = [core.board(con, user["id"], x) for x in con.execute("SELECT * FROM campaigns ORDER BY id DESC").fetchall()]
            extra["current"] = [b for b in boards if b["c"]["id"] in now]
            extra["past"] = [b for b in boards if b["c"]["id"] not in now]
    if tab == "campagne":
        extra["ready"] = user["id"] in iphone.holders()
        extra["phone"] = iphone.status(user["id"], cid)
        extra.update(invite_url=invite.url(cid), share=invite.share_text(c))
    return page(request, f"admin_{tab}.html", status, user=user, users=users, nav=NAV.get(tab, "gerer"),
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
        r = {k: str(form.get(f"p{i}_{k}", "")).strip() for k in ("name", "unit", "emoji", "color", "src", "no_photo",
                                                                "part_n", "part_u", "weight", "note")}
        r["formats"] = [(str(a), str(b)) for a, b in zip(form.getlist(f"p{i}_size"), form.getlist(f"p{i}_price"))]
        r["file"] = form.get(f"p{i}_photo")
        if r["name"] or any(a.strip() or b.strip() for a, b in r["formats"]):
            rows.append({**r, "i": int(i), "src": int(r["src"]) if re.fullmatch(r"\d{1,9}", r["src"]) else ""})
    return rows


def read_product(r: dict) -> dict:
    """Vérifie une ligne ; le message d'erreur dit de quel produit il s'agit."""
    try:
        sizes = core.parse_formats(*zip(*r["formats"])) if r["formats"] else {}
        step = core.parse_step(r["unit"], r["part_n"], r["part_u"], r["weight"])
        core._product_fields(r["name"], r["unit"], sizes, step)
        image = uploaded(r["file"]) if hasattr(r["file"], "file") else None
    except Refus as e:
        raise Refus(f"{r['name'] or 'Produit sans nom'} : {e}") from None
    return {"name": r["name"], "unit": r["unit"], **dict(zip(("step", "base", "sub"), step)), "sizes": sizes, "emoji": r["emoji"], "color": r["color"], "note": r["note"],
            "photo": image or (b"" if r["no_photo"] else None), "src": r["src"]}


def with_photos(rows: list[dict]) -> list[dict]:
    with db.read() as con:
        return [{**r, "photo": bool(r["src"] and con.execute("SELECT 1 FROM photos WHERE product_id=?",
                                                              (r["src"],)).fetchone())} for r in rows]


def act(request, user, tab, fn, *args, cid=0, part="", anchor="", done=False):
    try:
        fn(*args)
    except Refus as e:
        return render_admin(request, user, tab, str(e), status=409, cid=cid, part=part)
    return RedirectResponse(admin_url(cid, part, anchor, done) if tab == "campagne" else f"/admin/{tab}?fait=1", 303)


@app.get("/admin", response_class=HTMLResponse)
def admin_campaign(request: Request, c: int = 0, user=Depends(admin)):
    """Une campagne. Sans numéro : la seule à suivre, sinon la liste, sinon la création de la première."""
    if not c:
        with db.read() as con:
            now, some = core.running(con), core.latest(con)
        if not some:
            return RedirectResponse("/admin/nouvelle", 303)
        if len(now) != 1:
            return render_admin(request, user, "campagnes")
        c = now[0]["id"]
    return render_admin(request, user, cid=c)


@app.get("/admin/campagnes", response_class=HTMLResponse)
def admin_campaigns(request: Request, user=Depends(admin)):
    return render_admin(request, user, "campagnes")


@app.get("/admin/nouvelle", response_class=HTMLResponse)
def admin_new(request: Request, depuis: int = 0, user=Depends(admin)):
    with db.read() as con:
        rows = core.import_rows(con, depuis) if depuis else []
        # Le lieu de retrait change rarement : on propose celui de la campagne reprise, sinon de la dernière.
        near = con.execute("SELECT place FROM campaigns ORDER BY id=? DESC, id DESC LIMIT 1", (depuis,)).fetchone()
    return render_admin(request, user, "nouvelle", draft={"depuis": depuis if rows else 0, "place": near["place"] if near else "", "rows": rows or [BLANK]})


@app.post("/admin/supprimer")
def a_campaign_delete(request: Request, cid: int = Form(...), user=Depends(admin)):
    try:
        core.delete_campaign(cid)
    except Refus as e:
        return render_admin(request, user, error=str(e), status=409, cid=cid, part="reglages")
    return RedirectResponse("/admin/campagnes", 303)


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
               pickup: str = Form(""), place: str = Form(""),
               ship_on: str = Form(""), ship_amount: str = Form(""), ship_mode: str = Form("egal"),
               audience_id: int = Form(0),
               user=Depends(admin), form=Depends(raw_form)):
    dates = dict(zip(core.DATES, (order_start, order_end, adjust_start, adjust_end,
                                  pay_start, pay_end, pickup)))

    def save():
        shipping = core.parse_shipping(bool(ship_on), ship_amount, ship_mode)
        if cid:
            return core.edit_campaign(cid, name, dates, shipping, audience_id, place)
        if not rows:
            raise Refus("Ajoute au moins un produit.")
        return core.new_campaign(name, dates, shipping, [read_product(r) for r in rows], audience_id, place)

    rows = [] if cid else product_rows(form)
    try:
        new = save()
    except Refus as e:
        if cid:
            return render_admin(request, user, error=str(e), status=409, cid=cid, part="reglages")
        # On rend la saisie telle quelle : seules les photos choisies sont à remettre.
        draft = {**dates, "name": name, "place": place, "shipping": bool(ship_on), "ship_amount": ship_amount,
                 "ship_mode": ship_mode, "audience_id": audience_id, "rows": with_photos(rows) or [BLANK]}
        return render_admin(request, user, "nouvelle", str(e), status=409, draft=draft)
    return RedirectResponse(admin_url(cid or new, done=bool(cid)), 303)


@app.get("/admin/retrait", response_class=HTMLResponse)
def admin_pickup(request: Request, c: int = 0, user=Depends(admin)):
    with db.read() as con:
        ready = [x["id"] for x in con.execute("SELECT id FROM campaigns WHERE phase='commandee' ORDER BY id DESC")]
    c = c or next(iter(ready), 0)
    if c not in ready:
        return RedirectResponse(admin_url(c), 303)
    return render_admin(request, user, "retrait", cid=c)


@app.post("/admin/retrait")
def a_deliver(request: Request, uid: int = Form(...), pid: int = Form(...), done: int = Form(...),
              user=Depends(admin)):
    try:
        core.deliver(uid, pid, bool(done))
    except Refus as e:
        return render_admin(request, user, error=str(e), status=409, cid=core.of_product(pid))
    return RedirectResponse(f"/admin/retrait?c={core.of_product(pid)}#p{uid}", 303)


@app.post("/admin/phase")
def a_phase(request: Request, cid: int = Form(...), frm: str = Form(...), step: int = Form(...),
            user=Depends(admin)):
    return act(request, user, "campagne", core.move_phase, cid, frm, step, cid=cid)


@app.post("/admin/produit")
def a_product(request: Request, cid: int = Form(...), pid: int = Form(0), name: str = Form(""),
              unit: str = Form("kg"), size: list[str] = Form([]), price: list[str] = Form([]),
              emoji: str = Form(""), color: str = Form(""), photo: UploadFile | None = File(None),
              no_photo: str = Form(""), part_u: str = Form(""), weight: str = Form(""), form=Depends(raw_form), user=Depends(admin)):
    # Lus à part : un champ vidé n'est pas un champ absent (page ouverte avant une mise à jour).
    part_n, note = form.get("part_n"), form.get("note")

    def save():
        step = None if part_n is None else core.parse_step(unit, part_n, part_u, weight)
        sizes = core.parse_formats(size, price)
        image = uploaded(photo) or (b"" if no_photo else None)
        if pid:
            core.edit_product(pid, name, unit, sizes, emoji, color, image, step, note)
        else:
            core.add_product(cid, name, unit, sizes, emoji or None, color, image, step or core.WHOLE, note or "")
    return act(request, user, "campagne", save, cid=cid, part="produits", anchor=f"p{pid}" if pid else "produits", done=True)


@app.get("/admin/apparence")
def a_look(nom: str = "", user=Depends(admin)):
    emoji, color = look.guess(nom)
    return {"emoji": emoji, "color": color}


@app.post("/admin/produit/{pid}/{action}")
def a_product_action(request: Request, pid: int, action: str, user=Depends(admin)):
    fn = {"deverrouiller": core.unlock, "retirer": core.drop_product}.get(action)
    if not fn:
        return PlainTextResponse("Action inconnue.", 404)
    return act(request, user, "campagne", fn, pid, cid=core.of_product(pid), part="produits", anchor="produits")


@app.post("/admin/paiement")
def a_payment(request: Request, cid: int = Form(...), uid: int = Form(...), method: str = Form(""),
              user=Depends(admin)):
    return act(request, user, "campagne", core.set_payment, cid, uid, method, cid=cid, anchor="paiements")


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
    return RedirectResponse("/admin/donnees?fait=1", 303)


@app.post("/admin/donnees/texte")
def a_privacy_text(request: Request, text: str = Form(""), action: str = Form(""), user=Depends(admin)):
    try:
        policy.save_text("" if action == "reset" else text)
    except Refus as e:
        return render_privacy(request, user, draft=text, error=str(e), status=409)
    return RedirectResponse("/admin/donnees?fait=1", 303)


def user_fields(con, uid: int, name: str, phone: str, email: str, is_admin: bool) -> tuple:
    """Prénom, numéro facultatif, et e-mail pour les admins seulement : c'est là qu'arrive leur code."""
    if not name.strip():
        raise Refus("Il faut un prénom.")
    phone = core.normalize_phone(phone) if phone.strip() else None
    if is_admin and not email.strip():
        raise Refus("Il faut une adresse e-mail pour gérer le site : le code de connexion y arrive.")
    email = mail.valid(email) if is_admin else ""
    if phone and con.execute("SELECT 1 FROM users WHERE phone=? AND id<>?", (phone, uid)).fetchone():
        raise Refus("Ce numéro est déjà utilisé.")
    if email and con.execute("SELECT 1 FROM users WHERE email=? AND id<>?", (email, uid)).fetchone():
        raise Refus("Cette adresse e-mail est déjà utilisée.")
    return name.strip()[:40], phone, email


def save_user(name: str, phone: str = "", is_admin: bool = False, email: str = "") -> None:
    with db.write() as con:
        con.execute("INSERT INTO users(name,phone,email,is_admin) VALUES(?,?,?,?)",
                    (*user_fields(con, 0, name, phone, email, is_admin), int(is_admin)))


def edit_user(uid: int, name: str, phone: str, is_admin: bool, by: int, email: str = "") -> None:
    is_admin = is_admin or uid == by                   # on ne peut pas perdre ses propres droits par erreur
    with db.write() as con:
        old = con.execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
        if not old:
            raise Refus("Utilisateur introuvable.")
        name, phone, email = user_fields(con, uid, name, phone, email, is_admin)
        con.execute("UPDATE users SET name=?, phone=?, email=?, is_admin=? WHERE id=?",
                    (name, phone, email, int(is_admin), uid))
        if is_admin and not old["is_admin"]:           # un admin n'entre plus par lien
            con.execute("UPDATE users SET key_hash='', link_key='' WHERE id=?", (uid,))
        if not is_admin:
            con.execute("DELETE FROM phone_keys WHERE user_id=?", (uid,))
        if email != old["email"]:                      # droits ou adresse changés : on se reconnecte
            con.execute("UPDATE logins SET used=1 WHERE user_id=?", (uid,))
            if uid != by:
                con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def remove_user(uid: int, by: int) -> None:
    if uid == by:
        raise Refus("Tu ne peux pas te retirer toi-même.")
    privacy.erase(uid)


@app.post("/admin/utilisateur")
def a_user(request: Request, uid: int = Form(0), name: str = Form(""), phone: str = Form(""),
           email: str = Form(""), is_admin: str = Form(""), user=Depends(admin)):
    if uid:
        return act(request, user, "utilisateurs", edit_user, uid, name, phone, bool(is_admin), user["id"], email)
    return act(request, user, "utilisateurs", save_user, name, phone, bool(is_admin), email)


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
    return RedirectResponse("/admin/utilisateurs?fait=1#audiences", 303)


# --- SMS depuis l'iPhone ------------------------------------------------------

def render_iphone(request, user, status=200, draft=("", ""), **kw):
    kinds = [{"key": k, "title": title, "text": draft[1] if draft[0] == k else iphone.text(k),
              "custom": iphone.text(k) != text} for k, (_, title, text) in iphone.KINDS.items()]
    return render_admin(request, user, "iphone", status=status, kinds=kinds, vars=iphone.VARS,
                        holders=iphone.holders(), api=f"{config.BASE_URL}/api/sms", test=iphone.TEST, **kw)


@app.get("/admin/iphone", response_class=HTMLResponse)
def admin_iphone(request: Request, user=Depends(admin)):
    return render_iphone(request, user)


@app.post("/admin/iphone/cle", response_class=HTMLResponse)
def a_iphone_key(request: Request, action: str = Form(""), user=Depends(admin)):
    if action == "off":
        iphone.drop_key(user["id"])
        return RedirectResponse("/admin/iphone", 303)
    return render_iphone(request, user, key=iphone.new_key(user["id"]))


@app.get("/admin/iphone/raccourci")
def iphone_file(user=Depends(admin)):
    """Raccourci signé sur un Mac, sans clé dedans : l'iPhone la demande à l'installation."""
    return FileResponse(HERE / "raccourci" / "bulksplit.shortcut", media_type="application/octet-stream",
                        filename="Bulksplit.shortcut")


def sms_link(request: Request, number: str, text: str) -> str:
    apple = re.search(r"iPhone|iPad|Macintosh", request.headers.get("user-agent", ""))
    return f"sms:{number}{'&' if apple else '?'}body={quote(text, safe='')}"


@app.get("/admin/envoyer", response_class=HTMLResponse)
def admin_send(request: Request, kind: str = "", c: int = 0, user=Depends(admin)):
    messages = [{**m, "href": sms_link(request, m["numero"], m["texte"])} for m in iphone.one_by_one(user, kind, c)]
    return render_admin(request, user, "envoyer", cid=c, messages=messages, title=iphone.KINDS.get(kind, ("", "SMS"))[1])


@app.post("/admin/envoye")
def a_sent(ref: str = Form(""), annuler: str = Form(""), user=Depends(admin)):
    try:
        iphone.unsent(ref) if annuler else iphone.sent(ref)
    except Refus as e:
        return JSONResponse({"erreur": str(e)}, 409)
    return {"ok": True}


@app.post("/admin/iphone/texte")
def a_iphone_text(request: Request, kind: str = Form(""), text: str = Form(""), action: str = Form(""),
                  user=Depends(admin)):
    try:
        iphone.save_text(kind, "" if action == "reset" else text)
    except Refus as e:
        return render_iphone(request, user, 409, (kind, text), error=str(e))
    return RedirectResponse(f"/admin/iphone?fait=1#{kind}", 303)


@app.post("/admin/iphone/renvoyer")
def a_iphone_again(request: Request, cid: int = Form(...), kind: str = Form(...), user=Depends(admin)):
    return act(request, user, "campagne", iphone.forget, cid, kind, cid=cid, anchor="iphone")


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
def a_invite(cid: int = Form(...), action: str = Form(""), user=Depends(admin)):
    invite.disable(cid) if action == "off" else invite.renew(cid)
    return RedirectResponse(admin_url(cid, "lien", "lien"), 303)


@app.post("/admin/retour/{claim}")
def a_back(request: Request, claim: int, action: str = Form(""), user=Depends(admin)):
    return act(request, user, "utilisateurs", invite.answer, claim, action == "oui")


@app.post("/admin/utilisateur/{uid}/retirer")
def a_user_remove(request: Request, uid: int, user=Depends(admin)):
    return act(request, user, "utilisateurs", remove_user, uid, user["id"])


@app.get("/sante", response_class=PlainTextResponse)
def health():
    with db.read() as con:
        con.execute("SELECT 1 FROM users LIMIT 1")
    return "ok"
