import asyncio
import io
import re
import smtplib
import socket
import time
from datetime import datetime
import threading

import pytest
from fastapi import testclient
from PIL import Image

from app import audience, auth, config, core, db, guard, invite, iphone, jobs, look, mail, main, policy, porte, privacy

DEVICE = "appareil-de-test"


def plain(text: str) -> str:
    return text.replace("&nbsp;", " ").replace("\u00a0", " ")


class TestClient(testclient.TestClient):
    """Lit les espaces insécables comme des espaces simples. `test_numbers_stay_with_their_unit` les vérifie, eux."""
    __test__ = False

    def send(self, *args, **kw):
        r = super().send(*args, **kw)
        if "text/html" in r.headers.get("content-type", ""):
            r.raw_text, r._text = r.text, plain(r.text)
        return r


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(config, "ADMIN_EMAIL", "chef@exemple.fr")
    monkeypatch.setattr(config, "SITE_NAME", "")
    monkeypatch.setattr(config, "PAY_URL", "")
    monkeypatch.setattr(config, "MAIL_MODE", "console")
    db.init()
    for i in range(1, 31):
        main.save_user(f"Ami{i}", f"06000001{i:02d}")
    core.new_campaign("Test")
    core.add_product(1, "Oranges", "kg", {9: 2500})


def q(sql, *a):
    with db.read() as con:
        return con.execute(sql, a).fetchone()[0]


def admin_session():
    """Session de l'admin créé par ADMIN_EMAIL au démarrage."""
    return auth.open_session(q("SELECT id FROM users WHERE is_admin=1"))


def code_of(email="chef@exemple.fr"):
    return re.search(r"\b\d{6}\b", auth.create_login(email, DEVICE)).group()


def reuse(cid):
    """Produits d'une ancienne campagne, comme après « Importer » puis « Créer »."""
    with db.read() as con:
        return [{**p, "sizes": dict(p["formats"]), "photo": None} for p in core.import_rows(con, cid)]


def take(uid, n):
    for _ in range(n):
        core.change_qty(uid, 1, 1)


def together(jobs):
    """Lance tous les appels au même instant et renvoie les erreurs."""
    gate, errors = threading.Barrier(len(jobs)), []

    def run(fn, args):
        gate.wait()
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=run, args=j) for j in jobs]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not any(t.is_alive() for t in ts), "blocage"
    return errors


def test_thirty_people_one_place_left(base):
    take(1, 8)
    core.move_phase(1, "ouverte", 1)
    errors = together([(core.change_qty, (u, 1, 1)) for u in range(1, 31)])
    assert len(errors) == 29 and all(isinstance(e, core.Refus) for e in errors)
    assert q("SELECT SUM(qty) FROM orders") == 9
    assert q("SELECT locked FROM products") == 1


def test_mixed_up_and_down_never_loses_a_click(base):
    for u in range(1, 21):
        take(u, 1)
    take(1, 1)  # 21 kg
    before = 21
    core.move_phase(1, "ouverte", 1)
    jobs = [(core.change_qty, (u, 1, 1 if u % 2 else -1)) for u in range(1, 21)]
    errors = together(jobs)
    assert all(isinstance(e, core.Refus) for e in errors)
    total, locked = q("SELECT SUM(qty) FROM orders"), q("SELECT locked FROM products")
    assert locked == (total % 9 == 0)
    assert abs(total - before) <= 20 - len(errors)


def test_open_phase_keeps_every_click(base):
    assert together([(core.change_qty, (u, 1, 1)) for u in range(1, 31)]) == []
    assert q("SELECT SUM(qty) FROM orders") == 30 and q("SELECT locked FROM products") == 0


def test_locks_going_down_and_unlock(base):
    take(1, 10)
    core.move_phase(1, "ouverte", 1)
    core.change_qty(1, 1, -1)
    with pytest.raises(core.Refus):
        core.change_qty(1, 1, -1)
    core.unlock(1)
    core.change_qty(1, 1, -1)
    assert q("SELECT qty FROM orders") == 8


def test_phase_rules(base):
    with pytest.raises(core.Refus):
        core.move_phase(1, "ouverte", 1)          # personne n'a commandé
    take(1, 8)
    core.move_phase(1, "ouverte", 1)
    with pytest.raises(core.Refus, match="incomplets"):
        core.move_phase(1, "ajustement", 1)
    take(2, 1)
    core.move_phase(1, "ajustement", 1)
    with pytest.raises(core.Refus):
        core.change_qty(1, 1, 1)
    with pytest.raises(core.Refus, match="manquants"):
        core.move_phase(1, "paiement", 1)
    core.set_payment(1, 1, "cash")
    with pytest.raises(core.Refus):
        core.move_phase(1, "paiement", -1)
    core.set_payment(1, 2, "virement")
    core.move_phase(1, "paiement", 1)
    core.new_campaign("Suivante", products=reuse(1))
    assert q("SELECT COUNT(*) FROM products p JOIN formats f ON f.product_id=p.id WHERE campaign_id=2 AND price=2500") == 1


def test_split_is_exact():
    for total in (2500, 1, 999, 0):
        for qtys in ([1, 1, 1], [2, 7], [4, 4, 1], [9]):
            assert sum(core.split_cents(total, qtys)) == total


def test_phone_and_price():
    assert core.normalize_phone("06 12 34 56 78") == "+33612345678"
    assert core.normalize_phone("0032470123456") == "+32470123456"
    assert core.parse_price("24,5") == 2450 and core.parse_price("7") == 700
    for bad in ("12", "abc", "0612"):
        with pytest.raises(core.Refus):
            core.normalize_phone(bad)


def test_login_flow_and_admin_guard(base, monkeypatch):
    sent = []
    monkeypatch.setattr(mail, "send", lambda to, m: sent.append((to, m)))
    main.save_user("Zoé", "0611223344")
    with TestClient(main.app) as web:
        assert "Je gère le site" in web.get("/").text
        assert web.post("/connexion", data={"email": "0600000101"}).status_code == 400
        a = web.post("/connexion", data={"email": "inconnu@exemple.fr"})
        assert not sent and a.status_code == 200                              # inconnu : aucun e-mail
        b = web.post("/connexion", data={"email": " Chef@Exemple.fr "})
        assert a.text.replace("inconnu@", "chef@") == b.text                  # et rien ne le révèle
        assert sent[0][0] == "chef@exemple.fr" and "/lien/" in sent[0][1] and "«\u00a0Test\u00a0»" in sent[0][1]
        code = re.search(r"\b\d{6}\b", sent[0][1]).group()
        assert "Gérer" in web.post("/connexion/code", data={"email": "Chef@exemple.fr", "code": code}).text
        web.cookies.set(main.COOKIE, auth.open_session(1))                    # simple membre
        assert all(web.get(t, follow_redirects=False).status_code == 303 for t in ("/admin", "/admin/campagnes", "/admin/nouvelle", "/admin/utilisateurs", "/admin/iphone", "/admin/donnees", "/admin/retrait"))
        assert web.post("/ajuster", data={"product": 1, "delta": 1}).status_code == 200
        assert web.post("/ajuster", data={"product": 1, "delta": 5}).status_code == 409
        assert web.post("/ajuster", data={"product": 1, "delta": 1},
                        headers={"origin": "https://mechant.example"}).status_code == 403
        assert q("SELECT qty FROM orders") == 1


def test_code_attempts_and_link(base):
    main.save_user("Chef", "", True, "chef@exemple.fr")
    main.save_user("Bis", "", True, "bis@exemple.fr")
    p, code = "chef@exemple.fr", code_of()
    assert auth.create_login(p, DEVICE) is None                    # trop tôt pour un second code
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert auth.check_code(p, wrong, DEVICE) is None
    assert auth.check_code(p, code, DEVICE) is None                # bloqué après 5 essais
    p, code = "bis@exemple.fr", code_of("bis@exemple.fr")
    assert auth.check_code(p, code, DEVICE) and auth.check_code(p, code, DEVICE) is None
    with db.write() as con:
        con.execute("DELETE FROM logins")
    link = re.search(r"/lien/(\S+)", auth.create_login(p, DEVICE))[1]
    token = auth.check_link(link)
    assert auth.user_for(token)["name"] == "Bis" and auth.check_link(link) is None
    main.remove_user(auth.user_for(token)["id"], 999)
    assert auth.user_for(token) is None


def test_admin_pages_every_phase(base):
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        web.post("/admin/produit", data={"cid": 1, "name": "Citrons", "size": 2, "price": "6,20"})
        take(1, 9)
        for frm in ("ouverte", "ajustement", "paiement"):
            if frm == "paiement":
                refused = web.post("/admin/phase", data={"cid": 1, "frm": frm, "step": 1, "force": "1"})
                assert refused.status_code == 409 and "Il manque Ami1" in refused.text
                core.set_payment(1, 1, "cash")
                assert "Tout le monde a payé" in web.get("/admin").text
            r = web.post("/admin/phase", data={"cid": 1, "frm": frm, "step": 1})
            assert r.status_code == 200, r.text
            assert web.get("/").status_code == 200
        assert "Liste pour le jour du retrait" in r.text
        for tab in ("/admin", "/admin/campagnes", "/admin/nouvelle", "/admin/utilisateurs", "/admin/iphone", "/admin/donnees", "/admin/retrait"):
            assert web.get(tab).status_code == 200
        for gone in ("/admin/prevenir", "/admin/envoi", "/admin/sms", "/moi/email", "/moi/sms"):
            assert web.post(gone).status_code == 404
        assert web.get("/sante").text == "ok"


def test_edit_campaign_and_products(base):
    core.edit_campaign(1, "Février", {"order_end": "2099-02-01", "adjust_start": "2099-02-02"})
    for bad in ({"order_end": "2027-02-10", "adjust_start": "2027-02-10"},
                {"order_start": "2027-02-10", "order_end": "2027-02-05"}, {"pickup": "demain"},
                {"pay_start": "2027-02-10", "pickup": "2027-02-01"}):
        with pytest.raises(core.Refus):
            core.edit_campaign(1, "Février", bad)
    core.edit_product(1, "Oranges", "kg", {10: 2600})
    take(1, 10)
    core.move_phase(1, "ouverte", 1)
    core.edit_product(1, "Oranges", "kg", {10: 2700})
    with pytest.raises(core.Refus, match="tailles"):
        core.edit_product(1, "Oranges", "kg", {9: 2700})
    core.move_phase(1, "ajustement", 1)
    with pytest.raises(core.Refus, match="prix"):
        core.edit_product(1, "Oranges", "kg", {10: 1})
    with db.read() as con:
        assert core.shares(con, 1)[0]["total"] == 2700


def test_dates_drive_the_phases(base, monkeypatch):
    now = {"d": "2027-01-01"}
    monkeypatch.setattr(core, "today", lambda: now["d"])
    core.edit_campaign(1, "Janvier", {
        "order_start": "2027-01-02", "order_end": "2027-01-05", "adjust_start": "2027-01-06",
        "adjust_end": "2027-01-08", "pay_start": "2027-01-10", "pay_end": "2027-01-12"})

    def phase_on(day):
        now["d"] = day
        core.sync()
        return q("SELECT phase FROM campaigns")

    with pytest.raises(core.Refus, match="ouvre le 02/01/2027"):
        take(1, 1)
    assert phase_on("2027-01-05") == "ouverte"
    take(1, 8)                                             # dernier jour inclus
    assert phase_on("2027-01-06") == "ajustement"
    with pytest.raises(core.Refus, match="Repousse"):
        core.move_phase(1, "ajustement", -1)
    assert phase_on("2027-01-10") == "ajustement"          # caisse incomplète : on attend
    with pytest.raises(core.Refus, match="terminé"):
        take(2, 1)
    now["d"] = "2027-01-08"
    take(2, 1)
    assert phase_on("2027-01-10") == "paiement"
    assert phase_on("2027-01-20") == "paiement"            # commander reste une décision


def test_edit_users(base):
    with pytest.raises(core.Refus, match="déjà"):
        main.save_user("Autre", "0600000101")
    main.save_user("Sans numéro")
    main.save_user("Léa", "0611223344", email="lea@exemple.fr")
    assert q("SELECT email FROM users WHERE name='Léa'") == ""                # l'e-mail, pour les admins seulement
    token, link = auth.open_session(1), invite.personal_link(1)
    main.edit_user(1, "Alice", "0611111111", False, by=2)
    assert q("SELECT phone FROM users WHERE id=1") == "+33611111111"
    assert auth.user_for(token) and invite.personal_link(1) == link           # changer de numéro ne déconnecte pas
    with pytest.raises(core.Refus, match="e-mail"):
        main.edit_user(1, "Alice", "", True, by=2)
    main.edit_user(1, "Alice", "", True, by=2, email="Alice@exemple.fr")
    assert q("SELECT email FROM users WHERE id=1") == "alice@exemple.fr"
    assert auth.user_for(token) is None and invite.owner(link.split("/")[-1]) is None   # devenue admin
    main.edit_user(1, "Alice", "0611111111", False, by=1, email="alice@exemple.fr")
    assert q("SELECT is_admin FROM users WHERE id=1") == 1                    # on garde ses propres droits
    with pytest.raises(core.Refus, match="déjà utilisé"):
        main.edit_user(1, "Alice", "0600000102", True, by=2, email="alice@exemple.fr")
    token = auth.open_session(1)
    main.edit_user(1, "Alice", "", False, by=2, email="alice@exemple.fr")
    assert q("SELECT email FROM users WHERE id=1") == "" and auth.user_for(token) is None


def test_background_tasks(base, monkeypatch):
    core.edit_campaign(1, "T", {"adjust_start": "2027-01-05"})
    take(1, 1)
    monkeypatch.setattr(core, "today", lambda: "2027-01-04")
    jobs.tick()
    assert q("SELECT phase FROM campaigns") == "ouverte"
    monkeypatch.setattr(core, "today", lambda: "2027-01-05")
    done = []
    monkeypatch.setattr(privacy, "purge", lambda: done.append(1))
    jobs.tick()
    jobs.tick()
    assert q("SELECT phase FROM campaigns") == "ajustement" and done == [1]   # ménage une fois par jour


def test_cheapest_crates():
    citrons = {2: 700, 6: 1500, 9: 2000}
    f = core.fill(citrons, 11)
    assert f["ok"] and f["crates"] == [(9, 1), (2, 1)] and f["cost"] == 2700
    f = core.fill(citrons, 12)
    assert f["crates"] == [(6, 2)] and f["cost"] == 3000
    f = core.fill({6: 1500, 10: 2200}, 8)
    assert not f["ok"] and f["missing"] == 2 and f["excess"] == 2
    assert core.fill({9: 2500}, 0)["cost"] == 0


def test_several_formats(base):
    core.add_product(1, "Citrons", "kg", {2: 700, 6: 1500, 9: 2000})
    for _ in range(7):
        core.change_qty(1, 2, 1)
    core.move_phase(1, "ouverte", 1)
    core.change_qty(2, 2, 1)                               # 8 = 6 + 2 : commandable, donc complet tout de suite
    assert q("SELECT locked FROM products WHERE id=2") == 1
    core.unlock(2)
    core.change_qty(2, 2, 1)                               # rouvert, on va jusqu'au lot suivant
    assert q("SELECT locked FROM products WHERE id=2") == 1 and q("SELECT SUM(qty) FROM orders") == 9
    core.unlock(2)
    core.change_qty(2, 2, -1)
    core.move_phase(1, "ajustement", 1)
    with db.read() as con:
        assert sum(s["total"] for s in core.shares(con, 1)) == 2200


def test_format_form():
    assert core.parse_formats(["2", "", "9"], ["7", "", "20,50"]) == {2: 700, 9: 2050}
    for sizes, prices in ((["2", "2"], ["1", "2"]), (["2,5"], ["3"]), (["2"], [""])):
        with pytest.raises(core.Refus):
            core.parse_formats(sizes, prices)


def test_participants_do_not_see_each_other(base):
    take(1, 3)
    take(2, 2)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(3))
        for phase in ("ouverte", "ajustement"):
            for url in ("/", "/vue"):
                html = web.get(url).text
                assert "5/9 kg" in html and "Ami1" not in html and "Ami2" not in html
            if phase == "ouverte":
                core.move_phase(1, "ouverte", 1)


def test_site_name_from_environment(base, monkeypatch):
    monkeypatch.setattr(config, "SITE_NAME", "Les fruits du quartier")
    main.save_user("Chef", "", True, "chef@exemple.fr")
    assert "Les fruits du quartier" in auth.create_login("chef@exemple.fr", DEVICE)
    with TestClient(main.app) as web:
        assert "<title>Les fruits du quartier</title>" in web.get("/connexion").text
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "<title>Les fruits du quartier</title>" in html
        assert "<h1>Commande « Test »</h1>" in html


def test_guess_look():
    assert look.guess("Citrons verts") == ("🍋‍🟩", "#7cb342")
    assert look.guess("Citrons") == ("🍋", "#f4cf2b")
    assert look.guess("Pêches jaunes")[0] == "🍑" and look.guess("Truc") == look.DEFAULT
    for emoji, color in (("<b>", "#ffffff"), ("🍊", "red"), ("🍊", "#fff;x"), ("abc🍊", "#ffffff")):
        with pytest.raises(look.BadLook):
            look.check(emoji, color)


def test_photo_and_color(base):
    raw = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "SECRET"
    Image.new("RGB", (900, 600), "red").save(raw, "JPEG", exif=exif)
    form = {"cid": 1, "pid": 1, "name": "Oranges", "size": "9", "price": "25", "emoji": "🍊", "color": "#123456"}
    with TestClient(main.app) as web:
        assert "Connexion" in web.get("/photo/1").text                    # réservé aux inscrits
        web.cookies.set(main.COOKIE, admin_session())
        assert "🍊" in web.post("/admin/produit", data=form).text
        assert "--fruit:#123456" in web.get("/").text
        assert web.get("/admin/apparence?nom=Avocats").json()["emoji"] == "🥑"
        bad = web.post("/admin/produit", data=form, files={"photo": ("x.jpg", b"pas une image")})
        assert bad.status_code == 409 and "illisible" in bad.text
        web.post("/admin/produit", data=form, files={"photo": ("x.jpg", raw.getvalue())})
        r = web.get("/photo/1")
        assert r.headers["content-type"] == "image/webp" and b"SECRET" not in r.content
        assert Image.open(io.BytesIO(r.content)).size == (320, 320)
        web.post("/admin/produit", data=form)                             # sans nouvelle photo : gardée
        assert web.get("/photo/1").status_code == 200
        take(1, 9)
        for frm in ("ouverte", "ajustement", "paiement"):
            if frm == "paiement":
                core.set_payment(1, 1, "cash")
            core.move_phase(1, frm, 1)
        core.new_campaign("Suivante", products=reuse(1))
        assert web.get("/photo/2").content == r.content                   # reprise
        web.post("/admin/produit", data={**form, "cid": 2, "pid": 2, "no_photo": "1"})
        assert web.get("/photo/2").status_code == 404
        core.drop_product(2)


def test_picture():
    assert core.picture(9, 17, 6) == {"size": 9, "full": 1, "rest": 8, "rest_mine": 6}
    assert core.picture(9, 18, 12) == {"size": 9, "full": 2, "rest": 0, "rest_mine": 0}
    assert core.picture(9, 13, 11)["rest_mine"] == 4
    assert core.picture(9, 0, 0)["full"] == 0


def test_lots_wording_and_piles(base):
    take(1, 23)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "<b>×2</b>" in html and html.count('class="me"') == 5 and "Lot de 9 kg" in html
        assert "aisse" not in html
    f = lambda sizes, step, unit="kg": plain(core.lots({"formats": [(k, 1) for k in sizes], "unit": unit, **dict(zip(("step", "base", "sub"), step))}))
    assert f([2, 6, 9], (500, 1000, "g")) == "Lots de 2, 6 ou 9 kg" and f([1], (450, 900, "g"), "lot") == "Lot de 900 g"
    assert f([1, 4], (250, 500, "g"), "paquet") == "Lots de 500 g ou 2 kg" and f([1, 4], core.WHOLE, "paquet") == "Lots de 1 ou 4 paquet"


def test_pay_button_and_announcement(base, monkeypatch):
    monkeypatch.setattr(config, "ORGANIZER", "Kévin")
    monkeypatch.setattr(config, "PAY_URL", "https://pay.example/kevin")
    take(1, 9)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        assert web.post("/paye", data={"cid": 1, "paid": 1}).status_code == 409   # trop tôt
        core.move_phase(1, "ouverte", 1)
        core.move_phase(1, "ajustement", 1)
        html = web.get("/").text
        assert 'href="https://pay.example/kevin"' in html and "Avancer 25,00 € à Kévin" in html
        assert "l&#39;avance à Kévin pour" in html and "saisis" in html
        monkeypatch.setattr(config, "PAY_URL", "https://paypal.me/kevin/{montant}EUR")
        html = web.get("/").text
        assert 'href="https://paypal.me/kevin/25.00EUR"' in html and "saisis" not in html
        monkeypatch.setattr(config, "PAY_URL", "https://pay.example/l?t=k&a={centimes}&d={reference}")
        html = web.get("/").text
        assert "https://pay.example/l?t=k&amp;a=2500&amp;d=" in html and "saisis" not in html
        monkeypatch.setattr(config, "PAY_NOTE", "Choisis le virement | Valide")
        html = web.get("/").text
        assert "<li>Choisis le virement</li><li>Valide</li>" in html
        assert html.index("Valide</li>") < html.index("https://pay.example")
        for cents in (99, 100_001):
            assert core.pay_link(cents, "A B") == "https://pay.example/l?t=k&d=A%20B" and not core.pay_filled(cents)
        assert "Avance annoncée" in web.post("/paye", data={"cid": 1, "paid": 1}).text
        with pytest.raises(core.Refus, match="manquants"):                        # annoncé n'est pas reçu
            core.move_phase(1, "paiement", 1)
        with pytest.raises(core.Refus, match="annoncés"):
            core.move_phase(1, "paiement", -1)
        core.set_payment(1, 1, "virement")
        assert "Avance reçue" in web.get("/").text
        assert web.post("/paye", data={"cid": 1, "paid": 0}).status_code == 409
        core.set_payment(1, 1, "")
        assert "j'ai avancé" in web.get("/").text


def test_displayed_price_is_a_ceiling(base):
    core.add_product(1, "Citrons", "kg", {2: 900, 6: 2300, 9: 2800})
    core.add_product(1, "Olives", "paquet", {1: 800, 4: 1800})
    core.add_product(1, "Pots", "pot", {1: 700})
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "4,50 € / kg</strong> <span>au maximum" in html and "Lots de 2, 6 ou 9 kg" in html
        assert "8,00 € / paquet</strong> <span>au maximum" in html and "7,00 € / pot</strong></p>" in html
        assert "2,78 € / kg</strong></p>" in html and "Lot de 9 kg" in html
        # Les caisses à remplir ensemble d'abord, ce qui se prend à l'unité ensuite, sans dessin de caisse.
        crates, singles = html.split("À l&#39;unité</h2>")
        assert "À partager</h2>" in crates and "Citrons" in crates and "Olives" not in crates
        assert "Olives" in singles and "Pots" in singles and 'class="crate"' not in singles
        assert re.search(r'aria-label="Retirer 1 pot de Pots" disabled', singles) and "Ajouter 1 pot" in singles   # rien à retirer à zéro
    for sizes in ({2: 900, 6: 2300, 9: 2800}, {1: 800, 4: 1800}, {5: 1800, 10: 3200}, {9: 2400}, {2: 1800, 6: 5200, 10: 7800}):
        for total in range(1, 80):
            assert core.fill(sizes, total)["cost"] <= core.unit_price(sizes) * total
    assert core.fill({2: 900, 6: 2300, 9: 2800}, 8)["cost"] == 3200                 # 2 + 6 kg
    assert core.fill({2: 900, 6: 2300, 9: 2800}, 9)["cost"] == 2800                 # une seule grande caisse


def test_transfer_details(base, monkeypatch):
    monkeypatch.setattr(config, "IBAN", "FR14 2004 1010 0505 0001 3M02 606")
    monkeypatch.setattr(config, "IBAN_HOLDER", "Zoé Exemple")
    take(1, 9)
    core.move_phase(1, "ouverte", 1)
    core.move_phase(1, "ajustement", 1)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert 'data-copy="FR1420041010050500013M02606"' in html and "Zoé Exemple" in html
        assert "BIC" not in html and "Wero" not in html
        monkeypatch.setattr(config, "BIC", "TESTFRPPXXX")
        monkeypatch.setattr(config, "WERO_PHONE", "0600000000")
        html = web.get("/").text
        assert 'data-copy="TESTFRPPXXX"' in html and "Virement, Wero ou espèces" in html


def test_undo_only_by_author_and_in_time(base, monkeypatch):
    take(1, 8)
    core.move_phase(1, "ouverte", 1)
    core.change_qty(2, 1, 1)
    with pytest.raises(core.Refus):
        core.undo(1, 1)                                    # quelqu'un d'autre a complété
    core.undo(2, 1)
    assert q("SELECT SUM(qty) FROM orders") == 8 and q("SELECT locked FROM products") == 0
    with pytest.raises(core.Refus):
        core.undo(2, 1)                                    # une seule fois
    core.change_qty(2, 1, 1)
    now = core.time.time()
    monkeypatch.setattr(core.time, "time", lambda: now + 60)
    with pytest.raises(core.Refus, match="Trop tard"):
        core.undo(2, 1)


def test_shipping(base):
    take(1, 6)
    take(2, 3)
    core.edit_campaign(1, "T", {}, (1001, "egal"))
    with db.read() as con:
        assert [s["shipping"] for s in core.shares(con, 1)] == [501, 500]
        assert sum(s["total"] for s in core.shares(con, 1)) == 2500 + 1001
    core.edit_campaign(1, "T", {}, (900, "montant"))
    with db.read() as con:
        assert [s["shipping"] for s in core.shares(con, 1)] == [600, 300]
    core.move_phase(1, "ouverte", 1)
    core.move_phase(1, "ajustement", 1)
    core.edit_campaign(1, "Autre nom", {}, (900, "montant"))
    with pytest.raises(core.Refus, match="frais"):
        core.edit_campaign(1, "T", {}, (0, "egal"))
    assert core.parse_shipping(False, "12", "egal") == (0, "egal")
    with pytest.raises(core.Refus):
        core.parse_shipping(True, "", "egal")


def test_todo_total_and_pickup(base):
    take(1, 8)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        uid = q("SELECT id FROM users WHERE is_admin=1")
        core.move_phase(1, "ouverte", 1)
        assert "Un lot à compléter" in web.get("/").text and "0,00 €</strong></a>" in web.get("/").text
        html = web.post("/ajuster", data={"product": 1, "delta": 1}).text
        assert "Tout tombe juste" in html and "1 lot complet !</span>" in html and "totalbar" in html
        assert "Un lot à compléter" in web.post("/annuler", data={"product": 1}).text
        core.change_qty(uid, 1, 1)
        web.post("/admin/commande", data={"cid": 1, "name": "T", "ship_on": "1", "ship_amount": "10"})
        assert "Frais de port" in web.get("/").text
        core.move_phase(1, "ajustement", 1)
        assert web.post("/admin/retrait", data={"uid": 1, "pid": 1, "done": 1}).status_code == 409
        core.set_payment(1, 1, "cash")
        core.set_payment(1, uid, "cash")
        core.move_phase(1, "paiement", 1)
        assert "0 personne" in web.get("/admin/retrait").text
        assert "1 personne servie sur 2" in web.post("/admin/retrait", data={"uid": 1, "pid": 1, "done": 1}).text
        assert "0 personne" in web.post("/admin/retrait", data={"uid": 1, "pid": 1, "done": 0}).text


def test_my_data_and_erasure(base):
    take(1, 9)
    with TestClient(main.app) as web:
        assert "CNIL" in web.get("/confidentialite").text
        web.cookies.set(main.COOKIE, auth.open_session(1))
        data = web.get("/moi/donnees").json()
        assert data["telephone"] == "+33600000101" and data["commandes"][0]["produits"][0]["quantite"] == 9
        assert web.post("/moi/effacer").status_code == 409                 # commande en cours
        core.move_phase(1, "ouverte", 1)
        core.move_phase(1, "ajustement", 1)
        core.set_payment(1, 1, "cash")
        core.move_phase(1, "paiement", 1)
        assert "produits à récupérer" in web.post("/moi/effacer").text
        core.deliver(1, 1, True)
        web.post("/moi/effacer")
        assert auth.user_for(web.cookies.get(main.COOKIE)) is None
    with db.read() as con:
        dump = " ".join(str(tuple(r)) for t in ("users", "sessions", "logins", "claims")
                        for r in con.execute(f"SELECT * FROM {t}"))
        assert "+33600000101" not in dump and "Ami1'" not in dump
        assert core.shares(con, 1)[0]["total"] == 2500                     # totaux intacts
    main.save_user("Revenu", "0600000101")
    assert q("SELECT name FROM users WHERE phone='+33600000101'") == "Revenu"


def test_purge_old_campaigns(base):
    take(1, 9)
    core.move_phase(1, "ouverte", 1)
    core.move_phase(1, "ajustement", 1)
    core.set_payment(1, 1, "cash")
    core.move_phase(1, "paiement", 1)
    with db.write() as con:
        con.execute("UPDATE campaigns SET phase_at=0")
    privacy.purge()
    assert q("SELECT COUNT(*) FROM campaigns") == 1                        # la dernière reste
    core.new_campaign("Suivante", products=reuse(1))
    privacy.purge()
    assert q("SELECT COUNT(*) FROM campaigns") == 1 and q("SELECT COUNT(*) FROM orders") == 0
    assert q("SELECT COUNT(*) FROM products") == 1 and q("SELECT COUNT(*) FROM payments") == 0


def test_policy_is_editable_and_applied(base):
    with TestClient(main.app) as web:
        assert web.get("/admin/donnees").url.path == "/connexion"
        web.cookies.set(main.COOKIE, admin_session())
        assert "90 jours (30 jours pour les organisateurs)" in web.get("/confidentialite").text
        web.post("/admin/donnees", data={"contact": "", "months": 6, "days": 7})
        assert "7 jours (7 jours pour les organisateurs)" in web.get("/confidentialite").text
        web.cookies.set(main.COOKIE, admin_session())
        web.post("/admin/donnees", data={"contact": "rgpd@exemple.fr", "months": 6, "days": 30})
        html = web.get("/confidentialite").text
        assert "rgpd@exemple.fr" in html and "6 mois" in html and "30 jours" in html and "{" not in html
        assert q("SELECT MAX(expires_at) FROM sessions") <= core.time.time() + 30 * 86400 + 5
        for bad in ({"months": 0, "days": 30}, {"months": 6, "days": 999}):
            assert web.post("/admin/donnees", data=bad).status_code == 409
        r = web.post("/admin/donnees/texte", data={"text": "Mon brouillon {inconnu}"})
        assert r.status_code == 409 and "Mon brouillon" in r.text
        web.post("/admin/donnees/texte", data={"text": "# Titre\n- un\n- deux\n<script>x</script> gardé {mois}"})
        html = web.get("/confidentialite").text
        assert "<h2>Titre</h2><ul><li>un</li><li>deux</li></ul>" in html
        assert "&lt;script&gt;" in html and "gardé 6 mois" in html
        web.post("/admin/donnees/texte", data={"action": "reset"})
        assert policy.text() == policy.DEFAULT
    take(1, 9)
    core.move_phase(1, "ouverte", 1)
    core.move_phase(1, "ajustement", 1)
    core.set_payment(1, 1, "cash")
    core.move_phase(1, "paiement", 1)
    with db.write() as con:
        con.execute("UPDATE campaigns SET phase_at=?", (core.time.time() - 200 * 86400,))
    core.new_campaign("Suivante", products=reuse(1))
    privacy.purge()                                                        # 200 jours > 6 mois
    assert q("SELECT COUNT(*) FROM campaigns") == 1


def test_source_link_on_public_page(base):
    with TestClient(main.app) as web:
        assert f'href="{config.SOURCE_URL}"' in web.get("/connexion").text


def fresh(tmp_path, monkeypatch, mail_mode):
    for k, v in {"DB_PATH": str(tmp_path / "s.db"), "ADMIN_EMAIL": "", "MAIL_MODE": mail_mode}.items():
        monkeypatch.setattr(config, k, v)


def test_first_start_creates_admin(tmp_path, monkeypatch, caplog):
    fresh(tmp_path, monkeypatch, "console")
    mails = []
    monkeypatch.setattr(mail, "send", lambda to, m: mails.append((to, m)))
    with TestClient(main.app) as web:
        key = re.search(r"/installation\?cle=(\S+)", caplog.text).group(1)
        assert "en cours d'installation" in web.get("/").text and key not in web.get("/").text
        assert web.get("/installation?cle=faux").status_code == 403
        me = {"name": "Kévin", "email": "Kevin@Exemple.fr"}
        assert web.post("/installation", data=me).status_code == 403
        assert web.post("/installation", data={**me, "cle": "é"}).status_code == 403
        assert q("SELECT COUNT(*) FROM users") == 0
        form = web.get(f"/installation?cle={key}").text
        assert "Ton adresse e-mail" in form and "téléphone" not in form
        r = web.post("/installation", data={"name": "Kévin", "email": "raté", "cle": key})
        assert r.status_code == 400 and "Kévin" in r.text                  # la saisie est gardée
        assert "Rien en cours" in web.post("/installation", data={**me, "cle": key}).text
        assert web.get("/admin").status_code == 200                        # connecté, et admin
        r = web.post("/installation", data={"name": "Eve", "email": "eve@exemple.fr", "cle": key})
        assert q("SELECT COUNT(*) FROM users") == 1                        # lien à usage unique
        web.post("/deconnexion")
        web.post("/connexion", data={"email": "kevin@exemple.fr"})
        code = re.search(r"\d{6}", mails[0][1]).group()
        assert "Rien en cours" in web.post("/connexion/code", data={"email": "kevin@exemple.fr", "code": code}).text
    caplog.clear()
    with TestClient(main.app):
        assert "/installation" not in caplog.text


def test_admin_from_environment_skips_setup(base, caplog):
    with TestClient(main.app) as web:
        assert "/installation" not in caplog.text
        assert "Connexion" in web.get("/installation").text


def test_new_campaign_with_products(base):
    raw = io.BytesIO()
    Image.new("RGB", (400, 400), "red").save(raw, "PNG")
    core.edit_product(1, "Oranges", "kg", {9: 2500}, "🍊", "#123456", look.shrink(raw.getvalue()))
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        assert "Nouvelle campagne" not in web.get("/admin").text and "Oranges" in web.get("/admin").text
        with db.write() as con:
            con.execute("UPDATE campaigns SET phase='commandee'")
        html = web.get("/admin/nouvelle").text
        assert "Test (1 produit)" in html and 'value="Oranges"' not in html       # rien sans demander
        html = web.get("/admin/nouvelle?depuis=1").text
        assert 'value="Oranges"' in html and 'value="25,00"' in html and "/photo/1" in html
        assert web.get("/admin/nouvelle?depuis=99").status_code == 200
        form = {"name": "Mars", "order_start": "2099-03-01", "row": ["0", "7", "8"],
                "p0_src": "1", "p0_name": "Oranges sanguines", "p0_unit": "kg", "p0_emoji": "🍊", "p0_color": "#123456",
                "p0_size": ["9", "18"], "p0_price": ["27,50", "50"],
                "p7_name": "Citrons", "p7_unit": "kg", "p7_size": "2", "p7_price": "cher",
                "p8_name": "", "p8_unit": "kg", "p8_size": "", "p8_price": ""}
        bad = web.post("/admin/commande", data=form)
        assert bad.status_code == 409 and "Citrons : Ce prix" in bad.text
        for kept in ("Mars", "2099-03-01", "Oranges sanguines", "27,50", "cher", "/photo/1"):
            assert kept in bad.text                                               # la saisie est gardée
        assert q("SELECT COUNT(*) FROM campaigns") == 1                           # tout ou rien
        assert web.post("/admin/commande", data={**form, "p7_price": "6,20"}).status_code == 200
        assert q("SELECT COUNT(*) FROM products WHERE campaign_id=2") == 2        # ligne vide ignorée
        assert q("SELECT price FROM formats WHERE product_id=2 AND size=9") == 2750
        assert q("SELECT price FROM formats WHERE product_id=1") == 2500          # l'ancienne ne bouge pas
        assert q("SELECT data FROM photos WHERE product_id=1") == q("SELECT data FROM photos WHERE product_id=2")
        assert "Citrons" in web.get("/admin").text and web.get("/admin/produits").status_code == 404


def test_join_with_only_a_first_name(base, monkeypatch):
    invite._recent.clear()
    with TestClient(main.app) as boss, TestClient(main.app) as web, TestClient(main.app) as other:
        boss.cookies.set(main.COOKIE, admin_session())
        assert web.get("/rejoindre/").status_code == 404 and web.get("/rejoindre/x").status_code == 404
        assert "Créer le lien</button>" in boss.get("/admin").text and "Lien de groupe" not in boss.get("/admin/utilisateurs").text
        boss.post("/admin/invitation", data={"cid": 1, "action": "new"})
        assert "Partager l'invitation" in boss.get("/admin").text
        path = "/rejoindre/" + invite.token(1)
        assert path in boss.get("/admin").text
        assert "Ton prénom" in web.get(path).text and web.post(path, data={"name": " 12 "}).status_code == 409
        assert "Oranges" in web.post(path, data={"name": "Zoé"}).text
        uid = q("SELECT id FROM users WHERE name='Zoé'")
        assert web.post("/ajuster", data={"product": 1, "delta": 1}).status_code == 200
        assert web.get("/admin", follow_redirects=False).status_code == 303   # simple membre
        assert "Oranges" in web.get(path).text                                # déjà connecté : pas de doublon
        for name in ("Zoé", " zoe ", "ZOÉ"):                                  # pas d'usurpation
            assert "Il y a déjà" in other.post(path, data={"name": name}).text
        assert "pas de numéro" in boss.get("/admin/utilisateurs").text
        assert "tu ne pourras pas revenir" in web.get("/moi").text               # avant de quitter sans lien
        # Lien personnel : montré une fois, réutilisable, remplaçable.
        first = re.search(r"/acces/[\w-]{20,}", web.post("/moi/lien").text).group()
        assert first not in web.get("/moi").text
        assert q("SELECT COUNT(*) FROM users WHERE key_hash=?", first.split("/")[-1]) == 0
        assert "Zoé" in other.get(first).text and "Connexion" in other.get("/").text   # l'aperçu n'ouvre rien
        assert "1 kg" in other.post(first).text
        assert first in boss.post(f"/admin/utilisateur/{uid}/lien").text          # toujours le même
        again = re.search(r"/acces/[\w-]{20,}", boss.post(f"/admin/utilisateur/{uid}/lien", data={"new": 1}).text).group()
        other.post("/deconnexion")
        assert other.post(first).status_code == 404 and other.post(again).status_code == 200
        # Renommer sans contact est possible ; devenir admin demande un contact et coupe le lien.
        assert boss.post("/admin/utilisateur", data={"uid": uid, "name": "Zoé B"}).status_code == 200
        assert q("SELECT name FROM users WHERE id=?", uid) == "Zoé B"
        assert boss.post("/admin/utilisateur", data={"uid": uid, "name": "Zoé B", "is_admin": "1"}).status_code == 409
        boss.post("/admin/utilisateur", data={"uid": uid, "name": "Zoé B", "is_admin": "1", "email": "zoe@exemple.fr"})
        assert other.post(again).status_code == 404 and "Connexion" in web.get("/").text
        boss.post("/admin/invitation", data={"cid": 1, "action": "new"})
        assert other.get(path).status_code == 404                             # ancien lien coupé
        boss.post("/admin/invitation", data={"cid": 1, "action": "off"})
        assert invite.url(1) == ""


def test_join_limits(base, monkeypatch):
    invite._recent.clear()
    invite.renew(1)
    t = invite.token(1)
    monkeypatch.setattr(invite, "MAX_PER_HOUR", 2)
    a = invite.join(t, "Anna")
    invite.join(t, "Boris")
    with pytest.raises(core.Refus, match="heure"):
        invite.join(t, "Chloé")
    invite._recent.clear()
    with pytest.raises(core.Refus, match="admin"):
        main.save_user("Chef", "0611111111", True, "c@exemple.fr")
        invite.personal_link(q("SELECT id FROM users WHERE name='Chef'"))
    link = invite.personal_link(a)
    privacy.erase(a)
    assert invite.owner(link.split("/")[-1]) is None
    with db.write() as con:
        con.execute("UPDATE campaigns SET phase='paiement'")
    with pytest.raises(core.Refus, match="bouclée"):
        invite.join(t, "Dora")


def test_its_me(base, monkeypatch):
    invite._recent.clear()
    invite.renew(1)
    path, uid = "/rejoindre/" + invite.token(1), invite.join(invite.token(1), "Zoé")
    take(uid, 2)
    with db.write() as con:                                   # même commande bouclée, on peut revenir
        con.execute("UPDATE campaigns SET phase='paiement'")
    with TestClient(main.app) as boss, TestClient(main.app) as web, TestClient(main.app) as thief:
        boss.cookies.set(main.COOKIE, admin_session())
        assert "C'est moi" in web.post(path, data={"name": "zoe"}).text
        assert "Envoie ce code" in web.post(path + "/moi", data={"name": "Zoé"}).text
        web.post(path + "/moi", data={"name": "Zoé"})
        thief.post(path + "/moi", data={"name": "Zoé"})
        mine, other = invite.waiting()                        # double appui : une seule demande
        assert mine["code"] in web.get(path).text and other["code"] not in web.get("/retour").text
        assert web.get("/", follow_redirects=False).status_code == 303                 # rien d'ouvert
        text = boss.get("/admin/utilisateurs").text
        assert mine["code"] in text and other["code"] in text
        # Un membre ne peut pas accepter sa propre demande.
        web.post(f"/admin/retour/{mine['id']}", data={"action": "oui"})
        assert len(invite.waiting()) == 2
        boss.post(f"/admin/retour/{mine['id']}", data={"action": "oui"})
        assert "Envoie ce code" in thief.get("/retour").text                           # l'autre attend toujours
        secret = web.cookies[main.ASK]
        assert "2 kg" in web.get("/retour").text
        assert invite.come_back(secret) is None                                        # une seule fois
        boss.post(f"/admin/retour/{other['id']}", data={"action": "non"})
        assert thief.get("/retour").status_code == 404 and "Connexion" in thief.get("/").text
        assert boss.post(f"/admin/retour/{other['id']}", data={"action": "oui"}).status_code == 409
        assert q("SELECT COUNT(*) FROM users WHERE name LIKE 'Zo%'") == 1
        # Annuler, puis lien du groupe remplacé.
        thief.post(path + "/moi", data={"name": "Zoé"})
        thief.post("/retour/annuler")
        assert invite.waiting() == []
        invite.renew(1)
        assert thief.post(path + "/moi", data={"name": "Zoé"}).status_code == 404


def test_its_me_limits(base, monkeypatch):
    invite._recent.clear()
    invite.renew(1)
    t = invite.token(1)
    uid = invite.join(t, "Zoé")
    main.save_user("Chef", "0611111111", True, "c@exemple.fr")
    with pytest.raises(core.Refus) as e:                      # jamais pour un admin
        invite.join(t, "Chef")
    assert not isinstance(e.value, invite.Taken)
    with pytest.raises(core.Refus):
        invite.ask_back(t, "Chef")
    keys = [invite.ask_back(t, "Zoé") for _ in range(invite.MAX_CLAIMS)]
    with pytest.raises(core.Refus, match="Trop"):
        invite.ask_back(t, "Zoé")
    invite.answer(invite.asking(keys[0])["id"], True)
    with db.write() as con:                                   # devenu admin entre-temps
        con.execute("UPDATE users SET is_admin=1 WHERE id=?", (uid,))
    assert invite.come_back(keys[0]) is None
    with db.write() as con:
        con.execute("UPDATE users SET is_admin=0 WHERE id=?", (uid,))
        con.execute("UPDATE claims SET created_at=created_at-90000")
    assert invite.come_back(keys[0]) is None and invite.asking(keys[1]) is None
    invite.ask_back(t, "Zoé")                                 # les demandes expirées ne comptent plus
    with db.write() as con:
        con.execute("DELETE FROM orders")
    privacy.erase(uid)
    assert q("SELECT COUNT(*) FROM claims") == 0


def test_audience(base):
    invite._recent.clear()
    audience.save(0, "Famille", [1, 2], "Léa 06 11 22 33 44\n\nTom : +33 6 11 22 33 55\nAmi 06 00 00 01 03")
    fam = q("SELECT id FROM audiences")
    lea = q("SELECT id FROM users WHERE name='Léa'")
    with db.read() as con:
        assert sorted(audience.all_of(con)[0]["people"]) == [1, 2, 3, lea, lea + 1]   # numéro connu : pas de doublon
    for bad in ("Léa 0611223399", "Zoé", "Zoé 12", "0611223388"):              # rien n'est créé à moitié
        with pytest.raises(core.Refus):
            audience.save(0, "Autre", [], "Max 0611223377\n" + bad)
    assert q("SELECT COUNT(*) FROM users WHERE name='Max'") == 0 and q("SELECT COUNT(*) FROM audiences") == 1
    with pytest.raises(core.Refus, match="existe déjà"):
        audience.save(0, "famille", [])
    take(5, 1)
    core.edit_campaign(1, "Test", {}, audience=fam)
    with pytest.raises(core.Refus, match="pas ouverte"):
        core.change_qty(6, 1, 1)
    core.change_qty(lea, 1, 1)
    core.change_qty(5, 1, 1)                                                  # a déjà commandé : garde l'accès
    with db.read() as con:
        assert core.board(con, 6)["c"] is None and core.board(con, 5)["c"] and core.board(con, lea)["c"]
    with pytest.raises(core.Refus, match="sert à la campagne « Test »"):
        audience.drop(fam)
    with db.read() as con:
        assert len(core.members(con, core.latest(con))) == 5
    invite.renew(1)
    new = invite.join(invite.token(1), "Zoé")                                  # le lien fait entrer dans l'audience
    core.change_qty(new, 1, 1)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(6))
        assert "Rien en cours" in web.get("/").text
        web.cookies.set(main.COOKIE, auth.open_session(q("SELECT id FROM users WHERE is_admin=1")))
        assert "Famille (6)" in web.get("/admin").text
        r = web.post("/admin/audience", data={"name": "Amis", "who": [1, 2], "new": "Zoé 0600"})
        assert r.status_code == 409 and "Zoé 0600</textarea>" in r.text        # saisie gardée
        assert web.post("/admin/audience", data={"name": "Amis", "who": [1, 2]}).status_code == 200
        web.post("/admin/commande", data={"cid": 1, "name": "Test", "audience_id": 0})
        assert q("SELECT audience_id FROM campaigns") == 0
        web.post("/admin/audience", data={"aid": fam, "action": "drop"})
        assert q("SELECT COUNT(*) FROM audiences") == 1


def test_iphone_shortcut(base, monkeypatch):
    clock = [datetime(2027, 1, 5, 12).timestamp()]
    monkeypatch.setattr("time.time", lambda: clock[0])
    audience.save(0, "Famille", [1, 2])
    core.edit_campaign(1, "Test", {}, audience=1)
    with TestClient(main.app) as boss, TestClient(main.app) as phone:
        boss.cookies.set(main.COOKIE, auth.open_session(q("SELECT id FROM users WHERE is_admin=1")))
        assert phone.post("/api/sms", json={}).status_code == 401              # pas encore de clé
        assert "Écrire à 2 personnes" in boss.get("/admin").text
        main.edit_user(q("SELECT id FROM users WHERE is_admin=1"), "Chef", "0600000000", True, 1, "chef@exemple.fr")
        boss.cookies.set(main.COOKIE, admin_session())
        page = boss.post("/admin/iphone/cle", data={"action": "new"}).text
        bearer = re.search(r"Bearer [\w-]{40,}", page).group()
        assert bearer not in boss.get("/admin/iphone").text and q("SELECT COUNT(*) FROM phone_keys WHERE key_hash=?", bearer[7:]) == 0

        def ask(**body):
            r = phone.post("/api/sms", json=body, headers={"Authorization": bearer})
            assert r.status_code == 200
            return r.json()

        def step(n=0):
            return ask(campagne="Test")["choix"][n]
        assert phone.post("/api/sms", json={}, headers={"Authorization": "Bearer x"}).status_code == 401
        assert phone.get("/admin", follow_redirects=False, headers={"Authorization": bearer}).status_code == 303
        assert ask() == {"choix": ["Test", iphone.TEST]}
        assert step() == "Commandes : c'est ouvert (2 SMS)"
        out = ask(campagne="Test", etape=step())
        assert out["resume"] == "2 SMS pour Test : Ami1, Ami2."
        one, two = out["messages"]
        assert one["numero"] == "+33600000101" and "Salut Ami1" in one["texte"]
        link = re.search(r"/acces/[\w-]+", one["texte"]).group()
        assert "Oranges" in phone.post(link).text                              # arrive sur sa commande
        ask(envoye=one["id"])
        assert [m["id"] for m in ask(campagne="Test", etape=step())["messages"]] == [two["id"]]   # pas de doublon
        ask(envoye=two["id"])
        assert ask(campagne="Test")["choix"] == [iphone.NOTHING]
        assert ask(campagne="Test", etape=iphone.NOTHING)["messages"] == []
        # Relance : le lendemain, à qui n'a rien pris, une fois par jour.
        take(1, 9)
        clock[0] += 86400
        assert step().startswith("Commandes : relancer") and "(1 SMS)" in step()
        ask(envoye=ask(campagne="Test", etape=step())["messages"][0]["id"])
        assert ask(campagne="Test")["choix"] == [iphone.NOTHING]
        core.move_phase(1, "ouverte", 1)
        assert ask(campagne="Test")["choix"] == [iphone.NOTHING]               # caisses déjà pleines
        core.unlock(1)
        take(2, 1)
        same = ask(campagne="Test", etape=step())["messages"][0]["texte"]
        assert link in same                                                    # le même lien à chaque étape
        take(2, 8)
        core.move_phase(1, "ajustement", 1)
        core.announce(2, 1, True)
        pay = ask(campagne="Test", etape=step())["messages"]
        assert len(pay) == 1 and "25,00 €" in pay[0]["texte"]
        assert ask(campagne="Test", etape="Ajustement : compléter les lots (1 SMS)")["messages"] == []
        # Essai, erreurs, clé retirée.
        assert ask(campagne=iphone.TEST, etape="Paiement : relancer")["messages"][0]["numero"] == "+33600000000"
        assert ask(envoye="essai") == {"ok": True} and "messages" in ask(envoye="1-x-1")
        assert "plus proposée" in ask(campagne="Autre")["resume"]
        assert phone.post("/api/sms", content=b"[1", headers={"Authorization": bearer}).json()["choix"][0] == "Test"
        assert "Tout renvoyer" not in boss.get("/admin").text
        ask(envoye=pay[0]["id"])
        assert "Tout renvoyer" in boss.get("/admin").text
        boss.post("/admin/iphone/renvoyer", data={"cid": 1, "kind": "paiement"})
        assert len(ask(campagne="Test", etape=step())["messages"]) == 1
        assert boss.post("/admin/iphone/texte", data={"kind": "rappel", "text": "Coucou"}).status_code == 409
        boss.post("/admin/iphone/texte", data={"kind": "paiement", "text": "Hello {prenom}, {montant} : {lien}"})
        assert ask(campagne="Test", etape=step())["messages"][0]["texte"].startswith("Hello Ami1, 25,00")
        assert "téléphone de" in boss.get("/confidentialite").text
        boss.post("/admin/iphone/cle", data={"action": "off"})
        assert phone.post("/api/sms", json={}, headers={"Authorization": bearer}).status_code == 401


def test_one_key_per_admin_and_install(base):
    main.save_user("Bis", "0611223344", True, "bis@exemple.fr")
    with TestClient(main.app) as web, TestClient(main.app) as other, TestClient(main.app) as member:
        ids = [r for r in (q("SELECT id FROM users WHERE name='Bis'"), q("SELECT id FROM users WHERE email='chef@exemple.fr'"))]
        other.cookies.set(main.COOKIE, auth.open_session(ids[0]))
        web.cookies.set(main.COOKIE, auth.open_session(ids[1]))
        member.cookies.set(main.COOKIE, auth.open_session(1))

        def key(client):
            return re.search(r"Bearer ([\w-]{40,})", client.post("/admin/iphone/cle", data={"action": "new"}).text)[1]
        a, b = key(web), key(other)
        assert iphone.owner(a)["id"] == ids[1] and iphone.owner(b)["name"] == "Bis"           # chacun la sienne
        assert "active aussi pour : Bis" in web.get("/admin/iphone").text
        assert "Installer le raccourci" in web.post("/admin/iphone/cle", data={"action": "new"}).text
        assert iphone.owner(a) is None and iphone.owner(b)                                    # remplacée, sans toucher l'autre
        got = web.get("/admin/iphone/raccourci")
        assert got.content.startswith(b"AEA1") and "attachment" in got.headers["content-disposition"]
        assert member.get("/admin/iphone/raccourci", follow_redirects=False).status_code == 303
        main.edit_user(ids[0], "Bis", "0611223344", False, ids[1])
        main.edit_user(ids[0], "Bis", "0611223344", True, ids[1], "bis@exemple.fr")
        assert iphone.owner(b) is None                                                        # retiré puis remis : nouvelle clé


def test_write_one_by_one(base):
    audience.save(0, "Famille", [1, 2])
    core.edit_campaign(1, "Test", {}, audience=1)
    with TestClient(main.app) as web, TestClient(main.app) as member:
        web.cookies.set(main.COOKIE, admin_session())
        member.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/admin/envoyer?c=1&kind=ouverte", headers={"user-agent": "Android"}).text
        assert "sms:+33600000101?body=Salut%20Ami1" in html and "Ami3" not in html and "%2Facces%2F" in html
        assert "sms:+33600000101&amp;body=" in web.get("/admin/envoyer?c=1&kind=ouverte", headers={"user-agent": "iPhone"}).text
        for other in ("", "paiement", "x"):
            assert "rien à envoyer" in web.get(f"/admin/envoyer?c=1&kind={other}").text
        assert member.get("/admin/envoyer?c=1&kind=ouverte", follow_redirects=False).status_code == 303
        assert member.post("/admin/envoye", data={"ref": "1-ouverte-1"}, follow_redirects=False).status_code == 303
        assert web.post("/admin/envoye", data={"ref": "1-ouverte-1"}).json() == {"ok": True}
        assert "Ami1" not in web.get("/admin/envoyer?c=1&kind=ouverte").text.split("envois")[1]
        web.post("/admin/envoye", data={"ref": "1-ouverte-1", "annuler": "1"})
        assert "Ami1" in web.get("/admin/envoyer?c=1&kind=ouverte").text
        assert web.post("/admin/envoye", data={"ref": "n'importe quoi"}).status_code == 409
        with db.write() as con:
            con.execute("DELETE FROM products")
            con.execute("DELETE FROM campaigns")
        assert "n&#39;existe plus" in web.get("/admin/envoyer?c=1&kind=ouverte").text


def test_returning_member_stays_connected(base):
    token = auth.open_session(1)
    assert not auth.renew(token)                                              # toute récente
    with db.write() as con:
        con.execute("UPDATE sessions SET expires_at=?", (core.time.time() + 86400,))
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, token)
        assert "max-age" in web.get("/").headers["set-cookie"].lower()
    assert q("SELECT expires_at FROM sessions") > core.time.time() + 80 * 86400
    with db.write() as con:
        con.execute("UPDATE sessions SET expires_at=1")
    assert not auth.renew(token) and not auth.renew(None)                     # expirée : ne revit pas


def test_old_database_gets_new_column(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "old.db"))
    con = db.connect()
    con.executescript(db.SCHEMA + "INSERT INTO users(name,phone) VALUES('Ancienne','+33611111111');")
    con.close()
    db.init()
    db.init()
    assert q("SELECT key_hash FROM users") == ""


def test_upgrade_drops_ovh_leftovers(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "old.db"))
    con = db.connect()
    con.executescript(db.SCHEMA + """
        ALTER TABLE users ADD COLUMN channel TEXT NOT NULL DEFAULT 'sms' CHECK(channel IN ('sms','email'));
        CREATE TABLE email_codes(user_id INTEGER); CREATE TABLE sms_log(id INTEGER);
        INSERT INTO settings VALUES('channels','email'),('phone_key','x'),('phone_owner','1');
        INSERT INTO users(name,phone,email,is_admin) VALUES('Chef','+33611111111','chef@exemple.fr',1),
                                                           ('Léa','+33611111112','lea@exemple.fr',0);""")
    con.close()
    db.init()
    db.init()
    with db.read() as con:
        assert [tuple(r) for r in con.execute("SELECT phone, email FROM users ORDER BY id")] == [
            ("+33611111111", "chef@exemple.fr"), ("+33611111112", "")]
        assert not con.execute("SELECT 1 FROM settings").fetchone()
        assert [tuple(r) for r in con.execute("SELECT * FROM phone_keys")] == [(1, "x")]       # le raccourci continue
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name IN ('email_codes','sms_log')").fetchone()


def test_part_in_grams(base):
    lot = {"step": 150, "base": 600, "sub": "g", "unit": "lot"}
    half = {"step": 50, "base": 100, "sub": "", "unit": "paquet"}
    assert [plain(core.amount(n, lot)) for n in (1, 4, 8, 7)] == ["150 g", "600 g", "1,2 kg", "1,05 kg"]
    assert [plain(core.amount(n, half)) for n in (1, 2, 3)] == ["0,5 paquet", "1 paquet", "1,5 paquet"]
    assert plain(core.progress(2, 4, lot)) == "300/600 g" and plain(core.progress(2, 8, lot)) == "300 g/1,2 kg"
    assert core.parse_step("kg", "250", "g", "") == (250, 1000, "g") and core.parse_step("L", "500", "ml", "") == (500, 1000, "ml")
    assert core.parse_step("lot", " 150 ", "g", "600") == (150, 600, "g") and core.parse_step("lot", "", "g", "") == core.WHOLE
    assert core.parse_step("kg", "0,5", "", "") == (50, 100, "")
    for bad in (("lot", "150", "g", ""), ("kg", "0", "g", ""), ("kg", "0", "", ""), ("kg", "abc", "", ""), ("kg", "1,5", "g", ""), ("kg", "5", "x", "")):
        with pytest.raises(core.Refus):
            core.parse_step(*bad)
    with pytest.raises(core.Refus, match="200.g ou 300.g"):
        core.add_product(1, "Passion", "lot", {1: 1300}, step=(250, 600, "g"))
    with pytest.raises(core.Refus, match="trop petite"):
        core.add_product(1, "Kiwis", "kg", {9: 1000}, step=(1, 1000, "g"))
    core.add_product(1, "Passion (lot de 600 g)", "lot", {1: 1300})
    form = {"cid": 1, "pid": 2, "name": "Passion (lot de 600 g)", "unit": "lot", "size": "1", "price": "13"}
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        assert 'value="600"' in web.get("/admin").text                             # poids lu dans le nom
        web.post("/admin/produit", data={**form, "part_n": "150", "part_u": "g", "weight": "600"})
        assert q("SELECT step||'/'||base||sub FROM products WHERE id=2") == "150/600g"
        core.change_qty(1, 2, 1)
        assert "150 g demandés, par 150 g" in web.get("/admin").text
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "Ajouter 150 g de Passion" in html and "150/600 g" in html and "3,25 €" in html
        web.cookies.set(main.COOKIE, admin_session())
        # La part change sans changer ce que chacun a pris, ou elle est refusée.
        assert "ne se compte pas par 100" in web.post("/admin/produit", data={**form, "part_n": "100", "part_u": "g", "weight": "600"}).text
        web.post("/admin/produit", data={**form, "part_n": "50", "part_u": "g", "weight": "600"})
        assert q("SELECT qty FROM orders WHERE product_id=2") == 3
        web.post("/admin/produit", data=form)                                      # page ouverte avant la mise à jour
        assert q("SELECT step FROM products WHERE id=2") == 50
        web.post("/admin/produit", data={**form, "part_n": "0,25", "part_u": ""})
        assert q("SELECT qty FROM orders WHERE product_id=2") == 1 and q("SELECT sub FROM products WHERE id=2") == ""
        web.post("/admin/produit", data={**form, "part_n": "150", "part_u": "g", "weight": "600"})
    core.move_phase(1, "ouverte", 1)
    with pytest.raises(core.Refus, match="pas ne change plus"):
        core.edit_product(2, "Passion", "lot", {1: 1300}, step=core.WHOLE)
    with pytest.raises(core.Refus, match="Passion"):                               # un quart de lot ne se commande pas
        core.move_phase(1, "ajustement", 1)
    for uid in (2, 3, 4):
        core.change_qty(uid, 2, 1)
    core.move_phase(1, "ajustement", 1)
    with db.read() as con:
        b = core.board(con, 1)
        assert [s["total"] for s in b["shares"]] == [325] * 4 and b["products"][1]["crates"] == [(4, 1)]
    assert reuse(1)[1]["sub"] == "g"


def test_step_added_to_an_old_database(base):
    take(1, 5)
    with db.write() as con:
        for col in ("step", "base", "sub", "note"):
            con.execute(f"ALTER TABLE products DROP COLUMN {col}")
    db.init()
    assert q("SELECT step FROM products") == 100 and q("SELECT qty FROM orders") == 5


def test_note_for_participants(base):
    core.add_product(1, "Huile", "L", {5: 7300}, step=(500, 1000, "ml"), note=" Apporte une  <b>bouteille</b> ")
    form = {"cid": 1, "pid": 2, "name": "Huile", "unit": "L", "size": "5", "price": "73"}
    note = "Apporte une &lt;b&gt;bouteille&lt;/b&gt;"
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        assert web.get("/").text.count(note) == 1
        html = web.post("/ajuster", data={"product": 2, "delta": 1}).text
        assert html.count(note) == 2 and "Huile, 500 ml" in html                    # liste et « Ta part »
        web.post("/admin/produit", data=form)                                      # note absente : gardée
        assert q("SELECT note FROM products WHERE id=2") == "Apporte une <b>bouteille</b>"
        assert reuse(1)[1]["note"]
        web.post("/admin/produit", data={**form, "note": ""})
        assert q("SELECT note FROM products WHERE id=2") == ""
        web.post("/admin/produit", data={**form, "part_n": ""})                     # part vidée : unité entière
        assert q("SELECT step FROM products WHERE id=2") == 500                     # refusé : 500 ml sont déjà pris
        core.change_qty(q("SELECT id FROM users WHERE is_admin=1"), 2, -1)
        web.post("/admin/produit", data={**form, "part_n": ""})
        assert q("SELECT step FROM products WHERE id=2") == 100


def test_next_lot_is_shown_while_open(base):
    take(1, 9)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert html.count('class="pile"') == 1 and html.count('<i class=""></i>') == 9 and "9/18 kg" in html
        assert "compte rond" not in html and "1 × 9 kg" not in html and "Ajouter 1 kg" in html
        core.move_phase(1, "ouverte", 1)                                          # verrouillé : plus de lot vide
        html = web.get("/").text
        assert html.count('class="me"') == 9 and 'class="pile none"' in html and "9/9 kg" in html and "✓ 1 lot complet</span>" in html and "1 × 9 kg" in html
        core.unlock(1)
        html = web.get("/").text
        assert "9/18 kg" in html and "✓ 1 lot complet</span>" in html and "encore ajustable" in html


def test_group_link_belongs_to_the_campaign(base):
    invite._recent.clear()
    aid = q("SELECT COALESCE(MAX(id),0) FROM audiences") + 1
    with db.write() as con:
        con.execute("INSERT INTO audiences VALUES(?, 'Voisins')", (aid,))
        con.execute("UPDATE campaigns SET audience_id=?", (aid,))
    with TestClient(main.app) as boss, TestClient(main.app) as web:
        boss.cookies.set(main.COOKIE, admin_session())
        html = boss.post("/admin/invitation", data={"cid": 1, "action": "new"}).text
        path = "/rejoindre/" + invite.token(1)
        assert path in html and 'id="lien" open' in html and "l'audience « Voisins »" in html
        assert path not in boss.get("/admin/utilisateurs").text
        assert "pas valide" in web.post(path, data={"name": "Léa", "phone": "12"}).text
        assert "déjà dans le groupe" in web.post(path, data={"name": "Léa", "phone": "06 00 00 01 01"}).text
        assert "Oranges" in web.post(path, data={"name": "Léa", "phone": "06 12 34 56 78"}).text
        assert q("SELECT phone FROM users WHERE name='Léa'") == "+33612345678"
        assert q("SELECT COUNT(*) FROM audience_members WHERE audience_id=?", aid) == 1
        with db.write() as con:
            con.execute("UPDATE campaigns SET phase='commandee'")
        core.new_campaign("Suivante")
        assert not invite.token(2) and web.get(path, follow_redirects=False).headers["location"] == "/?c=1"
        web.cookies.clear()
        assert "déjà bouclée" in web.post(path, data={"name": "Max"}).text


def two_campaigns():
    """Campagne 1 pour la famille (Ami1, Ami2), campagne 2 pour les voisins (Ami2, Ami3). Renvoie leurs audiences."""
    audience.save(0, "Famille", [1, 2])
    audience.save(0, "Voisins", [2, 3])
    fam, voi = (q("SELECT id FROM audiences WHERE name=?", n) for n in ("Famille", "Voisins"))
    core.edit_campaign(1, "Oranges de mars", {}, audience=fam)
    assert core.new_campaign("Fromages", audience=voi, products=[
        {"name": "Comté", "unit": "kg", "sizes": {4: 8000}}, {"name": "Beurre", "unit": "pièce", "sizes": {1: 300}}]) == 2
    return fam, voi


def test_two_campaigns_at_once(base):
    two_campaigns()
    raw = io.BytesIO()
    Image.new("RGB", (50, 50), "red").save(raw, "PNG")
    core.edit_product(2, "Comté", "kg", {4: 8000}, photo=look.shrink(raw.getvalue()))
    with TestClient(main.app) as a1, TestClient(main.app) as a2, TestClient(main.app) as a3, TestClient(main.app) as a4, \
            TestClient(main.app) as boss:
        for web, uid in ((a1, 1), (a2, 2), (a3, 3), (a4, 4)):
            web.cookies.set(main.COOKIE, auth.open_session(uid))
        boss.cookies.set(main.COOKIE, admin_session())
        # Une seule campagne : on y arrive directement. Deux : on choisit. Aucune : rien.
        assert "Ajouter 1 kg de Oranges" in a1.get("/").text and "Fromages" not in a1.get("/").text
        assert "Ajouter 1 kg de Comté" in a3.get("/").text and "Oranges" not in a3.get("/").text
        home = a2.get("/").text
        assert "Tes commandes" in home and 'href="/?c=1"' in home and 'href="/?c=2"' in home and "Rien en cours" in a4.get("/").text
        # On ne voit ni ne touche la campagne des autres, même en devinant l'adresse.
        for url in ("/?c=2", "/vue?c=2"):
            assert "Comté" not in a1.get(url).text
        assert a1.post("/ajuster", data={"product": 2, "delta": 1}).status_code == 409
        assert a1.get("/photo/2").status_code == 404 and a3.get("/photo/2").status_code == 200 == boss.get("/photo/2").status_code
        # Chaque appui répond sur sa propre campagne.
        r = a2.post("/ajuster", data={"product": 2, "delta": 1}, headers={"x-live": "1"}).text
        assert "Fromages" in r and "Comté, 1 kg" in r and "Oranges" not in r
        r = a2.post("/ajuster", data={"product": 1, "delta": 1}, headers={"x-live": "1"}).text
        assert "Oranges, 1 kg" in r and "Comté" not in r and "Toutes tes commandes" in r
        assert 'data-c="2"' in a2.get("/?c=2").text and "Comté" in a2.get("/vue?c=2").text
        # Les étapes avancent séparément, et chaque action ramène à sa campagne.
        assert "Oranges de mars" in boss.post("/admin/phase", data={"cid": 1, "frm": "ouverte", "step": 1}).text
        assert [q("SELECT phase FROM campaigns WHERE id=?", i) for i in (1, 2)] == ["ajustement", "ouverte"]
        listing = boss.get("/admin").text
        assert "Oranges de mars" in listing and "Fromages" in listing and "Voisins" in listing and "+ Nouvelle campagne" in listing
        page = boss.get("/admin?c=2").text
        assert "Comté" in page and "Oranges de mars" not in page
        r = boss.post("/admin/produit", data={"cid": 2, "pid": 3, "name": "Beurre doux", "unit": "pièce", "size": 1, "price": "3"})
        assert r.url.query == b"c=2&ouvert=produits&fait=1" and "enregistré" in r.text and 'id="produits" open' in r.text
        assert "déjà changé" in boss.post("/admin/phase", data={"cid": 1, "frm": "ouverte", "step": 1}).text
        # Supprimer l'une ne touche pas l'autre.
        boss.post("/admin/supprimer", data={"cid": 2})
        assert q("SELECT COUNT(*) FROM campaigns") == 1 == q("SELECT COUNT(*) FROM products") == q("SELECT COUNT(*) FROM orders")
        assert "Rien en cours" in a2.get("/vue?c=2").text and "Rien en cours" in a3.get("/").text
        assert "Oranges" in a2.get("/").text and "existe plus" in boss.get("/admin?c=2").text


def test_two_campaigns_dates_and_messages(base, monkeypatch):
    two_campaigns()
    me = {"id": 99, "phone": "+33600000199", "name": "Chef"}
    assert iphone.ask(me, "", "")["choix"] == ["Fromages", "Oranges de mars", iphone.TEST]
    texts = {c: iphone.ask(me, c, iphone.KINDS["ouverte"][1])["messages"] for c in ("Fromages", "Oranges de mars")}
    assert [m["nom"] for m in texts["Fromages"]] == ["Ami2", "Ami3"] and [m["nom"] for m in texts["Oranges de mars"]] == ["Ami1", "Ami2"]
    assert re.search(r"/acces/[\w-]+\?c=2$", texts["Fromages"][0]["texte"])               # droit sur la bonne commande
    iphone.sent(texts["Fromages"][0]["id"])                                           # noté pour cette campagne seulement
    assert [m["nom"] for m in iphone.one_by_one(me, "ouverte", 2)] == ["Ami3"] and len(iphone.one_by_one(me, "ouverte", 1)) == 2
    with TestClient(main.app) as web:
        link = texts["Fromages"][0]["texte"].split(config.BASE_URL)[1]
        assert "Continuer" in web.get(link).text and web.post(link).url.query == b"c=2"
        assert "Comté" in web.get(link).text                                          # déjà connecté : sans étape de plus
    # Une campagne bloquée ne retient pas les autres.
    core.edit_campaign(1, "Oranges de mars", {"adjust_start": "2020-01-01"})          # personne n'a commandé
    core.edit_campaign(2, "Fromages", {"adjust_start": "2020-01-01"})
    core.edit_campaign(2, "Fromages", {})
    core.change_qty(3, 2, 1)
    core.edit_campaign(2, "Fromages", {"adjust_start": "2020-01-01"})
    core.sync()
    assert [q("SELECT phase FROM campaigns WHERE id=?", i) for i in (1, 2)] == ["ouverte", "ajustement"]
    # Tant qu'une campagne plus ancienne est en cours, elle bloque l'effacement et n'est jamais purgée.
    core.edit_campaign(1, "Oranges de mars", {})
    core.change_qty(1, 1, 1)
    with pytest.raises(core.Refus, match="Oranges de mars"):
        privacy.erase(1)
    with db.write() as con:
        con.execute("UPDATE campaigns SET phase_at=0")
    privacy.purge()
    assert q("SELECT COUNT(*) FROM campaigns") == 2
    core.new_campaign("Fromages")                                                     # même nom : on les distingue
    assert iphone.ask(me, "", "")["choix"][:2] == ["Fromages (n° 3)", "Fromages (n° 2)"]


def test_group_link_adds_one_more_campaign(base):
    invite._recent.clear()
    two_campaigns()
    invite.renew(1)
    invite.renew(2)
    path = "/rejoindre/" + invite.token(2)
    with TestClient(main.app) as web, TestClient(main.app) as new, TestClient(main.app) as boss:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        assert "une commande de plus" in web.get(path).text and not invite.knows(core._campaign(db.connect(), 2), 1)
        assert "Comté" in web.post(path).text and "Tes commandes" in web.get("/").text
        assert "Comté" in web.get(path).text                                          # déjà dedans : on y va
        assert "Comté" in new.post(path, data={"name": "Zoé"}).text and "Oranges" not in new.get("/").text
        # « C'est moi » ouvre la campagne du lien suivi.
        new.cookies.clear()
        invite.join(invite.token(1), "Max")
        new.post(path + "/moi", data={"name": "Max"})
        boss.cookies.set(main.COOKIE, admin_session())
        boss.post(f"/admin/retour/{invite.waiting()[0]['id']}", data={"action": "oui"})
        assert "Comté" in new.get("/retour").text and "Tes commandes" in new.get("/").text
        with db.write() as con:
            con.execute("UPDATE campaigns SET phase='paiement' WHERE id=2")
        web.cookies.set(main.COOKIE, auth.open_session(5))
        assert "déjà bouclée" in web.post(path).text


def test_group_link_moves_to_its_campaign(base):
    with db.write() as con:
        con.execute("ALTER TABLE campaigns DROP COLUMN join_token")
        con.execute("ALTER TABLE claims DROP COLUMN campaign_id")
        con.execute("INSERT INTO settings VALUES('join_token','ancien-lien')")
    db.init()
    db.init()
    assert invite.token(1) == "ancien-lien" and q("SELECT COUNT(*) FROM settings WHERE key='join_token'") == 0


def test_typed_quantity(base):
    G = {"name": "Oranges", "unit": "kg", "step": 500, "base": 1000, "sub": "g"}
    P = {"name": "Papayes", "unit": "lot", "step": 450, "base": 900, "sub": "g"}
    H = {"name": "Huile", "unit": "L", "step": 500, "base": 1000, "sub": "ml"}
    C = {"name": "Confiture", "unit": "pot", "step": 100, "base": 100, "sub": ""}
    D = {"name": "Pain", "unit": "paquet", "step": 50, "base": 100, "sub": ""}
    # L'unité du champ ne change jamais, et ce qu'il montre se relit à l'identique.
    assert [core.field(3, p) for p in (G, P, H, C, D)] == [
        {"n": "1,5", "unit": "kg", "comma": True}, {"n": "1350", "unit": "g", "comma": False},
        {"n": "1,5", "unit": "L", "comma": True}, {"n": "3", "unit": "pot", "comma": False},
        {"n": "1,5", "unit": "paquet", "comma": True}]
    for p in (G, P, H, C, D):
        assert all(core.parse_qty(core.field(n, p)["n"], p) == (n, True) for n in range(150 // (1 if p in (G, H) else 2)))
    for typed, p, n in (("1,5", G, (3, True)), ("1.5", G, (3, True)), (" 2 ", G, (4, True)), ("1,3", G, (3, False)), ("1,2", G, (2, False)),
                        ("0,1", G, (1, False)), ("0", G, (0, True)), ("0,0", G, (0, True)), ("2,", G, (4, True)), ("900", P, (2, True)),
                        ("1000", P, (2, False)), ("1,5", C, (2, False)), ("0,5", D, (1, True)), ("99", G, (198, True))):
        assert core.parse_qty(typed, p) == n, typed
    for typed in ("abc", "-1", "1,5,2", "1e3", ",5", "²"):
        with pytest.raises(core.Refus, match="écris juste un nombre, en kg"):
            core.parse_qty(typed, G)
    with pytest.raises(core.Refus, match="Pour 500\u00a0g, écris 0,5"):
        core.parse_qty("500", G)
    with pytest.raises(core.Refus, match="Au plus 99\u00a0pot"):
        core.parse_qty("9999999", C)


def test_typed_quantity_on_the_page(base):
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert 'aria-label="Quantité de Oranges, en kg"' in html and 'placeholder="0"' in html
        put = lambda v, live=True: web.post("/quantite", data={"product": 1, "qty": v}, headers={"x-live": "1"} if live else {})
        r = put("4")
        assert r.status_code == 200 and 'value="4"' in r.text and 'id="avis"' not in r.text and "<html" not in r.text
        assert "<html" in put("5", live=False).text and q("SELECT qty FROM orders") == 5
        put("")                                                                  # champ vidé : rien ne change
        assert q("SELECT qty FROM orders") == 5
        r = put("2,4")
        assert "arrondi à 2 kg, car ça ne se partage pas" in r.text and q("SELECT qty FROM orders") == 2
        r = put("<b>")
        assert r.status_code == 409 and "écris juste un nombre" in r.text and q("SELECT qty FROM orders") == 2
        assert put("0").status_code == 200 and q("SELECT qty FROM orders") == 0
        assert web.post("/quantite", data={"product": 1, "qty": "3"}, headers={"origin": "https://mechant.example"}).status_code == 403
        assert web.post("/quantite", data={"product": 99, "qty": "3"}).status_code == 409


def test_typed_quantity_stops_at_a_full_lot(base):
    """Écrire un nombre revient à appuyer plusieurs fois : on ne saute jamais par-dessus un lot complet."""
    take(1, 4)
    take(2, 3)
    assert core.set_qty(1, 1, "20") == "" and core.set_qty(1, 1, "4") == ""       # commandes ouvertes : rien ne se verrouille
    assert q("SELECT locked FROM products") == 0
    core.move_phase(1, "ouverte", 1)
    assert core.set_qty(2, 1, "4") == "" and q("SELECT locked FROM products") == 0
    assert "complet avec 5 kg pour toi" in plain(core.set_qty(1, 1, "12"))
    assert (q("SELECT qty FROM orders WHERE user_id=1"), q("SELECT locked FROM products")) == (5, 1)
    with pytest.raises(core.Refus, match="déjà complet"):
        core.set_qty(2, 1, "0")
    core.undo(1, 1)                                                              # « Annuler » rend la quantité d'avant
    assert (q("SELECT qty FROM orders WHERE user_id=1"), q("SELECT locked FROM products")) == (4, 0)
    assert core.set_qty(1, 1, "5") == "" and q("SELECT locked FROM products") == 1    # pile le compte : rien à expliquer
    core.unlock(1)
    assert core.set_qty(1, 1, "5") == "" and q("SELECT locked FROM products") == 0    # même nombre : rien ne bouge


def test_typed_quantities_at_the_same_time(base):
    take(1, 1)
    core.move_phase(1, "ouverte", 1)
    errors = together([(core.set_qty, (u, 1, "2")) for u in range(2, 31)])
    assert all(isinstance(e, core.Refus) for e in errors)
    assert q("SELECT SUM(qty) FROM orders") == 9 and q("SELECT locked FROM products") == 1


def test_nothing_moves_when_tapping(base):
    """Le bloc d'un produit garde les mêmes éléments, qu'on ait pris zéro, un peu ou un lot entier."""
    def shape(html):
        html = html[html.index('<article id="produit-1"'):]
        html = re.sub(r'(?s)(<p class="(?:state|aim)">).*?(</p>)', r"\1\2", html)      # hauteur fixe, seul le texte change
        return re.findall(r"<(/?[a-z]+)", html[:html.index("</article>")])
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        shapes = []
        for n in ("0", "1", "9", "20"):
            shapes.append(shape(web.post("/quantite", data={"product": 1, "qty": n}).text))
        assert shapes[0] == shapes[1] == shapes[2] == shapes[3] and shapes[0].count("button") == 2
        for part in ("totalbar", 'id="ma-part"', "Rien pour l'instant"):
            assert part in web.post("/quantite", data={"product": 1, "qty": "0"}).text


def test_pickup_place(base):
    take(1, 9)
    with TestClient(main.app) as web, TestClient(main.app) as boss:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        boss.cookies.set(main.COOKIE, admin_session())
        assert 'class="where"' not in web.get("/").text
        boss.post("/admin/commande", data={"cid": 1, "name": "T", "pickup": "2099-02-01", "place": " 3 rue <b>des\nLilas "})
        html = web.get("/").text
        assert "Retrait le" in html and "3 rue &lt;b&gt;des Lilas" in html and 'value="3 rue &lt;b&gt;des Lilas"' in boss.get("/admin?c=1").text
        assert "3 rue &lt;b&gt;des Lilas" in boss.get("/admin/nouvelle").text                # proposée pour la suivante
        core.edit_campaign(1, "T", {}, place="3 rue des Lilas")
        assert "Retrait</strong><span>3 rue des Lilas" in web.get("/").text                  # adresse sans date
        with db.read() as con:
            c = con.execute("SELECT * FROM campaigns").fetchone()
        assert " Adresse : 3 rue des Lilas. " in iphone._write("commandee", c, "Léa", "L", 0)
        assert "Adresse" not in iphone._write("commandee", {**c, "place": ""}, "Léa", "L", 0)
        assert "Adresse : 3 rue des Lilas." in invite.share_text({**c, "phase": "commandee"})
        core.edit_campaign(1, "T", {})                                                       # non précisée : gardée
        assert q("SELECT place FROM campaigns") == "3 rue des Lilas"


def test_numbers_stay_with_their_unit(base):
    """Ni « 9 kg », ni « 24,00 € / kg » ne se coupent en fin de ligne, sur aucune page."""
    take(1, 9)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, admin_session())
        uid = q("SELECT id FROM users WHERE is_admin=1")
        core.set_qty(uid, 1, "3")
        core.add_product(1, "Confiture (300 g)", "pot", {1: 700}, note="Bocal de 50 cl")
        pages = [web.get(u) for u in ("/", "/admin?c=1", "/admin/campagnes", "/admin/nouvelle?depuis=1")] + [web.post("/quantite", data={"product": 1, "qty": "2,4"})]
        core.set_qty(uid, 1, "9")
        core.move_phase(1, "ouverte", 1)
        pages.append(web.get("/"))
        core.move_phase(1, "ajustement", 1)
        pages += [web.get("/"), web.get("/admin?c=1"), web.get("/admin/retrait?c=1")]
        for r in pages:
            seen = re.sub(r"<[^>]+>", "\n", r.raw_text)
            assert r.status_code == 200 and not re.findall(r".*(?:\d (?:kg|g|L|ml|cl)\b|\d €|€ /).*", seen), r.url
        assert "€&nbsp;/&nbsp;kg" in pages[0].raw_text and "2\u00a0kg" in pages[4].raw_text


# --- Sécurité ---

def chef():
    main.save_user("Chef", "", True, "chef@exemple.fr")
    return q("SELECT id FROM users WHERE is_admin=1")


def visitor(uid=None):
    web = TestClient(main.app, raise_server_exceptions=False, follow_redirects=False)
    if uid:
        web.cookies.set(main.COOKIE, auth.open_session(uid))
    return web


def routes():
    """Toutes les adresses de l'application, avec un numéro à la place des paramètres."""
    for r in main.app.routes:
        for method in getattr(r, "methods", None) or ():
            if method in ("GET", "POST"):
                yield method, re.sub(r"\{[^}]+\}", "1", r.path)


def test_admin_routes_are_closed_to_everyone_else(base):
    admin = [(m, p) for m, p in routes() if p.startswith("/admin")]
    assert len(admin) > 15
    with visitor() as nobody, visitor(1) as member:
        before = "\n".join(db.connect().iterdump())
        for m, p in admin:
            for web, who in ((nobody, "inconnu"), (member, "membre")):
                r = web.request(m, p, data={"cid": 1, "uid": 1, "pid": 1, "name": "x"} if m == "POST" else None)
                assert r.status_code in (303, 403, 404), (who, m, p, r.status_code)
                if r.status_code == 303:
                    assert r.headers["location"] in ("/connexion", "/"), (who, m, p, r.headers["location"])
        assert "\n".join(db.connect().iterdump()) == before           # et rien n'a changé


def test_nothing_is_open_without_logging_in(base):
    """Les seules pages qui répondent à un inconnu. Une nouvelle route publique doit être ajoutée ici exprès."""
    with visitor() as web:
        answered = {p for m, p in routes() if m == "GET" and web.get(p).status_code == 200}
    assert answered == {"/connexion", "/sante", "/confidentialite", "/lien/1"}


def test_headers_on_every_answer(base):
    with visitor(1) as web:
        for r in (web.get("/"), web.get("/connexion"), web.get("/rien"), web.get("/static/theme.js"),
                  web.post("/quantite", headers={"Origin": "https://mechant.fr"})):
            csp = r.headers["content-security-policy"]
            assert "default-src 'none'" in csp and "script-src 'self';" in csp and "frame-ancestors 'none'" in csp
            assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
            assert "server" not in r.headers
        assert web.get("/").headers["cache-control"] == "no-store"


def test_pages_have_no_inline_script(base):
    with visitor(chef()) as web:
        for p in ("/", "/connexion", "/moi", "/confidentialite", "/admin", "/admin/utilisateurs"):
            text = web.get(p).text
            assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=\"|javascript:|<style", text), p


def test_forms_only_from_our_own_site(base):
    with visitor(1) as web:
        form = {"pid": 1, "delta": 1}
        for headers in ({"Origin": "https://mechant.fr"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Sec-Fetch-Site": "same-site"}):
            r = web.post("/quantite", data=form, headers=headers)
            assert r.status_code == 403 and "Action refusée" in r.text, headers
        assert web.post("/quantite", data=form, headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
                        ).status_code != 403


def test_body_limits(base):
    big = b"x" * (guard.SMALL + 1)

    def pieces():
        for _ in range(30):
            yield b"nom=" + b"x" * 10_000
    form, boss = {"Content-Type": "application/x-www-form-urlencoded"}, chef()
    with visitor() as nobody, visitor(1) as member, visitor(boss) as admin:
        for web in (nobody, member):
            for path in ("/connexion", "/admin/produit", "/quantite", "/api/sms"):
                assert web.post(path, content=big, headers=form).status_code == 413, path
        r = nobody.post("/connexion", content=pieces(), headers=form)         # sans annoncer la taille
        assert r.status_code == 413 and "Envoi trop lourd" in r.text
        photo = {"photo": ("a.jpg", big, "image/jpeg")}
        assert member.post("/admin/produit", files=photo).status_code == 413
        assert admin.post("/admin/produit", files=photo).status_code != 413
        assert admin.post("/quantite", content=big, headers=form).status_code == 413
        assert admin.post("/admin/produit", headers={**form, "Content-Length": str(guard.PHOTOS + 1)}).status_code == 413


def test_friendly_error_pages(base, monkeypatch, caplog):
    with visitor(1) as web:
        r = web.get("/une/page/perdue")
        assert r.status_code == 404 and "Cette page n&#39;existe pas" in r.text and "Revenir à ma commande" in r.text
        r = web.post("/quantite", data={})
        assert r.status_code == 400 and "Il manque quelque chose" in r.text and "detail" not in r.text
        assert web.get("/deconnexion").status_code in (404, 405)
        monkeypatch.setattr(main, "render_me", lambda *a, **k: 1 / 0)
        r = web.get("/moi")
        assert r.status_code == 500 and "Petite panne" in r.text and "ZeroDivision" not in r.text
        assert "Erreur sur une page" in caplog.text
        monkeypatch.setattr(main, "page", lambda *a, **k: 1 / 0)                   # même la page d'erreur est en panne
        assert web.get("/moi").text.startswith("Petite panne")
        assert web.get("/api/rien").json() == {"erreur": "Cette page n'existe pas"}


def test_attacker_cannot_lock_the_admin_out(base):
    chef()
    p = "chef@exemple.fr"
    code = code_of()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(50):
        assert auth.check_code(p, wrong, "autre") is None and auth.check_code(p, code, "autre") is None
        assert auth.check_code(p, code, "") is None
    assert auth.check_code(p, code, DEVICE)                       # le vrai appareil n'est pas gêné


def test_a_request_by_someone_else_cancels_nothing(base):
    chef()
    p = "chef@exemple.fr"
    code = code_of()
    with db.write() as con:
        con.execute("UPDATE logins SET created_at=created_at-60")
    link = re.search(r"/lien/(\S+)", auth.create_login(p, "autre"))[1]
    assert auth.check_code(p, code, DEVICE)                       # mon code marche encore
    assert auth.check_link(link) is None                          # et une fois entré, tout le reste est annulé


def test_wrong_codes_have_a_daily_cap(base):
    chef()
    p = "chef@exemple.fr"
    for _ in range(4):
        code = code_of()
        for _ in range(5):
            assert auth.check_code(p, "000000" if code != "000000" else "111111", DEVICE) is None
        with db.write() as con:
            con.execute("UPDATE logins SET created_at=created_at-3700")
    message = auth.create_login(p, DEVICE)
    assert auth.check_code(p, re.search(r"\b\d{6}\b", message)[0], DEVICE) is None
    assert auth.check_link(re.search(r"/lien/(\S+)", message)[1])  # le lien de l'e-mail, lui, marche toujours


def test_login_link_lasts_one_hour(base):
    chef()
    link = re.search(r"/lien/(\S+)", auth.create_login("chef@exemple.fr", DEVICE))[1]
    with db.write() as con:
        con.execute("UPDATE logins SET created_at=created_at-3601")
    assert auth.check_link(link) is None


def test_login_page_does_not_reveal_who_exists(base):
    chef()
    with visitor() as a, visitor() as b:
        known = a.post("/connexion", data={"email": "chef@exemple.fr"})
        unknown = b.post("/connexion", data={"email": "inconnu@exemple.fr"})
    assert known.status_code == unknown.status_code
    assert known.text.replace("chef@", "x@") == unknown.text.replace("inconnu@", "x@")
    assert bool(known.cookies.get(main.CODE)) and bool(unknown.cookies.get(main.CODE))


def test_admin_sessions_are_shorter(base):
    boss = chef()
    auth.open_session(boss), auth.open_session(1)
    days = lambda uid: (q("SELECT expires_at FROM sessions WHERE user_id=?", uid) - time.time()) / 86400  # noqa: E731
    assert round(days(boss)) == policy.ADMIN_DAYS and round(days(1)) == policy.session_days()


def test_replacing_a_link_disconnects_the_lost_phone(base):
    boss = chef()
    lost, mine, other = auth.open_session(1), auth.open_session(1), auth.open_session(2)
    old = invite.personal_link(1)
    assert invite.personal_link(1) == old and auth.user_for(lost)          # le revoir ne change rien
    assert invite.personal_link(1, new=True, keep=mine) != old
    assert auth.user_for(mine) and auth.user_for(other) and auth.user_for(lost) is None
    with visitor(boss) as web:
        elsewhere = auth.open_session(boss)
        assert "me déconnecter partout" in web.get("/moi").text
        assert web.post("/deconnexion/partout").headers["location"] == "/connexion"
        assert auth.user_for(elsewhere) is None and web.get("/admin").status_code == 303
    with visitor(1) as web:
        assert "me déconnecter partout" not in web.get("/moi").text


def test_huge_pictures_are_refused(monkeypatch):
    def bomb(fmt, size):
        out = io.BytesIO()
        Image.new("L", size).save(out, fmt)
        return out.getvalue()
    for raw in (bomb("PNG", (6000, 5000)), bomb("GIF", (10, 10)), b"<svg onload=alert(1)>", b""):
        with pytest.raises(look.BadLook):
            look.shrink(raw)
    assert look.shrink(bomb("JPEG", (6000, 5000)))                         # une photo de téléphone, elle, passe


def test_gate_carries_both_ways_and_nothing_else():
    async def play():
        async def shout(reader, writer):
            writer.write((await reader.read()).upper())
            await writer.drain()
            writer.close()
        there = await asyncio.start_server(shout, "127.0.0.1", 0)
        port = there.sockets[0].getsockname()[1]
        here = await asyncio.start_server(porte.gate("127.0.0.1", port), "127.0.0.1", 0)
        dead = await asyncio.start_server(porte.gate("127.0.0.1", 1), "127.0.0.1", 0)

        async def ask(server, data):
            r, w = await asyncio.open_connection(*server.sockets[0].getsockname())
            w.write(data)
            w.write_eof()
            try:
                return await asyncio.wait_for(r.read(), 5)
            finally:
                w.close()
        assert await asyncio.gather(*(ask(here, b"bonjour" * n) for n in (1, 50_000))) == [b"BONJOUR", b"BONJOUR" * 50_000]
        assert await ask(dead, b"") == b"" and porte._open == 0
        porte.MOST, most = 0, porte.MOST
        assert await ask(here, b"") == b""
        porte.MOST = most
    asyncio.run(play())
    assert porte.read("8000=bulksplit:8000 465=smtp.exemple.fr:465") == [(8000, "bulksplit", 8000), (465, "smtp.exemple.fr", 465)]


def test_mail_through_the_gate_still_checks_the_real_name(monkeypatch):
    asked = {}

    class Context:
        def wrap_socket(self, raw, server_hostname):
            asked["name"] = server_hostname
            raise OSError("fin de l'essai")
    monkeypatch.setattr(socket, "create_connection", lambda to, timeout: asked.update(to=to))
    monkeypatch.setattr(config, "SMTP_VIA", "porte:465")
    with pytest.raises(OSError):
        mail.Smtp("smtp.exemple.fr", 465, timeout=1, context=Context())
    assert asked == {"to": ("porte", 465), "name": "smtp.exemple.fr"}
    monkeypatch.setattr(config, "SMTP_VIA", "")
    with pytest.raises(OSError):
        mail.Smtp("smtp.exemple.fr", 465, timeout=1, context=Context())
    assert asked["to"] == ("smtp.exemple.fr", 465) and issubclass(mail.Smtp, smtplib.SMTP_SSL)


def test_untaken_product_is_closed_in_adjustment(base):
    core.add_product(1, "Citrons", "kg", {2: 700, 6: 1500})
    core.add_product(1, "Miel", "pot", {1: 700})
    take(1, 5)
    core.change_qty(2, 2, 1)
    core.change_qty(2, 2, -1)                                                     # pris puis rendu : compte comme zéro
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(2))
        assert "Ajouter 1 kg de Citrons" in web.get("/").text
        core.move_phase(1, "ouverte", 1)
        html = web.get("/").text
        assert 'id="produit-1"' in html and 'id="produit-2"' not in html and 'id="produit-3"' not in html
        assert "Pas commandés" in html and "2 produits" in html and "À l'unité" not in html
        for url, data in (("/ajuster", {"delta": 1}), ("/quantite", {"qty": "2"})):
            r = web.post(url, data={"product": 2, **data})
            assert r.status_code == 409 and "plus proposé" in r.text
    assert q("SELECT COALESCE(SUM(qty),0) FROM orders WHERE product_id=2") == 0
    core.move_phase(1, "ajustement", -1)                                          # retour aux commandes : de nouveau proposé
    core.change_qty(2, 2, 1)


def test_emptied_product_can_only_be_put_back_by_its_author(base):
    take(1, 2)
    core.move_phase(1, "ouverte", 1)
    core.set_qty(1, 1, "0")
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "Plus personne" in html and "pour le remettre" in html and "Ajouter 1 kg" in html
        web.cookies.set(main.COOKIE, auth.open_session(2))
        html = web.get("/").text
        assert 'id="produit-1"' in html and "Il ne sera pas commandé" in html and "Ajouter 1 kg" not in html
    with pytest.raises(core.Refus, match="plus proposé"):
        core.change_qty(2, 1, 1)
    core.change_qty(1, 1, 1)
    core.change_qty(2, 1, 1)                                                      # remis : ouvert à tous de nouveau
    assert q("SELECT SUM(qty) FROM orders") == 2


def test_every_whole_lot_is_complete_in_adjustment(base):
    """Dès le passage en ajustement, et en vidant le trop-plein comme en complétant."""
    core.add_product(1, "Avocats", "kg", {2: 1800, 6: 5200, 10: 7800}, step=(500, 1000, "g"))
    core.add_product(1, "Citrons", "kg", {2: 700, 6: 1500})
    take(1, 1)
    core.set_qty(1, 2, "1,5")
    core.set_qty(1, 3, "4")
    core.move_phase(1, "ouverte", 1)
    assert [q("SELECT locked FROM products WHERE id=?", i) for i in (1, 2, 3)] == [0, 0, 1]
    with db.read() as con:
        a, c = core.board(con, 1)["products"][1:]
    assert (a["size"], a["rest"], a["full"], a["target"], a["missing"]) == (4, 3, 0, 4, 1)      # on vise 2 kg, pas 10
    assert (c["size"], c["rest"], c["full"], c["target"]) == (2, 2, 1, 4)                       # 2 lots de 2 kg, pleins
    assert "complet avec 4,5 kg" in plain(core.set_qty(2, 2, "5"))                               # 6,5 demandés en tout : 6
    core.unlock(2)
    core.set_qty(2, 2, "9,5")                                                                   # 11 : on s'arrête à 10 kg
    assert q("SELECT SUM(qty) FROM orders WHERE product_id=2") == 20
    core.unlock(2)
    core.set_qty(2, 2, "8")
    core.set_qty(2, 2, "0")                                                                     # il reste 1,5 kg
    assert q("SELECT qty FROM orders WHERE product_id=2 AND user_id=1") == 3
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = re.sub(r"\s+", " ", web.get("/").text)
        assert "✓ 2 lots complets</span>" in html and "2 × 2 kg = 14,00 €" in html


def test_orderable_agrees_with_fill():
    for sizes in ({9: 1}, {2: 700, 6: 1500, 9: 2000}, {4: 1, 12: 2, 20: 3}, {1: 5}, {6: 1, 10: 2, 15: 3}):
        can = core.orderable(sizes, 50)
        assert can == [n > 0 and core.fill(sizes, n)["ok"] for n in range(51)]
        for n in range(1, 51):                                                     # le dessin garde le compte
            row = core.fill(sizes, n)["crates"]
            d, flat = core.lay(row, n, n), [k for k, m in row for _ in range(m)]
            assert sum(flat[:d["full"]]) + d["rest"] == n and 0 < d["rest"] <= d["size"]


def test_full_lot_is_announced_while_ordering(base):
    core.add_product(1, "Miel", "pot", {1: 700})
    done = lambda html: re.findall(r'data-done="(\d+)"', html)
    with TestClient(main.app) as web:
        web.cookies.set(main.COOKIE, auth.open_session(1))
        html = web.get("/").text
        assert "Pas encore commencé" in html and done(html) == ["0", "0"]
        html = web.post("/quantite", data={"product": 1, "qty": "7"}).text
        assert "Encore 2 kg pour un lot complet" in html and done(html) == ["0", "0"]
        html = web.post("/quantite", data={"product": 1, "qty": "9"}).text
        assert "✓ 1 lot complet !</span>" in html and 'data-cheer="✓ 1 lot complet !"' in html and "suivant ouvert" in html and done(html) == ["9", "0"]
        html = web.post("/quantite", data={"product": 1, "qty": "20"}).text
        assert "✓ 2 lots complets !</span>" in html and 'data-cheer="✓ 2 lots complets !"' in html and "20/27 kg" in html and done(html) == ["18", "0"]
        assert done(web.post("/ajuster", data={"product": 2, "delta": 1}).text) == ["18", "0"]    # à l'unité : rien à fêter


def test_page_reads_do_not_grow_with_products(base, monkeypatch):
    """Une lecture par produit ralentit tout le monde dès que trente personnes regardent la page ensemble."""
    seen, connect = [], db.connect

    def spied():
        con = connect()
        con.set_trace_callback(seen.append)
        return con
    monkeypatch.setattr(db, "connect", spied)

    def reads():
        seen.clear()
        with db.read() as con:
            assert core.board(con, 1)["products"]
        return len(seen)
    take(1, 3)
    few = reads()
    for i in range(20):
        core.add_product(1, f"Produit {i}", "kg", {2: 700, 6: 1500})
        core.change_qty(1, i + 2, 1)
    assert reads() == few


def test_lot_calculation_is_not_shared_between_callers():
    core.fill({9: 2500}, 5)["target"] = 0
    assert core.fill({9: 2500}, 5)["target"] == 9
