import os
import base64
from functools import wraps
from io import BytesIO
from datetime import datetime, timedelta
from urllib.parse import quote
import unicodedata
import re

from flask import Flask, render_template, redirect, url_for, request, flash, abort, send_from_directory, make_response, session
from markupsafe import Markup, escape
from flask_login import (
    LoginManager, login_user, logout_user, login_required, current_user
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from xhtml2pdf import pisa
from xhtml2pdf.default import DEFAULT_FONT
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

import logging

import click
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from models import (db, User, Education, Experience, Certificate, Project,
                    Department, Message, ApiAnahtari)
from api import (api as api_blueprint, hata_yaniti as api_hata_yaniti, ogrenci_sorgusu,
                 anahtar_uret)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# Veritabani ve yuklenen dosyalar nereye yazilacak?
#
# Yerelde proje klasoru (varsayilan). Sunucuda ise kap (container) dosya
# sistemi her yeniden baslatmada sifirlandigi icin bunlarin KALICI bir
# diskte durmasi gerekir: Fly.io'da volume /data'ya baglanir ve
# DATA_DIR=/data verilir. Aksi halde her dagitimda veritabani ve
# yuklenen transkriptler silinir.
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)

# PDF fontlari.
#
# Sitedeki uc register PDF'te de karsiliksiz kalmasin diye ucu de kayitli:
#   serif -> belge basliklari      sans -> govde      mono -> tarih/etiket
# Fontlar projeye KOPYALANDI (static/fonts). Sistem fontuna guvenmek
# kirilgandir; sunucuda bulunmayabilir.
#
# NEDEN @font-face DEGIL:
# Sablonda @font-face kullanilirsa xhtml2pdf 0.2.16 font dosyasini once
# bir NamedTemporaryFile'a kopyalayip reportlab'e o gecici dosyanin ADINI
# veriyor. Windows acik bir gecici dosyanin adla yeniden acilmasina izin
# vermedigi icin uretim "TTFError: Can't open file" ile cokuyordu.
# Fontu dogrudan kaydedip xhtml2pdf'in font haritasina tanitinca gecici
# dosya hic olusmuyor; ayni kod Windows'ta ve Linux'ta calisiyor.
_FONT_KLASORU = os.path.join(BASE_DIR, "static", "fonts")
_FONT_YOLU = os.path.join(_FONT_KLASORU, "DejaVuSans.ttf")

_PDF_FONTLARI = [
    ("DejaVuSans",       "DejaVuSans.ttf"),
    ("DejaVuSans-Bold",  "DejaVuSans-Bold.ttf"),
    ("DejaVuSerif",      "DejaVuSerif.ttf"),
    ("DejaVuSerif-Bold", "DejaVuSerif-Bold.ttf"),
    ("DejaVuSansMono",   "DejaVuSansMono.ttf"),
]

try:
    for _ad, _dosya in _PDF_FONTLARI:
        pdfmetrics.registerFont(TTFont(_ad, os.path.join(_FONT_KLASORU, _dosya)))

    # Kalin yazim icin aile tanimi: <b> ve font-weight:bold bu esleme
    # sayesinde gercek kalin dosyaya gider, yapay kalinlastirmaya degil.
    pdfmetrics.registerFontFamily("DejaVuSans", normal="DejaVuSans", bold="DejaVuSans-Bold")
    pdfmetrics.registerFontFamily("DejaVuSerif", normal="DejaVuSerif", bold="DejaVuSerif-Bold")

    # xhtml2pdf font adlarini kucuk harfe cevirerek arar
    DEFAULT_FONT["dejavusans"] = "DejaVuSans"
    DEFAULT_FONT["dejavuserif"] = "DejaVuSerif"
    DEFAULT_FONT["dejavusansmono"] = "DejaVuSansMono"
except Exception as _font_hata:        # font yoksa PDF yine uretilir, varsayilana duser
    logging.getLogger("pdf").warning("PDF fontu yuklenemedi: %s", _font_hata)

TRANSCRIPT_FOLDER = os.path.join(DATA_DIR, "uploads", "transcripts")
PHOTO_FOLDER = os.path.join(DATA_DIR, "uploads", "photos")

ALLOWED_TRANSCRIPT_EXTENSIONS = {"pdf", "jpg", "jpeg", "png"}
ALLOWED_PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-anahtari-degistir")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(DATA_DIR, "cv_platform.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = TRANSCRIPT_FOLDER
app.config["PHOTO_FOLDER"] = PHOTO_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB

# --- Oturum cerezi sertlestirmesi ---
#
# HTTPONLY  : cerez JavaScript'ten okunamaz (XSS ile oturum calinmasini zorlastirir)
# SECURE    : cerez yalnizca HTTPS uzerinden gonderilir. Yerelde http://127.0.0.1
#             kullandigimiz icin sadece disa acik calistirmada (FLASK_DEBUG=0) acilir,
#             aksi halde yerelde hic giris yapilamazdi.
# SAMESITE  : baska bir siteden gelen isteklere cerez eklenmez; CSRF'e ikinci savunma.
# LIFETIME  : oturum 31 gun degil 8 saat yasar. Yonetici bilgisayarini acik
#             biraktiginda riskin suresini kisaltir.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_DEBUG", "1") == "0"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

# Giris denemelerini goruntulemek icin basit log. Sunucu ciktisinda
# (PythonAnywhere error log / fly logs) gorunur.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
guvenlik_log = logging.getLogger("guvenlik")

# Uygulama bir vekil sunucunun (PythonAnywhere / Fly nginx) arkasinda
# calisiyor. ProxyFix olmadan Flask her istegin VEKIL SUNUCUDAN geldigini
# sanir; o zaman "IP basina 10 giris/dakika" sinirimiz IP basina degil
# TUM SITE icin gecerli olur ve tek bir kullanici herkesi kilitleyebilir.
# x_for=1: yalnizca en son vekilin ekledigi IP'ye guvenilir. Daha fazlasina
# guvenmek, istemcinin X-Forwarded-For basligini uydurmasina izin verirdi.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# CSRF (siteler arasi istek sahteciligi) korumasi.
#
# Koruma olmadan, giris yapmis bir kullanici kotu niyetli bir sayfayi
# ziyaret ettiginde o sayfa onun adina bu siteye POST gonderebilir:
# yonetici farkinda olmadan bir kurumu onaylayabilir, ogrenci CV'si
# degistirilebilirdi. CSRFProtect her POST/PUT/DELETE istegine gizli bir
# token sartı koyar; token yalnizca bizim sayfalarimizda uretildigi icin
# baska bir site bunu taklit edemez.
#
# Token sablonlara {{ csrf_token() }} ile gelir ve SECRET_KEY ile imzalanir.
csrf = CSRFProtect(app)

# --- Giris denemesi sinirlamasi (brute-force korumasi) ---
#
# Sinirlama olmadan bir betik dakikada binlerce sifre deneyebilir; zayif bir
# sifre saniyeler icinde kirilir. Adresin gizli olmasi koruma degildir,
# /admin/giris tahmin edilebilir bir adrestir. Asil engel budur.
#
# storage_uri="memory://": sayaclar surecin belleginde tutulur. Tek islemli
# calistirmada (PythonAnywhere ucretsiz katman, gunicorn --workers 2) yeterli.
# Cok sunuculu bir kuruluma gecilirse Redis'e alinmalidir, yoksa her sunucu
# kendi sayacini tutar ve sinir etkisini kaybeder.
#
# default_limits: kendi siniri olmayan her sayfa icin IP basina taban. F5'e
# basili tutmak ya da basit bir betik sayfalari sinirsizca isletemesin diye.
# Tek bir IP'yi durdurur; binlerce farkli IP'den gelen saldiriyi (DDoS) degil.
# Okuldaki herkes tek IP'den gorunebilir, bu yuzden sayi fazla dusuk tutulmadi.
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["120 per minute"],
    storage_uri="memory://",
    strategy="fixed-window",
)

db.init_app(app)

# render_as_batch: SQLite ALTER TABLE'i cok sinirli destekler (kolon silme,
# kisit degistirme yok). Alembic bu modda tabloyu gecici bir kopyaya tasiyip
# yeniden olusturur; SQLite'ta migrasyon icin pratikte zorunludur.
migrate = Migrate(app, db, render_as_batch=True)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "index"


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# Kayit formlari icin ortak dogrulama kurallari.
#
# Tarayicinin type="email" kontrolu yeterli degil: HTML5 "ad@gmail" gibi
# TLD'siz adresleri GECERLI sayar. Canli sistemde boyle bir kayit olustu.
# Sunucu tarafinda da kontrol sart -- istemci kontrolu her zaman atlanabilir.
EPOSTA_DESENI = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

SIFRE_EN_AZ = 6

# Ogrenci kaydi yalnizca universite e-postasina acik. Turkiye'deki tum
# universiteler ".edu.tr" altinda (ornek: @ogr.ege.edu.tr, @metu.edu.tr);
# saglayici (Outlook/Gmail) degil, adresin uzantisi onemli. Bastaki nokta
# sart: "x@kotuedu.tr" gibi benzeyen adresler elenir. Kurumlar bu kurala
# TABI DEGIL. Yurt disi universiteler (.edu, .ac.uk) bilerek disarida.
OGRENCI_EPOSTA_SONEKI = ".edu.tr"


def kayit_dogrula(email, sifre, sifre_tekrar):
    """Kayit alanlarini dogrular; sorun varsa mesaji, yoksa None doner."""
    if not EPOSTA_DESENI.match(email):
        return "Geçerli bir e-posta adresi girin (örnek: ad.soyad@ornek.com)."
    if len(sifre) < SIFRE_EN_AZ:
        return f"Şifre en az {SIFRE_EN_AZ} karakter olmalı."
    if sifre != sifre_tekrar:
        return "Şifreler eşleşmiyor. Lütfen ikisini de kontrol edin."
    return None


def dosyayi_sil(klasor, dosya_adi):
    """Yuklenen bir dosyayi diskten siler.

    Dosya zaten yoksa sessizce gecer. Veritabani kaydini silmek yetmez:
    kayit silinse de dosya diskte kalirsa ogrencinin transkripti sunucuda
    durmaya devam eder.
    """
    if not dosya_adi:
        return
    try:
        os.remove(os.path.join(klasor, dosya_adi))
    except OSError:
        pass


def giris_yap(user):
    """Oturumu acar ve son giris zamanini kaydeder.

    son_giris_at saklama suresi icin gerekli: uzun suredir kullanilmayan
    hesabin verisi "flask saklama-suresi" ile silinir (KVKK md. 7).
    """
    user.son_giris_at = datetime.utcnow()
    db.session.commit()
    login_user(user)


def hesabi_sil(user):
    """Hesabi ve ona bagli HER SEYI siler. GERI ALINAMAZ.

    Uc yerden cagrilir: yonetici silmesi, ogrencinin kendi silme talebi
    (KVKK md. 11) ve saklama suresi komutu. Tek yerde durmasi, uc yolun da
    ayni seyi sildiginden emin olmayi saglar.

      * Egitim/deneyim/sertifika/proje: cascade ile veritabanindan gider.
      * Mesajlar: kisinin yazdigi ve ona yazilan mesajlar da kisisel veridir;
        cascade tanimli olmadigi icin acikca silinir.
      * Transkript ve fotograf: diskte durur, ayrica silinir. Aksi halde kayit
        gitse de belge sunucuda kalirdi.
    """
    dosyayi_sil(TRANSCRIPT_FOLDER, user.transcript_filename)
    dosyayi_sil(PHOTO_FOLDER, user.photo_filename)
    Message.query.filter(
        (Message.sender_id == user.id) | (Message.recipient_id == user.id)
    ).delete(synchronize_session=False)
    db.session.delete(user)
    db.session.commit()


def kvkk_onaylandi_mi():
    """Kayit formundaki aydinlatma metni kutusu isaretlenmis mi?"""
    return request.form.get("kvkk_onay") == "evet"


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_TRANSCRIPT_EXTENSIONS


def allowed_photo(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_PHOTO_EXTENSIONS


def role_required(*roles):
    """Sayfayi yalnizca belirtilen rollere acar.

    Birden fazla rol verilebilir: role_required("company", "admin").
    Yonetici, transkripti dogrulayabilmek icin kurum sayfalarindan bazilarina
    (CV goruntuleme, transkript acma) erismek zorunda.
    """
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated or current_user.role not in roles:
                abort(403)
            return f(*args, **kwargs)
        return wrapped
    return decorator


# Ogrencinin girdigi adresler sablonda href="" icine yaziliyor. Jinja
# ozel karakterleri kacirir ama SEMAYI denetlemez: "javascript:..." yazan bir
# ogrencinin baglantisina tiklayan kurum, o kodu kendi oturumunda calistirir.
# O yuzden yalnizca http/https gecer. Ayrica insanlar adresi cogu zaman
# "credly.com/..." diye semasiz yaziyor; onu reddetmek yerine https ekliyoruz.
IZINLI_SEMALAR = ("http://", "https://")


def guvenli_baglanti(adres):
    """Gosterilmesi guvenli bir http(s) adresi veya bos dize doner."""
    adres = (adres or "").strip()
    if not adres:
        return ""
    if adres.lower().startswith(IZINLI_SEMALAR):
        return adres
    # Sema yok: ":" varsa bu baska bir sema denemesidir (javascript:, data:),
    # atilir. Yoksa kullanici sadece alan adini yazmis, https ekliyoruz.
    if ":" in adres.split("/", 1)[0]:
        return ""
    return "https://" + adres


# --- CV PDF sablonlari icin Jinja suzgecleri ---
#
# Sablonlar xhtml2pdf ile PDF'e cevriliyor; o motorda white-space:pre-wrap yok
# ve bosluksuz uzun metin satira sigmiyor, bu yuzden bu isleri Python'da yapiyoruz.

@app.template_filter("nl2br")
def nl2br(metin):
    """Satir sonlarini <br /> yapar. Metin once KACIRILIR, yani ogrencinin
    yazdigi '<' ve '&' PDF'e HTML olarak girmez."""
    parcalar = (metin or "").replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")
    return Markup("<br />").join(escape(p) for p in parcalar)


@app.template_filter("kisa_url")
def kisa_url(adres, uzunluk=70):
    """Cok uzun adresleri keser. xhtml2pdf bosluksuz uzun metni satira
    sigdiramaz, tablo hucresinden tasar."""
    adres = (adres or "").strip()
    return adres if len(adres) <= uzunluk else adres[: uzunluk - 1] + "…"


def parse_dynamic_rows(prefix, fields, required_field):
    lists = {f: request.form.getlist(f"{prefix}_{f}[]") for f in fields}
    length = max((len(v) for v in lists.values()), default=0)
    rows = []
    for i in range(length):
        row = {f: (lists[f][i].strip() if i < len(lists[f]) else "") for f in fields}
        if row.get(required_field):
            rows.append(row)
    return rows


def seed_departments():
    """Tabloda bölüm yoksa ilk açılışta deneme bölümlerini yükler."""
    initial_departments = [
        "Fiber Teknolojisi",
        "Kurumsal Bilişim"
    ]
    for dept_name in initial_departments:
        if not Department.query.filter_by(name=dept_name).first():
            db.session.add(Department(name=dept_name))
    db.session.commit()


# ---------- Genel sayfalar ve Medya ----------

@app.context_processor
def inject_globals():
    """Her sablonda kullanilabilen degerler (footer telif yili gibi)."""
    return {"now_year": datetime.now().year}


# ---------- Hata sayfalari ----------
# Varsayilan Flask sayfalari stilsiz geliyor; tasarim sistemiyle ayni
# kabukta gosterilsinler diye tek bir sablona baglandilar.

def _error_page(code, title, text):
    # /api/ altindaki hatalar HTML sayfasi degil JSON donmeli: istemcinin
    # ayristiricisi HTML gorurse coker. Bu TEK kontrol asagidaki butun
    # errorhandler'lari kapsiyor -- her birine ayri ayri eklemeye gerek yok.
    if request.path.startswith("/api/v1"):
        return api_hata_yaniti(code, title, text)
    return render_template("error.html", code=code, title=title, text=text), code


@app.errorhandler(403)
def error_forbidden(e):
    return _error_page(
        403, "Bu sayfaya erişiminiz yok",
        "Bu bölüm başka bir hesap türü için. Öğrenci hesabıyla kurum sayfalarına "
        "(veya tersi) girilemez.",
    )


@app.errorhandler(404)
def error_not_found(e):
    return _error_page(
        404, "Sayfa bulunamadı",
        "Aradığınız adres değişmiş ya da hiç var olmamış olabilir.",
    )


@app.errorhandler(CSRFError)
def error_csrf(e):
    """CSRF token eksik veya gecersiz.

    Gercek bir saldiri olabilir; ama cok daha sik rastlanan sebep, formun
    uzun sure acik kalip oturumun zaman asimina ugramasidir. Mesaj bu
    yuzden sucgucu degil yol gosterici.
    """
    return _error_page(
        400, "Form gönderilemedi",
        "Güvenlik doğrulaması geçersiz. Form uzun süre açık kaldıysa oturumunuz "
        "zaman aşımına uğramış olabilir. Sayfayı yenileyip tekrar deneyin.",
    )


@app.errorhandler(429)
def error_too_many_requests(e):
    return _error_page(
        429, "Çok fazla istek",
        "Kısa sürede çok sayıda istek gönderildi. Güvenlik gereği bir süre "
        "beklemeniz gerekiyor; birkaç dakika sonra tekrar deneyin.",
    )


@app.errorhandler(413)
def error_too_large(e):
    return _error_page(
        413, "Dosya çok büyük",
        "Yüklediğiniz dosya 10 MB sınırını aşıyor. Daha küçük bir dosya seçip "
        "tekrar deneyin.",
    )


@app.errorhandler(500)
def error_server(e):
    return _error_page(
        500, "Bir şeyler ters gitti",
        "Sunucuda beklenmedik bir hata oluştu. Lütfen biraz sonra tekrar deneyin.",
    )


@app.route("/kvkk")
def kvkk():
    return render_template("kvkk.html")


@app.route("/api")
@login_required
@role_required("admin")
def api_docs():
    """API'nin insan yuzu. YALNIZCA YONETICI gorur.

    Veri anahtarsiz paylasilmadigi icin belgeyi herkese acik tutmanin anlami
    yok; anahtari alan kisiye belge koordinator tarafindan iletilir.

    /api/v1 altindaki uc noktalar JSON doner ve tarayicida ciplak metin gibi
    gorunur. Bu sayfa onlari listeler, ne dondurduklerini anlatir ve indirme
    baglantilari verir -- gercek API'lerdeki Swagger/Redoc belgesinin
    karsiligi. Adres bilerek /api: /api/v1 ile karismaz, tahmin edilmesi
    kolaydir.
    """
    uclar = [
        {"yol": "/api/v1/", "csv": False,
         "aciklama": "API'nin kendini tanitmasi: adres listesi, filtreler ve CSV kullanimi."},
        {"yol": "/api/v1/ozet", "csv": False,
         "aciklama": "Ogrenci, kurum ve sertifika sayimlari tek bakista."},
        {"yol": "/api/v1/ogrenciler", "csv": True,
         "aciklama": "Anonim ogrenci kayitlari. 13 alan, sayfalanmis ve filtrelenebilir."},
        {"yol": "/api/v1/bolumler", "csv": True,
         "aciklama": "Bolum bazinda ogrenci sayisi, ortalama not ve profil dolulugu."},
        {"yol": "/api/v1/yetkinlikler", "csv": True,
         "aciklama": "Hangi yetkinligin kac ogrencide gectigi, azalan sirada."},
    ]
    sayim = {
        "ogrenci": User.query.filter_by(role="student").count(),
        "bolum": Department.query.count(),
        "sertifika": Certificate.query.count(),
    }
    return render_template("api_docs.html", uclar=uclar, sayim=sayim,
                           taban=request.url_root.rstrip("/"))


@app.route("/")
def index():
    if current_user.is_authenticated:
        if current_user.role == "student":
            return redirect(url_for("student_dashboard"))
        if current_user.role == "admin":
            return redirect(url_for("admin_overview"))
        return redirect(url_for("company_dashboard"))
    return render_template("index.html")


@app.route("/uploads/photos/<filename>")
@login_required
# Aday havuzunda sayfa basina 25 fotograf var; taban sinira dahil olsaydi kurum
# bes sayfa gezince engellenirdi. Ayri ve genis sinir: sayfa basina 25 x 24 sayfa.
@limiter.limit("600 per minute")
def uploaded_photo(filename):
    """Profil fotografi.

    login_required sart: dosya adi photo_<kullanici_id>_<zaman>.png
    bicimindedir, yani tahmin edilebilir. Koruma olmadan adresi bilen
    herkes ogrencilerin fotografini indirebiliyordu. Fotograf zaten
    yalnizca girisli sayfalarda gosteriliyor, bu yuzden bir sey bozulmaz.
    """
    return send_from_directory(app.config["PHOTO_FOLDER"], filename)


# ---------- Öğrenci: kayıt / giriş ----------

@app.route("/student/register", methods=["GET", "POST"])
def student_register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        full_name = request.form.get("full_name", "").strip()

        # Hata durumunda girilen bilgiler kaybolmasin diye sayfa yeniden
        # cizilir (yonlendirme yapilmaz); sifreler bilerek tasinmaz.
        def hatayla_don(mesaj):
            flash(mesaj, "error")
            return render_template("student_register.html", girilen=request.form), 400

        if not email or not password or not full_name:
            return hatayla_don("Lütfen tüm alanları doldurun.")

        if not kvkk_onaylandi_mi():
            return hatayla_don("Kayıt için aydınlatma metnini okuyup onaylamanız gerekiyor.")

        hata = kayit_dogrula(email, password, password2)
        if hata:
            return hatayla_don(hata)

        if not email.endswith(OGRENCI_EPOSTA_SONEKI):
            return hatayla_don(
                "Öğrenci kaydı için üniversite e-postanızı kullanın "
                "(örnek: ad.soyad@ogr.universite.edu.tr).")

        if User.query.filter_by(email=email).first():
            return hatayla_don("Bu e-posta ile zaten bir hesap var.")

        user = User(
            email=email,
            password_hash=generate_password_hash(password),
            role="student",
            full_name=full_name,
            is_approved=True,  # Öğrenci doğrudan aktif
            kvkk_onay_at=datetime.utcnow(),
        )
        db.session.add(user)
        db.session.commit()
        giris_yap(user)
        flash("Kayıt başarılı, şimdi özgeçmiş bilgilerinizi girebilirsiniz.", "success")
        return redirect(url_for("student_cv_form"))

    return render_template("student_register.html")


@app.route("/student/login", methods=["GET", "POST"])
# Kampus aginda onlarca ogrenci AYNI dis IP'yi paylasir (NAT). Sinir cok
# darsa toplu veri girisi sirasinda gercek kullanicilar kilitlenir. Bu
# deger otomatik sozluk saldirisini hala engeller (saniyede yuzlerce
# deneme yapilamaz) ama bir sinifin ayni anda giris yapmasina izin verir.
@limiter.limit("60 per minute; 400 per hour", methods=["POST"])
def student_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email, role="student").first()

        if user and check_password_hash(user.password_hash, password):
            giris_yap(user)
            return redirect(url_for("student_dashboard"))

        guvenlik_log.warning(
            "Basarisiz ogrenci girisi: %s (IP: %s)", email, get_remote_address())
        flash("E-posta veya şifre hatalı.", "error")
        return redirect(url_for("student_login"))

    return render_template("student_login.html")


# ---------- Öğrenci: dashboard / CV formu ----------

@app.route("/student/dashboard")
@login_required
@role_required("student")
def student_dashboard():
    return render_template("student_dashboard.html", student=current_user)


@app.route("/student/ayarlar")
@login_required
@role_required("student")
def student_settings():
    """Ogrenci hesap ayarlari: profil ozeti, sifre degistirme, hesap silme.

    Hesap silme gibi hassas islemler panelde basibos durmasin diye burada
    toplandi; profil/fotograf duzenleme ise CV formunda yapiliyor.
    """
    return render_template("student_settings.html", student=current_user)


@app.route("/student/sifre-degistir", methods=["POST"])
@login_required
@role_required("student")
def student_change_password():
    """Ogrenci kendi sifresini degistirir; once mevcut sifre dogrulanir."""
    mevcut = request.form.get("mevcut", "")
    yeni = request.form.get("yeni", "")
    yeni2 = request.form.get("yeni2", "")

    if not check_password_hash(current_user.password_hash, mevcut):
        flash("Mevcut şifreniz hatalı.", "error")
    elif len(yeni) < SIFRE_EN_AZ:
        flash(f"Yeni şifre en az {SIFRE_EN_AZ} karakter olmalı.", "error")
    elif yeni != yeni2:
        flash("Yeni şifreler eşleşmiyor.", "error")
    elif yeni == mevcut:
        flash("Yeni şifre mevcut şifreyle aynı olamaz.", "error")
    else:
        user = db.session.get(User, current_user.id)
        user.password_hash = generate_password_hash(yeni)
        db.session.commit()
        guvenlik_log.info("Ogrenci sifresini degistirdi: %s", current_user.email)
        flash("Şifreniz güncellendi.", "success")
    return redirect(url_for("student_settings"))


@app.route("/student/cv", methods=["GET", "POST"])
@login_required
@role_required("student")
def student_cv_form():
    departments = Department.query.order_by(Department.name).all()

    if request.method == "POST":
        current_user.full_name = request.form.get("full_name", "").strip()
        current_user.department = request.form.get("department", "").strip()
        current_user.phone = request.form.get("phone", "").strip()
        current_user.summary = request.form.get("summary", "").strip()
        current_user.skills = request.form.get("skills", "").strip()

        # Profil Fotoğrafı: kaldırma ya da yükleme
        photo = request.files.get("photo")
        if request.form.get("remove_photo") == "1":
            dosyayi_sil(app.config["PHOTO_FOLDER"], current_user.photo_filename)
            current_user.photo_filename = None
        elif photo and photo.filename:
            if not allowed_photo(photo.filename):
                flash("Fotoğraf için sadece JPG, PNG veya WEBP yükleyebilirsiniz.", "error")
                return redirect(url_for("student_cv_form"))
            ext = photo.filename.rsplit(".", 1)[1].lower()
            photo_filename = secure_filename(f"photo_{current_user.id}_{int(datetime.utcnow().timestamp())}.{ext}")
            # Dosya adinda zaman damgasi var, yani her yukleme YENI bir ad
            # uretir. Eskisi elle silinmezse diskte sonsuza kadar kalir.
            eski = current_user.photo_filename
            photo.save(os.path.join(app.config["PHOTO_FOLDER"], photo_filename))
            current_user.photo_filename = photo_filename
            if eski and eski != photo_filename:
                dosyayi_sil(app.config["PHOTO_FOLDER"], eski)

        # Transkript: kaldırma ya da yükleme
        file = request.files.get("transcript")
        if request.form.get("remove_transcript") == "1":
            dosyayi_sil(app.config["UPLOAD_FOLDER"], current_user.transcript_filename)
            current_user.transcript_filename = None
            # Belge gidince doğrulama da anlamsız kalır
            current_user.transcript_verified = False
            current_user.transcript_verified_at = None
            current_user.transcript_verified_by_id = None
        elif file and file.filename:
            if not allowed_file(file.filename):
                flash("Sadece PDF, JPG veya PNG dosyası yükleyebilirsiniz.", "error")
                return redirect(url_for("student_cv_form"))
            ext = file.filename.rsplit(".", 1)[1].lower()
            filename = secure_filename(f"transcript_{current_user.id}.{ext}")
            # Uzanti degisirse (.pdf -> .png) ad da degisir ve eski dosya
            # diskte kalir; o yuzden yenisini yazmadan once eskisi silinir.
            eski = current_user.transcript_filename
            file.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))
            current_user.transcript_filename = filename
            if eski and eski != filename:
                dosyayi_sil(app.config["UPLOAD_FOLDER"], eski)

            # Yeni belge yuklendi: onceki dogrulama artik gecersiz.
            # Bu sifirlama olmadan ogrenci dogrulanmis transkripti baska bir
            # dosyayla degistirip "dogrulandi" rozetini tasimaya devam
            # edebilirdi -- dogrulamanin tum anlamini bosa cikarirdi.
            current_user.transcript_verified = False
            current_user.transcript_verified_at = None
            current_user.transcript_verified_by_id = None

        # Dinamik bölümleri sıfırlayıp yeniden oluştur
        Education.query.filter_by(student_id=current_user.id).delete()
        Experience.query.filter_by(student_id=current_user.id).delete()
        Certificate.query.filter_by(student_id=current_user.id).delete()
        Project.query.filter_by(student_id=current_user.id).delete()

        for row in parse_dynamic_rows(
            "edu", ["degree_type", "school", "department", "gpa", "start_year", "end_year"], "school"
        ):
            db.session.add(Education(student_id=current_user.id, **row))
            
        for row in parse_dynamic_rows(
            "exp", ["company", "position", "start_date", "end_date", "description"], "company"
        ):
            db.session.add(Experience(student_id=current_user.id, **row))

        for row in parse_dynamic_rows(
            "cert", ["name", "institution", "date", "credential_id", "credential_url"], "name"
        ):
            row["credential_url"] = guvenli_baglanti(row["credential_url"])
            db.session.add(Certificate(student_id=current_user.id, **row))

        for row in parse_dynamic_rows(
            "proj", ["title", "description", "tech_stack", "link"], "title"
        ):
            row["link"] = guvenli_baglanti(row["link"])
            db.session.add(Project(student_id=current_user.id, **row))

        db.session.commit()
        flash("Özgeçmişiniz güncellendi.", "success")
        return redirect(url_for("student_dashboard"))

    return render_template("student_cv_form.html", student=current_user, departments=departments)


@app.route("/student/preview")
@login_required
@role_required("student")
def student_preview():
    return render_template("cv_detail.html", student=current_user, is_own_preview=True)


# ---------- Kurum: kayıt / giriş ----------

@app.route("/company/register", methods=["GET", "POST"])
def company_register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        company_name = request.form.get("company_name", "").strip()
        contact_person = request.form.get("contact_person", "").strip()

        def hatayla_don(mesaj):
            flash(mesaj, "error")
            return render_template("company_register.html", girilen=request.form), 400

        if not email or not password or not company_name:
            return hatayla_don("Lütfen tüm alanları doldurun.")

        if not kvkk_onaylandi_mi():
            return hatayla_don("Kayıt için aydınlatma metnini okuyup onaylamanız gerekiyor.")

        hata = kayit_dogrula(email, password, password2)
        if hata:
            return hatayla_don(hata)

        if User.query.filter_by(email=email).first():
            return hatayla_don("Bu e-posta ile zaten bir hesap var.")

        user = User(
            email=email,
            password_hash=generate_password_hash(password),
            role="company",
            company_name=company_name,
            contact_person=contact_person,
            is_approved=False,  # <-- Yönetici onayı bekleyecek
            kvkk_onay_at=datetime.utcnow(),
        )
        db.session.add(user)
        db.session.commit()
        
        flash("Kurum kaydınız alındı. Kariyer Merkezi/Yönetici onayından sonra aday havuzuna erişebilirsiniz.", "info")
        return redirect(url_for("company_login"))

    return render_template("company_register.html")

@app.route("/company/login", methods=["GET", "POST"])
# Kampus aginda onlarca ogrenci AYNI dis IP'yi paylasir (NAT). Sinir cok
# darsa toplu veri girisi sirasinda gercek kullanicilar kilitlenir. Bu
# deger otomatik sozluk saldirisini hala engeller (saniyede yuzlerce
# deneme yapilamaz) ama bir sinifin ayni anda giris yapmasina izin verir.
@limiter.limit("60 per minute; 400 per hour", methods=["POST"])
def company_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email, role="company").first()

        if user and check_password_hash(user.password_hash, password):
            if user.basvuru_durumu == "reddedildi":
                mesaj = "Başvurunuz kampüs koordinatörü tarafından reddedildi."
                if user.rejection_reason:
                    mesaj += f" Gerekçe: {user.rejection_reason}"
                flash(mesaj, "error")
                return redirect(url_for("company_login"))

            if not user.is_approved:
                flash("Hesabınız henüz onaylanmadı. Kampüs koordinatörünün onayını bekleyiniz.", "error")
                return redirect(url_for("company_login"))

            giris_yap(user)
            return redirect(url_for("company_dashboard"))

        guvenlik_log.warning(
            "Basarisiz kurum girisi: %s (IP: %s)", email, get_remote_address())
        flash("E-posta veya şifre hatalı.", "error")
        return redirect(url_for("company_login"))

    return render_template("company_login.html")


@app.route("/company/profil", methods=["GET", "POST"])
@login_required
@role_required("company")
def company_profile():
    """Kurumun kendi profili.

    `focus_skills` burada doldurulur ve aday havuzunda tek tikla filtreye
    donusur: kurum "Network, Linux" yazdiysa, havuzda bu yetkinliklere
    sahip adaylari dogrudan suzebilir. Bolum bazli aramadan cok daha dar
    bir eslestirme saglar.
    """
    if request.method == "POST":
        current_user.company_name = request.form.get("company_name", "").strip() or current_user.company_name
        current_user.contact_person = request.form.get("contact_person", "").strip() or None
        current_user.sector = request.form.get("sector", "").strip()[:160] or None
        current_user.website = request.form.get("website", "").strip()[:255] or None
        current_user.about = request.form.get("about", "").strip() or None

        # Yetkinlikleri normalize et: fazla bosluk ve tekrarlari temizle
        ham = request.form.get("focus_skills", "")
        temiz, gorulen = [], set()
        for parca in ham.split(","):
            parca = parca.strip()
            if parca and parca.casefold() not in gorulen:
                gorulen.add(parca.casefold())
                temiz.append(parca)
        current_user.focus_skills = ", ".join(temiz)[:400] or None

        db.session.commit()
        flash("Kurum profiliniz güncellendi.", "success")
        return redirect(url_for("company_profile"))

    return render_template("company_profile.html")


# ---------- Kurum: aday havuzu & İndirme ----------

# Aday havuzunda sıralanabilir kolonlar.
# Her kolon için iki fonksiyon: (sıralama değeri, değer eksik mi?)
# Ortalama ve doluluk yüzdesi SQL'de değil Python'da hesaplanıyor (biri metin
# alanından parse ediliyor, diğeri ilişkilere bakan bir metot), bu yüzden
# sıralamanın tamamı Python tarafında yapılır.
CANDIDATE_SORTERS = {
    "name":        (lambda s: (s.full_name or "").casefold(), lambda s: not (s.full_name or "").strip()),
    "department":  (lambda s: (s.department or "").casefold(), lambda s: not (s.department or "").strip()),
    "gpa":         (lambda s: s.gpa_value or 0.0, lambda s: s.gpa_value is None),
    "experience":  (lambda s: len(s.experiences), lambda s: False),
    "project":     (lambda s: len(s.projects), lambda s: False),
    "certificate": (lambda s: len(s.certificates), lambda s: False),
    "transcript":  (lambda s: (bool(s.transcript_filename), s.transcript_verified),
                    lambda s: False),
    "completion":  (lambda s: s.profile_completion(), lambda s: False),
    "created":     (lambda s: s.created_at or datetime.min, lambda s: s.created_at is None),
}

# Aday havuzunda sayfa basina kayit sayisi
CANDIDATES_PER_PAGE = 25


@app.route("/company/dashboard")
@login_required
@role_required("company")
def company_dashboard():
    selected_department = request.args.get("department", "")
    q = request.args.get("q", "").strip()
    only_with_transcript = request.args.get("has_transcript") == "1"
    only_verified = request.args.get("verified") == "1"
    # Yetkinlik filtresi: "Network" gibi tek bir beceri, ya da kurumun
    # profilindeki aranan yetkinliklerin tamami ("odak" modu).
    skill = request.args.get("skill", "").strip()
    use_focus = request.args.get("focus") == "1"

    try:
        min_completion = int(request.args.get("min_completion", 0))
    except ValueError:
        min_completion = 0

    sort = request.args.get("sort", "name")
    if sort not in CANDIDATE_SORTERS:
        sort = "name"
    direction = "desc" if request.args.get("dir") == "desc" else "asc"

    # Doluluk ve ortalama iliskili tablolardan hesaplanir; ogrenci_sorgusu()
    # olmadan her ogrenci icin ayri sorgu calisirdi (N+1).
    query = ogrenci_sorgusu()
    if selected_department:
        query = query.filter_by(department=selected_department)
    if q:
        # İsim, e-posta ve yetkinliklerde birlikte ara
        like = f"%{q}%"
        query = query.filter(
            db.or_(
                User.full_name.ilike(like),
                User.email.ilike(like),
                User.skills.ilike(like),
            )
        )
    if only_with_transcript:
        query = query.filter(User.transcript_filename.isnot(None))
    if only_verified:
        query = query.filter(User.transcript_verified.is_(True))

    if skill:
        query = query.filter(User.skills.ilike(f"%{skill}%"))
    elif use_focus and current_user.focus_list:
        # Kurumun aradigi yetkinliklerden EN AZ BIRINE sahip adaylar.
        # "hepsine sahip" degil: tek bir eksik beceri iyi bir adayi
        # listeden dusurur, bu da aramayi fazla daraltirdi.
        query = query.filter(db.or_(
            *[User.skills.ilike(f"%{y}%") for y in current_user.focus_list]
        ))

    students = query.all()
    total_students = User.query.filter_by(role="student").count()

    if min_completion:
        students = [s for s in students if s.profile_completion() >= min_completion]

    # İki aşamalı kararlı sıralama: önce değere göre, sonra "eksik olanlar
    # en sona" diye. Python'un sort'u kararlı olduğu için yön ne olursa olsun
    # ortalaması girilmemiş adaylar listenin sonunda kalır.
    value_of, is_missing = CANDIDATE_SORTERS[sort]
    students.sort(key=value_of, reverse=(direction == "desc"))
    students.sort(key=is_missing)

    # Sayfalama: siralama Python tarafinda yapildigi icin dilimleme de burada.
    # Istenen sayfa aralik disindaysa son sayfaya kirpilir, hata vermez.
    match_count = len(students)
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    page_count = max(1, -(-match_count // CANDIDATES_PER_PAGE))
    page = min(page, page_count)
    start = (page - 1) * CANDIDATES_PER_PAGE
    students = students[start:start + CANDIDATES_PER_PAGE]

    departments = Department.query.order_by(Department.name).all()

    return render_template(
        "company_dashboard.html",
        students=students,
        departments=departments,
        selected_department=selected_department,
        q=q,
        only_with_transcript=only_with_transcript,
        only_verified=only_verified,
        skill=skill,
        use_focus=use_focus,
        min_completion=min_completion,
        sort=sort,
        direction=direction,
        total_students=total_students,
        match_count=match_count,
        page=page,
        page_count=page_count,
        range_start=start + 1 if match_count else 0,
        range_end=start + len(students),
    )


@app.route("/company/student/<int:student_id>")
@login_required
@role_required("company", "admin")
def student_detail(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    return render_template("cv_detail.html", student=student, is_own_preview=False)


# ---------- CV PDF: ortak yardimcilar ----------

# PDF kutuphanesinin acabilecegi resim bicimleri. Liste acik tutuluyor cunku
# desteklenmeyen bir bicim PDF uretimini tamamen cokertir; resimsiz bir CV,
# hata sayfasindan iyidir. (png, jpg ve webp sorunsuz gomuluyor.)
PDF_RESIM_BICIMLERI = (".png", ".jpg", ".jpeg", ".webp")


def pdf_foto_adi(student):
    """Fotograf PDF'e girebilecek durumdaysa dosya adini, degilse None doner."""
    foto = student.photo_filename
    if not foto:
        return None
    uygun = foto.lower().endswith(PDF_RESIM_BICIMLERI)
    varmi = os.path.exists(os.path.join(PHOTO_FOLDER, os.path.basename(foto)))
    return foto if (uygun and varmi) else None


def pdf_link_callback(uri, rel):
    """Sablondaki goreli yollari diskteki gercek dosyaya cevirir.

    Profil fotograflari static/ altinda DEGIL, DATA_DIR altindaki
    uploads/photos klasorunde duruyor (kalici disk). Bu yuzden ayri
    ele alinmalari gerekiyor; yoksa xhtml2pdf dosyayi bulamaz ve
    resim PDF'e hic girmez.
    """
    if uri.startswith("data:"):
        # pdf_foto_uri() fotografi data URI olarak gomer; yola cevrilmemeli.
        return uri
    if uri.startswith("uploads/photos/"):
        return os.path.join(PHOTO_FOLDER, os.path.basename(uri))
    if uri.startswith("static/"):
        return os.path.join(BASE_DIR, uri)
    return os.path.join(BASE_DIR, "static", uri)


def pdf_uret(sablon, **baglam):
    """Sablonu PDF'e cevirir. Basarisizsa None, basariliysa PDF baytlari doner."""
    html_content = render_template(sablon, **baglam)
    pdf_buffer = BytesIO()
    pisa_status = pisa.CreatePDF(
        src=html_content,
        dest=pdf_buffer,
        encoding="utf-8",
        link_callback=pdf_link_callback,
    )
    if pisa_status.err:
        return None
    return pdf_buffer.getvalue()


def _daire_kes(foto, zemin, halka="#ffffff", halka_orani=0.035):
    """Kare bir fotografi daire seklinde keser, beyaz ince bir halka ekler.

    xhtml2pdf'te border-radius yok; yuvarlak cerceve ancak resmin kendisi
    yuvarlaksa elde edilir. Kenarlar puruzsuz olsun diye maskeler 4 kat
    buyuk cizilip kucultuluyor. Arka plan SAYDAM birakilmiyor, sablonun
    zemin rengiyle dolduruluyor: saydam PNG'nin PDF'e her surumde ayni
    gomulecegi garanti degil, duz renk her yerde ayni gorunur.
    """
    from PIL import Image, ImageDraw

    n = foto.size[0]
    kat = 4
    hal = max(2, int(n * halka_orani))

    dis = Image.new("L", (n * kat, n * kat), 0)
    ImageDraw.Draw(dis).ellipse((0, 0, n * kat - 1, n * kat - 1), fill=255)
    ic = Image.new("L", (n * kat, n * kat), 0)
    ImageDraw.Draw(ic).ellipse((hal * kat, hal * kat, (n - hal) * kat - 1, (n - hal) * kat - 1), fill=255)
    dis = dis.resize((n, n), Image.LANCZOS)
    ic = ic.resize((n, n), Image.LANCZOS)

    tuval = Image.new("RGB", (n, n), zemin)
    tuval.paste(Image.new("RGB", (n, n), halka), (0, 0), dis)
    tuval.paste(foto, (0, 0), ic)
    return tuval


def pdf_foto_uri(dosya_adi, bicim, zemin="#ffffff"):
    """Profil fotografini PDF icin hazirlar ve data URI olarak doner.

    bicim: "yuvarlak" (kare kirpilip daire kesilir) veya "dikdortgen" (3:4
    vesikalik orani). Ogrencinin yukledigi fotograf her oranda olabilir;
    sablonda width ve height'i elle vermek fotografi ezerdi, bu yuzden
    resim burada ortadan kirpilip hedef orana getiriliyor.

    Fotograf bozuksa veya acilamiyorsa None doner: fotografsiz bir CV,
    hata sayfasindan iyidir.
    """
    from PIL import Image, ImageOps

    yol = os.path.join(PHOTO_FOLDER, os.path.basename(dosya_adi))
    try:
        with Image.open(yol) as kaynak:
            kaynak = ImageOps.exif_transpose(kaynak).convert("RGB")
            boyut = (360, 360) if bicim == "yuvarlak" else (300, 400)
            # centering y=0.3: yuz genelde karenin ust yarisindadir
            foto = ImageOps.fit(kaynak, boyut, Image.LANCZOS, centering=(0.5, 0.3))
        tampon = BytesIO()
        if bicim == "yuvarlak":
            _daire_kes(foto, zemin).save(tampon, "PNG")
            tur = "image/png"
        else:
            foto.save(tampon, "JPEG", quality=88)
            tur = "image/jpeg"
    except Exception as hata:
        logging.getLogger("pdf").warning("Fotograf PDF icin hazirlanamadi: %s", hata)
        return None
    return f"data:{tur};base64," + base64.b64encode(tampon.getvalue()).decode("ascii")


# ---------- CV PDF: mevcut tek sayfalik indirme ----------

@app.route("/company/student/<int:student_id>/pdf")
@app.route("/student/cv-pdf", endpoint="download_own_cv_pdf")
@login_required
def download_student_cv_pdf(student_id=None):
    """CV'yi PDF olarak indirir.

    Kurum ve yonetici herhangi bir adayin CV'sini; ogrenci YALNIZCA kendi
    CV'sini indirebilir. Ogrenciler icin /student/cv-pdf kisayolu var,
    boylece adres cubugunda /company/... gormuyorlar.
    """
    if student_id is None:                       # /student/cv-pdf
        student_id = current_user.id

    if current_user.role == "student":
        if current_user.id != student_id:
            abort(403)
    elif current_user.role not in ("company", "admin"):
        abort(403)

    student = User.query.filter_by(id=student_id, role="student").first_or_404()

    pdf_data = pdf_uret("cv_pdf.html", student=student, foto=pdf_foto_adi(student))
    if pdf_data is None:
        flash("PDF oluşturulurken bir hata meydana geldi.", "error")
        return redirect(url_for("student_detail", student_id=student.id))

    # Dosya adi tek yerden: Turkce karakterleri de dogru isleyen cv_dosya_adlari.
    ascii_ad, utf8_ad = cv_dosya_adlari(student.full_name)
    response = make_response(pdf_data)
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=\"{ascii_ad}\"; filename*=UTF-8''{quote(utf8_ad)}"
    )
    return response


# ---------- CV PDF: sablon secerek indirme ----------
#
# Numara -> sablon. "foto" sablonun fotografi nasil gosterdigini soyler:
#   None                      fotografsiz (Sade, Akademik)
#   ("yuvarlak", zemin_rengi) daire; zemin, fotografin durdugu bolgenin rengi
#   ("dikdortgen", None)      3:4 vesikalik
# Sablonlar xhtml2pdf icin yazildi: flex/grid yok, her cok kolonlu yerlesim
# <table>. Sablon eklerken bu sozluge bir satir + templates/cv_templates/
# altina bir dosya yeter.
CV_SABLONLARI = {
    1: {"ad": "Sade",        "dosya": "cv_templates/template_1.html", "foto": None},
    2: {"ad": "Modern",      "dosya": "cv_templates/template_2.html", "foto": ("yuvarlak", "#1f2a44")},
    3: {"ad": "Profesyonel", "dosya": "cv_templates/template_3.html", "foto": ("dikdortgen", None)},
    4: {"ad": "Akademik",    "dosya": "cv_templates/template_4.html", "foto": None},
    5: {"ad": "Yaratıcı",    "dosya": "cv_templates/template_5.html", "foto": ("yuvarlak", "#0f5c63")},
    6: {"ad": "Klasik",      "dosya": "cv_templates/template_6.html", "foto": ("dikdortgen", None)},
}

_TR_ASCII = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


def cv_dosya_adlari(ad_soyad):
    """('Ad_Soyad_CV.pdf', 'Ad_Soyad_CV.pdf' Turkce karakterli) cifti doner.

    NFKD tek basina yetmez: 'ı' ayrismaz ve ASCII'ye cevrilirken kaybolur
    ('Kırıkkale' -> 'Krkkale'). Once Turkce harfler elle esleniyor.
    """
    ad = (ad_soyad or "").strip() or "Ogrenci"
    ascii_ad = unicodedata.normalize("NFKD", ad.translate(_TR_ASCII)).encode("ascii", "ignore").decode("ascii")
    ascii_ad = re.sub(r"[^A-Za-z0-9]+", "_", ascii_ad).strip("_") or "Ogrenci"
    # filename* icin gercek ad: bosluklar alt cizgi, dosya sistemi icin
    # sakincali karakterler atilir.
    gercek_ad = re.sub(r'[\\/:;*?"<>|\x00-\x1f\x7f]+', "", ad)
    gercek_ad = re.sub(r"\s+", "_", gercek_ad).strip("_.") or "Ogrenci"
    return f"{ascii_ad}_CV.pdf", f"{gercek_ad}_CV.pdf"


@app.route("/download_template/<int:template_id>")
@login_required
@role_required("student")
# PDF uretimi islemciyi yorar; yine de bir sinifin ayni IP'den (NAT) ayni anda
# indirebilmesi icin sinir genis tutuldu.
@limiter.limit("30 per minute; 300 per hour")
def download_template(template_id):
    """Oturum acmis ogrencinin CV'sini secilen sablonla PDF olarak indirir.

    1-6 disindaki numara 404 doner. Yalnizca ogrencinin KENDI verisi
    kullanilir (adreste ogrenci numarasi yok), baskasinin CV'sini indirmek
    icin parametre oynatilamaz.
    """
    sablon = CV_SABLONLARI.get(template_id)
    if sablon is None:
        abort(404)

    student = current_user._get_current_object()

    foto_uri = None
    foto_adi = pdf_foto_adi(student)
    if sablon["foto"] and foto_adi:
        bicim, zemin = sablon["foto"]
        foto_uri = pdf_foto_uri(foto_adi, bicim, zemin)

    yetkinlikler = [y.strip() for y in (student.skills or "").split(",") if y.strip()]

    pdf_data = pdf_uret(
        sablon["dosya"],
        student=student,
        foto_uri=foto_uri,
        yetkinlikler=yetkinlikler,
    )
    if pdf_data is None:
        flash("PDF oluşturulurken bir hata meydana geldi.", "error")
        return redirect(url_for("student_cv_form"))

    ascii_ad, utf8_ad = cv_dosya_adlari(student.full_name)
    yanit = make_response(pdf_data)
    yanit.mimetype = "application/pdf"
    yanit.headers["Content-Disposition"] = (
        f'attachment; filename="{ascii_ad}"; filename*=UTF-8\'\'{quote(utf8_ad)}'
    )
    # Kisisel veri iceriyor: ara bellekte ve paylasimli vekillerde kalmasin.
    yanit.headers["Cache-Control"] = "private, no-store"
    return yanit


@app.route("/company/transcript/<int:student_id>")
@login_required
@role_required("company", "admin")
def download_transcript(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    if not student.transcript_filename:
        abort(404)
    return send_from_directory(app.config["UPLOAD_FOLDER"], student.transcript_filename)


@app.route("/student/transcript")
@login_required
@role_required("student")
def download_own_transcript():
    if not current_user.transcript_filename:
        abort(404)
    return send_from_directory(app.config["UPLOAD_FOLDER"], current_user.transcript_filename)


# ---------- Mesajlaşma ----------
#
# Kim kime BASLATABILIR:
#   kurum  -> ogrenci    (onayli kurum, bir adayi gorup iletisime gecer)
#   herkes -> yonetici   (destek)
#   yonetici -> herkes
#   ogrenci -> kurum     yalnizca CEVAP olarak (once kurum yazmis olmali)
#
# Ogrencinin kuruma kendiliginden yazamamasinin sebebi: ogrenci kurum
# listesini zaten gormuyor, ve bu kisit istenmeyen mesaji bastan engelliyor.


def mesaj_atabilir_mi(gonderen, alici):
    """gonderen, alici'ya YENI bir konusma baslatabilir mi?"""
    if gonderen.id == alici.id:
        return False

    # Yonetici her iki yonde de serbest (destek kanali)
    if gonderen.role == "admin" or alici.role == "admin":
        return True

    # Kurum -> ogrenci: kurumun onayli olmasi sart
    if gonderen.role == "company" and alici.role == "student":
        return gonderen.is_approved

    # Ogrenci -> kurum: yalnizca o kurum daha once yazmissa (cevap)
    if gonderen.role == "student" and alici.role == "company":
        return Message.query.filter_by(
            sender_id=alici.id, recipient_id=gonderen.id
        ).first() is not None

    return False


def konusma_sorgusu(a_id, b_id):
    """Iki kullanici arasindaki tum mesajlar (her iki yon)."""
    return Message.query.filter(
        db.or_(
            db.and_(Message.sender_id == a_id, Message.recipient_id == b_id),
            db.and_(Message.sender_id == b_id, Message.recipient_id == a_id),
        )
    )


@app.context_processor
def inject_unread():
    """Üst menüdeki okunmamış sayısı. Her şablonda kullanılabilir."""
    if not current_user.is_authenticated:
        return {"okunmamis_mesaj": 0}
    return {"okunmamis_mesaj": Message.query.filter_by(
        recipient_id=current_user.id, read_at=None).count()}


@app.route("/mesajlar")
@login_required
def messages_inbox():
    uid = current_user.id
    hepsi = (Message.query
             .filter(db.or_(Message.sender_id == uid, Message.recipient_id == uid))
             .order_by(Message.created_at.desc())
             .all())

    # En yeniden eskiye gidildigi icin her kisinin ILK gorulen mesaji son mesajidir
    konusmalar = {}
    for m in hepsi:
        diger_id = m.recipient_id if m.sender_id == uid else m.sender_id
        if diger_id not in konusmalar:
            konusmalar[diger_id] = {"kisi": m.karsi_taraf(uid), "son": m, "okunmamis": 0}
        if m.recipient_id == uid and m.read_at is None:
            konusmalar[diger_id]["okunmamis"] += 1

    return render_template("messages_inbox.html", konusmalar=list(konusmalar.values()))


@app.route("/mesajlar/<int:user_id>", methods=["GET", "POST"])
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def messages_thread(user_id):
    diger = User.query.get_or_404(user_id)
    if diger.id == current_user.id:
        abort(403)

    var_olan = konusma_sorgusu(current_user.id, diger.id).first()

    # Konusma yoksa yeni baslatma izni aranir; varsa taraflar devam edebilir.
    if not var_olan and not mesaj_atabilir_mi(current_user, diger):
        abort(403)

    if request.method == "POST":
        govde = request.form.get("body", "").strip()
        if not govde:
            flash("Boş mesaj gönderilemez.", "error")
        elif len(govde) > 4000:
            flash("Mesaj çok uzun (en fazla 4000 karakter).", "error")
        else:
            db.session.add(Message(
                sender_id=current_user.id, recipient_id=diger.id, body=govde))
            db.session.commit()
        return redirect(url_for("messages_thread", user_id=diger.id))

    mesajlar = konusma_sorgusu(current_user.id, diger.id).order_by(Message.created_at).all()

    # Acilan konusmadaki okunmamislari okundu isaretle
    okunmamis = [m for m in mesajlar if m.recipient_id == current_user.id and m.read_at is None]
    if okunmamis:
        simdi = datetime.now()
        for m in okunmamis:
            m.read_at = simdi
        db.session.commit()

    return render_template("messages_thread.html", diger=diger, mesajlar=mesajlar)


# ---------- Yönetici (kampüs koordinatörü) ----------
#
# Kurum hesaplari is_approved=False olarak dogar ve onaylanmadan giris
# yapamaz. Onay, bugune kadar yalnizca "flask approve-company" komutuyla
# veriliyordu; buradaki ekranlar ayni isi tarayicidan yapar.
#
# Yonetici hesabi tarayicidan ACILAMAZ: kayit sayfasi yoktur, yalnizca
# "flask create-admin" komutuyla olusturulur. Aksi halde isteyen herkes
# yonetici olup butun ogrenci verisine erisebilirdi.


# Yonetici girisi en dar sinira tabi: tek bir hesap var, mesru kullanici
# gunde birkac kez giriyor. Saldirgan icin ise 5 deneme/dakika, sozluk
# saldirisini pratikte imkansiz hale getirir.
@app.route("/admin/giris", methods=["GET", "POST"])
@limiter.limit("15 per minute; 60 per hour", methods=["POST"])
def admin_login():
    if current_user.is_authenticated and current_user.role == "admin":
        return redirect(url_for("admin_overview"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email, role="admin").first()
        if user and check_password_hash(user.password_hash, password):
            giris_yap(user)
            guvenlik_log.info(
                "Yonetici girisi: %s (IP: %s)", email, get_remote_address())
            return redirect(url_for("admin_overview"))

        # Yonetici hesabina yonelik denemeler ayrica dikkat cekici
        guvenlik_log.warning(
            "BASARISIZ YONETICI GIRISI: %s (IP: %s)", email, get_remote_address())
        flash("E-posta veya şifre hatalı.", "error")
        return redirect(url_for("admin_login"))

    return render_template("admin_login.html")


@app.route("/admin/kurumlar")
@login_required
@role_required("admin")
def admin_companies():
    companies = User.query.filter_by(role="company").order_by(User.created_at.desc()).all()
    pending = [c for c in companies if c.basvuru_durumu == "bekliyor"]
    approved = [c for c in companies if c.basvuru_durumu == "onayli"]
    rejected = [c for c in companies if c.basvuru_durumu == "reddedildi"]
    return render_template(
        "admin_companies.html", pending=pending, approved=approved, rejected=rejected
    )


@app.route("/admin/kurumlar/<int:company_id>/onayla", methods=["POST"])
@login_required
@role_required("admin")
def admin_approve_company(company_id):
    company = User.query.filter_by(id=company_id, role="company").first_or_404()
    company.is_approved = True
    company.approved_at = datetime.now()
    company.approved_by_id = current_user.id
    # Daha once reddedilmisse o kayit silinir: hesap artik onayli.
    company.rejected_at = None
    company.rejected_by_id = None
    company.rejection_reason = None
    db.session.commit()
    flash(f"{company.company_name} onaylandı. Artık aday havuzuna erişebilir.", "success")
    return redirect(url_for("admin_companies"))


@app.route("/admin/kurumlar/<int:company_id>/reddet", methods=["POST"])
@login_required
@role_required("admin")
def admin_reject_company(company_id):
    """Basvuruyu reddeder.

    Hesap SILINMEZ, "reddedildi" olarak isaretlenir. Boylece kurum giris
    denediginde sonsuza kadar "onay bekleniyor" gormek yerine net bir
    cevap alir, karar kayda geçer ve gerekirse yeniden degerlendirilir.
    """
    company = User.query.filter_by(id=company_id, role="company").first_or_404()
    sebep = request.form.get("reason", "").strip()[:500]

    company.is_approved = False
    company.rejected_at = datetime.now()
    company.rejected_by_id = current_user.id
    company.rejection_reason = sebep or None
    db.session.commit()

    guvenlik_log.info("Kurum basvurusu reddedildi: %s, yonetici=%s",
                      company.email, current_user.email)
    flash(f"{company.company_name} başvurusu reddedildi.", "success")
    return redirect(url_for("admin_companies"))


@app.route("/admin/kurumlar/<int:company_id>/yeniden", methods=["POST"])
@login_required
@role_required("admin")
def admin_reconsider_company(company_id):
    """Reddedilen basvuruyu tekrar 'bekliyor' durumuna alir."""
    company = User.query.filter_by(id=company_id, role="company").first_or_404()
    company.rejected_at = None
    company.rejected_by_id = None
    company.rejection_reason = None
    db.session.commit()
    flash(f"{company.company_name} yeniden değerlendirmeye alındı.", "success")
    return redirect(url_for("admin_companies"))


@app.route("/admin/kurumlar/<int:company_id>/iptal", methods=["POST"])
@login_required
@role_required("admin")
def admin_revoke_company(company_id):
    company = User.query.filter_by(id=company_id, role="company").first_or_404()
    company.is_approved = False
    # approved_at/approved_by MEVCUT onayi tarif eder; erisim kalkinca
    # temizlenir. Tam bir gecmis (her onay/iptal hareketi) istenirse ayri
    # bir tablo gerekir; bu iki kolon yalnizca son durumu tutar.
    company.approved_at = None
    company.approved_by_id = None
    db.session.commit()
    flash(f"{company.company_name} erişimi kaldırıldı.", "success")
    return redirect(url_for("admin_companies"))


@app.route("/admin")
@login_required
@role_required("admin")
def admin_overview():
    """Koordinatorun giris ekrani: platformun tek bakista ozeti."""
    students = ogrenci_sorgusu().all()
    companies = User.query.filter_by(role="company").all()
    departments = Department.query.order_by(Department.name).all()

    ozet = {
        "ogrenci": len(students),
        "eksiksiz": sum(1 for s in students if s.is_profile_complete()),
        "transkript": sum(1 for s in students if s.transcript_filename),
        "dogrulanmis": sum(1 for s in students if s.transcript_verified),
        "kurum_onayli": sum(1 for c in companies if c.is_approved),
        "kurum_bekleyen": sum(1 for c in companies if c.basvuru_durumu == "bekliyor"),
        "kurum_reddedilen": sum(1 for c in companies if c.basvuru_durumu == "reddedildi"),
    }

    # Bolum dagilimi: hangi bolumde kac ogrenci, en kalabaliktan baslayarak
    dagilim = sorted(
        ((d.name, sum(1 for s in students if s.department == d.name)) for d in departments),
        key=lambda x: -x[1],
    )
    # Listede olmayan bir bolume kayitli ogrenciler (eski/bozuk veri)
    bilinen = {d.name for d in departments}
    baska = sum(1 for s in students if s.department and s.department not in bilinen)

    return render_template(
        "admin_overview.html", ozet=ozet, dagilim=dagilim, baska=baska,
        en_cok=max((a for _, a in dagilim), default=0),
    )


@app.route("/admin/ogrenciler")
@login_required
@role_required("admin")
def admin_students():
    """Ogrenci listesi.

    Koordinatorun ogrencileri gorebilmesi gerekir: destek istegi geldiginde
    kisiyi bulmak, profili eksik olanlari tespit edip hatirlatma yapmak ve
    sahte kayitlari temizlemek icin.
    """
    q = request.args.get("q", "").strip()
    durum = request.args.get("durum", "")

    query = ogrenci_sorgusu()
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(User.full_name.ilike(like), User.email.ilike(like)))

    students = query.all()

    if durum == "eksik":
        students = [s for s in students if not s.is_profile_complete()]
    elif durum == "transkriptsiz":
        students = [s for s in students if not s.transcript_filename]
    elif durum == "dogrulanmamis":
        students = [s for s in students if s.transcript_filename and not s.transcript_verified]

    students.sort(key=lambda s: (s.full_name or "").casefold())

    return render_template(
        "admin_students.html", students=students, q=q, durum=durum,
        toplam=User.query.filter_by(role="student").count(),
    )


@app.route("/admin/ogrenciler/<int:student_id>/transkript-dogrula", methods=["POST"])
@login_required
@role_required("admin")
def admin_verify_transcript(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    if not student.transcript_filename:
        flash("Bu öğrencinin yüklenmiş transkripti yok.", "error")
        return redirect(url_for("admin_students"))

    student.transcript_verified = True
    student.transcript_verified_at = datetime.now()
    student.transcript_verified_by_id = current_user.id
    db.session.commit()
    guvenlik_log.info("Transkript dogrulandi: ogrenci=%s, yonetici=%s",
                      student.email, current_user.email)
    flash(f"{student.full_name} — transkript doğrulandı.", "success")
    return redirect(request.referrer or url_for("admin_students"))


@app.route("/admin/ogrenciler/<int:student_id>/transkript-iptal", methods=["POST"])
@login_required
@role_required("admin")
def admin_unverify_transcript(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    student.transcript_verified = False
    student.transcript_verified_at = None
    student.transcript_verified_by_id = None
    db.session.commit()
    guvenlik_log.info("Transkript dogrulamasi kaldirildi: ogrenci=%s, yonetici=%s",
                      student.email, current_user.email)
    flash(f"{student.full_name} — transkript doğrulaması kaldırıldı.", "success")
    return redirect(request.referrer or url_for("admin_students"))


@app.route("/admin/kullanici/<int:user_id>/sil", methods=["POST"])
@login_required
@role_required("admin")
def admin_delete_user(user_id):
    """Hesabi ve ona bagli her seyi siler. GERI ALINAMAZ.

    Veritabani kaydi cascade ile gider (egitim/deneyim/sertifika/proje), ama
    diskteki dosyalar otomatik silinmez -- onlari elle kaldirmak gerekir,
    aksi halde silinen ogrencinin transkripti sunucuda kalirdi.
    """
    user = User.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash("Kendi hesabınızı silemezsiniz.", "error")
        return redirect(url_for("admin_students"))
    if user.role == "admin":
        flash("Yönetici hesapları buradan silinemez.", "error")
        return redirect(url_for("admin_students"))

    ad = user.full_name or user.company_name or user.email
    eposta, rol = user.email, user.role
    hesabi_sil(user)

    guvenlik_log.warning("Hesap silindi: %s (%s), silen yonetici=%s",
                         eposta, rol, current_user.email)
    flash(f"{ad} hesabı ve tüm kayıtları silindi.", "success")
    return redirect(url_for("admin_students") if rol == "student"
                    else url_for("admin_companies"))


@app.route("/admin/bolumler", methods=["GET", "POST"])
@login_required
@role_required("admin")
def admin_departments():
    """Bolum listesi yonetimi.

    Bolumler onceden yalnizca seed_departments() icinde sabitti; yeni bolum
    eklemek kod degisikligi gerektiriyordu. Burasi koordinatorun kendi
    ekleyip silebilmesi icin.
    """
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Bölüm adı boş olamaz.", "error")
        elif Department.query.filter_by(name=name).first():
            flash(f"'{name}' zaten listede.", "error")
        else:
            db.session.add(Department(name=name))
            db.session.commit()
            flash(f"'{name}' bölümü eklendi.", "success")
        return redirect(url_for("admin_departments"))

    departments = Department.query.order_by(Department.name).all()
    # Her bolumde kac ogrenci var: silmeden once uyarmak icin
    counts = {
        d.name: User.query.filter_by(role="student", department=d.name).count()
        for d in departments
    }
    return render_template(
        "admin_departments.html", departments=departments, counts=counts
    )


@app.route("/admin/bolumler/<int:department_id>/sil", methods=["POST"])
@login_required
@role_required("admin")
def admin_delete_department(department_id):
    department = Department.query.get_or_404(department_id)

    # Bolum, ogrenci kayitlarinda metin olarak tutuluyor (iliski degil).
    # Silinirse o ogrencilerin bolumu listede olmayan bir metne doner ve
    # filtrelerde kaybolurlar; bu yuzden doluyken silinmesine izin yok.
    in_use = User.query.filter_by(role="student", department=department.name).count()
    if in_use:
        flash(
            f"'{department.name}' silinemez: {in_use} öğrenci bu bölüme kayıtlı. "
            "Önce o öğrencilerin bölümünü değiştirin.",
            "error",
        )
    else:
        db.session.delete(department)
        db.session.commit()
        flash(f"'{department.name}' bölümü silindi.", "success")

    return redirect(url_for("admin_departments"))


# ---------- KVKK: ilgili kişinin silme talebi ----------

@app.route("/student/hesap-sil", methods=["POST"])
@login_required
@role_required("student")
@limiter.limit("10 per hour")
def student_delete_account():
    """Ogrenci kendi hesabini ve tum verisini siler (KVKK md. 7 ve md. 11).

    Yanlislikla tiklamaya karsi sifre tekrar istenir. Silme geri alinamaz;
    yedeklerde kalan kopyalar yedek saklama suresi dolunca kendiliginden
    gider ("flask yedekle" son N yedegi tutar).
    """
    if not check_password_hash(current_user.password_hash, request.form.get("password", "")):
        flash("Şifre hatalı; hesabınız silinmedi.", "error")
        return redirect(url_for("student_dashboard"))

    user = db.session.get(User, current_user.id)
    eposta = user.email
    logout_user()
    hesabi_sil(user)
    guvenlik_log.warning("Ogrenci kendi hesabini sildi (KVKK silme talebi): %s", eposta)
    flash("Hesabınız ve tüm kayıtlarınız silindi.", "success")
    return redirect(url_for("index"))


# ---------- Yönetici: API anahtarları ----------

# Anahtar gecerlilik secenekleri (gun -> etiket). Suresiz secenek BILEREK yok:
# her erisim bir gun kendiliginden kapanmali.
API_ANAHTAR_SURELERI = {7: "7 gün", 30: "30 gün", 90: "3 ay", 180: "6 ay", 365: "1 yıl"}
API_ANAHTAR_VARSAYILAN_SURE = 30

# Iptal edilen ya da suresi dolan bir anahtar bu kadar gun sonra kayit olarak
# da silinir; o zamana dek listede "iptal/suresi doldu" olarak kalir, boylece
# yonetici son durumu gorebilir. Kalici denetim izi zaten guvenlik_log'da
# tutuldugu icin eski satiri veritabaninda suresiz saklamanin degeri sinirli.
# Daha kisa/uzun istenirse yalnizca bu sayi degistirilir.
API_ANAHTAR_SAKLAMA_GUN = 7


def eski_api_anahtarlarini_temizle():
    """Saklama suresini asmis (iptal edilmis ya da suresi dolmus) anahtarlari siler.

    Zamanlanmis bir is (cron) yok; temizlik yonetici anahtar sayfasini her
    actiginda firsatci olarak yapilir. Silinen anahtar sayisini doner.
    """
    sinir = datetime.utcnow() - timedelta(days=API_ANAHTAR_SAKLAMA_GUN)
    silinecek = ApiAnahtari.query.filter(
        db.or_(
            db.and_(ApiAnahtari.iptal_at.isnot(None), ApiAnahtari.iptal_at < sinir),
            db.and_(ApiAnahtari.iptal_at.is_(None), ApiAnahtari.son_gecerlilik_at < sinir),
        )
    ).all()
    for anahtar in silinecek:
        db.session.delete(anahtar)
    if silinecek:
        db.session.commit()
        guvenlik_log.info("%d eski API anahtari kaydi otomatik silindi (saklama %d gun)",
                          len(silinecek), API_ANAHTAR_SAKLAMA_GUN)
    return len(silinecek)


@app.route("/admin/api-anahtarlari", methods=["GET", "POST"])
@login_required
@role_required("admin")
def admin_api_keys():
    """API anahtari uretme ve listeleme.

    Uretilen anahtar YALNIZCA BIR KEZ gosterilir; veritabanina yalnizca
    ozeti yazilir.

    POST-Redirect-GET: POST'tan sonra ayni sayfaya yonlendirilir. Yonlendirme
    olmasaydi tarayicida "yenile" formu tekrar gonderir ve her yenilemede
    yeni bir anahtar uretilirdi. Ham anahtar yonlendirme arasinda oturumda
    tasinir ve GET'te session.pop ile okunup HEMEN silinir; ikinci GET'te
    artik yoktur.
    """
    if request.method == "POST":
        ad = request.form.get("ad", "").strip()
        sure = request.form.get("sure_gun", type=int)
        if not ad:
            flash("Anahtarın kime verildiğini yazın.", "error")
        elif len(ad) > 120:
            flash("Ad en fazla 120 karakter olabilir.", "error")
        elif sure not in API_ANAHTAR_SURELERI:
            flash("Geçerlilik süresini listeden seçin.", "error")
        else:
            ham, ozet, on_ek = anahtar_uret()
            simdi = datetime.utcnow()
            db.session.add(ApiAnahtari(ad=ad, on_ek=on_ek, ozet=ozet,
                                       olusturan_id=current_user.id,
                                       olusturma_at=simdi,
                                       son_gecerlilik_at=simdi + timedelta(days=sure)))
            db.session.commit()
            guvenlik_log.info("API anahtari uretildi: %s (%s), yonetici=%s",
                              ad, on_ek, current_user.email)
            session["yeni_api_anahtari"] = {
                "ad": ad, "deger": ham,
                "bitis": (simdi + timedelta(days=sure)).strftime("%d.%m.%Y")}
        return redirect(url_for("admin_api_keys"))

    yeni_anahtar = session.pop("yeni_api_anahtari", None)
    eski_api_anahtarlarini_temizle()
    anahtarlar = ApiAnahtari.query.order_by(ApiAnahtari.iptal_at.isnot(None),
                                            ApiAnahtari.olusturma_at.desc()).all()
    return render_template("admin_api_keys.html", anahtarlar=anahtarlar,
                           yeni_anahtar=yeni_anahtar, sureler=API_ANAHTAR_SURELERI,
                           varsayilan_sure=API_ANAHTAR_VARSAYILAN_SURE,
                           taban=request.url_root.rstrip("/"))


@app.route("/admin/api-anahtarlari/<int:anahtar_id>/iptal", methods=["POST"])
@login_required
@role_required("admin")
def admin_revoke_api_key(anahtar_id):
    """Anahtari iptal eder. Kayit silinmez: kimin ne zaman eristigi kalir."""
    anahtar = ApiAnahtari.query.get_or_404(anahtar_id)
    if anahtar.aktif:
        anahtar.iptal_at = datetime.utcnow()
        db.session.commit()
        guvenlik_log.warning("API anahtari iptal edildi: %s (%s), yonetici=%s",
                             anahtar.ad, anahtar.on_ek, current_user.email)
        flash(f"'{anahtar.ad}' anahtarı iptal edildi; artık veri çekemez.", "success")
    return redirect(url_for("admin_api_keys"))


# ---------- Çıkış ----------

@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("index"))


# ---------- API katmani ----------
# JSON'u girintili bas. Varsayilan sikistirilmis bicim tek satirdir ve
# tarayicida okunaksiz bir metin duvari olarak gorunur. Bu API insan
# tarafindan da acilacagi icin (uc noktayi tarayiciya yazip bakmak) okunurluk
# birkac yuz baytlik buyumeye deger.
app.json.compact = False


# Blueprint, Flask'ta rotalari ortak bir onek ve ortak davranis altinda
# grupladan yapidir -- Laravel'deki routes/api.php dosyasinin karsiligi.
# Ayri bir dosyada (api.py) durur: sayfalar insana, API makineye konusur.
app.register_blueprint(api_blueprint)

# API acik bir veri kaynagi; sayfalardan daha genis bir sinir yeterli ama
# sinirsiz olmamali. Bir betik saniyede yuzlerce istek atarsa ucretsiz
# katmanin gunluk CPU butcesi tukenir ve SITE TAMAMEN durur.
limiter.limit("120 per minute; 2000 per hour")(api_blueprint)

# API CSRF'ten muaf DEGIL: CSRF yalnizca durum degistiren metotlara uygulanir ve
# API'de yalnizca GET var, muafiyete gerek yok. Ileride POST eklenirse varsayilan
# olarak korumali gelir; muafiyet ancak bilincli bir kararla eklenir.


def create_app():
    with app.app_context():
        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
        os.makedirs(app.config["PHOTO_FOLDER"], exist_ok=True)
        db.create_all()
        seed_departments()
    return app


if __name__ == "__main__":
    create_app()
    # Debug modu disa acik bir adreste ASLA acik olmamali: hata aninda
    # tarayicida interaktif Python konsolu acilir, yani sunucuda kod
    # calistirilabilir. Yerel gelistirmede varsayilan olarak acik kalir;
    # tunel/sunucu icin FLASK_DEBUG=0 verilir.
    debug = os.environ.get("FLASK_DEBUG", "1") != "0"
    port = int(os.environ.get("PORT", 5000))

    # Dinlenecek adres ortamdan okunur; varsayilan olarak yalnizca yerel
    # makineye (127.0.0.1) baglanir. Disa acmak gerektiginde (konteyner,
    # tunel) HOST=0.0.0.0 ortam degiskeni verilir -- ama o zaman debug
    # kapali ve SECRET_KEY ayarlanmis olmalidir (asagidaki kontrol).
    host = os.environ.get("HOST", "127.0.0.1")

    if not debug and app.config["SECRET_KEY"] == "dev-secret-anahtari-degistir":
        raise SystemExit(
            "SECRET_KEY ayarlanmamis. Disa acik calistirmadan once ortam "
            "degiskeni olarak guclu ve rastgele bir deger verin."
        )

    app.run(debug=debug, host=host, port=port)
    
@app.cli.command("approve-company")
def approve_company():
    """Onay bekleyen kurumları listeler ve onaylama imkanı verir."""
    pending = User.query.filter_by(role="company", is_approved=False).all()
    if not pending:
        click.echo("Onay bekleyen kurum bulunmuyor.")
        return

    click.echo("\n--- Onay Bekleyen Kurumlar ---")
    for c in pending:
        click.echo(f"ID: {c.id} | Şirket: {c.company_name} | Yetkili: {c.contact_person} | E-posta: {c.email}")
    
    comp_id = input("\nOnaylamak istediğiniz Kurum ID'sini girin (Tümünü onaylamak için 'all'): ").strip()
    if comp_id == "all":
        for c in pending:
            c.is_approved = True
        db.session.commit()
        click.echo("Tüm kurumlar onaylandı.")
    elif comp_id.isdigit():
        target = User.query.get(int(comp_id))
        if target and target.role == "company":
            target.is_approved = True
            db.session.commit()
            click.echo(f"{target.company_name} başarıyla onaylandı.")
        else:
            click.echo("Geçersiz kurum ID.")


@app.cli.command("create-admin")
def create_admin():
    """Yonetici (kampus koordinatoru) hesabi olusturur.

    Yonetici hesabi tarayicidan acilamaz; tek yol bu komuttur.
    Kullanim:  flask --app app create-admin
    """
    import getpass

    email = input("Yonetici e-postasi: ").strip().lower()
    if not email:
        click.echo("E-posta bos olamaz.")
        return

    if User.query.filter_by(email=email).first():
        click.echo(f"'{email}' ile zaten bir hesap var.")
        return

    full_name = input("Ad soyad: ").strip() or "Kampus Koordinatoru"

    password = getpass.getpass("Sifre (en az 6 karakter): ")
    if len(password) < 6:
        click.echo("Sifre en az 6 karakter olmali.")
        return
    if password != getpass.getpass("Sifre (tekrar): "):
        click.echo("Sifreler eslesmiyor.")
        return

    db.session.add(User(
        email=email,
        password_hash=generate_password_hash(password),
        role="admin",
        full_name=full_name,
    ))
    db.session.commit()
    click.echo(f"Yonetici olusturuldu: {email}")
    click.echo("Giris: /admin/giris")


@app.cli.command("seed-demo")
def seed_demo():
    """Tanitim icin UYDURMA ogrenci verisi olusturur.

    Gercek kisisel veri iceren veritabani sunucuya hic gonderilmez
    (.dockerignore); dagitim bos bir veritabaniyla acilir. Bu komut,
    aray�z� dolu gostermek icin tamamen kurgusal kayitlar uretir.

    Kullanim:  flask --app app seed-demo
    """
    import random
    from datetime import timedelta

    if User.query.filter(User.email.like("%@ornek.edu.tr")).first():
        click.echo("Demo verisi zaten var. Once temizlemek icin: flask --app app clear-demo")
        return

    random.seed(42)   # her calistirmada ayni sonuc

    adlar = ["Elif", "Yusuf", "Zeynep", "Mert", "Ayse", "Burak", "Deniz", "Emre",
             "Selin", "Kaan", "Irem", "Ozan", "Ece", "Baris", "Nehir", "Tolga",
             "Melis", "Arda", "Sude", "Efe", "Derya", "Cem", "Buse", "Hakan",
             "Pinar", "Onur", "Gizem", "Serkan"]
    soyadlar = ["Yilmaz", "Demir", "Kaya", "Celik", "Sahin", "Aydin", "Ozturk",
                "Arslan", "Dogan", "Kilic", "Aslan", "Cetin", "Kara", "Koc"]
    okullar = ["Kirikkale Universitesi", "Yalova Universitesi", "Ege Universitesi",
               "Anadolu Universitesi", "Karadeniz Teknik Universitesi"]
    sirketler = ["Teknoloji A.S.", "Veri Sistemleri", "Fiber Net", "Mavi Yazilim",
                 "Kuzey Telekom", "Akilli Sebeke"]
    pozisyonlar = ["Stajyer Yazilim Gelistirici", "Ag Teknisyeni Stajyeri",
                   "Veri Analisti Stajyeri", "Saha Destek Stajyeri"]
    sertifikalar = [("Ag Temelleri", "Cisco"), ("Bulut Temelleri", "AWS"),
                    ("Veri Analizi", "Google"), ("Siber Guvenlik 101", "TUBITAK")]
    projeler = [("Kampus Ag Simulasyonu", "Python, NS-3"),
                ("Fiber Kesinti Haritasi", "Flask, Leaflet"),
                ("Ogrenci Yoklama Sistemi", "Django, SQLite"),
                ("Sensor Veri Panosu", "Python, Grafana")]

    bolumler = [d.name for d in Department.query.all()] or ["Fiber Teknolojisi"]
    sifre = generate_password_hash("demo1234")
    bugun = datetime.now()

    # Paylasilan ornek transkript (gercek bir belge degil)
    os.makedirs(PHOTO_FOLDER, exist_ok=True)
    os.makedirs(TRANSCRIPT_FOLDER, exist_ok=True)
    ornek_transkript = "ornek_transkript.pdf"
    yol = os.path.join(TRANSCRIPT_FOLDER, ornek_transkript)
    if not os.path.exists(yol):
        from reportlab.pdfgen import canvas
        c = canvas.Canvas(yol)
        c.setFont("Helvetica-Bold", 20)
        c.drawString(70, 760, "ORNEK TRANSKRIPT")
        c.setFont("Helvetica", 11)
        c.drawString(70, 730, "Bu belge tanitim amaciyla uretilmistir.")
        c.drawString(70, 712, "Gercek bir ogrenciye ait degildir.")
        c.save()

    olusan = 0
    for i in range(28):
        ad = f"{adlar[i % len(adlar)]} {random.choice(soyadlar)}"
        eposta = f"ogrenci{i + 1:02d}@ornek.edu.tr"

        # Doluluk cesitliligi: bazilari eksik profil, bazilari eksiksiz
        seviye = i % 4          # 0=cok eksik, 3=eksiksiz
        ogr = User(
            email=eposta,
            password_hash=sifre,
            role="student",
            full_name=ad,
            department=random.choice(bolumler),
            phone=f"05{random.randint(10, 59)}{random.randint(1000000, 9999999)}",
            summary=("Kariyerine aglar ve veri alaninda devam etmek isteyen "
                     "son sinif ogrencisi.") if seviye >= 1 else None,
            skills=", ".join(random.sample(
                ["Python", "SQL", "Linux", "Ag Yonetimi", "Excel", "Git",
                 "Fiber Optik", "Ingilizce"], k=random.randint(3, 5))
            ) if seviye >= 1 else None,
            transcript_filename=ornek_transkript if seviye >= 2 else None,
            created_at=bugun - timedelta(days=random.randint(1, 300)),
        )
        db.session.add(ogr)
        db.session.flush()

        bitis = random.randint(2023, 2027)
        db.session.add(Education(
            student_id=ogr.id, degree_type="Lisans",
            school=random.choice(okullar), department=ogr.department,
            gpa=f"{random.uniform(2.1, 3.95):.2f}",
            start_year=str(bitis - 4), end_year=str(bitis),
        ))
        if seviye >= 2:
            sirket = random.choice(sirketler)
            db.session.add(Experience(
                student_id=ogr.id, company=sirket,
                position=random.choice(pozisyonlar),
                start_date="Haz 2025", end_date="Agu 2025",
                description=f"{sirket} bunyesinde yaz stajini tamamladi.",
            ))
        if seviye >= 3:
            sad, kurum = random.choice(sertifikalar)
            # Demo verisinde sertifikalarin bir kismi dogrulanabilir olsun ki
            # "doğrula" baglantisinin ve belge no'nun nasil gorundugu denenebilsin.
            kod = f"{kurum[:3].upper()}-{random.randint(10000, 99999)}"
            db.session.add(Certificate(
                student_id=ogr.id, name=sad, institution=kurum, date="2025",
                credential_id=kod,
                credential_url=(f"https://ornek-dogrulama.test/belge/{kod}"
                                if random.random() < 0.6 else None)))
            pad, tek = random.choice(projeler)
            db.session.add(Project(
                student_id=ogr.id, title=pad, tech_stack=tek,
                description="Donem projesi kapsaminda gelistirildi."))
        olusan += 1

    # Tanitim icin onayli bir kurum hesabi
    if not User.query.filter_by(email="demo@ornek.com").first():
        db.session.add(User(
            email="demo@ornek.com", password_hash=sifre, role="company",
            company_name="Ornek Kurum A.S.", contact_person="Demo Yetkili",
            is_approved=True, created_at=bugun,
        ))

    # Onay ekraninda gosterilecek, onay BEKLEYEN bir kurum
    if not User.query.filter_by(email="bekleyen@ornek.com").first():
        db.session.add(User(
            email="bekleyen@ornek.com", password_hash=sifre, role="company",
            company_name="Bekleyen Kurum Ltd.", contact_person="Aday Yetkili",
            is_approved=False, created_at=bugun,
        ))

    db.session.commit()
    click.echo(f"{olusan} uydurma ogrenci olusturuldu.")
    click.echo("  Kurum (onayli) : demo@ornek.com / demo1234")
    click.echo("  Kurum (bekleyen): bekleyen@ornek.com")
    click.echo("  Ogrenci         : ogrenci01@ornek.edu.tr / demo1234")
    click.echo("\nYonetici hesabi ayrica olusturulmali: flask --app app create-admin")


@app.cli.command("clear-demo")
def clear_demo():
    """seed-demo ile olusturulan uydurma kayitlari siler."""
    demo = User.query.filter(
        db.or_(User.email.like("%@ornek.edu.tr"), User.email.like("%@ornek.com"))
    ).all()
    for u in demo:
        db.session.delete(u)      # cascade ile CV kayitlari da gider
    db.session.commit()
    click.echo(f"{len(demo)} demo kaydi silindi.")


# ---------------------------------------------------------------------------
# Ana veri gocu: bolum listesini CSV'den ice aktarma
# ---------------------------------------------------------------------------

def bolum_anahtari(ad):
    """Mukerrer kontrolu icin karsilastirma anahtari.

    "Kurumsal  Bilişim", "kurumsal bilişim" ve "KURUMSAL BİLİŞİM" ayni bolumdur.
    Turkce I/İ casefold'da dogru donmedigi icin once elle cevrilir.
    """
    ad = unicodedata.normalize("NFC", ad or "")
    ad = ad.replace("I", "ı").replace("İ", "i")
    return re.sub(r"\s+", " ", ad).strip().casefold()


@app.cli.command("bolum-ice-aktar")
@click.argument("dosya", type=click.Path(exists=True, dir_okay=False))
@click.option("--kuru", is_flag=True,
              help="Hicbir sey yazmadan yalnizca ne olacagini raporla.")
def bolum_ice_aktar(dosya, kuru):
    """Bolum listesini CSV'den aktarir (ana veri gocu).

    Dosyada 'name' (veya 'bolum') kolonu olmali; ';' ve ',' ayiricilari
    otomatik taninir. Bos satirlar, dosya icindeki tekrarlar ve veritabaninda
    zaten olan bolumler (buyuk/kucuk harf ve bosluk farki dahil) atlanir.
    Ya hepsi yazilir ya hicbiri: tek commit.
    """
    import csv

    with open(dosya, encoding="utf-8-sig", newline="") as f:
        ornek = f.read(4096)
        f.seek(0)
        try:
            lehce = csv.Sniffer().sniff(ornek, delimiters=";,")
        except csv.Error:
            lehce = csv.excel  # Tek kolonlu dosyada ayirici bulunamaz
        okuyucu = csv.DictReader(f, dialect=lehce)
        kolonlar = {(k or "").strip().lower(): k for k in (okuyucu.fieldnames or [])}
        kolon = kolonlar.get("name") or kolonlar.get("bolum") or kolonlar.get("bölüm")
        if not kolon:
            raise click.ClickException(
                f"'name' veya 'bolum' kolonu bulunamadi. Kolonlar: {okuyucu.fieldnames}")
        satirlar = [(satir.get(kolon) or "") for satir in okuyucu]

    mevcut = {bolum_anahtari(d.name): d.name for d in Department.query.all()}
    eklenecek, zaten_var, dosyada_tekrar, bos = [], [], [], 0
    gorulen = {}

    for ham in satirlar:
        ad = re.sub(r"\s+", " ", ham).strip()
        if not ad:
            bos += 1
            continue
        anahtar = bolum_anahtari(ad)
        if anahtar in mevcut:
            zaten_var.append(f"{ad} (kayitli: {mevcut[anahtar]})")
        elif anahtar in gorulen:
            dosyada_tekrar.append(f"{ad} (ilk hali: {gorulen[anahtar]})")
        else:
            gorulen[anahtar] = ad
            eklenecek.append(ad)

    # Department.name String(120); uzun ad tum aktarimi durdurur, kirpilmaz
    if any(len(ad) > 120 for ad in eklenecek):
        raise click.ClickException("120 karakteri asan bolum adi var; hicbir sey yazilmadi.")

    click.echo(f"Okunan satir       : {len(satirlar)}")
    click.echo(f"Eklenecek          : {len(eklenecek)}")
    for ad in eklenecek:
        click.echo(f"  + {ad}")
    click.echo(f"Zaten kayitli      : {len(zaten_var)}")
    for ad in zaten_var:
        click.echo(f"  = {ad}")
    click.echo(f"Dosyada tekrar     : {len(dosyada_tekrar)}")
    for ad in dosyada_tekrar:
        click.echo(f"  x {ad}")
    click.echo(f"Bos satir          : {bos}")

    if kuru:
        click.echo("Kuru calistirma: veritabanina hicbir sey yazilmadi.")
        return

    db.session.add_all(Department(name=ad) for ad in eklenecek)
    db.session.commit()
    click.echo(f"{len(eklenecek)} bolum eklendi.")


# ---------------------------------------------------------------------------
# Zamanlanmis gorev: veritabani yedegi
# ---------------------------------------------------------------------------

@app.cli.command("saklama-suresi")
@click.option("--ay", default=24, show_default=True, type=click.IntRange(1, 240),
              help="Bu kadar ay giris yapilmayan hesaplar silinir.")
@click.option("--uygula", is_flag=True,
              help="Gercekten sil. Verilmezse yalnizca liste gosterilir.")
def saklama_suresi(ay, uygula):
    """Saklama suresi dolan ogrenci hesaplarini listeler ya da siler.

    KVKK md. 7: isleme amaci ortadan kalkan kisisel veri silinir. Mezun
    portalinin amaci is bulmaktir; uzun suredir giris yapmayan hesabin
    verisini tutmak icin bir sebep kalmaz. Silme, Yok Etme veya Anonim Hale
    Getirme Yonetmeligi periyodik imhanin en fazla 6 ayda bir yapilmasini
    istedigi icin komut zamanlanmis gorev olarak calistirilabilir.

    VARSAYILAN OLARAK HICBIR SEY SILMEZ. Once listeyi gorun, sonra --uygula.

      flask --app app saklama-suresi            # kimler silinecek?
      flask --app app saklama-suresi --uygula   # sil

    Son giris bilgisi olmayan (bu ozellikten once acilmis) hesaplarda kayit
    tarihi esas alinir. Yalnizca ogrenci hesaplari kapsanir; kurum hesaplari
    koordinatorun onay kaydina bagli oldugu icin elle yonetilir.
    """
    simdi = datetime.utcnow()
    sinir = simdi - timedelta(days=30 * ay)
    adaylar = [
        u for u in User.query.filter_by(role="student").all()
        if (u.son_giris_at or u.created_at or simdi) < sinir
    ]

    click.echo(f"Sinir: {ay} ay ({sinir:%Y-%m-%d} oncesinden beri giris yok)")
    click.echo(f"Suresi dolan ogrenci hesabi: {len(adaylar)}")
    for u in adaylar:
        son = u.son_giris_at or u.created_at
        click.echo(f"  #{u.id}  son etkinlik {son:%Y-%m-%d}")

    if not adaylar:
        return
    if not uygula:
        click.echo("Hicbir sey silinmedi. Silmek icin --uygula ekleyin "
                   "(once 'flask yedekle' ile yedek alin).")
        return

    for u in adaylar:
        hesabi_sil(u)
    guvenlik_log.warning("Saklama suresi: %d ogrenci hesabi silindi (sinir %d ay)",
                         len(adaylar), ay)
    click.echo(f"{len(adaylar)} hesap ve bagli tum veriler silindi.")


@app.cli.command("yedekle")
@click.option("--sakla", default=7, show_default=True, type=click.IntRange(min=1),
              help="Klasorde tutulacak en yeni yedek sayisi; eskiler silinir.")
def yedekle(sakla):
    """Veritabaninin tutarli bir kopyasini DATA_DIR/yedekler altina alir.

    PythonAnywhere'de "Tasks" sekmesinden gunluk zamanlanmis gorev olarak
    calistirilmak icin yazildi. Dosyayi kopyalamak yerine SQLite'in yedekleme
    API'si kullanilir: yazma o sirada devam etse bile yarim kopya olusmaz.
    Yuklenen dosyalar (uploads) bu yedege dahil degildir.
    """
    import sqlite3

    kaynak_yolu = db.engine.url.database
    klasor = os.path.join(DATA_DIR, "yedekler")
    os.makedirs(klasor, exist_ok=True)
    hedef_yolu = os.path.join(
        klasor, f"cv_platform-{datetime.now():%Y%m%d-%H%M%S}.db")

    kaynak = sqlite3.connect(kaynak_yolu)
    hedef = sqlite3.connect(hedef_yolu)
    try:
        with hedef:
            kaynak.backup(hedef)
        durum = hedef.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        hedef.close()
        kaynak.close()

    if durum != "ok":
        os.remove(hedef_yolu)
        raise click.ClickException(f"Yedek butunluk denetiminden gecmedi: {durum}")

    yedekler = sorted(f for f in os.listdir(klasor)
                      if f.startswith("cv_platform-") and f.endswith(".db"))
    silinen = yedekler[:-sakla]
    for ad in silinen:
        os.remove(os.path.join(klasor, ad))

    boyut_kb = os.path.getsize(hedef_yolu) / 1024
    click.echo(f"Yedek alindi: {hedef_yolu} ({boyut_kb:.0f} KB, butunluk: ok)")
    if silinen:
        click.echo(f"{len(silinen)} eski yedek silindi; {sakla} yedek tutuluyor.")
