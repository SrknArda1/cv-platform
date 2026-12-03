"""KVKK akislari (aydinlatma onayi, silme talebi, saklama suresi) ve
yonetici panelinden API anahtari uretme / iptal etme."""
import os
import re
from datetime import datetime, timedelta

import pytest

from conftest import EPOSTA, TRANSKRIPT, oturum_ac
import app as uygulama_modulu
from models import (db, User, Education, Certificate, Message, ApiAnahtari)


# ---------- Aydinlatma onayi ----------

KAYIT = {"full_name": "Yeni Ogrenci", "email": "yeni@ornek.edu.tr",
         "password": "sifre123", "password2": "sifre123"}


def test_onaysiz_kayit_reddedilir_hesap_acilmaz(uygulama, istemci):
    cevap = istemci.post("/student/register", data=KAYIT)
    assert cevap.status_code == 400
    with uygulama.app_context():
        assert User.query.filter_by(email=KAYIT["email"]).first() is None


@pytest.mark.parametrize("yol,alanlar", [
    ("/student/register", KAYIT),
    ("/company/register", {"company_name": "Kurum", "contact_person": "Y",
                           "email": "ik@kurum.test", "password": "sifre123",
                           "password2": "sifre123"}),
])
def test_onayli_kayitta_onay_zamani_saklanir(uygulama, istemci, yol, alanlar):
    cevap = istemci.post(yol, data={**alanlar, "kvkk_onay": "evet"})
    assert cevap.status_code == 302
    with uygulama.app_context():
        assert User.query.filter_by(email=alanlar["email"]).one().kvkk_onay_at is not None


def test_kayit_formlarinda_aydinlatma_kutusu_var(istemci):
    for yol in ("/student/register", "/company/register"):
        html = istemci.get(yol).get_data(as_text=True)
        assert 'name="kvkk_onay"' in html and "/kvkk" in html


# ---------- Ogrenci kaydi yalnizca .edu.tr'ye acik ----------

@pytest.mark.parametrize("eposta", [
    "ogrenci@gmail.com", "ogrenci@outlook.com", "ogrenci@kurum.com.tr",
    "ogrenci@kotuedu.tr",          # bastaki nokta sart: ".edu.tr" ile bitmez
    "ogrenci@abc.edu",             # yurt disi: bilerek disarida
])
def test_ogrenci_kaydi_universite_disi_maili_reddeder(uygulama, istemci, eposta):
    alanlar = {"full_name": "T", "email": eposta, "password": "sifre123",
               "password2": "sifre123", "kvkk_onay": "evet"}
    cevap = istemci.post("/student/register", data=alanlar)
    assert cevap.status_code == 400
    assert "üniversite e-postanızı" in cevap.get_data(as_text=True).lower()
    with uygulama.app_context():
        assert User.query.filter_by(email=eposta).first() is None


@pytest.mark.parametrize("eposta", [
    "ayse@ogr.ege.edu.tr", "mehmet@metu.edu.tr", "veli@std.yildiz.edu.tr",
])
def test_ogrenci_kaydi_edu_tr_maili_kabul_eder(uygulama, istemci, eposta):
    alanlar = {"full_name": "T", "email": eposta, "password": "sifre123",
               "password2": "sifre123", "kvkk_onay": "evet"}
    cevap = istemci.post("/student/register", data=alanlar)
    assert cevap.status_code == 302
    with uygulama.app_context():
        assert User.query.filter_by(email=eposta).one().role == "student"


def test_kurum_kaydi_edu_tr_zorunlulugundan_etkilenmez(uygulama, istemci):
    alanlar = {"company_name": "Kurum", "contact_person": "Y",
               "email": "ik@sirket.com", "password": "sifre123",
               "password2": "sifre123", "kvkk_onay": "evet"}
    cevap = istemci.post("/company/register", data=alanlar)
    assert cevap.status_code == 302
    with uygulama.app_context():
        assert User.query.filter_by(email="ik@sirket.com").one().role == "company"


def test_giris_son_giris_zamanini_kaydeder(uygulama, istemci, veri):
    istemci.post("/student/login", data={"email": EPOSTA, "password": "sifre123"})
    with uygulama.app_context():
        assert db.session.get(User, veri["dolu"]).son_giris_at is not None


# ---------- Ogrencinin silme talebi (KVKK md. 11) ----------

@pytest.fixture
def transkript_dosyasi(uygulama):
    yol = os.path.join(uygulama_modulu.TRANSCRIPT_FOLDER, TRANSKRIPT)
    os.makedirs(os.path.dirname(yol), exist_ok=True)
    with open(yol, "wb") as f:
        f.write(b"%PDF-1.4 test")
    return yol


def test_yanlis_sifreyle_hesap_silinmez(uygulama, istemci, veri):
    oturum_ac(istemci, veri["dolu"])
    istemci.post("/student/hesap-sil", data={"password": "yanlis"})
    with uygulama.app_context():
        assert db.session.get(User, veri["dolu"]) is not None


def test_ogrenci_hesabini_ve_tum_verisini_siler(uygulama, istemci, veri, transkript_dosyasi):
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.post("/student/hesap-sil", data={"password": "sifre123"})
    assert cevap.status_code == 302

    with uygulama.app_context():
        assert db.session.get(User, veri["dolu"]) is None
        assert Education.query.filter_by(student_id=veri["dolu"]).count() == 0
        assert Certificate.query.filter_by(student_id=veri["dolu"]).count() == 0
        assert Message.query.filter(
            (Message.sender_id == veri["dolu"]) | (Message.recipient_id == veri["dolu"])
        ).count() == 0
        assert db.session.get(User, veri["bos"]) is not None   # baskasina dokunulmadi
    assert not os.path.exists(transkript_dosyasi)
    # Oturum kapandi: panel artik acilmaz
    assert istemci.get("/student/dashboard").status_code in (302, 401)


def test_kurum_ogrenci_silme_adresini_kullanamaz(istemci, veri):
    oturum_ac(istemci, veri["kurum"])
    assert istemci.post("/student/hesap-sil", data={"password": "sifre123"}).status_code == 403


# ---------- Ayarlar sayfasi (hesap silme buraya tasindi) ----------

def test_ayarlar_sayfasi_hesap_silme_formunu_tasir(istemci, veri):
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.get("/student/ayarlar")
    assert cevap.status_code == 200
    html = cevap.get_data(as_text=True)
    assert "/student/hesap-sil" in html and 'name="password"' in html


def test_panelde_hesap_silme_formu_yok(istemci, veri):
    oturum_ac(istemci, veri["dolu"])
    html = istemci.get("/student/dashboard").get_data(as_text=True)
    assert 'name="password"' not in html          # silme formu panelden kalkti
    assert "/student/ayarlar" in html             # Ayarlar'a baglanti var


def test_ayarlar_yalnizca_ogrenciye_acik(istemci, veri):
    oturum_ac(istemci, veri["kurum"])
    assert istemci.get("/student/ayarlar").status_code == 403


# ---------- Sifre degistirme ----------

def test_ogrenci_sifresini_degistirir(uygulama, istemci, veri):
    from werkzeug.security import check_password_hash
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.post("/student/sifre-degistir",
                         data={"mevcut": "sifre123", "yeni": "yenisifre1", "yeni2": "yenisifre1"})
    assert cevap.status_code == 302
    with uygulama.app_context():
        u = db.session.get(User, veri["dolu"])
        assert check_password_hash(u.password_hash, "yenisifre1")
        assert not check_password_hash(u.password_hash, "sifre123")


@pytest.mark.parametrize("data,beklenen", [
    ({"mevcut": "yanlis",   "yeni": "yenisifre1", "yeni2": "yenisifre1"}, "Mevcut şifreniz hatalı"),
    ({"mevcut": "sifre123", "yeni": "kisa",       "yeni2": "kisa"},       "en az 6"),
    ({"mevcut": "sifre123", "yeni": "yenisifre1", "yeni2": "baska123"},   "eşleşmiyor"),
    ({"mevcut": "sifre123", "yeni": "sifre123",   "yeni2": "sifre123"},   "aynı olamaz"),
])
def test_sifre_degistirme_hatalari_sifreyi_degistirmez(uygulama, istemci, veri, data, beklenen):
    from werkzeug.security import check_password_hash
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.post("/student/sifre-degistir", data=data, follow_redirects=True)
    assert beklenen in cevap.get_data(as_text=True)
    with uygulama.app_context():                      # eski sifre gecerli kalmali
        assert check_password_hash(db.session.get(User, veri["dolu"]).password_hash, "sifre123")


# ---------- Saklama suresi ----------

def _eskit(uygulama, kullanici_id, ay):
    with uygulama.app_context():
        u = db.session.get(User, kullanici_id)
        u.son_giris_at = datetime.utcnow() - timedelta(days=30 * ay)
        db.session.commit()


def test_saklama_suresi_varsayilan_olarak_silmez(uygulama, veri):
    _eskit(uygulama, veri["dolu"], 30)
    sonuc = uygulama.test_cli_runner().invoke(args=["saklama-suresi"])
    assert sonuc.exit_code == 0, sonuc.output
    assert "Suresi dolan ogrenci hesabi: 1" in sonuc.output
    assert "Hicbir sey silinmedi" in sonuc.output
    with uygulama.app_context():
        assert db.session.get(User, veri["dolu"]) is not None


def test_saklama_suresi_uygula_yalnizca_suresi_dolani_siler(uygulama, veri):
    _eskit(uygulama, veri["dolu"], 30)     # 30 ay once: silinmeli
    _eskit(uygulama, veri["bos"], 3)       # 3 ay once: kalmali
    sonuc = uygulama.test_cli_runner().invoke(args=["saklama-suresi", "--uygula"])
    assert sonuc.exit_code == 0, sonuc.output
    with uygulama.app_context():
        assert db.session.get(User, veri["dolu"]) is None
        assert db.session.get(User, veri["bos"]) is not None
        assert db.session.get(User, veri["kurum"]) is not None   # kurumlar kapsam disi


# ---------- Yonetici: API anahtari uretme ve iptal ----------

def _uretilen_anahtar(html):
    bulunan = re.search(r'id="yeni-anahtar">(kp_[A-Za-z0-9_-]+)<', html)
    return bulunan.group(1) if bulunan else None


def _uret(yonetici, ad):
    """Formu gonderir, yonlendirmeyi izler ve gosterilen anahtari doner."""
    cevap = yonetici.post("/admin/api-anahtarlari", data={"ad": ad, "sure_gun": "30"},
                          follow_redirects=True)
    return _uretilen_anahtar(cevap.get_data(as_text=True))


def test_yonetici_anahtar_uretir_anahtar_bir_kez_gosterilir(uygulama, veri):
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    cevap = yonetici.post("/admin/api-anahtarlari", data={"ad": "Ders hocasi", "sure_gun": "30"})
    # POST-Redirect-GET: yenile dugmesi formu tekrar gondermesin
    assert cevap.status_code == 302
    anahtar = _uretilen_anahtar(yonetici.get("/admin/api-anahtarlari").get_data(as_text=True))
    assert anahtar

    # Uretilen anahtar API'de calisir
    dis = uygulama.test_client()
    assert dis.get("/api/v1/ozet", headers={"X-API-Key": anahtar}).status_code == 200

    # Sayfa tekrar acildiginda anahtar bir daha gorunmez
    assert anahtar not in yonetici.get("/admin/api-anahtarlari").get_data(as_text=True)
    with uygulama.app_context():
        kayit = ApiAnahtari.query.one()
        assert kayit.ad == "Ders hocasi" and kayit.olusturan_id == veri["yonetici"]


def test_yonetici_anahtari_iptal_edince_erisim_kapanir(uygulama, veri):
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    anahtar = _uret(yonetici, "Gecici")
    with uygulama.app_context():
        anahtar_id = ApiAnahtari.query.one().id

    yonetici.post(f"/admin/api-anahtarlari/{anahtar_id}/iptal")

    dis = uygulama.test_client()
    assert dis.get("/api/v1/ozet", headers={"X-API-Key": anahtar}).status_code == 401
    with uygulama.app_context():
        assert ApiAnahtari.query.one().iptal_at is not None   # kayit silinmez


def test_bos_adla_anahtar_uretilmez(uygulama, veri):
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    yonetici.post("/admin/api-anahtarlari", data={"ad": "  ", "sure_gun": "30"})
    with uygulama.app_context():
        assert ApiAnahtari.query.count() == 0


@pytest.mark.parametrize("rol", ["dolu", "kurum"])
def test_yonetici_disinda_anahtar_sayfasi_kapali(uygulama, veri, rol):
    istemci = oturum_ac(uygulama.test_client(), veri[rol])
    assert istemci.get("/admin/api-anahtarlari").status_code == 403
    assert istemci.post("/admin/api-anahtarlari", data={"ad": "x"}).status_code == 403


def test_yenilemek_yeni_anahtar_uretmez(uygulama, veri):
    """Uretimden sonra sayfayi tekrar acmak (yenilemek) ikinci anahtar uretmemeli."""
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    _uret(yonetici, "Tek anahtar")
    for _ in range(3):
        yonetici.get("/admin/api-anahtarlari")
    with uygulama.app_context():
        assert ApiAnahtari.query.count() == 1


def test_anahtar_kutusunda_kopyala_dugmesi_var(uygulama, veri):
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    yonetici.post("/admin/api-anahtarlari", data={"ad": "Kopya", "sure_gun": "30"})
    html = yonetici.get("/admin/api-anahtarlari").get_data(as_text=True)
    assert 'data-kopyala="#yeni-anahtar"' in html
    # Ornek komutta anahtarin kendisi tekrar yazilmaz
    assert html.count(_uretilen_anahtar(html)) == 1


@pytest.mark.parametrize("rol", [None, "dolu", "kurum"])
def test_api_belge_sayfasi_yalnizca_yoneticiye_acik(uygulama, veri, rol):
    istemci = uygulama.test_client()
    if rol:
        oturum_ac(istemci, veri[rol])
    assert istemci.get("/api").status_code in (302, 403)
    assert "Veri API" not in istemci.get("/").get_data(as_text=True)

    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    assert yonetici.get("/api").status_code == 200


@pytest.mark.parametrize("gun", [7, 90, 365])
def test_secilen_sure_son_gecerlilik_tarihine_yazilir(uygulama, veri, gun):
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    yonetici.post("/admin/api-anahtarlari", data={"ad": "Sureli", "sure_gun": str(gun)})
    with uygulama.app_context():
        a = ApiAnahtari.query.one()
        assert (a.son_gecerlilik_at - a.olusturma_at).days == gun


@pytest.mark.parametrize("sure", ["", "0", "3650", "abc"])
def test_listede_olmayan_sure_reddedilir(uygulama, veri, sure):
    """Suresiz ya da uydurma sure ile anahtar uretilemez."""
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    yonetici.post("/admin/api-anahtarlari", data={"ad": "X", "sure_gun": sure})
    with uygulama.app_context():
        assert ApiAnahtari.query.count() == 0


def test_suresi_dolan_anahtar_listede_isaretlenir(uygulama, veri):
    with uygulama.app_context():
        db.session.add(ApiAnahtari(ad="Eski", on_ek="kp_eski000", ozet="0" * 64,
                                   son_gecerlilik_at=datetime.utcnow() - timedelta(days=1)))
        db.session.commit()
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    assert "SÜRESİ DOLDU" in yonetici.get("/admin/api-anahtarlari").get_data(as_text=True)


# ---------- Eski (iptal/suresi dolmus) anahtar kayitlarinin otomatik temizligi ----------

def test_temizlik_saklama_suresini_asan_eski_kayitlari_siler(uygulama):
    saklama = uygulama_modulu.API_ANAHTAR_SAKLAMA_GUN
    with uygulama.app_context():
        simdi = datetime.utcnow()
        # Cok once iptal edilmis: silinmeli
        db.session.add(ApiAnahtari(ad="Eski iptal", on_ek="kp_a", ozet="a" * 64,
                                   son_gecerlilik_at=simdi + timedelta(days=30),
                                   iptal_at=simdi - timedelta(days=saklama + 1)))
        # Cok once suresi dolmus (iptal edilmemis): silinmeli
        db.session.add(ApiAnahtari(ad="Eski suresi dolmus", on_ek="kp_b", ozet="b" * 64,
                                   son_gecerlilik_at=simdi - timedelta(days=saklama + 1)))
        db.session.commit()

        silinen = uygulama_modulu.eski_api_anahtarlarini_temizle()
        assert silinen == 2
        assert ApiAnahtari.query.count() == 0


def test_temizlik_aktif_ve_yeni_iptalli_kayitlari_korur(uygulama):
    saklama = uygulama_modulu.API_ANAHTAR_SAKLAMA_GUN
    with uygulama.app_context():
        simdi = datetime.utcnow()
        # Aktif anahtar: dokunulmaz
        db.session.add(ApiAnahtari(ad="Aktif", on_ek="kp_c", ozet="c" * 64,
                                   son_gecerlilik_at=simdi + timedelta(days=30)))
        # Yeni iptal edilmis (saklama suresi dolmamis): listede kalmali
        db.session.add(ApiAnahtari(ad="Yeni iptal", on_ek="kp_d", ozet="d" * 64,
                                   son_gecerlilik_at=simdi + timedelta(days=30),
                                   iptal_at=simdi - timedelta(days=max(saklama - 1, 0))))
        db.session.commit()

        silinen = uygulama_modulu.eski_api_anahtarlarini_temizle()
        assert silinen == 0
        assert ApiAnahtari.query.count() == 2


def test_anahtar_sayfasi_acilinca_eski_kayitlari_temizler(uygulama, veri):
    saklama = uygulama_modulu.API_ANAHTAR_SAKLAMA_GUN
    with uygulama.app_context():
        db.session.add(ApiAnahtari(ad="Cok eski", on_ek="kp_e", ozet="e" * 64,
                                   son_gecerlilik_at=datetime.utcnow() - timedelta(days=saklama + 5)))
        db.session.commit()
    yonetici = oturum_ac(uygulama.test_client(), veri["yonetici"])
    yonetici.get("/admin/api-anahtarlari")
    with uygulama.app_context():
        assert ApiAnahtari.query.filter_by(on_ek="kp_e").first() is None
