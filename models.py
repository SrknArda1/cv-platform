from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin

db = SQLAlchemy()

class Department(db.Model):
    __tablename__ = "departments"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)

    def __repr__(self):
        return f"<{self.name}>"


class User(UserMixin, db.Model):
    """Hem öğrenci hem kurum hesapları burada tutulur, 'role' alanı ile ayrılır."""
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # 'student' veya 'company'
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Öğrenciye özel alanlar
    full_name = db.Column(db.String(255))
    department = db.Column(db.String(120))
    phone = db.Column(db.String(50))
    summary = db.Column(db.Text)  # Kısa profesyonel özet
    transcript_filename = db.Column(db.String(255))
    photo_filename = db.Column(db.String(255))
    skills = db.Column(db.Text)

    # Kuruma özel alanlar
    company_name = db.Column(db.String(255))
    contact_person = db.Column(db.String(255))
    is_approved = db.Column(db.Boolean, default=False)

    # Kurum profili
    #
    # sector: "Fiber altyapı", "Yazılım" gibi serbest metin — kurumun ne iş
    #   yaptığı. Öğrenciye kimin yazdığını anlaması için gösterilir.
    # focus_skills: virgülle ayrılmış aranan yetkinlikler ("Network, Linux").
    #   Aday havuzunda tek tıkla bu yetkinliklere göre filtre yapılmasını
    #   sağlar — bölüm bazlı aramadan çok daha dar bir eşleştirme.
    sector = db.Column(db.String(160))
    focus_skills = db.Column(db.String(400))
    about = db.Column(db.Text)
    website = db.Column(db.String(255))

    @property
    def focus_list(self):
        """focus_skills metnini temiz bir listeye çevirir."""
        if not self.focus_skills:
            return []
        return [p.strip() for p in self.focus_skills.split(",") if p.strip()]

    # Onay kaydı: kurum hesabı öğrencilerin kişisel verisine erişim kazandığı
    # için bu kararın kim tarafından, ne zaman verildiği kayda geçer.
    approved_at = db.Column(db.DateTime)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    approved_by = db.relationship(
        "User", remote_side=[id], foreign_keys=[approved_by_id], uselist=False
    )

    # Başvuru reddi (kuruma ait)
    #
    # Kurum hesabının üç durumu var ve ikisi `is_approved` ile anlatılamaz:
    #   bekliyor   -> is_approved=False, rejected_at=None
    #   onaylı     -> is_approved=True
    #   reddedildi -> is_approved=False, rejected_at dolu
    #
    # Reddi ayrı tutmanın sebebi: hesabı silmek yerine işaretlemek, kuruma
    # net bir cevap verir (sonsuza kadar "bekleniyor" görmez) ve kararın
    # kaydı kalır. Yeniden değerlendirilebilir.
    rejected_at = db.Column(db.DateTime)
    rejected_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    rejected_by = db.relationship(
        "User", remote_side=[id], foreign_keys=[rejected_by_id], uselist=False
    )
    rejection_reason = db.Column(db.String(500))

    @property
    def basvuru_durumu(self):
        """'onayli' | 'reddedildi' | 'bekliyor' — şablonlarda kullanılır."""
        if self.is_approved:
            return "onayli"
        if self.rejected_at:
            return "reddedildi"
        return "bekliyor"

    # Transkript doğrulama (öğrenciye ait)
    #
    # Herkes herhangi bir PDF yükleyip "transkriptim" diyebilir. Koordinatör
    # belgeyi açıp doğruladığında kurum tarafında "VAR" yerine "DOĞRULANDI"
    # görünür — platformun kuruma sunduğu güven buna dayanır.
    #
    # ÖNEMLİ: Öğrenci yeni bir transkript yüklediğinde bu alan sıfırlanır
    # (bkz. student_cv_form). Aksi halde doğrulanmış belgeyi değiştirip
    # doğrulanmış görünmeye devam edebilirdi.
    transcript_verified = db.Column(db.Boolean, default=False, nullable=False)
    transcript_verified_at = db.Column(db.DateTime)
    transcript_verified_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    transcript_verified_by = db.relationship(
        "User", remote_side=[id], foreign_keys=[transcript_verified_by_id], uselist=False
    )

    # KVKK
    #
    # kvkk_onay_at: Kullanıcı kayıt olurken aydınlatma metnini okuduğunu
    #   onayladığı an. KVKK md. 10 aydınlatma yükümlülüğünün yerine
    #   getirildiğinin kanıtıdır. Bu alan eklenmeden önce açılan hesaplarda
    #   boştur.
    # son_giris_at: Saklama süresi hesabı buna göre yapılır (bkz.
    #   "flask saklama-suresi"). Uzun süre giriş yapılmayan hesabın verisi,
    #   işleme amacı ortadan kalktığı için silinir (KVKK md. 7).
    kvkk_onay_at = db.Column(db.DateTime)
    son_giris_at = db.Column(db.DateTime)

    # İlişkili kayıtlar (öğrenci CV blokları)
    educations = db.relationship(
        "Education", backref="student", cascade="all, delete-orphan",
        order_by="Education.id"
    )
    experiences = db.relationship(
        "Experience", backref="student", cascade="all, delete-orphan",
        order_by="Experience.id"
    )
    certificates = db.relationship(
        "Certificate", backref="student", cascade="all, delete-orphan",
        order_by="Certificate.id"
    )
    projects = db.relationship(
        "Project", backref="student", cascade="all, delete-orphan",
        order_by="Project.id"
    )

    @property
    def initials(self):
        name = (self.full_name or self.company_name or self.email or "?").strip()
        parts = [p for p in name.split() if p]
        if not parts:
            return "?"
        if len(parts) == 1:
            return parts[0][0].upper()
        return (parts[0][0] + parts[-1][0]).upper()

    @property
    def latest_education(self):
        """En güncel eğitim kaydı — bitiş yılı en büyük olan, yoksa son eklenen."""
        if not self.educations:
            return None

        def year_key(edu):
            try:
                return int(str(edu.end_year or "").strip()[:4])
            except (ValueError, TypeError):
                return -1

        return max(self.educations, key=year_key)

    @property
    def gpa_display(self):
        """Aday havuzunda gösterilecek ortalama (ham metin, girildiği gibi)."""
        edu = self.latest_education
        gpa = (edu.gpa or "").strip() if edu else ""
        return gpa or None

    @property
    def gpa_value(self):
        """Sıralama için sayısal ortalama. gpa metin alanı olduğu için
        '3,42' gibi virgüllü girişleri de tolere eder; çözülemezse None."""
        gpa = self.gpa_display
        if not gpa:
            return None
        try:
            return float(gpa.replace(",", "."))
        except ValueError:
            return None

    def profile_completion(self):
        """Öğrenci profilinin doluluk yüzdesini hesaplar (0-100)."""
        if self.role != "student":
            return 100
        score = 0
        if self.full_name and self.department and self.phone and self.summary:
            score += 25
        if self.educations:
            score += 25
        if self.transcript_filename:
            score += 20
        if self.experiences or self.projects:
            score += 15
        if self.certificates:
            score += 15
        return min(score, 100)

    def missing_sections(self):
        """Tamamlanması gereken bölümlerin okunabilir listesi."""
        missing = []
        if not (self.full_name and self.department and self.phone and self.summary):
            missing.append("Genel bilgiler ve özet")
        if not self.educations:
            missing.append("Eğitim geçmişi")
        if not self.transcript_filename:
            missing.append("Transkript")
        if not (self.experiences or self.projects):
            missing.append("Deneyim veya proje")
        if not self.certificates:
            missing.append("Sertifikalar")
        return missing

    def is_profile_complete(self):
        return self.profile_completion() >= 85


class Message(db.Model):
    """İki kullanıcı arasındaki tek bir mesaj.

    Ayrı bir "konuşma" tablosu yok: iki kişi arasındaki tüm mesajlar bir
    konuşma sayılır. Bu ölçekte fazladan tablo karmaşa getirir, sorgular
    da basit kalır (gönderen/alıcı çiftine bak).

    Kim kime yazabilir kuralı app.py'deki mesaj_atabilir_mi() içinde;
    burada tutulmaz çünkü karar rollere ve onay durumuna bakıyor.
    """
    __tablename__ = "messages"

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    # Alıcı mesajı açtığı an doldurulur. None = okunmamış.
    read_at = db.Column(db.DateTime)

    sender = db.relationship("User", foreign_keys=[sender_id])
    recipient = db.relationship("User", foreign_keys=[recipient_id])

    def karsi_taraf(self, user_id):
        """Verilen kullanıcıya göre konuşmanın diğer tarafı."""
        return self.recipient if self.sender_id == user_id else self.sender


class Education(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    degree_type = db.Column(db.String(50))
    school = db.Column(db.String(255), nullable=False)
    department = db.Column(db.String(255))
    gpa = db.Column(db.String(10))
    start_year = db.Column(db.String(10))
    end_year = db.Column(db.String(10))


class Experience(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    company = db.Column(db.String(255), nullable=False)
    position = db.Column(db.String(255))
    start_date = db.Column(db.String(30))
    end_date = db.Column(db.String(30))
    description = db.Column(db.Text)


class Certificate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    institution = db.Column(db.String(255))
    date = db.Column(db.String(30))

    # Dijital dogrulama: gunumuzde sertifika verenler (Coursera, AWS, Credly,
    # Microsoft Learn) belgeyle birlikte bir numara ve o numarayi sorgulayan
    # bir adres veriyor. Ikisi olmadan sertifika kurum icin dogrulanamaz bir
    # iddiadir; bu yuzden ikisi de CV'de ve PDF'te gosterilir.
    credential_id = db.Column(db.String(120))
    credential_url = db.Column(db.String(500))

    @property
    def dogrulanabilir(self):
        """Kurum bu sertifikayi kaynagindan teyit edebilir mi?"""
        return bool(self.credential_url or self.credential_id)


class Project(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text)
    tech_stack = db.Column(db.String(255))
    link = db.Column(db.String(255))


class ApiAnahtari(db.Model):
    """API'ye erişim için verilen anahtar.

    Anahtarın KENDİSİ veritabanında tutulmaz, yalnızca SHA-256 özeti tutulur.
    Şifrelerde olduğu gibi: veritabanı dosyası sızsa bile anahtarlar
    kullanılamaz. Bu yüzden anahtar yalnızca üretildiği an bir kez
    gösterilir; kaybolursa yenisi üretilir.

    Her anahtarın bir sahibi (ad) olduğu için kimin ne zaman eriştiği
    görülebilir ve tek bir kullanıcının erişimi diğerlerine dokunmadan
    iptal edilebilir.
    """
    __tablename__ = "api_anahtarlari"

    id = db.Column(db.Integer, primary_key=True)
    ad = db.Column(db.String(120), nullable=False)          # kimin için: "Hoca - analiz"
    on_ek = db.Column(db.String(16), nullable=False)        # listede tanımak için: "kp_Ab12Cd"
    ozet = db.Column(db.String(64), unique=True, nullable=False, index=True)
    olusturan_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    olusturma_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    son_kullanim_at = db.Column(db.DateTime)
    kullanim_sayisi = db.Column(db.Integer, default=0, nullable=False)
    iptal_at = db.Column(db.DateTime)

    # Her anahtarin bir son kullanma tarihi vardir; suresiz anahtar yoktur.
    # Unutulan ya da sahibi degisen bir anahtar kendiliginden kapanir.
    son_gecerlilik_at = db.Column(db.DateTime, nullable=False)

    olusturan = db.relationship("User", foreign_keys=[olusturan_id])

    @property
    def suresi_doldu(self):
        return datetime.utcnow() >= self.son_gecerlilik_at

    @property
    def aktif(self):
        return self.iptal_at is None and not self.suresi_doldu

    @property
    def durum(self):
        """'aktif' | 'iptal' | 'suresi_doldu' -- sablonda kullanilir."""
        if self.iptal_at is not None:
            return "iptal"
        return "suresi_doldu" if self.suresi_doldu else "aktif"
