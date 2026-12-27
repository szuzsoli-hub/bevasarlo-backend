# A fotók törlése és a fióktörlés (2026.12.27.).
#
# Mit ellenőriz:
#   - csak a törölt tétel, vagy a külön jelzett levétel képe törlődik, a lista
#     sikeres mentése után; áthelyezésnél és bizonytalan esetben a kép marad;
#   - két telefon egyszerre érkező mentése nem hagy törölt képre mutató tételt;
#   - fiókot csak igazolással lehet törölni, megszakítás és elveszett válasz
#     után az ismétlés befejezi;
#   - az 1.0.83 hívásai változatlanul működnek.

import io
import threading
import time
from datetime import timedelta

import pytest
from pymongo import _csot
from pymongo.errors import ExecutionTimeout
from test_vedelem import FEJLEC, JPEG, ai, app, ora, szerver  # noqa: F401

MUVELET = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def igazolasok(szerver, monkeypatch):
    """Az igazolás szövege maga a Google-azonosító; előtaggal a hibás esetek."""
    ig = szerver.igazolas

    def ellenoriz(token):
        if not token:
            return ig.Eredmeny(ig.NINCS, None)
        if token.startswith("lejart:"):
            return ig.Eredmeny(ig.LEJART, token[7:])
        if token in ("hibas", "nem_ellenorizheto"):
            return ig.Eredmeny(token, None)
        return ig.Eredmeny(ig.ERVENYES, token)
    monkeypatch.setattr(szerver.IGAZOLAS, "ellenoriz", ellenoriz)


def fej(google=None, telefon=None):
    f = dict(FEJLEC)
    if google:
        f["X-ID-TOKEN"] = google
    if telefon:
        f["X-TELEFON-KULCS"] = telefon.ljust(36, "k")
    return f


def kep(app, google=None, telefon=None, app_user_id=None):
    adat = {"image": (io.BytesIO(JPEG), "k.jpg", "image/jpeg")}
    if app_user_id or telefon:
        adat["app_user_id"] = adat["user_id"] = app_user_id or telefon
    r = app.post("/upload_image", headers=fej(google, telefon),
                 content_type="multipart/form-data", data=adat)
    assert r.status_code == 200
    return r.get_json()["image_url"]


def kep_id(url):
    return url.rsplit("/", 1)[-1]


def el(app, url):
    return app.get("/get_image/" + kep_id(url)).status_code == 200


def torzs(kod, tetelek, user="anna", torolt=(), attett=None, jel=":::", base=None, levett=None):
    """tetelek: {tétel-azonosító: képcím vagy None}, az 1.0.83 formájában."""
    t = {"family_id": kod, "user_id": user, "list_data": {
        "storeName": kod, "groupId": kod, "_deletedIds": list(torolt), "movedItems": attett or {},
        "items": [{"id": i, "name": i, "quantity": "1", "unit": f"db{jel}{u}" if u else "db"}
                  for i, u in tetelek.items()]}}
    if base is not None:
        t["base_timestamp"] = base
    if levett is not None:
        t["levett_kepek"] = levett
    return t


def ment(app, *a, **k):
    r = app.post("/sync_list", headers=FEJLEC, json=torzs(*a, **k))
    assert r.status_code == 200, r.get_json()
    return r.get_json()["timestamp"]


def belep(app, kod, user):
    assert app.post("/join_group", headers=FEJLEC, json={
        "family_id": kod, "user_id": user, "user_name": user, "timestamp": 1}).status_code == 200


def kilep(app, kod, user):
    return app.post("/leave_group", headers=FEJLEC,
                    json={"family_id": kod, "user_id": user}).get_json()["status"]


def lista(app, kod, user="bela"):
    return app.get(f"/get_list?family_id={kod}&user_id={user}", headers=FEJLEC)


def torol_fiok(app, google=None, telefon=None, app_user_id=None, muvelet=MUVELET):
    return app.post("/delete_user_data", headers=fej(google, telefon), json={
        "app_user_id": app_user_id or telefon, "muvelet": muvelet})


class Kozbeszol:
    """Egy gyűjtemény, amelynek egy művelete előtt előbb lefut a teendő."""

    def __init__(self, gyujtemeny, muvelet, teendo):
        self._gy, self._muvelet, self._teendo = gyujtemeny, muvelet, teendo

    def __getattr__(self, nev):
        eredeti = getattr(self._gy, nev)
        if nev != self._muvelet:
            return eredeti

        def hivas(*a, **k):
            self._teendo()
            return eredeti(*a, **k)
        return hivas


def hiba():
    raise RuntimeError("megszakadt")


def beragad():
    """Az adatbázis nem válaszol: a pymongo a közös időkeret végén adja fel."""
    marad = _csot.remaining()
    assert marad is not None, "nincs időkeret: örökre beragadna"
    time.sleep(max(marad, 0))
    raise ExecutionTimeout("lejárt az időkeret")


@pytest.fixture()
def rovid_ido(szerver, monkeypatch):
    monkeypatch.setattr(szerver, "ZAR_IDO", {"lista": (0.1, 0.4), "fiok": (0.1, 0.4)})


def allapot(szerver):
    """Az adatbázis teljes tartalma (a képek bájtjai nélkül)."""
    return {gy: sorted(map(str, szerver.db[gy].find({}, {"image_data": 0})))
            for gy in sorted(szerver.db.list_collection_names())}


# ---------------------------------------------------------------------------
# Fotók
# ---------------------------------------------------------------------------

def test_torolt_tetel_kepe_torlodik(app):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {}, torolt=["1"])
    assert not el(app, k)


@pytest.mark.parametrize("cel_elobb", [True, False])
def test_athelyezett_kep_megmarad_a_celon_torolve_torlodik(app, cel_elobb):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "BBBBBB", {})
    lepesek = [lambda: ment(app, "BBBBBB", {"2": k}),
               lambda: ment(app, "AAAAAA", {}, attett={"1": "BBBBBB"})]
    for lepes in lepesek if cel_elobb else lepesek[::-1]:
        lepes()
        assert el(app, k)
    ment(app, "BBBBBB", {}, torolt=["2"])
    assert not el(app, k)


def test_vissza_athelyezes_ugyanarra_a_listara(app):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "BBBBBB", {})
    ment(app, "AAAAAA", {}, attett={"1": "BBBBBB"})
    ment(app, "BBBBBB", {"2": k})
    ment(app, "BBBBBB", {}, attett={"2": "AAAAAA"})
    ment(app, "AAAAAA", {"3": k}, attett={"1": "BBBBBB"})
    assert el(app, k)
    ment(app, "AAAAAA", {}, torolt=["3"], attett={"1": "BBBBBB"})
    assert not el(app, k)


def test_ellentmondo_jelnel_a_kep_marad(app):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {}, torolt=["1"], attett={"1": "BBBBBB"})
    assert el(app, k)


def test_jel_nelkul_eltunt_tetel_kepe_marad(app):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {})
    assert el(app, k)


@pytest.mark.parametrize("jel", [":::", "@@@"])
def test_mas_kozos_listan_is_rajta_van(app, jel):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k}, jel=jel)
    ment(app, "BBBBBB", {"2": k}, jel=jel)
    ment(app, "AAAAAA", {}, torolt=["1"])
    assert el(app, k)
    ment(app, "BBBBBB", {}, torolt=["2"])
    assert not el(app, k)


def test_a_regi_app_kepcim_eltunese_nem_torol(app):
    """1.0.83: hálózati hibánál a tétel megmarad, csak a kép címe tűnik el."""
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {"1": None})
    assert el(app, k)


@pytest.mark.parametrize("csere", [True, False])
def test_a_jelzett_levetel_es_csere_torol(app, csere):
    k, uj = kep(app), kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {"1": uj if csere else None}, levett=[kep_id(k)])
    assert not el(app, k) and el(app, uj)


def test_a_levetel_jele_csak_a_tetelen_volt_kepre_hat(app, szerver):
    sajat, masik, privat = kep(app), kep(app), kep(app)
    ment(app, "AAAAAA", {"1": sajat})
    ment(app, "BBBBBB", {"2": masik}, user="bela")
    # Más listájának képe, sehol nem lévő kép, és a listán maradó saját.
    ment(app, "AAAAAA", {"1": sajat}, levett=[kep_id(k) for k in (sajat, masik, privat)])
    assert el(app, sajat) and el(app, masik) and el(app, privat)
    # A jel nem kerül a listába.
    assert "levett_kepek" not in str(szerver.kollekcio.find_one({"family_id": "AAAAAA"}))


@pytest.mark.parametrize("rossz", ["x", 5, {"a": 1}, [None, 7, {"$ne": 1}]])
def test_hibas_levetel_jel_nem_rontja_el_a_mentest(app, rossz):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    ment(app, "AAAAAA", {"1": None}, levett=rossz)
    assert el(app, k)


@pytest.mark.parametrize("user", ["idegen", "kitiltott"])
def test_nem_tag_nem_torolhet_kepet(app, szerver, user):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    belep(app, "AAAAAA", "kitiltott")
    szerver.tagok_kollekcio.update_one({"user_id": "kitiltott"}, {"$set": {"banned": True}})
    r = app.post("/sync_list", headers=FEJLEC, json=torzs("AAAAAA", {}, user=user, torolt=["1"]))
    assert r.status_code == 403 and el(app, k)


def test_elrontott_mentesnel_a_kep_marad(app, szerver, monkeypatch):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    monkeypatch.setattr(szerver, "kollekcio", Kozbeszol(szerver.kollekcio, "update_one", hiba))
    r = app.post("/sync_list", headers=FEJLEC, json=torzs("AAAAAA", {}, torolt=["1"]))
    assert r.status_code == 500 and el(app, k)


def test_a_keptorles_hibaja_nem_rontja_el_a_mentest(app, szerver, monkeypatch):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    for muvelet in ("delete_one", "delete_many"):
        monkeypatch.setattr(szerver, "kepek_kollekcio", Kozbeszol(szerver.kepek_kollekcio, muvelet, hiba))
    ment(app, "AAAAAA", {}, torolt=["1"])
    assert szerver.kollekcio.find_one({"family_id": "AAAAAA"})["list_data"]["items"] == []


@pytest.mark.parametrize("torlo_elobb", [True, False])
def test_ket_telefon_egyszerre_ment(app, szerver, ora, monkeypatch, torlo_elobb):
    """Az egyik törli a fotós tételt, a másik ugyanarról az állapotról indulva
    mást ír hozzá. Csak az egyik mentés mehet át, a másik ütközést kap."""
    k = kep(app)
    alap = ment(app, "AAAAAA", {"1": k})
    belep(app, "AAAAAA", "bela")
    ora[0] += 5
    torlo = torzs("AAAAAA", {}, torolt=["1"], base=alap)
    iro = torzs("AAAAAA", {"1": k, "2": None}, user="bela", base=alap)
    elso, masodik = (torlo, iro) if torlo_elobb else (iro, torlo)

    irna, mehet, valaszok = threading.Event(), threading.Event(), {}

    def megall():
        if threading.current_thread().name == "elso":
            irna.set()
            mehet.wait(5)
    monkeypatch.setattr(szerver, "kollekcio", Kozbeszol(szerver.kollekcio, "update_one", megall))

    def kuld(nev, adat):
        valaszok[nev] = szerver.app.test_client().post("/sync_list", headers=FEJLEC, json=adat).status_code
    szalak = [threading.Thread(target=kuld, args=a, name=a[0]) for a in (("elso", elso), ("masodik", masodik))]
    szalak[0].start()
    assert irna.wait(5)
    szalak[1].start()
    szalak[1].join(0.5)   # zár nélkül ez itt be is fejeződne
    mehet.set()
    for sz in szalak:
        sz.join(5)
    assert valaszok == {"elso": 200, "masodik": 409}
    assert el(app, k) == (not torlo_elobb)


@pytest.mark.parametrize("ki,allapot", [("anna", "owner_dissolved"), ("bela", "left")])
def test_feloszlatas_es_kilepes_nem_torol_kepet(app, ki, allapot):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    belep(app, "AAAAAA", "bela")
    assert kilep(app, "AAAAAA", ki) == allapot
    assert el(app, k)


def test_a_kepvalasz_nem_tarolhato(app):
    r = app.get("/get_image/" + kep_id(kep(app)))
    assert r.headers["Cache-Control"] == "no-store"


def test_a_naploba_csak_darabszam_kerul(app, capsys):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    capsys.readouterr()
    ment(app, "AAAAAA", {}, torolt=["1"])
    ki = capsys.readouterr().out
    assert "törölt 1, áthelyezett 0, jel nélkül 0" in ki
    assert kep_id(k) not in ki and "AAAAAA" not in ki


# ---------------------------------------------------------------------------
# Fióktörlés
# ---------------------------------------------------------------------------

def test_rendes_vasarlo_teljes_keszt_kap(app, szerver):
    """Bejelentkezve: a lista, a listás, a soha nem közös és a kijelentkezve
    feltöltött fotó is törlődik."""
    listas, privat = kep(app, "anna", "t1"), kep(app, "anna", "t1")
    kijelentkezve = kep(app, None, "t1")
    ment(app, "AAAAAA", {"1": listas})
    r = torol_fiok(app, "anna", "t1")
    assert (r.status_code, r.get_json()) == (200, {"status": "deleted", "google": True})
    assert not any(el(app, k) for k in (listas, privat, kijelentkezve))
    for gy in (szerver.kollekcio, szerver.tagok_kollekcio, szerver.telefonok):
        assert gy.count_documents({}) == 0
    assert "anna" not in str(list(szerver.fiok_torlesek.find()))


def test_ai_naplo_es_kupon(app, szerver, ora, ai):
    most = szerver.datetime.now(szerver.timezone.utc)
    for a in ("t1", "t2"):
        for nap in (1, 40):
            szerver.ai_naplo.insert_one({"app_user_id": a, "action": "analyze_image", "status": "success",
                                         "timestamp": most - timedelta(days=nap)})
        szerver.kuponok_kollekcio.insert_one({"code": a, "redeemed": True, "redeemed_by": a})
    assert torol_fiok(app, "anna", "t1").get_json()["status"] == "deleted"
    maradt = list(szerver.ai_naplo.find({"app_user_id": {"$ne": "t2"}}))
    assert len(maradt) == 1 and "app_user_id" not in maradt[0]
    assert szerver.ai_naplo.index_information()["torlendo_1"]["expireAfterSeconds"] == 0
    vege = maradt[0]["torlendo"].replace(tzinfo=szerver.timezone.utc)
    assert timedelta(days=30) < vege - most <= timedelta(days=31)
    # A keret nem indul elölről, a kupon elhasznált marad, de senkihez nem kötött.
    assert szerver.ai_monthly_usage("t1", most, ["id:" + szerver.ujjlenyomat("t1")]) == 1
    assert szerver.kuponok_kollekcio.find_one({"code": "t1"})["redeemed"] is True
    assert szerver.kuponok_kollekcio.find_one({"code": "t1"})["redeemed_by"] is None
    # A másik telefon adataihoz nem nyúlt.
    assert szerver.ai_naplo.count_documents({"app_user_id": "t2"}) == 2
    assert szerver.kuponok_kollekcio.find_one({"code": "t2"})["redeemed_by"] == "t2"


def test_mas_kozos_listajan_a_kep_marad(app, szerver):
    kozos, csak_sajat = kep(app, "anna", "t1"), kep(app, "anna", "t1")
    ment(app, "AAAAAA", {"1": kozos, "2": csak_sajat})   # megszűnő saját lista
    ment(app, "BBBBBB", {"3": kozos}, user="bela")       # tovább élő családi lista
    belep(app, "BBBBBB", "anna")
    assert torol_fiok(app, "anna", "t1").get_json()["status"] == "deleted"
    assert el(app, kozos) and not el(app, csak_sajat)
    assert "feltolto" not in szerver.kepek_kollekcio.find_one({"image_id": kep_id(kozos)})
    ment(app, "BBBBBB", {}, user="bela", torolt=["3"])
    assert not el(app, kozos)


def test_kitiltott_tag_nem_tartja_eletben_a_listat(app, szerver):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    belep(app, "AAAAAA", "bela")
    szerver.tagok_kollekcio.update_one({"user_id": "bela"}, {"$set": {"banned": True}})
    torol_fiok(app, "anna", "t1")
    assert szerver.kollekcio.count_documents({}) == szerver.tagok_kollekcio.count_documents({}) == 0
    assert not el(app, k)


def test_alapito_torli_a_fiokjat_a_tobbiek_listaja_ep(app, szerver):
    k = kep(app, "bela")
    ment(app, "AAAAAA", {"1": k})
    for tag in ("bela", "cili"):
        belep(app, "AAAAAA", tag)
    assert lista(app, "AAAAAA").get_json()["has_owner"] is True
    torol_fiok(app, "anna", "t1")

    adat = lista(app, "AAAAAA").get_json()
    assert adat["has_owner"] is False and adat["owner_id"] is None and adat["owner_name"] is None
    assert adat["member_count"] == 2 and len(adat["list_data"]["items"]) == 1 and el(app, k)
    assert "anna" not in str(list(szerver.kollekcio.find())) + str(list(szerver.tagok_kollekcio.find()))
    # Az 1.0.83 tovább ment, új tag beléphet, senki nem lesz magától alapító.
    ment(app, "AAAAAA", {"1": k, "2": None}, user="bela", base=adat["timestamp"])
    belep(app, "AAAAAA", "dani")
    assert lista(app, "AAAAAA").get_json()["owner_id"] is None
    assert app.get("/list_members?family_id=AAAAAA&user_id=bela", headers=FEJLEC).status_code == 403
    assert kilep(app, "AAAAAA", "cili") == "left"
    assert szerver.kollekcio.count_documents({}) == 1
    # A törölt fiók későn érkező feltöltése nem teszi vissza taggá.
    r = app.post("/sync_list", headers=FEJLEC, json=torzs("AAAAAA", {}, torolt=["1"]))
    assert r.status_code == 403 and el(app, k)


@pytest.mark.parametrize("gyujtemeny,muvelet", [
    ("kepek_kollekcio", "delete_many"), ("kepek_kollekcio", "update_many"),
    ("torolt_listak", "update_one"), ("kollekcio", "delete_one"), ("kollekcio", "update_many"),
    ("tagok_kollekcio", "delete_many"), ("ai_naplo", "delete_many"), ("telefonok", "delete_one"),
])
def test_megszakadt_torlest_az_ismetles_befejezi(app, szerver, monkeypatch, gyujtemeny, muvelet):
    sajat, kozos = kep(app, None, "t1"), kep(app, "anna", "t1")
    ment(app, "AAAAAA", {"1": sajat})
    ment(app, "BBBBBB", {"2": kozos}, user="anna")
    belep(app, "BBBBBB", "bela")
    szerver.ai_naplo.insert_one({"app_user_id": "t1", "action": "analyze_image", "status": "error"})
    with monkeypatch.context() as m:
        m.setattr(szerver, gyujtemeny, Kozbeszol(getattr(szerver, gyujtemeny), muvelet, hiba))
        assert torol_fiok(app, "anna", "t1").status_code == 500
    # Közben lejárt az igazolás: még nincs kész, új bejelentkezés kell.
    r = torol_fiok(app, "lejart:anna", "t1")
    assert (r.status_code, r.get_json()["error"]) == (401, "login_required")
    assert torol_fiok(app, None, "t1").status_code == 401
    r = torol_fiok(app, "bela", "t1")
    assert (r.status_code, r.get_json()["error"]) == (409, "other_account")
    assert szerver.tagok_kollekcio.count_documents({"user_id": "bela"}) == 1

    assert torol_fiok(app, "anna", "t1").get_json() == {"status": "deleted", "google": True}
    assert not el(app, sajat) and el(app, kozos)
    assert szerver.torolt_listak.count_documents({"family_id": "AAAAAA"}) == 1
    assert [l["family_id"] for l in szerver.kollekcio.find()] == ["BBBBBB"]
    assert [t["user_id"] for t in szerver.tagok_kollekcio.find()] == ["bela"]
    assert szerver.ai_naplo.count_documents({}) == 0


@pytest.mark.parametrize("igazolas", ["lejart:anna", "anna", None, "nem_ellenorizheto"])
def test_elveszett_valasz_utan_ugyanaz_a_muvelet_megmondja(app, igazolas):
    ment(app, "AAAAAA", {})
    elso = torol_fiok(app, "anna", "t1")
    r = torol_fiok(app, igazolas, "t1")
    assert (r.status_code, r.get_json()) == (200, elso.get_json()) == (200, {"status": "deleted", "google": True})


@pytest.mark.parametrize("google,telefon,kod,hibakod", [
    ("lejart:anna", "t1", 401, "login_required"),
    ("hibas", "t1", 401, "login_required"),
    ("nem_ellenorizheto", "t1", 503, "try_later"),
    (None, None, 403, "not_verified"),
    (None, "tolvaj", 403, "not_verified"),
])
def test_igazolas_nelkul_semmi_nem_torlodik(app, szerver, google, telefon, kod, hibakod):
    k, regi = kep(app, None, "t1"), kep(app)
    ment(app, "AAAAAA", {"1": regi})
    szerver.ai_naplo.insert_one({"app_user_id": "t1", "action": "analyze_image", "status": "error"})
    r = torol_fiok(app, google, telefon, app_user_id="t1")
    assert (r.status_code, r.get_json()["error"]) == (kod, hibakod)
    # A régi hívás más azonosítójával sem megy.
    assert app.post("/delete_user_data", headers=FEJLEC, json={"user_id": "anna"}).status_code == 400
    assert el(app, k) and el(app, regi)
    assert szerver.kollekcio.count_documents({}) == szerver.tagok_kollekcio.count_documents({}) == 1
    assert szerver.ai_naplo.count_documents({"app_user_id": "t1"}) == 1


def test_idegen_a_sajat_fiokjaval_sem_torli_mas_telefonjat(app, szerver):
    """Az idegen ismeri a támogatási azonosítót (t1), de a kulcsot nem."""
    k = kep(app, None, "t1")
    szerver.ai_naplo.insert_one({"app_user_id": "t1", "action": "analyze_image", "status": "error"})
    r = torol_fiok(app, "idegen", "tolvaj", app_user_id="t1")
    assert r.get_json() == {"status": "partial", "google": True}
    assert el(app, k) and szerver.ai_naplo.count_documents({"app_user_id": "t1"}) == 1


def test_a_kulcs_elotti_fotora_a_kulcs_nem_ad_jogot(app):
    """A régi appal, kijelentkezve feltöltött fotó: az elsőként bejegyzett kulcs
    (akár egy idegené) sem törölheti."""
    regi = kep(app, app_user_id="t1")
    assert torol_fiok(app, None, "tolvaj", app_user_id="t1").get_json() == {"status": "deleted", "google": False}
    assert el(app, regi)


@pytest.mark.parametrize("vegpont", ["ai_quota", "analyze", "upload_image"])
def test_a_kulcsot_az_elso_hivas_jegyzi_be(app, szerver, ai, vegpont):
    if vegpont == "ai_quota":
        app.get("/ai_quota?app_user_id=t1", headers=fej(None, "t1"))
    elif vegpont == "analyze":
        app.post("/analyze", headers=fej(None, "t1"), content_type="multipart/form-data", data={
            "app_user_id": "t1", "image": (io.BytesIO(JPEG), "k.jpg", "image/jpeg")})
    else:
        kep(app, None, "t1")
    assert torol_fiok(app, None, "tolvaj", app_user_id="t1").status_code == 403


def test_a_telefonkulcs_nem_kerul_naploba_es_adatbazisba(app, szerver, capsys):
    kep(app, None, "t1")
    ment(app, "AAAAAA", {})
    torol_fiok(app, "anna", "tolvaj", app_user_id="t1")
    torol_fiok(app, "anna", "t1", muvelet="2" * 36)
    kimenet = capsys.readouterr()
    adatok = "".join(str(list(szerver.db[gy].find())) for gy in szerver.db.list_collection_names())
    for titok in ("t1".ljust(36, "k"), "tolvaj".ljust(36, "k"), MUVELET):
        assert titok not in kimenet.out + kimenet.err + adatok


def test_mas_feltolto_fotoja_megmarad(app, szerver):
    """Béla kilépett, a listát privátként megtartotta; Anna az utolsó tag."""
    belae, annae, regi = kep(app, "bela"), kep(app, "anna"), kep(app)
    ment(app, "AAAAAA", {"1": belae, "2": annae, "3": regi})
    belep(app, "AAAAAA", "bela")
    assert kilep(app, "AAAAAA", "bela") == "left"
    assert torol_fiok(app, "anna", "t1").get_json()["status"] == "deleted"
    assert szerver.kollekcio.count_documents({}) == 0
    assert el(app, belae) and not el(app, annae) and not el(app, regi)
    # Béla a saját fiókját törölve a sajátját is törli.
    torol_fiok(app, "bela", "t2", muvelet="2" * 36)
    assert not el(app, belae)


# ---------------------------------------------------------------------------
# A közös zár és az időkorlát
# ---------------------------------------------------------------------------

def zarolt_hivasok():
    return [("/sync_list", torzs("AAAAAA", {}, torolt=["1"])),
            ("/join_group", {"family_id": "AAAAAA", "user_id": "cili", "user_name": "cili", "timestamp": 1}),
            ("/moderate_member", {"family_id": "AAAAAA", "requester_id": "anna",
                                  "target_user_id": "bela", "banned": True}),
            ("/leave_group", {"family_id": "AAAAAA", "user_id": "bela"}),
            ("/delete_user_data", {"app_user_id": "t1", "muvelet": MUVELET})]


def test_foglalt_zarnal_503_es_semmi_nem_irodik(app, szerver, rovid_ido):
    ment(app, "AAAAAA", {"1": kep(app, "anna", "t1")})
    belep(app, "AAAAAA", "bela")
    elotte = allapot(szerver)
    with szerver.lista_zar:
        for cim, adat in zarolt_hivasok():
            r = app.post(cim, headers=fej("anna", "t1"), json=adat)
            assert (r.status_code, r.get_json()) == (503, {"error": "try_later"}), cim
    assert allapot(szerver) == elotte
    for cim, adat in zarolt_hivasok():
        assert app.post(cim, headers=fej("anna", "t1"), json=adat).status_code == 200, cim


@pytest.mark.parametrize("sorszam,gyujtemeny,muvelet", [
    (0, "kollekcio", "update_one"), (1, "tagok_kollekcio", "update_one"),
    (2, "tagok_kollekcio", "update_one"), (3, "tagok_kollekcio", "delete_one"),
    (4, "kollekcio", "delete_one")])
def test_beragadt_hivas_utan_masok_mentese_tovabbmegy(app, szerver, rovid_ido, monkeypatch,
                                                      sorszam, gyujtemeny, muvelet):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    belep(app, "AAAAAA", "bela")
    cim, adat = zarolt_hivasok()[sorszam]
    if cim == "/delete_user_data":
        kilep(app, "AAAAAA", "bela")
    with monkeypatch.context() as m:
        m.setattr(szerver, gyujtemeny, Kozbeszol(getattr(szerver, gyujtemeny), muvelet, beragad))
        kezdet = time.monotonic()
        assert app.post(cim, headers=fej("anna", "t1"), json=adat).status_code == 500
        assert time.monotonic() - kezdet < 2
    ment(app, "BBBBBB", {"5": None}, user="dani")
    # Az ismétlés befejezi.
    assert app.post(cim, headers=fej("anna", "t1"), json=adat).status_code == 200


def test_beragadt_keptorles_nem_rontja_el_a_mentest(app, szerver, rovid_ido, monkeypatch):
    k = kep(app)
    ment(app, "AAAAAA", {"1": k})
    monkeypatch.setattr(szerver, "kepek_kollekcio", Kozbeszol(szerver.kepek_kollekcio, "delete_many", beragad))
    ment(app, "AAAAAA", {}, torolt=["1"])
    ment(app, "BBBBBB", {"5": None}, user="dani")


@pytest.mark.parametrize("gyujtemeny,muvelet", [
    ("kepek_kollekcio", "delete_many"), ("kollekcio", "delete_one"),
    ("tagok_kollekcio", "delete_many"), ("ai_naplo", "delete_many")])
def test_idotullepes_a_fioktorlesben_az_ismetles_befejezi(app, szerver, rovid_ido, monkeypatch,
                                                          gyujtemeny, muvelet):
    k = kep(app, "anna", "t1")
    ment(app, "AAAAAA", {"1": k})
    with monkeypatch.context() as m:
        m.setattr(szerver, gyujtemeny, Kozbeszol(getattr(szerver, gyujtemeny), muvelet, beragad))
        assert torol_fiok(app, "anna", "t1").status_code == 500
    assert torol_fiok(app, "anna", "t1").get_json() == {"status": "deleted", "google": True}
    assert not el(app, k)
    assert szerver.kollekcio.count_documents({}) == szerver.tagok_kollekcio.count_documents({}) == 0


def test_az_idokorlatok_az_app_varakozasan_belul_vannak(szerver):
    kulcsletoltes = szerver.igazolas.LETOLTES_IDOKORLAT
    assert sum(szerver.ZAR_IDO["lista"]) + kulcsletoltes < 15
    assert sum(szerver.ZAR_IDO["fiok"]) + kulcsletoltes < 60


# ---------------------------------------------------------------------------
# Belépés, kilépés, tiltás: a válaszok változatlanok (a mai kódon is zöld)
# ---------------------------------------------------------------------------

def test_belepes_kilepes_tiltas_valaszai(app):
    def hiv(cim, **adat):
        r = app.post(cim, headers=FEJLEC, json=adat)
        return r.status_code, r.get_json()
    ment(app, "AAAAAA", {"1": None})
    tag = {"family_id": "AAAAAA", "user_id": "bela", "user_name": "Béla", "timestamp": 1}
    tilt = {"family_id": "AAAAAA", "requester_id": "anna", "target_user_id": "bela"}
    nincs = {"error": "Ehhez a kódhoz nem tartozik lista.", "exists": False}

    assert hiv("/join_group", family_id="AAAAAA") == (400, {"error": "Hiányzó azonosító!"})
    assert hiv("/join_group", **dict(tag, family_id="x")) == (404, nincs)
    assert hiv("/join_group", **dict(tag, family_id="CCCCCC")) == (404, nincs)
    assert hiv("/join_group", **tag) == (200, {"status": "joined"})
    assert hiv("/moderate_member", **tilt) == (400, {"error": "Hiányzó paraméter"})
    assert hiv("/moderate_member", **dict(tilt, banned=True)) == (200, {"status": "ok", "banned": True})
    assert hiv("/join_group", **tag) == (403, {"error": "Ki lettél tiltva erről a listáról.", "banned": True})
    assert hiv("/moderate_member", **dict(tilt, banned=False)) == (200, {"status": "ok", "banned": False})
    assert hiv("/moderate_member", **dict(tilt, requester_id="bela", banned=True)) == (
        403, {"error": "Csak az Alapító tilthat ki/engedhet vissza tagot."})
    assert hiv("/moderate_member", **dict(tilt, target_user_id="anna", banned=True)) == (
        400, {"error": "Az Alapítót nem lehet kitiltani."})
    assert hiv("/moderate_member", **dict(tilt, target_user_id="cili", banned=True)) == (
        404, {"error": "Ez a felhasználó nem tagja a listának."})
    assert hiv("/moderate_member", **dict(tilt, family_id="CCCCCC", banned=True)) == (
        404, {"error": "Nincs ilyen lista", "exists": False})
    assert hiv("/leave_group", user_id="bela") == (200, {"status": "left"})
    assert hiv("/leave_group", family_id="AAAAAA", user_id="cili") == (200, {"status": "left"})
    assert hiv("/leave_group", family_id="AAAAAA", user_id="bela") == (200, {"status": "left"})
    assert hiv("/leave_group", family_id="AAAAAA", user_id="anna") == (200, {"status": "owner_dissolved"})


# ---------------------------------------------------------------------------
# Az 1.0.83 mai hívásai (a mai kódon is zöld)
# ---------------------------------------------------------------------------

def test_az_1_0_83_hivasai_valtozatlanok(app, ora, ai):
    k = kep(app, "anna", app_user_id="$RCAnonymousID:abc")
    ts = ment(app, "AAAAAA", {"1": k}, base=0)
    belep(app, "AAAAAA", "bela")
    adat = lista(app, "AAAAAA").get_json()
    assert {x: adat[x] for x in ("exists", "timestamp", "member_count", "owner_id", "owner_name")} == {
        "exists": True, "timestamp": ts, "member_count": 2, "owner_id": "anna", "owner_name": "Alapító"}
    assert k in adat["list_data"]["items"][0]["unit"]
    assert app.get("/get_list?family_id=AAAAAA", headers=FEJLEC).get_json()["owner_id"] is None
    ora[0] += 1
    uj = ment(app, "AAAAAA", {"1": k, "2": None}, user="bela", base=ts)
    r = app.post("/sync_list", headers=FEJLEC, json=torzs("AAAAAA", {}, base=ts))
    assert r.status_code == 409 and r.get_json()["timestamp"] == uj
    tagok = app.get("/list_members?family_id=AAAAAA&user_id=anna", headers=FEJLEC).get_json()["members"]
    assert [(t["user_id"], t["is_owner"]) for t in tagok] == [("anna", True), ("bela", False)]
    for tilt in (True, False):
        assert app.post("/moderate_member", headers=FEJLEC, json={
            "family_id": "AAAAAA", "requester_id": "anna", "target_user_id": "bela",
            "banned": tilt}).get_json() == {"status": "ok", "banned": tilt}
    assert app.get("/ai_quota?app_user_id=t1", headers=FEJLEC).get_json()["remaining"] == 60
    assert app.post("/topup_credits", headers=FEJLEC,
                    json={"user_id": "t1", "transaction_id": "x"}).get_json()["credits_added"] == 20
    assert kilep(app, "AAAAAA", "bela") == "left"
    assert kilep(app, "AAAAAA", "anna") == "owner_dissolved"
    r = app.post("/sync_list", headers=FEJLEC, json=torzs("AAAAAA", {}, user="bela"))
    assert r.status_code == 410 and r.get_json()["deleted"] is True
