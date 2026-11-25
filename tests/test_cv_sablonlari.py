"""CV sablonu secip PDF indirme: /download_template/<1-6> ve vitrin modali.

Sablonlar xhtml2pdf ile PDF'e cevriliyor; bu motorun sessizce bozdugu seyler
(Turkce harf, bos hucre, cok sayfa, bozuk fotograf) burada tek tek sinaniyor.
"""
import os
from io import BytesIO

import pytest

from conftest import oturum_ac, AD, FOTO
import app as uygulama_modulu
from app import cv_dosya_adlari, nl2br, kisa_url, CV_SABLONLARI
from models import db, User, Experience, Education

pypdf = pytest.importorskip("pypdf")

SABLONLAR = sorted(CV_SABLONLARI)


def pdf_oku(cevap):
    """Cevap gercek bir PDF ise (sayfalar listesi, duz metin) doner."""
    assert cevap.status_code == 200
    ham = cevap.get_data()
    assert ham[:4] == b"%PDF"
    okuyucu = pypdf.PdfReader(BytesIO(ham))
    metin = "\n".join((s.extract_text() or "") for s in okuyucu.pages)
    return okuyucu, metin


# ---------- rota: temel davranis ----------

def test_alti_sablon_var():
    assert SABLONLAR == [1, 2, 3, 4, 5, 6]
    assert [CV_SABLONLARI[n]["ad"] for n in SABLONLAR] == [
        "Sade", "Modern", "Profesyonel", "Akademik", "Yaratıcı", "Klasik"]


@pytest.mark.parametrize("no", SABLONLAR)
def test_sablon_pdf_olarak_iniyor(istemci, veri, no):
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.get(f"/download_template/{no}")
    assert cevap.mimetype == "application/pdf"
    # Beyaz ekrana yonlendirmesin: dogrudan dosya olarak insin.
    assert cevap.headers["Content-Disposition"].startswith("attachment;")
    assert 'filename="Ayse_Yilmaz_Demirkan_CV.pdf"' in cevap.headers["Content-Disposition"]
    assert "no-store" in cevap.headers["Cache-Control"]
    _, metin = pdf_oku(cevap)
    assert AD.split()[0] in metin
    assert "Yalova" in metin
    assert "AWS" in metin
    # Font kaydi bozulursa Turkce harfler kare kutuya doner.
    assert "■" not in metin


@pytest.mark.parametrize("no", [0, 7, 99, -1, "abc", "1.5"])
def test_gecersiz_numara_404(istemci, veri, no):
    oturum_ac(istemci, veri["dolu"])
    assert istemci.get(f"/download_template/{no}").status_code == 404


def test_giris_yapmamis_kullanici_indiremez(istemci, veri):
    cevap = istemci.get("/download_template/1")
    assert cevap.status_code in (301, 302)
    # Uygulamanin giris sayfasi "/" ; geri donus adresi next ile tasiniyor.
    assert "next=%2Fdownload_template%2F1" in cevap.headers["Location"]


def test_kurum_ogrenci_sablonunu_indiremez(istemci, veri):
    oturum_ac(istemci, veri["kurum"])
    assert istemci.get("/download_template/1").status_code == 403


def test_ogrenci_yalnizca_kendi_verisini_gorur(istemci, veri):
    """Adreste ogrenci numarasi yok: kimlik oturumdan geliyor."""
    oturum_ac(istemci, veri["bos"])
    _, metin = pdf_oku(istemci.get("/download_template/2"))
    assert "Bos Profil" in metin
    assert AD.split()[0] not in metin


# ---------- Turkce karakter ----------

@pytest.mark.parametrize("no", SABLONLAR)
def test_turkce_karakterler_bozulmuyor(istemci, veri, uygulama, no):
    with uygulama.app_context():
        u = db.session.get(User, veri["dolu"])
        u.full_name = "Çağrı Öztürk İşleri Şahin"
        u.summary = "ğüşıİöç ĞÜŞİÖÇ karakterleri."
        db.session.commit()
    oturum_ac(istemci, veri["dolu"])
    cevap = istemci.get(f"/download_template/{no}")
    _, metin = pdf_oku(cevap)
    assert "■" not in metin
    for parca in ("Çağrı", "Öztürk", "Şahin"):
        assert parca in metin, parca
    # Dosya adi: ASCII yedegi + UTF-8 gercek ad
    baslik = cevap.headers["Content-Disposition"]
    assert 'filename="Cagri_Ozturk_Isleri_Sahin_CV.pdf"' in baslik
    assert "filename*=UTF-8''" in baslik and "%C3%87a%C4%9Fr%C4%B1" in baslik


# ---------- bos alanlar ----------

@pytest.mark.parametrize("no", SABLONLAR)
def test_bos_profil_hata_vermiyor(istemci, veri, uygulama, no):
    """Hicbir bolumu olmayan ogrenci: sablon coker, 'None' yazmaz."""
    with uygulama.app_context():
        u = db.session.get(User, veri["bos"])
        u.full_name = None
        u.skills = None
        u.phone = None
        u.department = None
        u.summary = None
        db.session.commit()
    oturum_ac(istemci, veri["bos"])
    _, metin = pdf_oku(istemci.get(f"/download_template/{no}"))
    assert "None" not in metin
    assert "Henüz bilgi eklenmemiş" in metin


@pytest.mark.parametrize("no", SABLONLAR)
def test_kismen_dolu_profil_bos_bolumleri_gizliyor(istemci, veri, no):
    """'bos' ogrencinin yalnizca yetkinligi var: Egitim/Deneyim basligi cikmaz."""
    oturum_ac(istemci, veri["bos"])
    _, metin = pdf_oku(istemci.get(f"/download_template/{no}"))
    assert "None" not in metin
    for baslik in ("DENEYİM", "İŞ DENEYİMİ", "Deneyim"):
        assert baslik not in metin
    assert "Python" in metin


# ---------- guvenlik ----------

@pytest.mark.parametrize("no", SABLONLAR)
def test_html_kacirma(istemci, veri, uygulama, no):
    """Ogrencinin yazdigi < > & PDF'e HTML olarak girmez, metin olarak basilir."""
    with uygulama.app_context():
        u = db.session.get(User, veri["dolu"])
        u.summary = "Ben <b>kalin</b> & <script>alert(1)</script> yazdim"
        db.session.commit()
    oturum_ac(istemci, veri["dolu"])
    _, metin = pdf_oku(istemci.get(f"/download_template/{no}"))
    assert "<b>kalin</b>" in metin
    assert "<script>" in metin


# ---------- uzun CV ----------

@pytest.mark.parametrize("no", SABLONLAR)
def test_uzun_cv_cok_sayfaya_bolunuyor(istemci, veri, uygulama, no):
    with uygulama.app_context():
        for i in range(25):
            db.session.add(Experience(student_id=veri["dolu"], company=f"Sirket {i}",
                                      position=f"Pozisyon {i}", start_date="Oca 2020",
                                      end_date="Ara 2021",
                                      description="Gorev aciklamasi satiri. " * 15))
            db.session.add(Education(student_id=veri["dolu"], school=f"Okul {i}",
                                     degree_type="Lisans", start_year="2000", end_year="2004"))
        u = db.session.get(User, veri["dolu"])
        u.skills = ", ".join(f"Yetkinlik {i}" for i in range(40))
        db.session.commit()
    oturum_ac(istemci, veri["dolu"])
    okuyucu, metin = pdf_oku(istemci.get(f"/download_template/{no}"))
    assert len(okuyucu.pages) >= 3
    # Son kayit da basilmis olmali: icerik sayfa sinirinda kaybolmasin.
    assert "Sirket 24" in metin
    assert "Yetkinlik 39" in metin


# ---------- fotograf ----------

@pytest.fixture
def foto_dosyasi(veri):
    """Gercek bir PNG: 'dolu' ogrencinin photo_filename'i (FOTO) bunu gosteriyor."""
    from PIL import Image
    yol = os.path.join(uygulama_modulu.PHOTO_FOLDER, FOTO)
    os.makedirs(os.path.dirname(yol), exist_ok=True)
    Image.new("RGB", (640, 480), "#88aacc").save(yol)   # yatay: kirpma da sinanir
    yield yol
    os.remove(yol)


@pytest.mark.parametrize("no,fotografli", [(1, False), (2, True), (3, True),
                                           (4, False), (5, True), (6, True)])
def test_fotograf_dogru_sablonlarda_gomuluyor(istemci, veri, foto_dosyasi, no, fotografli):
    oturum_ac(istemci, veri["dolu"])
    okuyucu, _ = pdf_oku(istemci.get(f"/download_template/{no}"))
    resimler = sum(len(s.images) for s in okuyucu.pages)
    assert (resimler >= 1) is fotografli


@pytest.mark.parametrize("no", SABLONLAR)
def test_bozuk_fotograf_pdf_uretimini_bozmuyor(istemci, veri, no):
    """Uzantisi .png ama icerigi resim degil: fotografsiz CV, hata sayfasi degil."""
    yol = os.path.join(uygulama_modulu.PHOTO_FOLDER, FOTO)
    os.makedirs(os.path.dirname(yol), exist_ok=True)
    with open(yol, "wb") as f:
        f.write(b"bu bir resim degil")
    try:
        oturum_ac(istemci, veri["dolu"])
        _, metin = pdf_oku(istemci.get(f"/download_template/{no}"))
        assert AD.split()[0] in metin
    finally:
        os.remove(yol)


# ---------- yardimci fonksiyonlar ----------

@pytest.mark.parametrize("ad,beklenen", [
    ("Ayşe Yılmaz", ("Ayse_Yilmaz_CV.pdf", "Ayşe_Yılmaz_CV.pdf")),
    # 'ı' NFKD ile ayrismaz; elle eslenmezse 'Krkkale' olurdu.
    ("Kırıkkale Şahin", ("Kirikkale_Sahin_CV.pdf", "Kırıkkale_Şahin_CV.pdf")),
    ("İbrahim Çakır", ("Ibrahim_Cakir_CV.pdf", "İbrahim_Çakır_CV.pdf")),
    ("", ("Ogrenci_CV.pdf", "Ogrenci_CV.pdf")),
    (None, ("Ogrenci_CV.pdf", "Ogrenci_CV.pdf")),
    ("   ", ("Ogrenci_CV.pdf", "Ogrenci_CV.pdf")),
])
def test_dosya_adi(ad, beklenen):
    assert cv_dosya_adlari(ad) == beklenen


def test_dosya_adi_tehlikeli_karakterleri_atiyor():
    ascii_ad, gercek = cv_dosya_adlari('../etc/passwd"; x=y\r\nSet-Cookie: a')
    for ad in (ascii_ad, gercek):
        assert not any(k in ad for k in '/\\"\r\n;:')
    assert ascii_ad.endswith("_CV.pdf")


def test_nl2br_kacirir_ve_satir_sonunu_cevirir():
    assert str(nl2br("a\nb")) == "a<br />b"
    assert str(nl2br("<b>x</b> & y")) == "&lt;b&gt;x&lt;/b&gt; &amp; y"
    assert str(nl2br("a\r\nb\rc")) == "a<br />b<br />c"
    assert str(nl2br(None)) == ""


def test_kisa_url():
    assert kisa_url("https://a.com/x") == "https://a.com/x"
    uzun = "https://a.com/" + "x" * 100
    kisa = kisa_url(uzun, 40)
    assert len(kisa) == 40 and kisa.endswith("…")


# ---------- form sayfasi: buton ve modal ----------

def test_form_sayfasinda_buton_projelerin_hemen_yaninda(istemci, veri):
    oturum_ac(istemci, veri["dolu"])
    html = istemci.get("/student/cv").get_data(as_text=True)
    proje = html.index('data-tab-target="proje">Projeler</button>')
    buton = html.index('id="cv-modal-ac"')
    cubuk_sonu = html.index("</div>", proje)
    # Buton Projeler sekmesinden sonra, ayni .tabs cubugunun icinde.
    assert proje < buton < cubuk_sonu
    # Sekme degil: main.js'in sekme mantigina karismamali.
    dugme = html[html.rindex("<button", 0, buton): html.index("</button>", buton)]
    assert "data-tab-target" not in dugme and 'role="tab"' not in dugme
    assert "CV Şablonları" in dugme


def test_modal_alti_kart_ve_indir_baglantisi_iceriyor(istemci, veri):
    oturum_ac(istemci, veri["dolu"])
    html = istemci.get("/student/cv").get_data(as_text=True)
    modal = html[html.index('id="cv-modal"'):]
    modal = modal[: modal.index("</script>")]
    assert modal.count('class="cvm-card"') == 6
    for no in SABLONLAR:
        assert f'href="/download_template/{no}"' in modal
    for ad in ("Sade", "Modern", "Profesyonel", "Akademik", "Yaratıcı", "Klasik"):
        assert ad in modal
    # Onizlemeler saf HTML/CSS: resim etiketi ve dis baglanti yok.
    govde = modal[: modal.index("<script")] if "<script" in modal else modal
    assert "<img" not in govde
    assert "http://" not in govde and "https://" not in govde
