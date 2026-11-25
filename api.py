"""REST API katmani -- /api/v1

Mevcut HTML sayfalarina hic dokunmadan, ayni veriyi program icin okunabilir
bicimde sunan IKINCI bir cikis. Ayri dosyada durmasinin sebebi app.py'nin
zaten 1500 satiri asmasi degil yalnizca; API kendi sozlesmesi olan ayri bir
katmandir: sayfalar insana, burasi makineye konusur.

TASARIM KARARLARI -- her biri savunulabilir olmali:

  * Surumleme ILK GUNDEN (/api/v1). Sonradan eklenemez: o noktada surumsuz
    calisan istemciler olur ve hepsi kirilir. /v2 acildiginda /v1 yasamaya
    devam eder.

  * Yalnizca GET. Dis sistemin veritabanimiza yazmasi gerekmiyor; salt-okunur
    bir API saldiri yuzeyini kucultur. POST/PUT/DELETE eslemesi bilinmiyor
    degil, GEREKMIYOR.

  * KISISEL VERI DONMEZ. Ad, e-posta, telefon ve transkript burada yoktur.
    Serilestirme katmani modeli degil, ACIKCA SECILEN alanlari doner -- modele
    yarin yeni bir kolon eklendiginde yanlislikla disari sizmasin diye.
    Veritabaninda gercek ogrencilerin verisi var; acik bir uc nokta sitenin
    tum giris korumasini baypas ederdi.

  * Ingilizce anahtar adlari. Turkce anahtarlar (bolum, dogrulandi) pandas ve
    Excel tarafinda kodlama sorunu cikarir; veriyi isleyen taraf icin pratik.

  * Her yanit ayni iskelette: data / meta / links. Hata da ayni bicimde doner,
    boylece istemci tek bir ayristirici yazar.

  * VERI ANAHTARSIZ PAYLASILMAZ. Kok adres (/api/v1/) disindaki her uc nokta
    X-API-Key basligi ister. Anahtari yonetici panelinden koordinator uretir
    ve kime verdigini kaydeder (bkz. models.ApiAnahtari). Veri anonim olsa da
    "kim, ne zaman, kac kez cekti" bilinmeli ve erisim tek tikla
    kapatilabilmeli. Yonetici panelindeki grafik oturumla calisir; tarayiciya
    anahtar gomulmez.
"""
import csv
import hashlib
import io
import secrets
from datetime import datetime
from functools import wraps

from flask import Blueprint, g, jsonify, make_response, request
from flask_login import current_user
from sqlalchemy.orm import selectinload

from models import db, User, Department, Certificate, Message, ApiAnahtari

api = Blueprint("api", __name__, url_prefix="/api/v1")

SURUM = "1.0"
SAYFA_BOYUTU = 50
EN_BUYUK_SAYFA = 200

# CSV kolon sirasi. JSON'da anahtar sirasi onemsizdir ama tabloda kolonlarin
# okunakli bir sirada durmasi gerekir: once kimlik ve bolum, sonra olculer.
CSV_OGRENCI_KOLONLARI = [
    "id", "department", "gpa", "profile_completion",
    "has_transcript", "transcript_verified",
    "education_count", "experience_count", "certificate_count",
    "verifiable_certificate_count", "project_count",
    "skills", "registered_at",
]

# Anahtar bicimi: "kp_" + 43 karakter rastgele metin (32 bayt = 256 bit).
# On ek, anahtarin bu sisteme ait oldugunu bir bakista belli eder (GitHub'in
# "ghp_" on eki gibi); yanlislikla bir yere yapistirilirsa taninir.
ANAHTAR_ON_EKI = "kp_"

# Anahtarsiz acik kalan uc noktalar: yalnizca API'nin kendini tanittigi kok.
# Veri donduren hicbir uc nokta bu listede degildir.
ACIK_UC_NOKTALAR = {"api.kok"}


# ---------- Ortak yanit bicimi ----------

def _simdi():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def yanit(data, meta=None, links=None):
    """Basarili yanit: data / meta / links."""
    govde = {
        "data": data,
        "meta": {"api_version": SURUM, "generated_at": _simdi(), **(meta or {})},
        "links": links or {},
    }
    return jsonify(govde), 200


def hata(kod, tur, mesaj):
    """Hata yaniti -- basariliyla AYNI iskelette.

    Istemci once durum kodunu okur; govdeyi ayristirmasi gerekirse yapisi
    degismedigi icin ayni kodla okuyabilir. HTML hata sayfasi donseydi
    ayristirici cokerdi.
    """
    govde = {
        "data": None,
        "error": {"status": kod, "type": tur, "message": mesaj},
        "meta": {"api_version": SURUM, "generated_at": _simdi()},
        "links": {},
    }
    return jsonify(govde), kod


def csv_yaniti(kayitlar, basliklar, dosya_adi):
    """Duz kayit listesini CSV'ye cevirir.

    Excel icin iki tuzak var, ikisi de burada cozuluyor:

      1. BOM. Excel, basinda BOM olmayan bir dosyayi sistemin eski kod
         sayfasiyla acar ve Turkce harfler bozulur ("Bilisim" -> "BiliÅim").
         utf-8-sig ile yazmak bu isaret baytlarini ekler.

      2. Ayirici. Turkce Windows'ta Excel'in liste ayiricisi NOKTALI VIRGUL
         oldugu icin virgullu dosyayi tek kolona yigar. Varsayilan ';'
         secildi; pandas gibi araclar icin ?delimiter=comma ile virgule
         donulebilir.
    """
    ayirici = "," if (request.args.get("delimiter") or "").lower() in ("comma", ",") else ";"

    tampon = io.StringIO()
    yazici = csv.writer(tampon, delimiter=ayirici, lineterminator="\r\n",
                        quoting=csv.QUOTE_MINIMAL)
    yazici.writerow(basliklar)
    for kayit in kayitlar:
        satir = []
        for alan in basliklar:
            deger = kayit.get(alan)
            if isinstance(deger, list):
                # CSV duz bir bicimdir, ic ice liste tasiyamaz: tek hucrede
                # birlestirilir. Ayirici olarak hucre ayiricisini KULLANMA,
                # yoksa kolonlar kayar.
                deger = " | ".join(deger)
            elif deger is None:
                deger = ""
            elif deger is True:
                deger = "evet"
            elif deger is False:
                deger = "hayir"
            satir.append(deger)
        yazici.writerow(satir)

    govde = tampon.getvalue().encode("utf-8-sig")
    cevap = make_response(govde)
    cevap.headers["Content-Type"] = "text/csv; charset=utf-8"
    cevap.headers["Content-Disposition"] = f'attachment; filename="{dosya_adi}"'
    return cevap


def csv_istendi():
    return (request.args.get("format") or "").lower() == "csv"


def hata_yaniti(kod, baslik, aciklama):
    """app.py'deki GENEL hata isleyicilerinden cagrilir.

    Blueprint'in kendi errorhandler'lari yalnizca bu blueprint'in islevlerinde
    olusan hatalari yakalar. /api/v1/olmayan-adres gibi ESLESMEYEN bir yol
    uygulama seviyesinde 404 uretir ve oraya hic ugramaz -- o yuzden app.py
    tarafinda da bir kontrol gerekiyor.
    """
    turler = {
        400: "bad_request", 403: "forbidden", 404: "not_found",
        413: "payload_too_large", 429: "rate_limited", 500: "server_error",
    }
    return hata(kod, turler.get(kod, "error"), f"{baslik}. {aciklama}")


@api.after_request
def _api_basliklari(cevap):
    # CORS: tarayicidaki JavaScript'in baska bir alan adindan bu API'yi
    # okuyabilmesi icin gerekli. Sunucudan sunucuya cagrilarda (Python,
    # Postman, curl) devreye girmez -- same-origin policy tarayici kuralidir.
    # "*" guvenli: veri anonim, salt-okunur ve zaten anahtar istiyor. Baska
    # bir sitedeki JavaScript'in X-API-Key basligini gonderebilmesi icin
    # Allow-Headers da gerekli.
    cevap.headers["Access-Control-Allow-Origin"] = "*"
    cevap.headers["Access-Control-Allow-Headers"] = "X-API-Key"
    # "private": yanit anahtara bagli; aradaki ortak onbellekler (proxy)
    # saklamasin. Vary, farkli anahtarlarin yanitlarinin karismasini onler.
    cevap.headers["Cache-Control"] = "private, max-age=60"
    cevap.headers["Vary"] = "X-API-Key, Cookie"
    return cevap


# ---------- Kimlik dogrulama (middleware) ----------

def anahtar_ozeti(ham_anahtar):
    """Anahtarin veritabaninda tutulan SHA-256 ozeti."""
    return hashlib.sha256(ham_anahtar.encode("utf-8")).hexdigest()


def anahtar_uret():
    """Yeni bir anahtar uretir: (ham_anahtar, ozet, on_ek).

    secrets modulu isletim sisteminin kriptografik rastgele kaynagini
    kullanir. random modulu KULLANILMAZ: onun urettigi sayilar tahmin
    edilebilir, anahtar icin uygun degildir.
    """
    ham = ANAHTAR_ON_EKI + secrets.token_urlsafe(32)
    return ham, anahtar_ozeti(ham), ham[:10]


@api.before_request
def anahtar_denetimi():
    """Her API isteginden ONCE calisir; anahtar gecersizse istegi keser.

    Flask'ta before_request, Laravel'deki middleware'in karsiligidir: gorunum
    fonksiyonuna hic ulasilmadan 401 donulur.

    Karsilastirma, gelen anahtarin ozeti uzerinden veritabaninda yapilir.
    Ham anahtar hicbir yerde saklanmadigi icin karakter karakter
    karsilastirma (ve ona dayali zamanlama saldirisi) yoktur.
    """
    if request.endpoint in ACIK_UC_NOKTALAR or request.method == "OPTIONS":
        return None

    # Yonetici panelindeki grafik ayni siteden, oturum acmis yonetici adina
    # istek atar. Tarayicidaki JavaScript'e anahtar gomulseydi sayfa
    # kaynagini acan herkes anahtari gorurdu.
    if current_user.is_authenticated and current_user.role == "admin":
        return None

    gelen = request.headers.get("X-API-Key", "").strip()
    if not gelen:
        return hata(401, "unauthorized",
                    "API anahtari gerekli. X-API-Key basligi ile gonderin; "
                    "anahtari kariyer merkezi koordinatorunden isteyin.")

    kayit = ApiAnahtari.query.filter_by(ozet=anahtar_ozeti(gelen)).first()
    if kayit is None or kayit.iptal_at is not None:
        return hata(401, "unauthorized", "Gecersiz ya da iptal edilmis API anahtari.")
    if kayit.suresi_doldu:
        # Ayri mesaj: istemci neden reddedildigini anlasin ve yeni anahtar istesin.
        return hata(401, "key_expired",
                    "API anahtarinin suresi doldu. Koordinatorden yeni anahtar isteyin.")

    # Kim, ne zaman, kac kez: erisim kaydi.
    kayit.son_kullanim_at = datetime.utcnow()
    kayit.kullanim_sayisi = (kayit.kullanim_sayisi or 0) + 1
    db.session.commit()
    g.api_anahtari = kayit
    return None


# ---------- Sorgu parametresi dogrulamasi ----------

def _tam_sayi(ad, varsayilan, en_az, en_cok):
    """Sorgu parametresini tam sayi olarak okur; sorun varsa mesaj doner."""
    ham = request.args.get(ad)
    if ham is None or ham == "":
        return varsayilan, None
    try:
        deger = int(ham)
    except ValueError:
        return None, f"'{ad}' tam sayi olmali, '{ham}' gonderildi."
    if deger < en_az or deger > en_cok:
        return None, f"'{ad}' {en_az} ile {en_cok} arasinda olmali, {deger} gonderildi."
    return deger, None


def _bayrak(ad):
    """?has_transcript=1 gibi ucuncu durumu olan bayrak: True / False / None."""
    ham = (request.args.get(ad) or "").strip().lower()
    if ham in ("1", "true", "evet"):
        return True
    if ham in ("0", "false", "hayir"):
        return False
    return None


# ---------- Serilestirme ----------
# Modeli dogrudan JSON'a cevirmiyoruz. Sebep: model yarin degisirse (yeni bir
# kolon eklenirse) o kolon kendiliginden disari sizardi. Burada her alan
# ACIKCA yaziliyor; yazilmayan hicbir sey disari cikmaz.

def _yetkinlikler(ham):
    if not ham:
        return []
    return [y.strip() for y in ham.split(",") if y.strip()]


def _tarih(deger):
    return deger.date().isoformat() if deger else None


def ogrenci_kaydi(ogrenci):
    """Tek ogrencinin ANONIM kaydi.

    Ad, e-posta, telefon ve transkript dosya adi BILEREK yoktur. Analiz icin
    kimlik gerekmiyor: bolum, ortalama ve yetkinlik dagilimi yeterli.
    """
    sertifikalar = ogrenci.certificates
    return {
        "id": ogrenci.id,
        "department": ogrenci.department or None,
        "gpa": ogrenci.gpa_value,
        "profile_completion": ogrenci.profile_completion(),
        "has_transcript": bool(ogrenci.transcript_filename),
        "transcript_verified": bool(ogrenci.transcript_verified),
        "education_count": len(ogrenci.educations),
        "experience_count": len(ogrenci.experiences),
        "certificate_count": len(sertifikalar),
        "verifiable_certificate_count": sum(1 for s in sertifikalar if s.dogrulanabilir),
        "project_count": len(ogrenci.projects),
        "skills": _yetkinlikler(ogrenci.skills),
        "registered_at": _tarih(ogrenci.created_at),
    }


def ogrenci_sorgusu():
    """Ogrenci sorgusu + iliskilerin tek seferde yuklenmesi.

    selectinload olmasaydi her ogrenci icin ayri ayri egitim/deneyim/sertifika/
    proje sorgusu calisirdi (N+1 problemi): 50 ogrenciye 201 sorgu. Boyle 5
    sorgu yetiyor.
    """
    return User.query.filter_by(role="student").options(
        selectinload(User.educations),
        selectinload(User.experiences),
        selectinload(User.certificates),
        selectinload(User.projects),
    )


# ---------- Uc noktalar ----------

@api.route("/")
def kok():
    """API'nin kendini tanitmasi: hangi adresler var, ne doner."""
    return yanit({
        "name": "Kariyer Portali API",
        "version": SURUM,
        "description": "Ogrenci-kurum eslestirme platformunun anonim veri seti.",
        "privacy": "Kisisel veri (ad, e-posta, telefon, transkript) donmez.",
        "authentication": ("Bu adres disindaki tum uc noktalar X-API-Key basligi ister. "
                           "Anahtari kariyer merkezi koordinatoru verir."),
        "endpoints": [
            {"path": "/api/v1/ozet", "method": "GET", "returns": "Genel sayimlar"},
            {"path": "/api/v1/ogrenciler", "method": "GET", "returns": "Anonim ogrenci kayitlari (sayfalanmis)"},
            {"path": "/api/v1/ogrenciler/<id>", "method": "GET", "returns": "Tek ogrenci kaydi"},
            {"path": "/api/v1/bolumler", "method": "GET", "returns": "Bolum bazinda dagilim"},
            {"path": "/api/v1/yetkinlikler", "method": "GET", "returns": "Yetkinlik frekansi"},
            {"path": "/api/v1/ozet/detay", "method": "GET", "returns": "Ayrintili metrikler"},
        ],
        "filters": {
            "/api/v1/ogrenciler": [
                "page", "page_size", "department", "skill",
                "has_transcript", "verified", "min_completion",
            ]
        },
        "csv_export": {
            "usage": "?format=csv",
            "available_on": ["/api/v1/ogrenciler", "/api/v1/bolumler",
                             "/api/v1/yetkinlikler"],
            "note": ("UTF-8 BOM ve noktali virgul ayirici ile uretilir; "
                     "Excel'de dogrudan acilir. Virgul icin ?delimiter=comma."),
            "example": "/api/v1/ogrenciler?format=csv",
        },
    })


@api.route("/ozet")
def ozet():
    """Tek bakista sayimlar -- analiz icin giris noktasi."""
    ogrenciler = ogrenci_sorgusu().all()
    ortalamalar = [o.gpa_value for o in ogrenciler if o.gpa_value is not None]
    sertifika_sayisi = Certificate.query.count()
    dogrulanabilir = Certificate.query.filter(
        db.or_(Certificate.credential_url.isnot(None),
               Certificate.credential_id.isnot(None))
    ).count()

    return yanit({
        "students": {
            "total": len(ogrenciler),
            "with_transcript": sum(1 for o in ogrenciler if o.transcript_filename),
            "transcript_verified": sum(1 for o in ogrenciler if o.transcript_verified),
            "profile_complete": sum(1 for o in ogrenciler if o.profile_completion() >= 85),
            "average_gpa": round(sum(ortalamalar) / len(ortalamalar), 2) if ortalamalar else None,
        },
        "companies": {
            "total": User.query.filter_by(role="company").count(),
            "approved": User.query.filter_by(role="company", is_approved=True).count(),
            "pending": User.query.filter_by(role="company", is_approved=False).count(),
        },
        "certificates": {
            "total": sertifika_sayisi,
            "verifiable": dogrulanabilir,
            # Sertifikanin kaynagindan teyit edilebilirlik orani: dijital
            # dogrulama alanlarinin ne kadar benimsendigini gosterir.
            "verifiable_ratio": round(dogrulanabilir / sertifika_sayisi, 3) if sertifika_sayisi else None,
        },
        "departments": Department.query.count(),
    })


@api.route("/ogrenciler")
def ogrenciler():
    """Anonim ogrenci kayitlari -- sayfalanmis ve filtrelenebilir."""
    sayfa, mesaj = _tam_sayi("page", 1, 1, 10_000)
    if mesaj:
        return hata(422, "invalid_parameter", mesaj)
    boyut, mesaj = _tam_sayi("page_size", SAYFA_BOYUTU, 1, EN_BUYUK_SAYFA)
    if mesaj:
        return hata(422, "invalid_parameter", mesaj)
    en_az_doluluk, mesaj = _tam_sayi("min_completion", 0, 0, 100)
    if mesaj:
        return hata(422, "invalid_parameter", mesaj)

    sorgu = ogrenci_sorgusu()
    bolum = (request.args.get("department") or "").strip()
    if bolum:
        sorgu = sorgu.filter(User.department == bolum)

    transkript = _bayrak("has_transcript")
    if transkript is True:
        sorgu = sorgu.filter(User.transcript_filename.isnot(None))
    elif transkript is False:
        sorgu = sorgu.filter(User.transcript_filename.is_(None))

    dogrulanmis = _bayrak("verified")
    if dogrulanmis is not None:
        sorgu = sorgu.filter(User.transcript_verified.is_(dogrulanmis))

    kayitlar = [ogrenci_kaydi(o) for o in sorgu.order_by(User.id).all()]

    # Yetkinlik ve doluluk filtreleri Python tarafinda: yetkinlikler virgulle
    # ayrilmis metin, doluluk ise iliskilerden HESAPLANAN bir deger -- ikisi de
    # SQL'de WHERE'e cevrilemiyor. Bu, veri modelinin bilinen zayif noktasi.
    yetkinlik = (request.args.get("skill") or "").strip().lower()
    if yetkinlik:
        kayitlar = [k for k in kayitlar
                    if any(yetkinlik in y.lower() for y in k["skills"])]
    if en_az_doluluk:
        kayitlar = [k for k in kayitlar if k["profile_completion"] >= en_az_doluluk]

    # CSV istendiginde sayfalama uygulanmaz: Excel'e aktaracak kisi veriyi
    # butun ister, sayfa sayfa indirmek istemez.
    if csv_istendi():
        return csv_yaniti(kayitlar, CSV_OGRENCI_KOLONLARI, "ogrenciler.csv")

    toplam = len(kayitlar)
    bas = (sayfa - 1) * boyut
    dilim = kayitlar[bas:bas + boyut]
    son_sayfa = max(1, -(-toplam // boyut))  # yukari yuvarlayan bolme

    def _adres(no):
        return f"/api/v1/ogrenciler?page={no}&page_size={boyut}"

    return yanit(dilim, meta={
        "total": toplam,
        "page": sayfa,
        "page_size": boyut,
        "total_pages": son_sayfa,
        "returned": len(dilim),
    }, links={
        "self": _adres(sayfa),
        "next": _adres(sayfa + 1) if sayfa < son_sayfa else None,
        "prev": _adres(sayfa - 1) if sayfa > 1 else None,
    })


@api.route("/ogrenciler/<int:ogrenci_id>")
def ogrenci(ogrenci_id):
    kayit = ogrenci_sorgusu().filter(User.id == ogrenci_id).first()
    if kayit is None:
        return hata(404, "not_found", f"{ogrenci_id} numarali ogrenci bulunamadi.")
    return yanit(ogrenci_kaydi(kayit),
                 links={"self": f"/api/v1/ogrenciler/{ogrenci_id}"})


@api.route("/bolumler")
def bolumler():
    """Bolum bazinda dagilim -- ogrenci sayisi ve ortalama gostergeler."""
    ogrenciler_ = ogrenci_sorgusu().all()
    sonuc = []
    for bolum in Department.query.order_by(Department.name).all():
        kume = [o for o in ogrenciler_ if o.department == bolum.name]
        ortalamalar = [o.gpa_value for o in kume if o.gpa_value is not None]
        sonuc.append({
            "id": bolum.id,
            "name": bolum.name,
            "student_count": len(kume),
            "with_transcript": sum(1 for o in kume if o.transcript_filename),
            "average_gpa": round(sum(ortalamalar) / len(ortalamalar), 2) if ortalamalar else None,
            "average_completion": round(sum(o.profile_completion() for o in kume) / len(kume), 1) if kume else None,
        })

    # Bolumu bos ya da artik var olmayan bir bolum olan ogrenciler: bolum
    # User tablosunda METIN tutuldugu icin bu kume olusabiliyor. Gizlemek
    # yerine raporluyoruz -- toplamlar tutsun.
    tanimli = {d.name for d in Department.query.all()}
    bosta = [o for o in ogrenciler_ if (o.department or "") not in tanimli]

    if csv_istendi():
        return csv_yaniti(sonuc, ["id", "name", "student_count", "with_transcript",
                                  "average_gpa", "average_completion"],
                          "bolumler.csv")

    return yanit(sonuc, meta={"unassigned_students": len(bosta)})


@api.route("/yetkinlikler")
def yetkinlikler():
    """Yetkinlik frekansi -- analiz icin en verimli uc nokta."""
    sayim = {}
    for o in ogrenci_sorgusu().all():
        for y in _yetkinlikler(o.skills):
            anahtar = y.lower()
            girdi = sayim.setdefault(anahtar, {"name": y, "student_count": 0})
            girdi["student_count"] += 1

    sirali = sorted(sayim.values(),
                    key=lambda g: (-g["student_count"], g["name"].lower()))

    if csv_istendi():
        return csv_yaniti(sirali, ["name", "student_count"], "yetkinlikler.csv")

    return yanit(sirali, meta={"distinct_skills": len(sirali)})


@api.route("/ozet/detay")
def ozet_detay():
    """Ayrintili metrikler: kayit egrisi, onay hunisi, mesaj hacmi.

    Kisisel veri yok; diger uc noktalar gibi API anahtari ister.
    """
    ogrenciler_ = ogrenci_sorgusu().all()

    aylik = {}
    for o in User.query.all():
        if o.created_at:
            ay = o.created_at.strftime("%Y-%m")
            girdi = aylik.setdefault(ay, {"month": ay, "students": 0, "companies": 0})
            if o.role == "student":
                girdi["students"] += 1
            elif o.role == "company":
                girdi["companies"] += 1

    basamaklar = [0, 25, 50, 75, 85, 100]
    dagilim = []
    for i in range(len(basamaklar) - 1):
        alt, ust = basamaklar[i], basamaklar[i + 1]
        dagilim.append({
            "range": f"{alt}-{ust}",
            "student_count": sum(1 for o in ogrenciler_
                                 if alt <= o.profile_completion() < ust
                                 or (ust == 100 and o.profile_completion() == 100)),
        })

    return yanit({
        "registrations_by_month": sorted(aylik.values(), key=lambda g: g["month"]),
        "completion_distribution": dagilim,
        "approval_funnel": {
            "applied": User.query.filter_by(role="company").count(),
            "approved": User.query.filter_by(role="company", is_approved=True).count(),
            "rejected": User.query.filter(User.role == "company",
                                          User.rejected_at.isnot(None)).count(),
        },
        "messages": {
            "total": Message.query.count(),
            "unread": Message.query.filter(Message.read_at.is_(None)).count(),
        },
    })


# ---------- Blueprint'e ozel hatalar ----------
# /api/v1/ altinda olusan hatalar HTML sayfasi degil JSON donmeli; istemcinin
# ayristiricisi HTML gorurse coker.

@api.errorhandler(404)
def _api_404(e):
    return hata(404, "not_found", "Boyle bir uc nokta yok. /api/v1/ adresi listeler.")


@api.errorhandler(405)
def _api_405(e):
    return hata(405, "method_not_allowed",
                "Bu API salt-okunurdur, yalnizca GET kabul eder.")


@api.errorhandler(429)
def _api_429(e):
    return hata(429, "rate_limited",
                "Cok fazla istek gonderildi. Bir dakika bekleyip tekrar deneyin.")


@api.errorhandler(500)
def _api_500(e):
    return hata(500, "server_error", "Sunucuda beklenmedik bir hata olustu.")
