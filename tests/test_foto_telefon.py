# A privát fotó a telefonon (2026.12.29.): a szerver négy új dolga.
#
#   - a kép azonosítóját a telefon is adhatja; meglévő képet nem ír felül;
#   - a mentés válasza megmondja, melyik kép hiányzik nálunk;
#   - a közösről privátra tett kép törlődik, ha a fájl a telefonon megvan és más
#     közös listán nincs rajta;
#   - feloszlatáskor feljegyzi a lista képeit, de semmit nem töröl.

import io

import pytest
from test_foto_torles import belep, el, fej, kep, kep_id, kilep, ment, torzs
from test_vedelem import FEJLEC, JPEG, PNG, app, ora, szerver  # noqa: F401

AZ = "0a1b2c3d-1111-4222-8333-444455556666"
AZ2 = "0a1b2c3d-1111-4222-8333-444455557777"


def felkuld(app, azonosito, adat=JPEG, fejlec=FEJLEC):
    return app.post("/upload_image", headers=fejlec, content_type="multipart/form-data", data={
        "image_id": azonosito, "image": (io.BytesIO(adat), "k.jpg", "image/jpeg")})


def mentes(app, *a, privat=None, **k):
    t = torzs(*a, **k)
    if privat is not None:
        t["privat_kepek"] = privat
    r = app.post("/sync_list", headers=FEJLEC, json=t)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def cim(azonosito):
    return "https://x/get_image/" + azonosito


def test_a_telefon_azonositojaval_megy_fel(app):
    r = felkuld(app, AZ)
    assert r.status_code == 200 and r.get_json()["image_url"].endswith("/get_image/" + AZ)
    assert app.get("/get_image/" + AZ).data == JPEG


def test_ugyanannak_az_ujrakuldese_siker_masik_kep_nem_irja_felul(app, szerver):
    assert felkuld(app, AZ, fejlec=fej("anna")).status_code == 200
    elso = szerver.kepek_kollekcio.find_one({"image_id": AZ})
    assert felkuld(app, AZ, fejlec=fej("bela")).status_code == 200
    assert felkuld(app, AZ, PNG).status_code == 409
    assert szerver.kepek_kollekcio.find_one({"image_id": AZ}) == elso
    assert szerver.kepek_kollekcio.count_documents({}) == 1


@pytest.mark.parametrize("rossz", ["", "abc", AZ + "0", AZ.upper(), AZ + "\n", "../" + AZ, "{}"])
def test_szabalytalan_azonosito_nem_megy_be(app, szerver, rossz):
    assert felkuld(app, rossz).status_code == 400
    assert szerver.kepek_kollekcio.count_documents({}) == 0


def test_azonosito_nelkul_a_regi_app_uj_kepet_kap(app, szerver):
    a, b = kep(app), kep(app)
    assert kep_id(a) != kep_id(b) and el(app, a) and el(app, b)


def test_a_mentes_valasza_megmondja_mi_hianyzik(app):
    felkuld(app, AZ)
    assert mentes(app, "AAAAAA", {"1": cim(AZ), "2": cim(AZ2), "3": None})["hianyzo_kepek"] == [AZ2]
    felkuld(app, AZ2)
    assert mentes(app, "AAAAAA", {"1": cim(AZ), "2": cim(AZ2)})["hianyzo_kepek"] == []


def test_masolas_utan_az_eredeti_torlese_a_masik_kozosen_hianyzokent_jon_vissza(app):
    """A forrás listája ér fel előbb: a kép törlődik, a célnál az app pótolja."""
    felkuld(app, AZ)
    ment(app, "AAAAAA", {"1": cim(AZ)})
    ment(app, "AAAAAA", {}, torolt=["1"])
    assert mentes(app, "BBBBBB", {"2": cim(AZ)})["hianyzo_kepek"] == [AZ]
    assert felkuld(app, AZ).status_code == 200 and el(app, cim(AZ))


def test_a_kereses_hibaja_nem_rontja_el_a_mentest(app, szerver, monkeypatch):
    monkeypatch.setattr(szerver, "kepek_kollekcio", None)
    valasz = mentes(app, "AAAAAA", {"1": cim(AZ)})
    assert valasz["status"] == "success" and "hianyzo_kepek" not in valasz
    assert szerver.kollekcio.find_one({"family_id": "AAAAAA"})["list_data"]["items"]


def test_kozosrol_privatra_a_kep_torlodik_ha_a_telefonon_megvan(app):
    felkuld(app, AZ)
    ment(app, "AAAAAA", {"1": cim(AZ)})
    mentes(app, "AAAAAA", {}, attett={"1": "Saját"}, privat=[AZ])
    assert not el(app, cim(AZ))


@pytest.mark.parametrize("privat", [None, [], [AZ2], "nem lista", [1, None, {}]])
def test_jelzes_nelkul_az_athelyezett_kep_marad(app, privat):
    felkuld(app, AZ)
    ment(app, "AAAAAA", {"1": cim(AZ)})
    mentes(app, "AAAAAA", {}, attett={"1": "Saját"}, privat=privat)
    assert el(app, cim(AZ))


def test_a_privat_jel_mas_kozos_lista_kepet_nem_torli(app):
    felkuld(app, AZ)
    ment(app, "AAAAAA", {"1": cim(AZ)})
    ment(app, "BBBBBB", {"2": cim(AZ)})
    mentes(app, "AAAAAA", {}, attett={"1": "Saját"}, privat=[AZ])
    assert el(app, cim(AZ))


def test_a_privat_jel_csak_athelyezett_kepre_hat(app):
    """Se a listán maradt, se a jel nélkül eltűnt, se az idegen kép nem törlődik."""
    for a in (AZ, AZ2):
        felkuld(app, a)
    idegen = kep(app)
    ment(app, "AAAAAA", {"1": cim(AZ), "2": cim(AZ2), "3": cim(AZ)})
    mentes(app, "AAAAAA", {"3": cim(AZ)}, attett={"1": "Saját"}, privat=[AZ, AZ2, kep_id(idegen)])
    assert el(app, cim(AZ)) and el(app, cim(AZ2)) and el(app, idegen)


@pytest.mark.parametrize("ki", ["owner_dissolved", "last_member_left"])
def test_feloszlataskor_a_kepek_feljegyezve_semmi_nem_torlodik(app, szerver, ki):
    felkuld(app, AZ, fejlec=fej("anna"))
    ment(app, "AAAAAA", {"1": cim(AZ), "2": None})
    if ki == "last_member_left":
        szerver.kollekcio.update_one({"family_id": "AAAAAA"}, {"$set": {"owner_id": None}})
    assert kilep(app, "AAAAAA", "anna") == ki
    jegyzet = szerver.torolt_listak.find_one({"family_id": "AAAAAA"}, {"_id": 0})
    assert set(jegyzet) == {"family_id", "deleted_at", "kepek"}
    assert jegyzet["kepek"] == [AZ] and isinstance(jegyzet["deleted_at"], int)
    assert el(app, cim(AZ))


def test_foto_nelkuli_lista_feljegyzese_a_regi(app, szerver):
    ment(app, "AAAAAA", {"1": None})
    belep(app, "AAAAAA", "bela")
    kilep(app, "AAAAAA", "anna")
    assert set(szerver.torolt_listak.find_one({"family_id": "AAAAAA"}, {"_id": 0})) == {"family_id", "deleted_at"}
