import os
import hmac
from flask import Flask, request, jsonify, Response, g
import openai
from openai import OpenAI
import base64
import json
import pymongo
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
import uuid
import certifi
from flask_socketio import SocketIO, join_room, leave_room, emit # <-- ÚJ: A Rádiótorony alkatrészei
from coupons import register_coupon_routes
import vedelem
from vedelem import Vedelem, szoveg, kod, nev, egesz, cim_kulcs, felhasznalo_kulcs, ujjlenyomat
import atexit
from contextlib import contextmanager
import re
import threading
import time
import igazolas

app = Flask(__name__)

# Egy kérés legfeljebb 5 MB (az app képei 1600 px-esek, ennél jóval kisebbek).
# Nagyobbra a Flask magától 413-at ad, mielőtt beolvasná.
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

# Ebből látszik kívülről (/latest_version), hogy melyik szerverkód fut.
SZERVER_VALTOZAT = "2026-11-06-igazolas"

# === ÚJ: RÁDIÓTORONY BEKAPCSOLÁSA (JAVÍTOTT VERZIÓ) ===
socketio = SocketIO(
    app, 
    cors_allowed_origins="*", 
    async_mode="threading",
    manage_session=False,    # <--- EZ AZ ÉLETMENTŐ SOR!
    ping_timeout=60, 
    ping_interval=25
)

# ==============================================================================
# 🛡️ BIZTONSÁGI PAJZS (KAPUŐR)
# ==============================================================================
# A kulcsok a Render környezeti változóiból jönnek, NEM a kódból:
#   BACKEND_API_KEY     — az új kulcs (az új app-verziók ezt küldik)
#   BACKEND_API_KEY_OLD — a régi kulcs, átmenetileg (a régi app-verziók miatt)
# Üres / hiányzó változó nem kerül be. Ha mindkettő hiányzik, a szerver fut,
# de minden védett végpont 401-et ad (üres kulccsal senki nem jut be).

def _env_key(name):
    v = (os.environ.get(name) or "").strip()
    return v or None

ACCEPTED_API_KEYS = [k for k in (_env_key("BACKEND_API_KEY"),
                                 _env_key("BACKEND_API_KEY_OLD")) if k]
if not ACCEPTED_API_KEYS:
    print("🚨 Nincs beállítva BACKEND_API_KEY / BACKEND_API_KEY_OLD: a védett végpontok zárva (401).")

# ==============================================================================
# 📱 LEGFRISSEBB APP VERZIÓ (kézzel frissítendő minden kiadás után!)
# Ezt a versionName-mel (pubspec.yaml "1.0.50+55" elejével) kell szinkronban
# tartani, NEM a buildNumberrel. Csak azután emeld, hogy a kiadás ténylegesen
# megjelent a Play Áruházban, különben olyan frissítésre figyelmeztetsz,
# ami még nem tölthető le.
# ==============================================================================
LATEST_VERSION = "1.0.84"

# Kulcs nélkül elérhető útvonalak:
#   /webhook                — a RevenueCat hívja, X-API-KEY nélkül; a végpont
#                             jelenleg NEM ellenőrzi a hívót (az Authorization
#                             fejlécet sem), csak naplóz (ai_naplo, "logged")
#   /admin_generate_coupons — saját ADMIN_SECRET védi (coupons.py)
#   /redeem                 — a Brevo emailekben kiküldött, böngészőből nyitott
#                             kattintható link, nincs hozzá X-API-KEY headere
#   /latest_version         — a frissítés-értesítés kulcscsere után is működjön
#                             (a régi kulccsal futó app-verzióknál is)
PUBLIC_PATHS = {'/', '/webhook', '/admin_generate_coupons', '/redeem', '/latest_version'}
PUBLIC_PREFIXES = ('/get_image/', '/socket.io/')

# ==============================================================================
# 🚦 TÚL SOK KÉRÉS ELLEN (vedelem.py; a számok ott, a SZABALYOK táblában)
# ==============================================================================

def _tiltas_naplo(adat):
    """Minden tiltás a Render naplójába és a vedelem_naplo gyűjteménybe kerül
    (30 napig). A cím és az azonosító helyett csak az ujjlenyomatuk."""
    print(f"🚦 Védelem: tiltás {adat['tiltas_mp'] // 60} percre – {adat['tipus']} "
          f"{adat['kulcs']}, terület: {adat['terulet']}, szabály: {adat['szabaly']}")
    vedelem_naplo.insert_one(dict(adat, ido=datetime.now(timezone.utc)))


VED = Vedelem(naplo=_tiltas_naplo)
_CF_FEJLEC_LATTUK = False


def kero_cim():
    """A kérő címének ujjlenyomata a Cloudflare fejlécéből, vagy None."""
    global _CF_FEJLEC_LATTUK
    c = cim_kulcs(request.headers.get('CF-Connecting-IP'))
    if c and not _CF_FEJLEC_LATTUK:
        _CF_FEJLEC_LATTUK = True
        print("ℹ️ Védelem: a Cloudflare címfejléce megérkezett, a címkorlátok élnek.")
    return c


def tul_sok(mp):
    valasz = jsonify({
        "error": "Túl sok kérés! 🚦\n\nKérlek, próbáld újra később.",
        "retry_after": int(mp),
    })
    valasz.headers['Retry-After'] = str(int(mp))
    return valasz, 429


def cim_korlat(*szabalyok):
    """A kérő címére vonatkozó szabályok; 429-es válasz vagy None."""
    c = kero_cim()
    if not c:
        return None
    for sz in szabalyok:
        mp = VED.esemeny(sz, c)
        if mp:
            return tul_sok(mp)
    return None


def cim_tiltva(terulet):
    """429-es válasz, ha a kérő címe ezen a területen tiltva van; különben None."""
    c = kero_cim()
    mp = VED.tiltva(c, terulet) if c else 0
    return tul_sok(mp) if mp else None


def felhasznalo_korlat(azonosito, *szabalyok):
    """Az azonosítóra vonatkozó szabályok (minden kérése, sok cím egyszerre,
    plusz a megadottak); 429-es válasz vagy None."""
    f = felhasznalo_kulcs(azonosito)
    c = kero_cim()
    if c:
        mp = VED.cim(f, c)
        if mp:
            return tul_sok(mp)
    for sz in ("f_osszes",) + szabalyok:
        mp = VED.esemeny(sz, f)
        if mp:
            return tul_sok(mp)
    return None


def felhasznalo_korlat_egy(azonosito, szabaly):
    """Egyetlen további szabály ugyanarra a kérésre (a felhasznalo_korlat()
    után, hogy a kérés ne számítson kétszer)."""
    mp = VED.esemeny(szabaly, felhasznalo_kulcs(azonosito))
    return tul_sok(mp) if mp else None


@app.before_request
def keresek_cimenkent():
    g.kezdet = time.monotonic()  # a legelső kapuőr: innen számít a FOTO_IDOKERET
    # A Socket.IO már élő kapcsolatának kérései (sid) nem számítanak, csak az
    # új kapcsolat; különben a régi, hosszú lekérdezéses mód is beleszámítana.
    if request.path.startswith('/socket.io/') and request.args.get('sid'):
        return
    return cim_korlat("ip_osszes")


def kero_json():
    """A kérés JSON-törzse szótárként; ha nem az (vagy hibás), üres szótár."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def hibas(uzenet="Hibás kérés."):
    return jsonify({"error": uzenet}), 400


@app.before_request
def require_api_key():
    if request.path in PUBLIC_PATHS or request.path.startswith(PUBLIC_PREFIXES):
        return

    client_key = (request.headers.get('X-API-KEY') or '').encode('utf-8')
    if not client_key or not any(hmac.compare_digest(client_key, k.encode('utf-8'))
                                 for k in ACCEPTED_API_KEYS):
        return jsonify({"error": "Hozzáférés megtagadva. Érvénytelen API kulcs!"}), 401

# ==============================================================================
# 🔒 KULCSOK ÉS ADATBÁZIS (Render Environment)
# ==============================================================================
API_KEY = os.environ.get("API_KEY")
# Csak a fotós AI használja; az újrapróbálás a foto_hivas() dolga.
client = OpenAI(api_key=API_KEY, max_retries=0)

MONGO_URI = os.environ.get("MONGO_URI")
mongo_client = MongoClient(MONGO_URI, tlsCAFile=certifi.where())
db = mongo_client["bevasarlo_adatbazis"]
kollekcio = db["listak"]
tagok_kollekcio = db["csoport_tagok"]
ai_naplo = db["ai_naplo"]
kepek_kollekcio = db["termek_kepek"]
kuponok_kollekcio = db["kuponok"]
# A törölt közös listák kódjai, lásd lista_torolve_jelol().
torolt_listak = db["torolt_listak"]
# A már feldolgozott +20 kép vásárlások (transaction_id), hogy ugyanaz
# kétszer ne íródjon jóvá (lásd /topup_credits).
topup_tranzakciok = db["topup_tranzakciok"]
try:
    topup_tranzakciok.create_index("transaction_id", unique=True)
except Exception as e:
    # Induláskor ne álljon le a szerver; a következő indításkor újra próbálja.
    print(f"🚨 topup_tranzakciok index hiba: {e}")
# A túl sok kérés miatti tiltások naplója (vedelem.py); 30 nap után törlődik.
vedelem_naplo = db["vedelem_naplo"]
try:
    vedelem_naplo.create_index("ido", expireAfterSeconds=30 * 24 * 3600)
except Exception as e:
    print(f"🚨 vedelem_naplo index hiba: {e}")
# Melyik telefon (RevenueCat-azonosító) milyen titkos kulccsal jelentkezett be
# először; mindkettő ujjlenyomat, lásd telefon_igazolt().
telefonok = db["telefonok"]
# A fióktörlések eredménye, hogy elveszett válasz után újra lehessen kérdezni.
fiok_torlesek = db["fiok_torlesek"]
try:
    # A fióktörlés után a keret miatt megmaradó, azonosító nélküli AI-bejegyzések
    # a bennük lévő "torlendo" időpontban törlődnek; a többit nem érinti.
    ai_naplo.create_index("torlendo", expireAfterSeconds=0)
    # A képtörlés zár alatt keres ezekre; index nélkül minden kép bájtjait végigolvasná.
    kepek_kollekcio.create_index("image_id")
    kepek_kollekcio.create_index("feltolto")
    fiok_torlesek.create_index("ido", expireAfterSeconds=30 * 24 * 3600)
except Exception as e:
    print(f"🚨 fióktörlés index hiba: {e}")
# A közös listák mentése és a képtörlés egyszerre csak egy kérésben futhat,
# különben az egyik telefon törölhetné azt a képet, amit a másik épp menteni fog.
# shortcut: egy folyamaton belül véd; több gunicorn workernél adatbázis-zár kell
lista_zar = threading.Lock()
# (legfeljebb ennyi mp várakozás a zárra, legfeljebb ennyi mp a zár alatti összes
# adatbázis-lépésre). Időkorlát nélkül egyetlen beragadt hívás minden vásárló
# mentését megállítaná. Az app a listánál 15, a fióktörlésnél 60 mp-ig vár, és
# előtte a Google kulcsainak letöltése is vihet 4 mp-et.
ZAR_IDO = {"lista": (3, 6), "fiok": (10, 20)}


class ZarFoglalt(Exception):
    pass


@contextmanager
def lista_zar_alatt(mi):
    """Végpontra téve az egész függvény a zár alatt fut (a kérés törzsét addigra
    az igazolas_jegyzes beolvasta, lassú telefonra tehát nem vár)."""
    varakozas, idokeret = ZAR_IDO[mi]
    if not lista_zar.acquire(timeout=varakozas):
        raise ZarFoglalt
    try:
        with pymongo.timeout(idokeret):
            yield
    finally:
        lista_zar.release()


@app.errorhandler(ZarFoglalt)
def zar_foglalt(_):
    """Semmi nem íródott; az app később újrapróbálja."""
    print("⏳ A közös zár foglalt, 503.")
    return jsonify({"error": "try_later"}), 503

# ==============================================================================
# 🔑 GOOGLE-IGAZOLÁS (igazolas.py): egyelőre csak ellenőrzés és számlálás
# ==============================================================================
# Az 1.0.81-es app az X-ID-TOKEN fejlécben elküldi a Google-bejelentkezés
# igazolását. Most még semmit nem utasítunk el miatta (a régi app nem küldi),
# csak számoljuk naponta és végpontonként az igazolas_szamlalo gyűjteményben
# (180 napig): jött-e, érvényes-e, és egyezik-e a kérés user_id-jével.
igazolas_szamlalo = db["igazolas_szamlalo"]
try:
    igazolas_szamlalo.create_index("letrejott", expireAfterSeconds=180 * 24 * 3600)
except Exception as e:
    print(f"🚨 igazolas_szamlalo index hiba: {e}")

IGAZOLAS = igazolas.Ellenorzo(
    cimzett=(os.environ.get("GOOGLE_WEB_CLIENT_ID") or "").strip() or igazolas.WEBES_KLIENS)
IGAZOLAS_SZAMLALO = igazolas.Szamlalo(igazolas_szamlalo)
atexit.register(IGAZOLAS_SZAMLALO.kiir)

# Az app ezeknél küldi az igazolást. Az érték: honnan jön a kérésben a
# Google-azonosító; None, ha a végpont a RevenueCat-azonosítóval dolgozik
# (azzal nincs mit összevetni, ott csak az érvényesség számít).
IGAZOLT_VEGPONTOK = {
    '/sync_list': lambda: kero_json().get('user_id'),
    '/get_list': lambda: request.args.get('user_id'),
    '/join_group': lambda: kero_json().get('user_id'),
    '/leave_group': lambda: kero_json().get('user_id'),
    '/list_members': lambda: request.args.get('user_id'),
    '/moderate_member': lambda: kero_json().get('requester_id'),
    '/ai_quota': None,
    '/analyze': None,
    '/upload_image': None,
    '/redeem_coupon': None,
    '/topup_credits': None,
}


def google_jel(sub):
    return "g:" + ujjlenyomat(sub)


def telefon_kulcsa():
    """A telefon titkos kulcsának ujjlenyomata, vagy None (a régi app nem küldi)."""
    kulcs = szoveg(request.headers.get("X-TELEFON-KULCS"), 64)
    return "t:" + ujjlenyomat(kulcs) if kulcs and len(kulcs) >= 32 else None


def telefon_igazolt(app_user_id):
    """True, ha a kérés a telefon saját kulcsával jött. A RevenueCat-azonosító
    nem titok (az app támogatási azonosítóként kiírja), ezért kell a kulcs.
    Az elsőként jelentkező kulcsot jegyezzük meg."""
    kulcs = telefon_kulcsa()
    if not app_user_id or not kulcs:
        return False
    telefonok.update_one({"_id": ujjlenyomat(app_user_id)},
                         {"$setOnInsert": {"kulcs": kulcs}}, upsert=True)
    return telefonok.find_one({"_id": ujjlenyomat(app_user_id)})["kulcs"] == kulcs


@app.before_request
def igazolas_jegyzes():
    """Csak számol: soha nem utasít el, és hiba esetén sem állítja meg a
    kérést. A kulcs nélküli és a címenkénti korlát miatt elutasított kérések
    ide már nem jutnak el (az előző két kapuőr megállítja őket)."""
    if request.path not in IGAZOLT_VEGPONTOK:
        return
    try:
        eredmeny = IGAZOLAS.ellenoriz(request.headers.get(igazolas.FEJLEC))
        kinyero = IGAZOLT_VEGPONTOK[request.path]
        azonosito = szoveg(kinyero()) if kinyero else None
        eset = igazolas.eset(eredmeny, azonosito, osszevetheto=kinyero is not None)
        csoport = {igazolas.EGYEZIK: "igazolt", igazolas.NINCS: "igazolas_nelkul"}.get(eset)
        IGAZOLAS_SZAMLALO.jegyez(request.path.strip('/'), eset,
                                 felhasznalo=azonosito, csoport=csoport)
    except Exception as e:
        print(f"🔑 Igazolás: számlálási hiba ({type(e).__name__}).")

# ==============================================================================
# 🔑 REVENUECAT SECRET KEY (modul-szinten, hogy a coupons.py is elérje)
# ==============================================================================
REVENUECAT_SECRET_KEY = os.environ.get("REVENUECAT_SECRET_KEY")

def encode_image(image_file):
    return base64.b64encode(image_file.read()).decode('utf-8')

@app.route('/', methods=['GET'])
def index():
    return "Bevasarlo Backend (Full Cloud Sync + AI + Images + WebSockets) is running!"

# ==============================================================================
# 📸 AI KÉPFELISMERÉS + OKOS KVÓTA RENDSZER
# ==============================================================================

TOPUP_PRODUCT_ID = "ai_topup_20"

def is_topup_product(prod_id):
    """
    True, ha a RevenueCat termékazonosító a +20 képes csomag. A Google Play
    azonosító jöhet simán ("ai_topup_20") vagy kiegészítéssel
    ("ai_topup_20:valami") — mindkettő számít, más termék nem.
    """
    return str(prod_id or "").split(":")[0] == TOPUP_PRODUCT_ID

class RevenueCatUnavailable(Exception):
    """A RevenueCat nem kérdezhető le (hálózat, hibás kulcs, szerverhiba).
    Ilyenkor NEM tudjuk, Pro-e a felhasználó: nem mondhatjuk, hogy elfogyott
    a kerete, és azt sem, hogy nincs előfizetése."""


def revenuecat_subscriber_url(app_user_id):
    """A RevenueCat ügyfél-címe. Az azonosító kódolva kerül bele, hogy egy
    "/" vagy "?" ne vihesse a kérést a titkos kulccsal más címre."""
    return ("https://api.revenuecat.com/v1/subscribers/"
            + urllib.parse.quote(app_user_id, safe=''))


def _tranzakcio_alap(tx):
    """A Play-rendelésszám megújítás nélküli része: "GPA.1-2-3-4..5" -> "GPA.1-2-3-4"."""
    return tx.split("..")[0] if isinstance(tx, str) and tx else None


_TX_NAPLOZVA = False


def revenuecat_lekerdez(app_user_id):
    """(is_pro, extra_quota, keret_kulcsok). Ha a RevenueCat nem válaszol
    rendesen, RevenueCatUnavailable-t dob. (Régen ilyenkor csendben "nem Pro"
    lett, amiből az app "elfogyott a képkereted" ablakot csinált.)

    keret_kulcsok: kikhez számít egy elemzett kép. Az azonosító mellett az
    előfizetés és a +20-as vásárlás azonosítója (ujjlenyomatként), hogy
    újratelepítés és "vásárlás visszaállítása" után (új azonosító, ugyanaz
    az előfizetés) a havi keret ne kezdődjön elölről."""
    global _TX_NAPLOZVA
    req = urllib.request.Request(revenuecat_subscriber_url(app_user_id))
    req.add_header('Authorization', f'Bearer {REVENUECAT_SECRET_KEY}')
    req.add_header('Content-Type', 'application/json')

    is_pro = False
    extra_quota = 0
    kulcsok = ["id:" + ujjlenyomat(app_user_id)]
    now = datetime.now(timezone.utc)

    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            # 201: a RevenueCat most hozta létre az ügyfelet (nincs vásárlása).
            if response.status not in (200, 201):
                raise RevenueCatUnavailable(f"HTTP {response.status}")
            data = json.loads(response.read().decode())
            subscriber = data.get("subscriber", {})
            subscriptions = subscriber.get("subscriptions") or {}

            entitlements = subscriber.get("entitlements", {})
            for ent_name, ent_data in entitlements.items():
                expires_date_str = ent_data.get("expires_date")
                aktiv = not expires_date_str
                if not aktiv:
                    expires_date = datetime.strptime(expires_date_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    aktiv = expires_date > now
                if aktiv:
                    is_pro = True
                    elofizetes = subscriptions.get(ent_data.get("product_identifier")) or {}
                    alap = _tranzakcio_alap(elofizetes.get("store_transaction_id"))
                    if alap:
                        kulcsok.append("tx:" + ujjlenyomat(alap))
                    if not _TX_NAPLOZVA:
                        _TX_NAPLOZVA = True
                        print(f"ℹ️ AI-keret: az előfizetés azonosítója "
                              f"{'megvan' if alap else 'NINCS meg'} a RevenueCat válaszában.")
                    break

            # A non_subscriptions kulcsa a termékazonosító; CSAK a +20
            # képes csomag ad képet (a kávé és más egyszeri vásárlás nem).
            non_subs = subscriber.get("non_subscriptions", {})
            for prod_id, purchases in non_subs.items():
                if not is_topup_product(prod_id):
                    continue
                for p in purchases:
                    p_date_str = p.get("purchase_date")
                    if p_date_str:
                        p_date = datetime.strptime(p_date_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                        if p_date > now - timedelta(days=30):
                            extra_quota += 20
                            tx = p.get("store_transaction_id") or p.get("id")
                            if isinstance(tx, str) and tx:
                                kulcsok.append("tx:" + ujjlenyomat(tx))

    except RevenueCatUnavailable:
        raise
    except Exception as e:
        print(f"🚨 RevenueCat hiba: {type(e).__name__}: {e}")
        raise RevenueCatUnavailable(str(e)) from e

    return is_pro, extra_quota, kulcsok


def get_user_status(app_user_id):
    """(is_pro, extra_quota), lásd revenuecat_lekerdez()."""
    is_pro, extra_quota, _ = revenuecat_lekerdez(app_user_id)
    return is_pro, extra_quota

AI_PRO_MONTHLY_QUOTA = 60

# A fotós AI választható modelljei: (a hívás beállításai, a kép beállításai).
# A Luna gondolkodó modell: a max_tokens-t nem fogadja, és a gondolkodás is a
# válaszhatárba számít, ezért kell neki a bővebb határ.
FOTO_MODELLEK = {
    "gpt-4o": ({"max_tokens": 300}, {}),
    "gpt-6-luna": ({"max_completion_tokens": 4000, "reasoning_effort": "low"},
                   {"detail": "high"}),
}


def foto_modell_env(ertek):
    """A FOTO_MODELL értéke; hiányzó vagy ismeretlen értéknél a gpt-4o."""
    modell = (ertek or "").strip() or "gpt-4o"
    if modell not in FOTO_MODELLEK:
        print("🚨 Ismeretlen FOTO_MODELL a beállításokban, marad a gpt-4o.")
        return "gpt-4o"
    return modell


FOTO_MODELL = foto_modell_env(os.environ.get("FOTO_MODELL"))
# Ezeknél az app_user_id-knál a Luna fut, mindenki másnál a FOTO_MODELL.
FOTO_PROBA_AZONOSITOK = {a.strip() for a in (os.environ.get("FOTO_PROBA_AZONOSITOK") or "").split(",") if a.strip()}


# Ennyi mp-e van egy képelemzésnek a kérés elejétől, az előfizetés
# ellenőrzésével együtt. Az app 90 mp-nél feladja; ami utána készülne el, azt a
# vásárló nem látná, mégis levonnánk a keretéből.
FOTO_IDOKERET = 70

# Amiből az app eredményt mutat. A multi_condition egymagában nem elég: az app
# csak a price_multi mellé írja ki, különben "Sikertelen elemzés" lesz.
FOTO_LATHATO_MEZOK = ("product_name", "packaging", "price_single", "price_multi", "unit_price")


def foto_hasznalhato(eredmeny):
    return isinstance(eredmeny, dict) and any(
        eredmeny.get(m) is not None and str(eredmeny[m]).strip() for m in FOTO_LATHATO_MEZOK)


def foto_hivas(hatarido, **keres):
    """Az AI válasza; átmeneti hibánál egyszer újrapróbálja, a maradék időből."""
    for utolso in (False, True):
        maradek = hatarido - time.monotonic()
        if maradek <= 0:
            raise TimeoutError("lejárt az időkeret")
        try:
            return client.chat.completions.create(timeout=maradek, **keres)
        except Exception as e:
            kod = getattr(e, "status_code", None) or 0
            atmeneti = isinstance(e, openai.APIConnectionError) or kod in (408, 409, 429) or kod >= 500
            if utolso or not atmeneti:
                raise
            print(f"📸 Képelemzés: átmeneti hiba ({type(e).__name__}), újrapróbálás.")
            time.sleep(1)


def foto_naplo(modell, kezdet, valasz):
    """Egy képelemzés a naplóba: modell, idő (az AI-é és a kérés elejétől),
    felhasznált mennyiség. Kép, terméknév, azonosító nem kerül bele. A jó
    választ a napló hibája nem buktathatja el."""
    try:
        most = time.monotonic()
        u = getattr(valasz, "usage", None)
        reszlet = getattr(u, "completion_tokens_details", None)
        print(f"📸 Képelemzés: {modell}, AI {most - kezdet:.1f} mp, összesen {most - g.kezdet:.1f} mp, "
              f"be {getattr(u, 'prompt_tokens', '?')}, ki {getattr(u, 'completion_tokens', '?')} "
              f"(gondolkodás {getattr(reszlet, 'reasoning_tokens', '?')}), "
              f"vége: {valasz.choices[0].finish_reason}")
    except Exception as e:
        print(f"📸 Képelemzés: {modell}, naplózási hiba ({type(e).__name__}).")


def ai_monthly_usage(app_user_id, now, kulcsok=()):
    """Az elmúlt 30 nap felhasznált képei. CSAK a sikeres képelemzés számít:
    az ai_naplo-ban más bejegyzés is "success" (pl. a +20 vásárlás naplója,
    topup_purchase), ami nélkül minden +20 vásárlás csak +19-et ért.

    Egy kép akkor is számít, ha más azonosítóval, de ugyanazzal az
    előfizetéssel készült (keret_kulcsok, lásd revenuecat_lekerdez), vagy ha
    az azonosító adatait azóta törölték (/delete_user_data)."""
    feltetel = [{"app_user_id": app_user_id}]
    if kulcsok:
        feltetel.append({"keret_kulcsok": {"$in": list(kulcsok)}})
    return ai_naplo.count_documents({
        "$or": feltetel,
        "action": "analyze_image",
        "timestamp": {"$gte": now - timedelta(days=30)},
        "status": "success"
    })


def ai_kero_azonosito(ertek):
    """Az AI-végpontok azonosítója (RevenueCat), vagy None, ha hiányzik/hibás."""
    return szoveg(ertek)


def ai_korlat(app_user_id):
    """Az AI-végpontok közös kéréskorlátja: cím és felhasználó."""
    return (cim_korlat("ip_ai")
            or felhasznalo_korlat(app_user_id, "f_ai_keres"))


def ai_total_quota(is_pro, extra_quota):
    """A 30 napos keret: Pro-nak 60, plusz minden 30 napon belüli +20."""
    return (AI_PRO_MONTHLY_QUOTA if is_pro else 0) + extra_quota


@app.route('/ai_quota', methods=['GET'])
def ai_quota():
    """A megmaradt AI-képek száma (az app ezt mutatja a "X/60 kép"
    címkén). A szerver az igazság forrása; a kliens csak tárolja."""
    app_user_id = ai_kero_azonosito(request.args.get('app_user_id'))
    if not app_user_id:
        return jsonify({"error": "Hiányzó azonosító!"}), 400
    tiltas = ai_korlat(app_user_id)
    if tiltas:
        return tiltas
    telefon_igazolt(app_user_id)  # az első kulcs bejegyzése
    try:
        is_pro, extra_quota, kulcsok = revenuecat_lekerdez(app_user_id)
    except RevenueCatUnavailable:
        return jsonify({"error": "subscription_check_failed"}), 503
    total = ai_total_quota(is_pro, extra_quota)
    used = ai_monthly_usage(app_user_id, datetime.now(timezone.utc), kulcsok)
    return jsonify({
        "remaining": max(total - used, 0),
        "total": total,
        "is_pro": is_pro,
    }), 200


@app.route('/analyze', methods=['POST'])
def analyze_image():
    app_user_id = ai_kero_azonosito(request.form.get('app_user_id'))

    if not app_user_id:
         return jsonify({"error": "Hiányzó azonosító!"}), 400

    tiltas = ai_korlat(app_user_id)
    if tiltas:
        return tiltas
    telefon_igazolt(app_user_id)  # az első kulcs bejegyzése

    # Egy azonosítóval egyszerre egy elemzés fut. Enélkül sok, egyszerre
    # beküldött kép mind átjutna az 5/perc és a havi keret ellenőrzésén,
    # mert a naplóba csak az elemzés végén kerülnek be.
    futo = felhasznalo_kulcs(app_user_id)
    if not VED.elkezd(futo):
        return jsonify({
            "error": "Túl sok kérés! 🚦\n\nKérlek, várj egy picit (kb. 1 percet) a következő kép elemzése előtt!"
        }), 429
    try:
        return _analyze_image(app_user_id)
    finally:
        VED.befejez(futo)


def _analyze_image(app_user_id):
    now = datetime.now(timezone.utc)

    # Hibakódok az appnak ("error"), emberi szöveg a "message"-ben:
    #   503 subscription_check_failed — a RevenueCat nem kérdezhető le
    #   403 not_pro                   — nincs Pro és nincs +20 kerete
    #   403 quota_exhausted           — elfogyott a képkeret
    # A régi app (1.0.78) csak a státuszkódot nézi: 403-ra a +20 ablakot
    # mutatja (mint eddig), 503-ra általános "próbáld újra" üzenetet.
    try:
        is_pro, extra_quota, kulcsok = revenuecat_lekerdez(app_user_id)
    except RevenueCatUnavailable:
        return jsonify({
            "error": "subscription_check_failed",
            "message": "Most nem sikerült ellenőrizni az előfizetésedet. Kérlek, próbáld újra később!"
        }), 503

    if not is_pro and extra_quota == 0:
        return jsonify({
            "error": "not_pro",
            "message": "Prémium funkció 💎\n\nAz AI képfelismerés használatához Pro előfizetés szükséges. Kérlek, válts Prémiumra a beállításokban!"
        }), 403

    one_minute_ago = now - timedelta(minutes=1)
    recent_requests = ai_naplo.count_documents({
        "app_user_id": app_user_id,
        "timestamp": {"$gte": one_minute_ago}
    })

    if recent_requests >= 5:
        return jsonify({
            "error": "Túl sok kérés! 🚦\n\nKérlek, várj egy picit (kb. 1 percet) a következő kép elemzése előtt!"
        }), 429

    monthly_usage = ai_monthly_usage(app_user_id, now, kulcsok)
    total_quota = ai_total_quota(is_pro, extra_quota)

    if monthly_usage >= total_quota:
        return jsonify({
            "error": "quota_exhausted",
            "remaining": 0,
            "total": total_quota,
            "message": f"Kimerítetted a keretedet! 🔒\n\nElhasználtad a rendelkezésre álló {total_quota} db AI fotódat az elmúlt 30 napban. Vásárolj extra csomagot a folytatáshoz!"
        }), 403

    if 'image' not in request.files: return jsonify({"error": "Nincs kép"}), 400

    # Óránként legfeljebb ennyi kép mehet elemzésre (vedelem.py, f_ai_kep).
    tiltas = felhasznalo_korlat_egy(app_user_id, "f_ai_kep")
    if tiltas:
        return tiltas

    image = request.files['image']
    base64_image = encode_image(image)

    modell = "gpt-6-luna" if app_user_id in FOTO_PROBA_AZONOSITOK else FOTO_MODELL
    hivas_beallitas, kep_beallitas = FOTO_MODELLEK[modell]
    kezdet = time.monotonic()
    hatarido = g.kezdet + FOTO_IDOKERET

    try:
        response = foto_hivas(
            hatarido,
            model=modell,
            messages=[
                {
                    "role": "system",
                    "content": """
                    Te egy profi magyar áruházi adatfeldolgozó AI vagy.
                    A feladatod: Kinyerni az adatokat egy termék fotójáról.
                    
                    A következő adatokat keresd meg és add vissza SZIGORÚAN JSON formátumban:
                    1. "product_name": A termék pontos neve (Márka + Típus).
                    2. "packaging": Kiszerelés (pl. "500 g", "1,5 l", "10 db"). Ha nincs, legyen "".
                    3. "price_single": Az 1 darabos ár. CSAK SZÁM! (pl. 1299).
                    4. "price_multi": A több darabos ár (pl. "2 db esetén"). CSAK SZÁM! Ha nincs, legyen "".
                    5. "multi_condition": A feltétel (pl. "2 db esetén"). Ha nincs, legyen "".
                    6. "unit_price": Egységár (pl. "2499 Ft/kg"). Ezt szövegesen hagyd meg.

                    Válasz formátum (JSON):
                    {
                        "product_name": "...",
                        "packaging": "...",
                        "price_single": "...",
                        "price_multi": "...",
                        "multi_condition": "...",
                        "unit_price": "..."
                    }
                    """
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Elemezd a képet és add vissza a JSON-t!"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{base64_image}",
                                **kep_beallitas
                            }
                        },
                    ],
                }
            ],
            response_format={"type": "json_object"},
            **hivas_beallitas
        )
        foto_naplo(modell, kezdet, response)

        # Levágott, használhatatlan vagy elkésett válasz: hibaüzenet, a
        # keretből nem von le.
        if response.choices[0].finish_reason == "length":
            raise ValueError("levágott válasz")
        parsed_result = json.loads(response.choices[0].message.content or "")
        if not foto_hasznalhato(parsed_result):
            raise ValueError("nincs használható adat")
        if time.monotonic() > hatarido:
            raise TimeoutError("lejárt az időkeret")

        ai_naplo.insert_one({
            "app_user_id": app_user_id,
            "keret_kulcsok": kulcsok,
            "timestamp": now,
            "action": "analyze_image",
            "status": "success"
        })
        monthly_usage += 1

        maradek = total_quota - monthly_usage
        if monthly_usage in [20, 40, 55]:
            parsed_result["warning"] = f"Még {maradek} fotód maradt a havi AI keretedből!"

        # Az app ebből frissíti a "X/60 kép" címkét (a régi app nem nézi).
        parsed_result["remaining"] = max(maradek, 0)
        parsed_result["total"] = total_quota

        return jsonify(parsed_result), 200

    except Exception as e:
        ai_naplo.insert_one({
            "app_user_id": app_user_id,
            "timestamp": now,
            "action": "analyze_image",
            "status": "error",
            "error_msg": str(e)[:500]
        })
        # A részletes hiba csak a naplóba kerül, az appnak általános szöveg.
        print(f"🚨 Képelemzési hiba: {type(e).__name__}, {modell}, {time.monotonic() - kezdet:.1f} mp")
        return jsonify({"error": "Most nem sikerült az elemzés. Kérlek, próbáld újra később!"}), 500

# ==============================================================================
# ☁️ KÉP TÁROLÁS ÉS KISZOLGÁLÁS
# ==============================================================================

def kep_tipusa(adat):
    """A kép típusa a fájl eleje alapján (nem a küldő szerint), vagy None,
    ha nem kép. Az app JPEG-et küld (a fájltípust nem adja meg); a régi
    képek között PNG, WebP, GIF és HEIC is lehet."""
    if not isinstance(adat, (bytes, bytearray)) or len(adat) < 12:
        return None
    if adat[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if adat[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if adat[:4] == b"RIFF" and adat[8:12] == b"WEBP":
        return "image/webp"
    if adat[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if adat[4:8] == b"ftyp" and adat[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
        return "image/heic"
    return None


KEP_AZONOSITO = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@app.route('/upload_image', methods=['POST'])
def upload_image():
    tiltas = cim_korlat("ip_kep_ora", "ip_kep_nap")
    if tiltas:
        return tiltas

    if 'image' not in request.files:
        return jsonify({"error": "Nincs kép a kérésben"}), 400

    image_file = request.files['image']
    image_data = image_file.read()

    if len(image_data) > 500 * 1024:
        return jsonify({"error": "A kép túl nagy! Maximum 500KB engedélyezett."}), 400

    # Csak valódi kép mehet be: egy HTML- vagy SVG-fájl a szerver címéről
    # kiszolgálva weboldalként futna (pl. adathalászat a mi címünkön).
    tipus = kep_tipusa(image_data)
    if not tipus:
        return jsonify({"error": "Ez a fájl nem kép."}), 400

    # Az új app maga adja a kép azonosítóját (a fájl a telefonján már ezen a néven
    # van), a régi nem küld ilyet.
    image_id = request.form.get('image_id')
    if image_id is None:
        image_id = str(uuid.uuid4())
    elif not KEP_AZONOSITO.fullmatch(image_id):
        return hibas("Hibás képazonosító.")

    # Ki töltötte fel (ujjlenyomat): a fióktörlés ebből tudja, mi az övé.
    telefon_igazolt(szoveg(request.form.get('app_user_id')))
    igazolt = IGAZOLAS.ellenoriz(request.headers.get(igazolas.FEJLEC))
    feltolto = google_jel(igazolt.sub) if igazolt.allapot == igazolas.ERVENYES else telefon_kulcsa()

    # Meglévő képet soha nem ír felül. Ugyanannak az újraküldése siker: az app
    # elveszett válasz után nem tudja, hogy felment-e.
    uj = kepek_kollekcio.update_one({"image_id": image_id}, {"$setOnInsert": {
        "image_data": image_data,
        "content_type": tipus,
        "created_at": datetime.now(timezone.utc),
        **({"feltolto": feltolto} if feltolto else {})
    }}, upsert=True).upserted_id is not None
    if not uj and not kepek_kollekcio.count_documents({"image_id": image_id, "image_data": image_data}):
        return jsonify({"error": "Ezen az azonosítón már más kép van."}), 409

    host_url = request.host_url.rstrip('/')
    image_url = f"{host_url}/get_image/{image_id}"

    return jsonify({"status": "success", "image_url": image_url}), 200

@app.route('/get_image/<image_id>', methods=['GET'])
def get_image(image_id):
    if not szoveg(image_id, 64):
        return "Kép nem található", 404
    kep_dok = kepek_kollekcio.find_one({"image_id": image_id})

    if not kep_dok:
        return "Kép nem található", 404

    # A típust a tartalomból állapítjuk meg (a régi bejegyzéseknél a küldő
    # adta meg, ami bármi lehetett). Ami nem kép, az letöltendő fájl lesz,
    # és a böngésző nem futtatja.
    adat = kep_dok.get("image_data") or b""
    tipus = kep_tipusa(adat)
    response = Response(adat, mimetype=tipus or "application/octet-stream")
    if not tipus:
        response.headers['Content-Disposition'] = 'attachment'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    response.headers['Cache-Control'] = 'no-store'
    return response

# ==============================================================================
# 🛡️ TAGSÁG / KITILTÁS SEGÉDFÜGGVÉNY
# ==============================================================================
#
# ÚJ, 2026.08.29-i MÓDOSÍTÁS — VALÓDI TAGSÁG-ELLENŐRZÉS BEVEZETÉSE
#
# EDDIG: aki ismerte a 6 karakteres kódot, korlátlanul írhatott/olvashatott —
#        a szerver soha nem ellenőrizte, hogy a kérő valóban regisztrált
#        tagja-e a listának. Ez azt jelentette, hogy egy kitiltás/kizárás
#        funkció önmagában csak díszlet lett volna: a kitiltott fél a kóddal
#        továbbra is hozzáférne, ha a szerver nem venné ezt figyelembe.
#
# MOSTANTÓL: minden MEGLÉVŐ lista írásakor, és a kliens által kifejezetten
#            "folyamatos szinkronként" jelzett olvasásakor (lásd /get_list),
#            a szerver megnézi: a kérő user_id-nak van-e tagsági bejegyzése,
#            és nincs-e kitiltva. Ha nincs bejegyzés, vagy ki van tiltva,
#            403-at ad vissza.
#
# FONTOS, SZÁNDÉKOS KIVÉTEL: az ELŐNÉZETI lekérdezés (amikor valaki még csak
#            megnézi, kié egy kód, mielőtt csatlakozna) NEM küld user_id-t —
#            ez marad mindenki számára nyitott, hiszen még nem is tag.
#            Ez a kliens felelőssége: csak a already-csatlakozott, folyamatos
#            szinkron küldjön user_id-t a /get_list hívásakor.
#
# VISSZAFELÉ KOMPATIBILIS: ha egy régebbi app-verzió egyáltalán nem küld
#            user_id-t olvasáskor, nem ellenőrzünk nála — az írás (/sync_list)
#            viszont már most is mindig kap user_id-t minden verziónál, ott
#            az ellenőrzés azonnal, kivétel nélkül érvényes.
# ==============================================================================

#
# 2026.11.06-I MÓDOSÍTÁS (biztonsági átnézés):
#   - Meglévő lista írásához a user_id KÖTELEZŐ (eddig nélküle bárki írhatott).
#     Minden appverzió küldi (az app feltöltés nélkül marad, ha nincs fiókja).
#   - Az előnézet (user_id nélküli /get_list) nem adja ki az Alapító
#     azonosítóját, csak a nevét: az azonosítóval bárki Alapítónak adhatta ki
#     magát (lista feloszlatása, tagok kitiltása). A tag a saját, user_id-s
#     lekérdezésében továbbra is megkapja.
#   - Az előnézet listaadata marad: a régi app (1.0.80) a csatlakozáskor ebből
#     építi fel a listát. Ezért a kitiltott tag user_id nélkül még olvashat;
#     ez a Google-igazolás kötelezővé tételével zárul le.
# ==============================================================================

def tagsag_tiltva(family_id, user_id):
    """
    True, ha a user_id-t BLOKKOLNI kell: nincs tagsági bejegyzése ehhez a
    listához, VAGY ki van tiltva. Ha nincs user_id megadva, nem blokkolunk
    (csak az előnézetnél fordulhat elő, lásd fenti megjegyzés; az írás
    user_id nélkül el sem jut idáig).
    """
    if not user_id:
        return False
    tag = tagok_kollekcio.find_one({"family_id": family_id, "user_id": user_id})
    if tag is None:
        return True
    return bool(tag.get("banned", False))


# Egy közös lista legfeljebb ennyi tétel és ennyi bájt (JSON-ként). Az app
# fájlmegnyitása is 5000 tételig enged; egy valódi lista ennek töredéke.
MAX_TETEL = 5000
MAX_LISTA_BAJT = 1024 * 1024


def lista_hibaja(list_data):
    """None, ha a feltöltött lista rendben van; különben (üzenet, kód)."""
    if not isinstance(list_data, dict):
        return "Hibás lista.", 400
    items = list_data.get("items", [])
    if not isinstance(items, list) or not all(isinstance(t, dict) for t in items):
        return "Hibás lista.", 400
    if len(items) > MAX_TETEL:
        return f"A lista túl hosszú (legfeljebb {MAX_TETEL} tétel).", 413
    try:
        meret = len(json.dumps(list_data, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return "Hibás lista.", 400
    if meret > MAX_LISTA_BAJT:
        return "A lista túl nagy.", 413
    return None


KEP_CIM = re.compile(r"/get_image/([\w-]{1,64})")


def kep_azonositok(list_data):
    """A listában hivatkozott, nálunk tárolt képek azonosítói. A tétel
    egységében vannak: "db:::https://…", a régi appnál "db@@@https://…"."""
    azonositok = set()
    items = list_data.get("items") if isinstance(list_data, dict) else None
    for item in items if isinstance(items, list) else []:
        unit = item.get("unit", "") if isinstance(item, dict) else ""
        if isinstance(unit, str):
            azonositok.update(KEP_CIM.findall(unit))
    return azonositok


def kozos_listan(kepek, kiveve=()):
    """A kepek közül azok, amelyek a kiveve listákon kívül rajta vannak egy
    közös listán."""
    if not kepek:
        return set()
    # shortcut: minden fotós listát végignéz; több ezer listánál index kell
    talalt = set()
    for lista in kollekcio.find({"list_data.items.unit": {"$regex": "/get_image/"},
                                 "family_id": {"$nin": list(kiveve)}},
                                {"list_data.items.unit": 1}):
        talalt |= kep_azonositok(lista.get("list_data"))
    return kepek & talalt


def lekerult_kepek(regi, uj, levett):
    """A mentéssel a listáról lekerült képek: (törölhető, áthelyezett, jel
    nélküli). Törölhető, amelyiknek a tételét törölték, vagy amelyikről az app
    külön jelezte (levett), hogy levették vagy kicserélték. A többi marad: az
    1.0.83 hálózati hibánál is leveszi a kép címét a tételről."""
    maradt = kep_azonositok(uj)
    tetelek = {t["id"] for t in uj.get("items", []) if isinstance(t.get("id"), str)}
    torolt_tetelek = uj.get("_deletedIds") if isinstance(uj.get("_deletedIds"), list) else []
    athelyezett_tetelek = uj.get("movedItems") if isinstance(uj.get("movedItems"), dict) else {}
    torolheto, athelyezett, jel_nelkul = set(), set(), set()
    for tetel in regi.get("items", []):
        kepek = kep_azonositok({"items": [tetel]}) - maradt
        if not kepek:
            continue
        if tetel.get("id") in athelyezett_tetelek:
            athelyezett |= kepek
        elif tetel.get("id") in tetelek:
            torolheto |= kepek & levett
            jel_nelkul |= kepek - levett
        elif tetel.get("id") in torolt_tetelek:
            torolheto |= kepek
        else:
            jel_nelkul |= kepek
    return torolheto - athelyezett - jel_nelkul, athelyezett, jel_nelkul


def lekerult_kepek_torlese(regi, uj, levett, privat):
    """A lista sikeres mentése UTÁN hívandó; hibája a mentést nem érinti.
    privat: a mentő app szerint privát listára tett képek, a fájljuk nála megvan."""
    try:
        torolheto, athelyezett, jel_nelkul = lekerult_kepek(regi or {}, uj, levett)
        torolheto |= (athelyezett & privat) - jel_nelkul
        torolheto -= kozos_listan(torolheto)
        if torolheto:
            kepek_kollekcio.delete_many({"image_id": {"$in": list(torolheto)}})
        if torolheto or athelyezett or jel_nelkul:
            print(f"🖼️ Lekerült képek: törölt {len(torolheto)}, "
                  f"áthelyezett {len(athelyezett)}, jel nélkül {len(jel_nelkul)}")
    except Exception as e:
        print(f"🚨 Képtörlési hiba a mentés után: {type(e).__name__}")


def hianyzo_kepek(list_data):
    """A listán lévő képek közül azok, amelyek nálunk nincsenek meg: az app ezeket
    pótolja. None, ha most nem tudjuk; a mentést a hiba nem érinti."""
    try:
        kepek = kep_azonositok(list_data)
        if kepek:
            kepek -= {k["image_id"] for k in kepek_kollekcio.find(
                {"image_id": {"$in": list(kepek)}}, {"image_id": 1})}
        return sorted(kepek)
    except Exception as e:
        print(f"🚨 A hiányzó képek keresése nem sikerült: {type(e).__name__}")
        return None


def aktiv_tagok_szama(family_id):
    """
    A ténylegesen aktív (nem kitiltott) tagok száma — 2026.08.29-től ez a
    valós, felhasználóknak megjelenített taglétszám alapja, NEM az összes
    valaha regisztrált tag (ami a kitiltottakat is tartalmazná).
    """
    return tagok_kollekcio.count_documents(
        {"family_id": family_id, "banned": {"$ne": True}}
    )


def lista_torolve_jelol(family_id):
    """
    Megjegyzi, hogy ezt a kódot töröltük. A lista törlése ELŐTT kell hívni: ha
    utána a törlés elakad, a lista él tovább, és a bejegyzés nem zavar, mert
    minden végpont előbb magát a listát keresi.

    Miért kell: akinek az appja nem kapta meg a törlés értesítését (nem futott,
    nem volt internetje), az a következő feltöltésével újra létrehozná a listát.
    A feltöltésből ez nem különböztethető meg egy új listától, ezért a szervernek
    emlékeznie kell. Személyes adatot nem tárol. Nem jár le, mert egy telefon
    hónapokig lehet kikapcsolva.

    A lista képeinek azonosítóját is ide jegyzi egy későbbi takarításhoz: a képek
    most maradnak, mert a tagok privát listáján még kellhetnek.
    """
    if not family_id:
        return
    lista = kollekcio.find_one({"family_id": family_id}, {"list_data.items.unit": 1}) or {}
    kepek = sorted(kep_azonositok(lista.get("list_data")))
    torolt_listak.update_one(
        {"family_id": family_id},
        {"$setOnInsert": {"deleted_at": int(datetime.now(timezone.utc).timestamp() * 1000)},
         **({"$addToSet": {"kepek": {"$each": kepek}}} if kepek else {})},
        upsert=True
    )


def lista_torolve(family_id):
    """True, ha ezt a kódot korábban töröltük (lásd lista_torolve_jelol)."""
    return bool(family_id) and torolt_listak.find_one({"family_id": family_id}) is not None


# ==============================================================================
# ☁️ LISTA SZINKRONIZÁCIÓ (+ KUKÁSAUTÓ ÉS ALAPÍTÓ RÖGZÍTÉSE)
# ==============================================================================
#
# (A szerver-oldali időbélyeg és ütközés-védelem korábbi megjegyzése változatlan.)
# ==============================================================================
@app.route('/sync_list', methods=['POST'])
def sync_list():
    data = kero_json()
    family_id = kod(data.get('family_id'))
    if not family_id: return jsonify({"error": "Nincs id"}), 400
    user_id = szoveg(data.get('user_id'))
    if not user_id:
        return jsonify({"error": "Hiányzó azonosító!"}), 400

    list_data = data.get('list_data')
    hiba = lista_hibaja(list_data)
    if hiba:
        return jsonify({"error": hiba[0]}), hiba[1]

    base_timestamp = data.get('base_timestamp')
    if base_timestamp is not None and egesz(base_timestamp) is None:
        return hibas()

    tiltas = felhasznalo_korlat(user_id)
    if tiltas:
        return tiltas

    # Az új app jelzi, melyik fotót vették le vagy cserélték ki szándékosan.
    levett = kep_jelek(data.get('levett_kepek'))
    # És azt is, melyiket tette át privát listára úgy, hogy a fájl nála megvan.
    privat = kep_jelek(data.get('privat_kepek'))

    return _lista_mentese(family_id, user_id, list_data, base_timestamp, levett, privat)


def kep_jelek(ertek):
    return {k for k in ertek[:500] if isinstance(k, str)} if isinstance(ertek, list) else set()


@lista_zar_alatt("lista")
def _lista_mentese(family_id, user_id, list_data, base_timestamp, levett, privat):
    """A /sync_list zár alatti része: az ütközés-ellenőrzéstől a képtörlésig."""
    regi_csalad = kollekcio.find_one({"family_id": family_id})

    # Új közös lista: óránként legfeljebb ennyi címenként és felhasználónként.
    if not regi_csalad and not lista_torolve(family_id):
        tiltas = cim_korlat("ip_uj_lista") or felhasznalo_korlat_egy(user_id, "f_uj_lista")
        if tiltas:
            return tiltas

    # Törölt listát nem hozunk létre újra, akármelyik appverzió kéri. Élő
    # listánál ez nem fut le. Az új app a 410-ből tudja, hogy priváttá tegye a
    # listát; a régi app sima hibának veszi, és a tartalom nála megmarad.
    if not regi_csalad and lista_torolve(family_id):
        return jsonify({
            "error": "Ezt a közös listát törölték.",
            "exists": False,
            "deleted": True
        }), 410

    # ÚJ: tagság/kitiltás-ellenőrzés — csak MEGLÉVŐ listánál. Új lista
    # létrehozásakor (regi_csalad is None) nincs mit ellenőrizni, hiszen
    # ekkor jön létre az Alapító tagsága is, lentebb.
    if regi_csalad and tagsag_tiltva(family_id, user_id):
        return jsonify({
            "error": "Nincs jogosultságod ehhez a listához.",
            "banned": True
        }), 403

    if regi_csalad:
        db_timestamp = regi_csalad.get("timestamp", 0)

        if base_timestamp is not None and base_timestamp != db_timestamp:
            print(f"⚠️ Ütközés! A kliens {base_timestamp} alapján mentett, "
                  f"de a szerveren jelenleg {db_timestamp} van (family_id={family_id}). "
                  f"Ez akkor is jelentkezik, ha a kliens 'base_timestamp'-je NAGYOBB, "
                  f"mint a szerveré — enélkül egy hibás/manipulált kliens megkerülhetné "
                  f"az ütközés-védelmet egy 'jövőbeli' értékkel.")
            # ÚJ, 2026.08.29: itt is a VALÓS, aktív taglétszámot adjuk vissza,
            # nem az összes valaha regisztráltat.
            conflict_member_count = aktiv_tagok_szama(family_id)
            return jsonify({
                "status": "conflict",
                "message": "Közben más frissítette a listát. Frissülj, majd próbáld újra.",
                "list_data": regi_csalad.get("list_data"),
                "timestamp": db_timestamp,
                "member_count": conflict_member_count
            }), 409

    # A szerver saját, aktuális ideje — SOHA nem a kliens órája.
    server_timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)

    kollekcio.update_one({"family_id": family_id},
                         {
                             "$set": {"list_data": list_data, "timestamp": server_timestamp},
                             "$setOnInsert": {"owner_id": user_id}
                         },
                         upsert=True)

    tagok_kollekcio.update_one(
        {"family_id": family_id, "user_id": user_id},
        {"$setOnInsert": {"user_name": "Alapító", "joined_at": server_timestamp, "banned": False}},
        upsert=True
    )

    if regi_csalad:
        lekerult_kepek_torlese(regi_csalad.get("list_data"), list_data, levett, privat)
    hianyzo = hianyzo_kepek(list_data)

    socketio.emit('list_updated', {"family_id": family_id, "timestamp": server_timestamp}, room=family_id)
    return jsonify({"status": "success", "timestamp": server_timestamp,
                    **({"hianyzo_kepek": hianyzo} if hianyzo is not None else {})}), 200

def nem_letezo_kod_valasz(family_id):
    """A "nincs ilyen lista" válasza. Ha nem is mi töröltük, ez rossz kód:
    címenként csak korlátozott számban (a kódok végigpróbálása ellen)."""
    deleted = lista_torolve(family_id) if family_id else False
    if not deleted:
        tiltas = cim_korlat("ip_kodkereses")
        if tiltas:
            return tiltas
    # ÚJ: explicit "exists": False — a kliens ne a member_count==0-ra
    # (ami egy vadonatúj, de legitim listánál is előfordulhatna) hanem
    # erre a mezőre alapozza a "nem létező kód" döntést.
    return jsonify({
        "exists": False,
        # Csak akkor igaz, ha mi töröltük: üres adatbázisnál vagy ismeretlen kódnál
        # hamis, ezért az app ezen kívül semmitől nem tesz priváttá egy listát.
        "deleted": deleted,
        "list_data": {"items": []},
        "timestamp": 0,
        "member_count": 0,
        "owner_id": None,
        "owner_name": None
    }), 200


@app.route('/get_list', methods=['GET'])
def get_list():
    # ÚJ, OPCIONÁLIS paraméter: csak a folyamatos szinkron küldje el —
    # az előnézeti lekérdezés (csatlakozás előtt) NE küldje, hogy bárki
    # megnézhesse, kié egy kód, mielőtt ténylegesen csatlakozna.
    user_id = request.args.get('user_id')
    if user_id is not None:
        user_id = szoveg(user_id)
        if not user_id:
            return hibas()
        tiltas = felhasznalo_korlat(user_id)
        if tiltas:
            return tiltas

    # Hibás formájú kód: ilyen lista nincs (az app így a "nincs ilyen kód"
    # üzenetet mutatja, nem hálózati hibát).
    family_id = kod(request.args.get('family_id'))
    if not family_id:
        return nem_letezo_kod_valasz(None)

    csalad = kollekcio.find_one({"family_id": family_id})
    if not csalad:
        return nem_letezo_kod_valasz(family_id)

    if user_id and tagsag_tiltva(family_id, user_id):
        return jsonify({
            "error": "Nincs jogosultságod ehhez a listához.",
            "banned": True
        }), 403

    # Előnézet (user_id nélkül): ha a címről túl sok rossz kód jött, ez is áll.
    if not user_id:
        tiltas = cim_tiltva("kod")
        if tiltas:
            return tiltas

    # ÚJ, 2026.08.29: a VALÓS, aktív taglétszám — a kitiltott tagok nem
    # számítanak bele, hogy a felhasználó a helyes, aktuális állapotot
    # lássa (kitiltáskor -1, visszaengedéskor +1).
    member_count = aktiv_tagok_szama(family_id)
    owner_id = csalad.get("owner_id")
    owner_name = None
    if owner_id:
        owner_doc = tagok_kollekcio.find_one({"family_id": family_id, "user_id": owner_id})
        if owner_doc:
            owner_name = owner_doc.get("user_name")
    return jsonify({
        "exists": True,
        "list_data": csalad.get("list_data"),
        "timestamp": csalad.get("timestamp"),
        "member_count": member_count,
        # Csak a tag kapja meg (lásd a tagsag_tiltva fölötti megjegyzést).
        "owner_id": owner_id if user_id else None,
        "owner_name": owner_name,
        # false: az alapító törölte a fiókját, a listának nincs kezelője.
        "has_owner": bool(owner_id)
    }), 200

# ==============================================================================
# 📱 LEGFRISSEBB VERZIÓ LEKÉRDEZÉSE (induláskori frissítés-értesítéshez)
# ==============================================================================
@app.route('/latest_version', methods=['GET'])
def latest_version():
    # A "szerver" és a "cimfigyeles" csak ellenőrzéshez (melyik kód fut, és
    # megérkezik-e a Cloudflare címfejléce); az app csak a latest_version-t nézi.
    kero_cim()
    return jsonify({
        "latest_version": LATEST_VERSION,
        "szerver": SZERVER_VALTOZAT,
        "cimfigyeles": _CF_FEJLEC_LATTUK,
    }), 200

# ==============================================================================
# 🤝 CSALÁD KEZELŐ FUNKCIÓK
# ==============================================================================

@app.route('/join_group', methods=['POST'])
@lista_zar_alatt("lista")
def join_group():
    data = kero_json()
    user_id = szoveg(data.get('user_id'))
    if not user_id:
        return jsonify({"error": "Hiányzó azonosító!"}), 400
    tiltas = felhasznalo_korlat(user_id)
    if tiltas:
        return tiltas
    user_name = nev(data.get('user_name'))
    family_id = kod(data.get('family_id'))
    if not family_id:
        tiltas = cim_korlat("ip_kodkereses")
        if tiltas:
            return tiltas
        return jsonify({"error": "Ehhez a kódhoz nem tartozik lista.", "exists": False}), 404

    # ÚJ: nem engedjük regisztrálni a tagságot/nevet nem létező (pl. elgépelt)
    # kódra — eddig ez "csendben sikeres" csatlakozásnak tűnt a kliens felől,
    # miközben valójában egy szellem-bejegyzés jött létre.
    # Idempotens marad: az Alapító (vagy bármely meglévő tag) a SAJÁT nevét
    # bármikor frissítheti ugyanezen a végponton, mert a saját listája már
    # mindig létezik ilyenkor.
    csalad = kollekcio.find_one({"family_id": family_id})
    if not csalad:
        if not lista_torolve(family_id):
            tiltas = cim_korlat("ip_kodkereses")
            if tiltas:
                return tiltas
        return jsonify({"error": "Ehhez a kódhoz nem tartozik lista.", "exists": False}), 404

    # ÚJ: ha valakit korábban kitiltottak, a kóddal való újra-"csatlakozás"
    # (join_group hívás) NE oldja fel automatikusan a tiltást — csak az
    # Alapító, a /moderate_member végponton keresztül teheti ezt meg.
    meglevo_tag = tagok_kollekcio.find_one({"family_id": family_id, "user_id": user_id})
    if meglevo_tag and meglevo_tag.get("banned", False):
        return jsonify({"error": "Ki lettél tiltva erről a listáról.", "banned": True}), 403

    # Új tag: ha a címről túl sok rossz kód jött, a csatlakozás is áll.
    if not meglevo_tag:
        tiltas = cim_tiltva("kod")
        if tiltas:
            return tiltas

    tagok_kollekcio.update_one(
        {"family_id": family_id, "user_id": user_id},
        {
            "$set": {"user_name": user_name, "joined_at": egesz(data.get('timestamp'))},
            "$setOnInsert": {"banned": False}
        },
        upsert=True
    )
    return jsonify({"status": "joined"}), 200

@app.route('/leave_group', methods=['POST'])
@lista_zar_alatt("lista")
def leave_group():
    data = kero_json()
    user_id = szoveg(data.get('user_id'))
    if not user_id:
        return jsonify({"error": "Hiányzó azonosító!"}), 400
    tiltas = felhasznalo_korlat(user_id)
    if tiltas:
        return tiltas
    family_id = kod(data.get('family_id'))
    # Kód nélkül nincs miből kilépni (a régi viselkedés szerint 200).
    if not family_id:
        return jsonify({"status": "left"}), 200

    # ÚJ, 2026.08.29-i SZABÁLY: az Alapító nem egyszerűen "kilép" — ha ő
    # kezdeményezi a leválasztást (a kliens "Priváttá tétel" gombja, ami
    # az Alapítónál az EGYETLEN elérhető opció, a sima kilépés nála nem is
    # jelenik meg), az az EGÉSZ közös lista feloszlatását jelenti mindenki
    # számára — nem csak neki válik priváttá, hanem mindenkinek. A kliens
    # ugyanezt a végpontot hívja Alapítóként és nem-Alapítóként is; itt,
    # szerveroldalon dől el, melyik eset áll fenn.
    csalad = kollekcio.find_one({"family_id": family_id})

    if csalad and csalad.get("owner_id") == user_id:
        # A fotók maradnak: a lista mindenkinél privátként él tovább.
        lista_torolve_jelol(family_id)
        tagok_kollekcio.delete_many({"family_id": family_id})
        kollekcio.delete_one({"family_id": family_id})

        # A maradék tagok kliensei ugyanazt a "group_deleted" eseményt kapják,
        # mint eddig is — a kliens-oldali kezelést kell privatizálásra
        # (tartalom megtartása, csak leválasztás a felhőről) módosítani,
        # NEM törlésre, ahogy eddig tette.
        socketio.emit('group_deleted', {"family_id": family_id}, room=family_id)
        return jsonify({"status": "owner_dissolved"}), 200

    # Nem az Alapító lép ki: csak az ő tagsága törlődik, a csoport a
    # többieknek változatlanul tovább él.
    torles = tagok_kollekcio.delete_one({"family_id": family_id, "user_id": user_id})
    # Aki nem volt tag, az nem törölhet listát (eddig egy tag nélküli listát
    # bárki törölhetett a kóddal).
    if torles.deleted_count == 0:
        return jsonify({"status": "left"}), 200
    maradek_tagok = tagok_kollekcio.count_documents({"family_id": family_id})

    if maradek_tagok == 0:
        lista_torolve_jelol(family_id)
        kollekcio.delete_one({"family_id": family_id})
        socketio.emit('group_deleted', {"family_id": family_id}, room=family_id)
        return jsonify({"status": "last_member_left"}), 200
        
    socketio.emit('list_updated', {"family_id": family_id}, room=family_id)
    return jsonify({"status": "left"}), 200

@app.route('/update_token', methods=['POST'])
def update_token():
    data = kero_json()
    user_id = szoveg(data.get('user_id'))
    fcm_token = data.get('fcm_token')
    if not user_id or (fcm_token is not None and not szoveg(fcm_token, 4096)):
        return hibas()
    tiltas = felhasznalo_korlat(user_id)
    if tiltas:
        return tiltas

    tagok_kollekcio.update_many(
        {"user_id": user_id},
        {"$set": {"fcm_token": fcm_token}}
    )
    return jsonify({"status": "token_updated"}), 200

# ==============================================================================
# 🛡️ MODERÁLÁS: TAGOK LISTÁZÁSA + KITILTÁS/VISSZAENGEDÉS (ÚJ, 2026.08.29)
# ==============================================================================
#
# Mindkét végpontot KIZÁRÓLAG az Alapító (owner_id) hívhatja sikeresen —
# bárki más 403-at kap. Az Alapítót saját magát nem lehet kitiltani.
# ==============================================================================

@app.route('/list_members', methods=['GET'])
def list_members():
    family_id = kod(request.args.get('family_id'))
    requester_id = szoveg(request.args.get('user_id'))
    if not family_id or not requester_id:
        return jsonify({"error": "Hiányzó paraméter"}), 400
    tiltas = felhasznalo_korlat(requester_id)
    if tiltas:
        return tiltas

    csalad = kollekcio.find_one({"family_id": family_id})
    if not csalad:
        return jsonify({"error": "Nincs ilyen lista", "exists": False}), 404

    if csalad.get("owner_id") != requester_id:
        return jsonify({"error": "Csak az Alapító kérheti le a tagok listáját."}), 403

    owner_id = csalad.get("owner_id")
    tagok = list(tagok_kollekcio.find({"family_id": family_id}))
    members = [{
        "user_id": t.get("user_id"),
        "user_name": t.get("user_name", "Ismeretlen"),
        "banned": bool(t.get("banned", False)),
        "joined_at": t.get("joined_at"),
        "is_owner": t.get("user_id") == owner_id,
    } for t in tagok]

    return jsonify({"members": members}), 200


@app.route('/moderate_member', methods=['POST'])
@lista_zar_alatt("lista")
def moderate_member():
    data = kero_json()
    family_id = kod(data.get('family_id'))
    requester_id = szoveg(data.get('requester_id'))
    target_user_id = szoveg(data.get('target_user_id'))
    banned = data.get('banned')  # true = kitiltás, false = visszaengedés

    if not all([family_id, requester_id, target_user_id]) or not isinstance(banned, bool):
        return jsonify({"error": "Hiányzó paraméter"}), 400
    tiltas = felhasznalo_korlat(requester_id)
    if tiltas:
        return tiltas

    csalad = kollekcio.find_one({"family_id": family_id})
    if not csalad:
        return jsonify({"error": "Nincs ilyen lista", "exists": False}), 404

    if csalad.get("owner_id") != requester_id:
        return jsonify({"error": "Csak az Alapító tilthat ki/engedhet vissza tagot."}), 403

    if target_user_id == csalad.get("owner_id"):
        return jsonify({"error": "Az Alapítót nem lehet kitiltani."}), 400

    result = tagok_kollekcio.update_one(
        {"family_id": family_id, "user_id": target_user_id},
        {"$set": {"banned": bool(banned)}}
    )
    if result.matched_count == 0:
        return jsonify({"error": "Ez a felhasználó nem tagja a listának."}), 404

    # Jelezzük a szobában, hogy valami változott — a kitiltott fél (és a
    # többiek) legközelebbi szinkronja már az új állapotot fogja látni.
    socketio.emit('list_updated', {"family_id": family_id}, room=family_id)

    return jsonify({"status": "ok", "banned": bool(banned)}), 200


# ==============================================================================
# 💳 TOP-UP KREDITEK (+20 AI szkennelés)
# ==============================================================================
@app.route('/topup_credits', methods=['POST'])
def topup_credits():
    data = kero_json()
    user_id = szoveg(data.get('user_id'))
    # Csak napló: a keretet a RevenueCat vásárlásaiból számoljuk, nem ebből.
    credits = egesz(data.get('credits', 20))
    if credits is None or not 0 <= credits <= 1000:
        credits = 20

    if not user_id:
        return jsonify({"error": "Hiányzó user_id"}), 400
    tiltas = felhasznalo_korlat(user_id)
    if tiltas:
        return tiltas

    now = datetime.now(timezone.utc)

    # Az új app-verziók a vásárlás tranzakció-azonosítóját is küldik, és
    # sikertelen válasznál újrapróbálják. Ugyanazt az azonosítót csak egyszer
    # írjuk jóvá; ismétlésnél 200 (hogy a kliens kivegye a sorából), de
    # credits_added: 0. Azonosító nélkül (régi app) marad a régi viselkedés.
    transaction_id = (szoveg(data.get('transaction_id'), 256) or '').strip()
    if transaction_id:
        try:
            topup_tranzakciok.insert_one({
                "transaction_id": transaction_id,
                "app_user_id": user_id,
                "credits": credits,
                "created_at": now
            })
        except DuplicateKeyError:
            return jsonify({"status": "success", "credits_added": 0, "duplicate": True}), 200

    # Naplózzuk a top-up vásárlást — a kvóta számítás (get_user_status)
    # a non_subscriptions alapján automatikusan látja a +20 kreditet,
    # ez a bejegyzés csak audit célú. Felhasznált képnek NEM számít: az
    # /analyze csak az "analyze_image" bejegyzéseket számolja.
    naplo = {
        "app_user_id": user_id,
        "timestamp": now,
        "action": "topup_purchase",
        "credits": credits,
        "status": "success"
    }
    if transaction_id:
        naplo["transaction_id"] = transaction_id
    ai_naplo.insert_one(naplo)

    return jsonify({"status": "success", "credits_added": credits}), 200


# ==============================================================================
# 🗑️ FELHASZNÁLÓ ADATOK TÖRLÉSE (GDPR — KÖTELEZŐ!)
# ==============================================================================
@app.route('/delete_user_data', methods=['POST'])
def delete_user_data():
    """A Google-azonosító CSAK az igazolásból jöhet, a telefoné csak a saját
    kulcsával számít. A hívás ismételhető: a "muvelet" azonosítót az app az első
    hívás előtt elteszi, és ugyanazzal újra kérdezve megtudja az eredményt.
    A pontos szerződés: APP_FIOKTORLES_HIVAS.md (bevasarlo-akciok, gp-jegyzet)."""
    data = kero_json()
    muvelet = szoveg(data.get('muvelet'), 64)
    if not muvelet or len(muvelet) < 32:
        return hibas()
    app_user_id = szoveg(data.get('app_user_id'))
    tiltas = felhasznalo_korlat(app_user_id or muvelet)
    if tiltas:
        return tiltas
    igazolt = IGAZOLAS.ellenoriz(request.headers.get(igazolas.FEJLEC))
    return _fiok_torlese(ujjlenyomat(muvelet), app_user_id, igazolt)


@lista_zar_alatt("fiok")
def _fiok_torlese(muvelet_id, app_user_id, igazolt):
    korabbi = fiok_torlesek.find_one({"_id": muvelet_id}) or {}
    # Kész műveletnél lejárt igazolás is elég: az azonosítót csak az app tudja.
    if korabbi.get("eredmeny"):
        return jsonify(korabbi["eredmeny"]), 200

    if igazolt.allapot == igazolas.NEM_ELLENORIZHETO:
        return jsonify({"error": "try_later"}), 503
    google = igazolt.sub if igazolt.allapot == igazolas.ERVENYES else None
    if not google and (igazolt.allapot != igazolas.NINCS or korabbi.get("google")):
        return jsonify({"error": "login_required"}), 401
    if google and korabbi.get("google") not in (None, ujjlenyomat(google)):
        return jsonify({"error": "other_account"}), 409
    sajat_telefon = telefon_igazolt(app_user_id)
    if not google and not sajat_telefon:
        return jsonify({"error": "not_verified"}), 403

    fiok_torlesek.update_one(
        {"_id": muvelet_id},
        {"$set": {"google": ujjlenyomat(google) if google else None},
         "$setOnInsert": {"ido": datetime.now(timezone.utc)}}, upsert=True)

    listak_es_kepek_torlese(google)
    if sajat_telefon:
        telefon_adatai_torlese(app_user_id)

    eredmeny = {"status": "deleted" if sajat_telefon else "partial", "google": bool(google)}
    fiok_torlesek.update_one({"_id": muvelet_id},
                             {"$set": {"eredmeny": eredmeny}, "$unset": {"google": ""}})
    print(f"🗑️ GDPR törlés elvégezve: {eredmeny['status']}")
    return jsonify(eredmeny), 200


def listak_es_kepek_torlese(user_id):
    """A Google-fiók közös listái, és a kérő feltöltött képei. Bárhol szakad
    meg, az ismétlés befejezi: előbb a képek, aztán a listák, végül a tagság."""
    jelek = [j for j in (user_id and google_jel(user_id), telefon_kulcsa()) if j]
    tagsagok = {t["family_id"] for t in tagok_kollekcio.find({"user_id": user_id})} if user_id else set()
    # Az a lista szűnik meg, amelyen nincs más aktív tag (a kitiltott nem az).
    megszuno = [f for f in tagsagok if not tagok_kollekcio.count_documents(
        {"family_id": f, "user_id": {"$ne": user_id}, "banned": {"$ne": True}})]

    kepek = set()
    for lista in kollekcio.find({"family_id": {"$in": megszuno}}):
        kepek |= kep_azonositok(lista.get("list_data"))
    # Amit más töltött fel (pl. egy kilépett tag), az a privát másolatán még él.
    kepek -= {k["image_id"] for k in kepek_kollekcio.find(
        {"image_id": {"$in": list(kepek)}, "feltolto": {"$nin": jelek + [None]}}, {"image_id": 1})}
    kepek |= {k["image_id"] for k in kepek_kollekcio.find({"feltolto": {"$in": jelek}}, {"image_id": 1})}
    kepek -= kozos_listan(kepek, kiveve=megszuno)
    kepek_kollekcio.delete_many({"image_id": {"$in": list(kepek)}})
    # Ami más közös listáján maradt, azon se legyen ott, ki töltötte fel.
    kepek_kollekcio.update_many({"feltolto": {"$in": jelek}}, {"$unset": {"feltolto": ""}})

    for family_id in megszuno:
        lista_torolve_jelol(family_id)
        kollekcio.delete_one({"family_id": family_id})
        socketio.emit('group_deleted', {"family_id": family_id}, room=family_id)
        tagok_kollekcio.delete_many({"family_id": family_id})
    if not user_id:
        return
    # A többiek listája él tovább, alapító nélkül (/get_list: has_owner).
    kollekcio.update_many({"owner_id": user_id}, {"$set": {"owner_id": None}})
    tagok_kollekcio.delete_many({"user_id": user_id})
    for family_id in tagsagok.difference(megszuno):
        socketio.emit('list_updated', {"family_id": family_id}, room=family_id)


def telefon_adatai_torlese(app_user_id):
    """A RevenueCat-azonosítóhoz kötött adatok (AI-napló, +20 képek, kupon)."""
    # Az utolsó 30 nap elemzett képei azonosító NÉLKÜL maradnak (csak a keret
    # ujjlenyomata), különben a törléssel a havi keret elölről kezdődne. A
    # torlendo indexe 31 nap múlva ezeket is törli.
    most = datetime.now(timezone.utc)
    sajat_kulcs = "id:" + ujjlenyomat(app_user_id)
    for bejegyzes in ai_naplo.find(
            {"app_user_id": app_user_id, "action": "analyze_image", "status": "success",
             "timestamp": {"$gte": most - timedelta(days=31)}},
            {"_id": 1, "keret_kulcsok": 1}):
        kulcsok = bejegyzes.get("keret_kulcsok")
        if not isinstance(kulcsok, list) or not kulcsok:
            kulcsok = [sajat_kulcs]
        ai_naplo.update_one({"_id": bejegyzes["_id"]},
                            {"$set": {"keret_kulcsok": kulcsok, "torlendo": most + timedelta(days=31)},
                             "$unset": {"app_user_id": ""}})
    ai_naplo.delete_many({"app_user_id": app_user_id})
    topup_tranzakciok.delete_many({"app_user_id": app_user_id})
    # A beváltás ténye marad (a kód ne legyen újra beváltható), a személy nem.
    kuponok_kollekcio.update_many({"redeemed_by": app_user_id}, {"$set": {"redeemed_by": None}})
    telefonok.delete_one({"_id": ujjlenyomat(app_user_id)})


# ==============================================================================
# 🔔 REVENUECAT WEBHOOK (Lemondás / Lejárat / Fizetési probléma)
# ==============================================================================
# A RevenueCat a webhookban az Authorization fejlécben azt a szöveget küldi,
# amit a felületén (Integrations → Webhooks → Authorization header value)
# megadtunk; a Renderen ugyanez a REVENUECAT_WEBHOOK_AUTH. Ha a változó
# nincs beállítva, a webhook zárva (401): a webhook csak naplóz, így ez nem
# rontja el a vásárlásokat.
REVENUECAT_WEBHOOK_AUTH = _env_key("REVENUECAT_WEBHOOK_AUTH")
if not REVENUECAT_WEBHOOK_AUTH:
    print("🚨 Nincs beállítva REVENUECAT_WEBHOOK_AUTH: a /webhook zárva (401).")


def webhook_jogos():
    kapott = (request.headers.get('Authorization') or '').strip().encode('utf-8')
    return bool(REVENUECAT_WEBHOOK_AUTH) and bool(kapott) and hmac.compare_digest(
        kapott, REVENUECAT_WEBHOOK_AUTH.encode('utf-8'))


@app.route('/webhook', methods=['POST'])
def revenuecat_webhook():
    if not webhook_jogos():
        return jsonify({"error": "unauthorized"}), 401

    data = kero_json()

    if not data:
        return jsonify({"error": "Üres webhook"}), 400

    event = data.get('event')
    if not isinstance(event, dict):
        return hibas()
    event_type = szoveg(event.get('type'), 64)
    app_user_id = szoveg(event.get('app_user_id'))
    product_id = szoveg(event.get('product_id'), 200) or ''
    expiration_at_ms = egesz(event.get('expiration_at_ms'))

    print(f"📣 RevenueCat webhook: {event_type} - "
          f"{ujjlenyomat(app_user_id) if app_user_id else '-'} - {product_id}")

    # Naplózzuk az eseményt — a tényleges zárolást a Flutter végzi
    # a RevenueCat SDK entitlement ellenőrzése alapján (expires_date)
    if event_type in ['CANCELLATION', 'EXPIRATION', 'BILLING_ISSUES_DETECTED']:
        ai_naplo.insert_one({
            "app_user_id": app_user_id,
            "timestamp": datetime.now(timezone.utc),
            "action": f"subscription_{event_type.lower()}",
            "product_id": product_id,
            "expires_at_ms": expiration_at_ms,
            "status": "logged"
        })

    return jsonify({"status": "ok"}), 200


# ==============================================================================
# 📻 SOCKET.IO (WALKIE-TALKIE) ESEMÉNYEK
# ==============================================================================

@socketio.on('join_room')
def handle_join_room(data):
    """Amikor egy app megnyílik, rácsatlakozik a családja csatornájára."""
    family_id = kod(data.get('family_id')) if isinstance(data, dict) else None
    if family_id:
        join_room(family_id)

@socketio.on('leave_room')
def handle_leave_room(data):
    """Amikor bezárja a közös listát, elhagyja a csatornát."""
    family_id = kod(data.get('family_id')) if isinstance(data, dict) else None
    if family_id:
        leave_room(family_id)

# ==============================================================================

def kupon_korlat(app_user_id):
    """A kuponbeváltás kéréskorlátja (coupons.py hívja)."""
    return (cim_korlat("ip_kupon")
            or felhasznalo_korlat(app_user_id, "f_kupon"))


register_coupon_routes(app, kuponok_kollekcio, REVENUECAT_SECRET_KEY,
                       korlat=kupon_korlat, subscriber_url=revenuecat_subscriber_url)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port)
