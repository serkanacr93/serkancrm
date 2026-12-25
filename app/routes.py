from flask import render_template, request, redirect, url_for, flash, send_file, jsonify, session
from flask_login import login_user, logout_user, login_required, current_user
from app.models import User, Customer, Deal, DealItem, Production, ProductionItem, PRODUCTION_STAGES, TICARET_STAGES, TICARET_STAGE_KEYS, TICARET_STAGE_LABELS, Shipment, ShipmentItem, ManualIrsaliye, ManualIrsaliyeItem, CARRIER_OPTIONS, SHIPMENT_STATUSES, CustomerStatement, Reminder, Product, Task, Commission, Invoice, InvoiceItem, CustomerVisit, DailyReport, Payment, PotentialCustomer, PlacesSearchConfig, PlacesSearchLog, CompanySettings, ManualPlanningEntry, ManualTedarikEntry, DailyProductionOutput, DailyProductionPhoto, CustomerOldName, DailyOutreachCount, PaymentReminder, HistoricalClosureLog, SystemError, TeklifYardimciConfig, KeseGramajKatalog, DoypackKatalog, BaskiFiyatKatalog, ProductionPlanOrder, TakipModuAtla, IrsaliyeDegisiklikLog, format_price_tr, TR_AYLAR, HATIRLATMA_KAPALI
from app.models import metin_temiz, uretim_metni_temiz  # 2026-11-27 (Paket 45), 2026-12-01 (Paket 47)
from app.pdf_utils import generate_deal_pdf, generate_statement_pdf, generate_cari_ekstre_pdf, generate_irsaliye_pdf, generate_manual_irsaliye_pdf, generate_is_emri_pdf, generate_is_emri_pdf_yatay, is_emri_kalem_bilgisi, is_emri_kalemleri, generate_siparis_dosyasi_pdf, generate_toplu_is_emri_pdf, generate_is_emri_kontrol_listesi_pdf, TOPLU_PARCA, generate_invoice_pdf, generate_production_list_pdf, generate_gunluk_uretim_form_pdf, generate_gorusme_formu_pdf, generate_bos_not_kagidi_pdf, generate_cari_hesap_pdf, generate_tahsilat_listesi_pdf, _clean_for_pdf
from app.statement_pdf_import import parse_statement_pdf
from app import db, places_search, siparisler, limiter, csrf
from app.tcmb import fetch_tcmb_rate
from datetime import datetime, timedelta, date
from functools import wraps
from io import BytesIO
from werkzeug.utils import secure_filename
import difflib
import hashlib
import json
import openpyxl
import os
import re
import time
import unicodedata
import uuid
from urllib.parse import quote as _url_quote
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from flask_wtf.csrf import generate_csrf, CSRFError

def calculate_customer_balance(customer):
    """Cari Hesap Birlestirme: Faturalanmis + Faturalanmamis Kazanilan
    Teklif - Tahsilat = Toplam Bakiye kirilimini dondurur. Customer.
    total_invoiced/total_uninvoiced_won/total_collected/balance
    property'leriyle (app/models.py) AYNI mantigi sarar - customer_detail()
    ve Cari Hesap Ozeti'nin bulk GROUP BY hesaplamasi (cari_hesap_ozeti())
    hep bu tek tanima dayanir, ikinci/farkli bir hesaplama yolu yok.
    customer: zaten yuklenmis bir Customer instance'i (tekrar sorgu atmaz)."""
    # 2026-11-16: muhasebeden gelen eski devir (eski borc + eski tahsilat).
    # 'collected' eskisi gibi SADECE CRM tahsilati; ekranda gosterilen toplam
    # 'collected_toplam' (muhasebe + CRM).
    eski = customer.eski_devir()
    invoiced = customer.total_invoiced
    uninvoiced_won = customer.total_uninvoiced_won
    collected = customer.total_collected
    return {
        'invoiced': invoiced,
        'uninvoiced_won': uninvoiced_won,
        'collected': collected,
        'eski_borc': eski['borc'],
        'eski_tahsilat': eski['tahsilat'],
        'eski_sayi': eski['sayi'],
        'collected_toplam': collected + eski['tahsilat'],
        'balance': round(invoiced + uninvoiced_won + eski['borc'] - collected - eski['tahsilat'], 2),
    }

def _customers_with_activity_subquery():
    """'Islem yapilmis' musteri id'lerinin birlesimi - sadece Deal (teklif)
    degil, DailyReport (gorusme/rapor), Payment, Invoice, CustomerVisit
    kayitlarindan herhangi biri de gercek bir islem sayilir. Onceden sadece
    Deal kontrol ediliyordu, bu yuzden cok sayida musterinin gorusme/odeme
    kaydi olmasina ragmen 'hic islem yapilmamis' listesinde kaliyordu."""
    return db.session.query(Deal.customer_id).union(
        db.session.query(Invoice.customer_id),
        db.session.query(Payment.customer_id),
        db.session.query(CustomerVisit.customer_id),
        db.session.query(DailyReport.customer_id).filter(DailyReport.customer_id.isnot(None)),
    )

TAKIP_GEREKEN_GUN = 60
GUNLUK_HEDEF_ILETISIM = 40

# 2026-10-06 (/takip-modu mantik duzeltmesi): bu ikisi SADECE takip_modu()
# route'unun kendi 3/4 gruplari icin kullanilir - TAKIP_GEREKEN_GUN'dan
# BILEREK ayri tutulmustur ki hizli_iletisim()/customers_takip_gerekiyor()
# davranisi degismesin.
TAKIP_SIPARIS_VERMIS_GUN = 60
TAKIP_TEKLIF_ALMIS_GUN = 30

# 2026-10-08 (Komuta Merkezi): '0' ise TUM kullanicilar icin eski ana
# sayfa (index.html) zorunlu kilinir - kod degisikligi gerekmeden acil
# durumda geri donulebilsin diye. Varsayilan acik (yeni gorunum).
ANASAYFA_YENI = os.environ.get('ANASAYFA_YENI', '1') != '0'

def _increment_daily_outreach(user_id, amount=1):
    """Is 1 - Takip Modu: kullanici+bugun icin DailyOutreachCount satirini
    (yoksa olusturup) +amount artirir. SADECE gercek iletisim (WhatsApp
    gonder, Arandi+not - 'Ulasilamadi' HARIC) bu fonksiyonu cagirir -
    devret/musteri-degil/birlestir/atla/sonra-ara hic cagirmaz."""
    today = date.today()
    row = DailyOutreachCount.query.filter_by(user_id=user_id, report_date=today).first()
    if not row:
        row = DailyOutreachCount(user_id=user_id, report_date=today, count=0)
        db.session.add(row)
    row.count += amount
    return row.count

def _last_contact_subquery():
    """Musteri basina 'son irtibat tarihi' - Gunluk Rapor/Teklif/Odeme
    kaynaklarindan EN SON olani (musteri takip donguleri icin). Hicbir
    kaynakta kaydi olmayan musteriler bu subquery'de hic gorunmez -
    cagiran taraf bunu outerjoin+NULL kontrolu ile 'hic irtibat yok'
    olarak ele almali."""
    deal_sub = db.session.query(
        Deal.customer_id.label('customer_id'),
        db.func.max(db.cast(Deal.created_at, db.Date)).label('last_contact')
    ).group_by(Deal.customer_id)
    report_sub = db.session.query(
        DailyReport.customer_id.label('customer_id'),
        db.func.max(DailyReport.report_date).label('last_contact')
    ).filter(
        DailyReport.customer_id.isnot(None),
        # Is 1 (Takip Modu): 'Ulasilamadi'/'Sonra Ara' GERCEK bir irtibat
        # sayilmaz - 60 gunluk sayaci sifirlamamali (musteri hala "sessiz"
        # kalmali, sadece sirada gecici olarak atlanmis olur).
        ~DailyReport.status.in_(['ulasilamadi', 'sonra_ara'])
    ).group_by(DailyReport.customer_id)
    payment_sub = db.session.query(
        Payment.customer_id.label('customer_id'),
        db.func.max(Payment.payment_date).label('last_contact')
    ).group_by(Payment.customer_id)

    combined = deal_sub.union_all(report_sub, payment_sub).subquery()
    return db.session.query(
        combined.c.customer_id.label('customer_id'),
        db.func.max(combined.c.last_contact).label('last_contact')
    ).group_by(combined.c.customer_id).subquery()

def _takip_gerekiyor_query():
    """60 gunluk takip dongusu: son irtibatin (Gunluk Rapor/Teklif/Odeme)
    uzerinden TAKIP_GEREKEN_GUN gunden fazla gecmis (veya hic irtibat
    kaydi olmayan) musterileri dondurur. Gercek zamanli hesaplanir,
    onbelleklenmez - her cagrida guncel veriye gore calisir.
    Is 1 madde 3: admin olmayan kullanicilar SADECE kendi musterilerini
    (owner_user_id == current_user.id) gorur; admin TUMUNU gorur. Sahipsiz
    (owner_user_id IS NULL) musteriler 'kimsenin musterisi degil' sayilir,
    normal kullaniciya gosterilmez (ama admin'in gordugu tum listede yer alir)."""
    cutoff = date.today() - timedelta(days=TAKIP_GEREKEN_GUN)
    last_contact = _last_contact_subquery()
    query = db.session.query(Customer, last_contact.c.last_contact).outerjoin(
        last_contact, Customer.id == last_contact.c.customer_id
    ).filter(
        Customer.status != 'musteri_degil',
        db.or_(
            last_contact.c.last_contact.is_(None),
            last_contact.c.last_contact < cutoff
        ),
        # 2026-10-07 (Is 2): bilgi_eksik=True VE telefonu bos olan musteri
        # (Gunluk Uretim'de sadece adla acilmis) aranamayacagi icin takip
        # listesini kirletmesin - telefon girilince kendiliginden gorunur olur.
        db.not_(db.and_(Customer.bilgi_eksik.is_(True), db.or_(Customer.phone.is_(None), Customer.phone == '')))
    )
    if not current_user.is_admin:
        query = query.filter(Customer.owner_user_id == current_user.id)
    return query.order_by(last_contact.c.last_contact.asc().nullsfirst())

def _get_company_settings():
    """Tekil satir (id=1) - yoksa varsayilan degerlerle olusturur."""
    settings = CompanySettings.query.get(1)
    if not settings:
        settings = CompanySettings(id=1, company_name='Lema Ambalaj')
        db.session.add(settings)
        db.session.commit()
    return settings

def _get_teklif_yardimci_config():
    """B3: PlacesSearchConfig ile AYNI tekil-satir deseni."""
    config = TeklifYardimciConfig.query.first()
    if not config:
        config = TeklifYardimciConfig(enabled=True)
        db.session.add(config)
        db.session.commit()
    return config

def _teklif_yardimci_catalog_json():
    """B1/B2: add_deal/edit_deal.html'e gomulen JS katalog verisi -
    'Kese seç'/'Doypack seç' panelleri bu veriyle doldurulur, sayfa her
    acildiginda tek seferde (ekstra API cagrisi olmadan) yuklenir."""
    kese = KeseGramajKatalog.query.order_by(KeseGramajKatalog.sira.asc()).all()
    doypack = DoypackKatalog.query.filter_by(aktif=True).order_by(DoypackKatalog.sira.asc()).all()
    baski = BaskiFiyatKatalog.query.all()
    return {
        'kese': [{
            'id': k.id, 'gramaj': k.gramaj, 'en': k.olcu_en, 'korugu': k.olcu_korugu, 'boy': k.olcu_boy,
            'kraft_min': k.kraft_adet_kg_min, 'kraft_max': k.kraft_adet_kg_max,
            'kuse_min': k.kuse_adet_kg_min, 'kuse_max': k.kuse_adet_kg_max, 'aktif': k.aktif,
        } for k in kese],
        'doypack': [{
            'id': d.id, 'en': d.olcu_en, 'boy': d.olcu_boy, 'korugu': d.korugu,
            'koli_adedi': d.koli_adedi, 'fiyat': d.fiyat,
        } for d in doypack],
        'baski': [{'yuz': b.yuz, 'renk_sayisi': b.renk_sayisi, 'fiyat': b.fiyat} for b in baski],
    }

def _save_uploaded_image(file_storage, subfolder):
    """Yuklenen gorseli static/uploads/<subfolder>/ altina guvenli/benzersiz
    bir isimle kaydeder, static/ koku itibariyle goreli yolu dondurur
    (Customer.tasarim_gorseli / Production.tasarim_gorseli_override icin).
    Gecersiz gorsel (PIL dogrulamasi) veya cok buyuk dosya durumunda None
    dondurur ve hata mesaji ile birlikte (None, hata_mesaji) verir."""
    if not file_storage or not file_storage.filename:
        return None, None
    data = file_storage.read()
    if len(data) > 2 * 1024 * 1024:
        return None, 'Görsel dosyası çok büyük (maks. 2 MB).'
    try:
        from PIL import Image as PILImage
        PILImage.open(BytesIO(data)).verify()
    except Exception:
        return None, 'Geçerli bir görsel dosyası değil (JPG/PNG olmalı).'

    ext = os.path.splitext(secure_filename(file_storage.filename))[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png'):
        return None, 'Sadece JPG/PNG dosyaları desteklenir.'

    upload_dir = os.path.join(os.path.dirname(__file__), 'static', 'uploads', subfolder)
    os.makedirs(upload_dir, exist_ok=True)
    filename = f'{uuid.uuid4().hex}{ext}'
    with open(os.path.join(upload_dir, filename), 'wb') as f:
        f.write(data)
    return f'uploads/{subfolder}/{filename}', None

_TR_FILENAME_MAP = str.maketrans({
    'ı': 'i', 'İ': 'I', 'ğ': 'g', 'Ğ': 'G', 'ü': 'u', 'Ü': 'U',
    'ş': 's', 'Ş': 'S', 'ö': 'o', 'Ö': 'O', 'ç': 'c', 'Ç': 'C', ' ': '_',
})

def _safe_filename_part(text):
    """Turkce karakterleri/bosluklari dosya adi icin guvenli ASCII'ye
    cevirir (orn. IsEmri_{musteri_adi}_{no}.pdf dosya adlarinda kullanilir)."""
    if not text:
        return 'Musteri'
    return text.translate(_TR_FILENAME_MAP)

def _normalize_phone_for_whatsapp(phone):
    """Turkce telefon formatlarini ('+90 533 721 83 26', '05397203547',
    '0 549 265 44 49', '5395171392' gibi) wa.me'nin bekledigi ulke kodlu,
    ayracsiz haline ('905397203547') cevirir (Is 5)."""
    if not phone:
        return None
    digits = re.sub(r'\D', '', phone)
    if digits.startswith('90') and len(digits) == 12:
        return digits
    if digits.startswith('0') and len(digits) == 11:
        return '90' + digits[1:]
    if len(digits) == 10:
        return '90' + digits
    return digits or None

# Is 2 - Sehir Bazli Hizli Iletisim: 81 il (Konya/Aksaray haric, onlar
# ilceleriyle birlikte asagida ayrica taniliyor - Yakin Bolge grubu).
_IL_LISTESI = [
    'Adana', 'Adıyaman', 'Afyonkarahisar', 'Ağrı', 'Amasya', 'Ankara', 'Antalya',
    'Artvin', 'Aydın', 'Balıkesir', 'Bilecik', 'Bingöl', 'Bitlis', 'Bolu', 'Burdur',
    'Bursa', 'Çanakkale', 'Çankırı', 'Çorum', 'Denizli', 'Diyarbakır', 'Edirne',
    'Elazığ', 'Erzincan', 'Erzurum', 'Eskişehir', 'Gaziantep', 'Giresun', 'Gümüşhane',
    'Hakkari', 'Hatay', 'Isparta', 'Mersin', 'İstanbul', 'İzmir', 'Kars', 'Kastamonu',
    'Kayseri', 'Kırklareli', 'Kırşehir', 'Kocaeli', 'Kütahya', 'Malatya', 'Manisa',
    'Kahramanmaraş', 'Mardin', 'Muğla', 'Muş', 'Nevşehir', 'Niğde', 'Ordu', 'Rize',
    'Sakarya', 'Samsun', 'Siirt', 'Sinop', 'Sivas', 'Tekirdağ', 'Tokat', 'Trabzon',
    'Tunceli', 'Şanlıurfa', 'Uşak', 'Van', 'Yozgat', 'Zonguldak', 'Bayburt', 'Karaman',
    'Kırıkkale', 'Batman', 'Şırnak', 'Bartın', 'Ardahan', 'Iğdır', 'Yalova', 'Karabük',
    'Kilis', 'Osmaniye', 'Düzce',
]

_KONYA_ILCELERI = [
    'Akşehir', 'Akören', 'Altınekin', 'Beyşehir', 'Bozkır', 'Cihanbeyli', 'Çeltik',
    'Derbent', 'Derebucak', 'Doğanhisar', 'Emirgazi', 'Ereğli', 'Güneysınır', 'Hadim',
    'Halkapınar', 'Hüyük', 'Ilgın', 'Kadınhanı', 'Karapınar', 'Karatay', 'Kulu',
    'Meram', 'Sarayönü', 'Selçuklu', 'Seydişehir', 'Taşkent', 'Tuzlukçu', 'Yalıhüyük',
    'Yunak',
]

_AKSARAY_ILCELERI = ['Ağaçören', 'Eskil', 'Gülağaç', 'Güzelyurt', 'Ortaköy', 'Sarıyahşi', 'Sultanhanı']

_TR_NORMALIZE_MAP = str.maketrans({'İ': 'i', 'I': 'ı', 'Ğ': 'ğ', 'Ü': 'ü', 'Ş': 'ş', 'Ö': 'ö', 'Ç': 'ç'})

def _tr_normalize(text):
    """Standart str.lower() Turkce 'İ'yi dogru kucultemedigi (i-nokta
    sorunu) icin once Turkce buyuk harfleri elle kucultup sonra lower()
    uyguluyoruz - il/ilce adi eslestirmesinde buyuk/kucuk harf farkini
    guvenilir sekilde yok etmek icin (Is 2)."""
    return text.translate(_TR_NORMALIZE_MAP).lower()

def _build_city_matchers():
    """TEK bir birlesik regex + (normalize edilmis isim -> il) sozlugu
    hazirlar. Performans: Is 6'da /api/customers/summary 1582 musteri icin
    bu fonksiyonu cagirinca, onceki surum (93 AYRI .search() cagrisi/
    musteri) olculebilir derecede yavasti (~6s); TEK alternation regex'i
    (tek .search() cagrisi/musteri) bunu onemli olcude hizlandirir. En
    uzun/spesifik isim once denensin diye uzunluga gore azalan sirada."""
    entries = []
    for ilce in _KONYA_ILCELERI:
        entries.append((ilce, 'Konya'))
    entries.append(('Konya', 'Konya'))
    for ilce in _AKSARAY_ILCELERI:
        entries.append((ilce, 'Aksaray'))
    entries.append(('Aksaray', 'Aksaray'))
    for il in _IL_LISTESI:
        entries.append((il, il))
    entries.sort(key=lambda e: -len(e[0]))
    value_map = {}
    alternatives = []
    for name, value in entries:
        norm_name = _tr_normalize(name)
        value_map[norm_name] = value
        alternatives.append(re.escape(norm_name))
    pattern = re.compile(r'\b(' + '|'.join(alternatives) + r')\b')
    return pattern, value_map

_CITY_PATTERN, _CITY_VALUE_MAP = _build_city_matchers()

def extract_customer_city(customer):
    """Musteri metin alanlarindan (first_name/last_name/company_name/
    address/company_address birlestirilmis) il/ilce adi gecirerek il
    cikarir (Is 2). Bu CRM'de cogu musterinin address/company_address
    alani BOS - sehir bilgisi genelde last_name/company_name icine serbest
    metin olarak girilmis (orn. 'Ambalaj Aksaray', 'Kutahya Yasin'), bu
    yuzden TUM metin alanlari birlikte taranir, sadece adres degil. Konya/
    Aksaray ilceleri de ilgili ile eslenir (Yakin Bolge grubu icin).
    Bulunamazsa None doner (Diger Iller grubuna da girmez)."""
    text = ' '.join(filter(None, [
        customer.first_name, customer.last_name, customer.company_name,
        customer.address, customer.company_address,
    ]))
    if not text:
        return None
    normalized = _tr_normalize(text)
    m = _CITY_PATTERN.search(normalized)
    return _CITY_VALUE_MAP[m.group(1)] if m else None

def _admin_deals_own_only():
    """Is 3: admin'in oturum bazli 'Sadece Benim Tekliflerim' tercihi.
    Normal kullanicilar icin bu ayarin hicbir etkisi yok - onlar zaten her
    zaman sadece kendi tekliflerini gorur."""
    return bool(session.get('admin_deals_own_only'))

_INVALID_PHONE_RAW = re.compile(r'^0*$|^-+$')

def _duplicate_phone_groups():
    """Is 8: telefon numarasini normalize ederek (_normalize_phone_for_whatsapp
    ile AYNI fonksiyon - tek kaynak) ayni numaraya sahip musteri gruplarini
    bulur. Gecersiz (bos/10 haneden kisa/sadece '0'-'-' gibi) numaralar
    atlanir; 5'ten fazla musteride gecen numaralar (muhtemelen ortak sabit
    hat/sahte numara) MUKERRER sayilmaz, ayri 'suspicious' listesinde
    donulur. Musteriler sag panelindeki sayac VE /customers/mukerrer
    sayfasi AYNI bu fonksiyonu kullanir (tek kaynak, modul cakismasi yok)."""
    customers = Customer.query.filter(Customer.phone.isnot(None)).all()
    groups_map = {}
    for c in customers:
        raw = (c.phone or '').strip()
        if not raw or _INVALID_PHONE_RAW.match(raw):
            continue
        digits = re.sub(r'\D', '', raw)
        if len(digits) < 10:
            continue
        norm = _normalize_phone_for_whatsapp(raw)
        if not norm:
            continue
        groups_map.setdefault(norm, []).append(c)
    duplicate_groups, suspicious_groups = [], []
    for norm, custs in groups_map.items():
        if len(custs) <= 1:
            continue
        (suspicious_groups if len(custs) > 5 else duplicate_groups).append({'phone': norm, 'customers': custs})
    duplicate_groups.sort(key=lambda g: -len(g['customers']))
    suspicious_groups.sort(key=lambda g: -len(g['customers']))
    return duplicate_groups, suspicious_groups

# PAKET B Is B6 (2026-10-14): Isimden mukerrer musteri tespiti - telefon
# bazli _duplicate_phone_groups()'tan AYRI/EK bir kaynak ('İsim benzerliği').
# SADECE TESPIT - otomatik birlestirme YAPMAZ, ayni merge akisi (bkz.
# merge_duplicate_customers()) kullanilir.

_NAME_DUP_TR_MAP = str.maketrans({
    'İ': 'i', 'I': 'i', 'ı': 'i', 'Ş': 's', 'ş': 's', 'Ğ': 'g', 'ğ': 'g',
    'Ü': 'u', 'ü': 'u', 'Ö': 'o', 'ö': 'o', 'Ç': 'c', 'ç': 'c',
})

def _normalize_name_for_dup(name):
    """Turkce'ye duyarli normalize - 'MİSS'/'MISS', 'KURUYEMİŞ'/'KURUYEMIS'
    gibi varyantlar AYNI sonuca duser. Dilbilimsel dogruluk degil, benzerlik
    karsilastirmasi icin tutarlilik hedeflenir: Turkce harfler ASCII'ye
    yakinsatilir (elle harita - Python'un str.lower()'i 'İ'yi 'i̇' (2
    karakter) yapar, bu karsilastirmayi bozardi), NFKD ile aksan/noktalama
    isaretleri ayristirilip atilir, sonra casefold. Firma eki/noktalama
    SILINMEZ - sadece bosluk/harf-disi karakterler tek bosluga indirgenir."""
    if not name:
        return ''
    s = name.strip().translate(_NAME_DUP_TR_MAP)
    s = unicodedata.normalize('NFKD', s)
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    s = s.casefold()
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return s

def _name_similarity_score(n1, n2):
    """İki normalize isim arasindaki benzerlik - TAM dizi orani (difflib
    ratio) ile 'kismi' oran (fuzzywuzzy'nin partial_ratio algoritmasinin
    difflib uzerine portu - rapidfuzz kurulu degil, bkz. arastirma)
    ikisinden BUYUK OLANI kullanir. Kismi oran, bir ismin digerinin
    BASINA/ICINE ek kelime eklenmis hali oldugu durumlari yakalar (orn.
    'MİSSS KURUYEMİŞ - HÜSEYİN İN' ile 'MİSS KURUYEMİŞ' - tam oran 0.70
    (dusuk), kismi oran 0.93 (dogru tespit) - bkz. B6 gorev tanimindaki
    zorunlu MİSS Kuruyemiş ciftinin yakalanmasi gerekliligi)."""
    if n1 == n2:
        return 1.0
    full = difflib.SequenceMatcher(None, n1, n2).ratio()
    if len(n1) <= len(n2):
        shorter, longer = n1, n2
    else:
        shorter, longer = n2, n1
    matcher = difflib.SequenceMatcher(None, longer, shorter)
    partial = 0.0
    for block in matcher.get_matching_blocks():
        start = max(0, block.a - block.b)
        substr = longer[start:start + len(shorter)]
        partial = max(partial, difflib.SequenceMatcher(None, substr, shorter).ratio())
    return max(full, partial)

def _customer_display_name_for_dup(c):
    """Karsilastirmada kullanilacak 'ad' - company_name varsa o, yoksa
    ad+soyad. Musteriler listesi/arama ile AYNI oncelik (bkz. Customer'in
    kendi display_name property'si de ayni mantigi kullanir)."""
    if c.company_name and c.company_name.strip():
        return c.company_name.strip()
    full = f"{c.first_name or ''} {c.last_name or ''}".strip()
    return full

def _similar_name_pairs(threshold=0.90, min_len=4):
    """Tum musteriler arasinda isim benzerligi >= threshold olan ciftleri
    bulur. Performans icin normalize edilmis ismin ilk 3 karakteriyle
    'bloklanir' - SADECE ayni blok icindeki ciftler karsilastirilir (1750+
    musteride tam O(n^2) yerine). min_len'den kisa normalize isimler
    (bos/tek harf gibi anlamsiz) karsilastirmaya hic girmez."""
    customers = Customer.query.all()
    entries = []
    for c in customers:
        norm = _normalize_name_for_dup(_customer_display_name_for_dup(c))
        if len(norm) < min_len:
            continue
        entries.append((c, norm))

    buckets = {}
    for c, norm in entries:
        buckets.setdefault(norm[:3], []).append((c, norm))

    pairs = []
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        for i in range(len(bucket)):
            c1, n1 = bucket[i]
            for j in range(i + 1, len(bucket)):
                c2, n2 = bucket[j]
                score = _name_similarity_score(n1, n2)
                if score < threshold:
                    continue
                # Daha KISA olan ismin en az 2 kelimesi (ad+soyad, unvan vb.)
                # olmali - SADECE tek kelimelik bir ad ('Ahmet', 'Murat' gibi
                # cok yaygin Turkce isimler) baska kayitlarla "eslesmesi"
                # guvenilir bir mukerrer sinyali DEGIL (binlerce farkli
                # musteri ayni ilk adi tasiyabilir) - hem BIREBIR AYNI tek
                # kelimelik eslesmeleri hem de kismi-oran (partial_ratio)
                # uzerinden bir tek kelimenin uzun bir isme "icerilmis"
                # gorunmesini (orn. 'Ahmet' <-> 'Ahmet Korkmaz') eler.
                shorter_word_count = min(n1.count(' ') + 1, n2.count(' ') + 1)
                if shorter_word_count < 2:
                    continue
                pairs.append({'customer1': c1, 'customer2': c2, 'score': score})
    pairs.sort(key=lambda p: -p['score'])
    return pairs

def _similar_name_matches_for(display_name, exclude_id=None, threshold=0.90, limit=3):
    """Tek bir (henuz kaydedilmemis/yeni) isim icin mevcut musteriler
    arasinda benzer olanlari bulur - add_customer/quick_add_customer'daki
    NON-BLOCKING uyari icin kullanilir (KARAR: bu bir UYARIDIR, kayit
    engellenmez - kullanici bilerek ayni isimde iki musteri tutabilir,
    orn. ayni isimli farkli sube/kisi)."""
    norm_new = _normalize_name_for_dup(display_name)
    if len(norm_new) < 4:
        return []
    matches = []
    for c in Customer.query.all():
        if exclude_id and c.id == exclude_id:
            continue
        norm_existing = _normalize_name_for_dup(_customer_display_name_for_dup(c))
        if len(norm_existing) < 4:
            continue
        if min(norm_new.count(' ') + 1, norm_existing.count(' ') + 1) < 2:
            continue
        score = _name_similarity_score(norm_new, norm_existing)
        if score >= threshold:
            matches.append((c, score))
    matches.sort(key=lambda m: -m[1])
    return matches[:limit]

# Is 8: customer_id (veya esdegeri) tutan TUM tablolar - musteri birlestirme
# sirasinda bu tablolardaki satirlar silinen musteriden ana musteriye
# tasinir. Production/Shipment/ProductionItem/ShipmentItem/DealItem/
# InvoiceItem dogrudan customer_id TUTMAZ (Deal/Production/Invoice
# uzerinden dolayli baglanir) - Deal.customer_id tasinca onlar otomatik
# "takip eder", ayrica islem gerekmez.
#
# 2026-10-07 (durum raporu madde g duzeltmesi): PaymentReminder ve
# CustomerOldName EKLENDI - eskiden listede yoktu, birlestirmede kopya
# musterinin acik odeme hatirlatmalari VE (varsa) onceki birlestirmelerden
# gelen eski-ad kayitlari tasinmadan kopyayla birlikte SILINIYORDU.
# CustomerOldName ozellikle onemli: eger "dup" musteri daha once BASKA bir
# musteriyi kendi uzerinde birlestirmisse (yani kendi customer_id'sine
# bagli CustomerOldName satirlari varsa), bu satirlar listede OLMADAN
# db.session.delete(dup) calisinca ForeignKeyViolation ile COKERDI (ayni
# sinif hata - bkz. Payment/CustomerStatement, bu oturumda daha once
# test sirasinda karsilasilan). TakipModuAtla ozellikle LISTEDE DEGIL -
# (user_id, customer_id, skip_date) benzersiz kisiti nedeniyle generic
# bulk UPDATE cakisma hatasi verebilir, asagida _merge_customers() icinde
# AYRI (cakisma varsa dup'unkini silen) mantikla tasiniyor.
_CUSTOMER_FK_TABLES = [
    (Deal, 'customer_id'),
    (ManualPlanningEntry, 'customer_id'),
    (ManualTedarikEntry, 'customer_id'),
    (ManualIrsaliye, 'customer_id'),
    (CustomerStatement, 'customer_id'),
    (Invoice, 'customer_id'),
    (Reminder, 'customer_id'),
    (Task, 'customer_id'),
    (CustomerVisit, 'customer_id'),
    (DailyReport, 'customer_id'),
    (Payment, 'customer_id'),
    (PotentialCustomer, 'converted_customer_id'),
    (DailyProductionOutput, 'customer_id'),
    (PaymentReminder, 'customer_id'),
    (CustomerOldName, 'customer_id'),
]

def _merge_customers(main_id, duplicate_ids, user):
    """Is 8: main_id DISINDAKI tum duplicate_ids'leri main_id'ye birlestirir.
    TEK transaction - herhangi bir adim hata verirse cagiran taraf
    (route) rollback yapar, HICBIR degisiklik kalici olmaz. Her tasinan
    musterinin ad/firma bilgisi CustomerOldName'e yazilir (Is 6 aramasinda
    eski isimle bulunabilme + kim/ne zaman birlestirdi logu - ayni kayit
    ikisine de hizmet eder). TOPLU OTOMATIK CAGRILMAZ - sadece kullanicinin
    acikca sectigi tek bir grup icin, kullanicinin sectigi 'kalacak' id ile
    cagrilir (bkz. merge_duplicate_customers() route'u)."""
    main = Customer.query.get(main_id)
    if not main:
        raise ValueError('Ana müşteri bulunamadı.')
    merged_names = []
    for dup_id in duplicate_ids:
        if dup_id == main_id:
            continue
        dup = Customer.query.get(dup_id)
        if not dup:
            continue
        for model, fk_field in _CUSTOMER_FK_TABLES:
            model.query.filter(getattr(model, fk_field) == dup_id).update(
                {fk_field: main_id}, synchronize_session=False
            )

        # TakipModuAtla: (user_id, customer_id, skip_date) benzersiz -
        # generic bulk UPDATE'e DAHIL EDILMEDI (cakisma hatasi verebilir).
        # Ana musteride AYNI kullanici+gun icin zaten bir "atla" kaydi
        # varsa dup'unkini TASIMADAN sil (cakisma yok); yoksa tasi.
        for skip in TakipModuAtla.query.filter_by(customer_id=dup_id).all():
            exists_for_main = TakipModuAtla.query.filter_by(
                user_id=skip.user_id, customer_id=main_id, skip_date=skip.skip_date
            ).first()
            if exists_for_main:
                db.session.delete(skip)
            else:
                skip.customer_id = main_id

        db.session.add(CustomerOldName(
            customer_id=main_id,
            eski_ad=dup.display_name,
            eski_musteri_no=dup.musteri_no,
            merged_from_customer_id=dup.id,
            merged_by_user_id=user.id,
        ))
        merged_names.append(dup.display_name)
        db.session.delete(dup)
    return merged_names

def _deal_visibility_user_id():
    """Bu istekte teklif gorunurlugunun kime kisitlanacagini dondurur:
    normal kullanici icin HER ZAMAN kendi id'si; admin icin varsayilan
    olarak None (kisitlama yok - herkesin teklifi gorunur), ama Is 3'teki
    gecis anahtari 'sadece benim tekliflerim' konumundaysa admin icin de
    kendi id'si. Is 1: teklif gorunurlugunun TUM route/istatistiklerde
    (Dashboard, /deals, /deals/export/excel, /calendar, /reports dahil)
    TEK bu fonksiyondan beslenmesini saglar - onceden bu kontrol bazi
    yerlerde hic yapilmiyordu, bu da ayni kullaniciya gore tutarsiz
    teklif sayilari/listeleri gorunmesine yol aciyordu."""
    if not current_user.is_admin:
        return current_user.id
    if _admin_deals_own_only():
        return current_user.id
    return None

def _apply_deal_visibility(query):
    """Deal.query veya Deal uzerinden kurulmus bir db.session.query(...)'a
    _deal_visibility_user_id()'nin dondurdugu kisitlamayi uygular."""
    scope_user_id = _deal_visibility_user_id()
    if scope_user_id is not None:
        query = query.filter(Deal.user_id == scope_user_id)
    return query

def _apply_bildirim_visibility(query):
    """2026-12-03 (Paket 49): Bildirimler (Reminder - zil simgesi ve
    /reminders) teklif gorunurluguyle AYNI kurala baglandi
    (_deal_visibility_user_id): yonetici hepsini gorur; normal kullanici
    SADECE kendi tekliflerinin bildirimlerini, teklife bagli olmayan
    bildirimde ise kendi musterisininkini. Eskiden herkes herkesin teklif
    bildirimini ve toplam okunmamis sayisini goruyordu."""
    scope_user_id = _deal_visibility_user_id()
    if scope_user_id is None:
        return query
    kendi_teklifleri = db.session.query(Deal.id).filter(Deal.user_id == scope_user_id)
    kendi_musterileri = db.session.query(Customer.id).filter(Customer.owner_user_id == scope_user_id)
    return query.filter(db.or_(
        Reminder.deal_id.in_(kendi_teklifleri),
        db.and_(Reminder.deal_id.is_(None), Reminder.customer_id.in_(kendi_musterileri)),
    ))

def _customer_full_name(customer):
    """Musterinin tam adini (kisaltmadan), gundelik hitaplardan (Abi/Amca/
    Abla/Baba/Dayi) temizlenmis halde dondurur. Teklif title'i olarak
    kullanilir (Is 3) - eskiden 'MEHMET-01.07-1' gibi kisaltilmis/karisik
    otomatik basliklar kullaniliyordu."""
    person = f"{_clean_for_pdf(customer.first_name) or ''} {_clean_for_pdf(customer.last_name) or ''}".strip()
    if customer.company_name:
        return f"{customer.company_name} - {person}" if person else customer.company_name
    return person or 'İsimsiz Müşteri'

def _apply_customer_updates_from_form(customer, form):
    """Fatura/teklif formlarinda 'eksik bilgi tamamlama' alanlarindan
    (customer_company_name, customer_tax_id, customer_phone,
    customer_address) gelen degerleri musteri kaydina yazar - bos
    birakilanlara dokunmaz.

    2026-12-23 (Paket 54): kolon sinirini asan deger (orn. 30 karakterden
    uzun Vergi No) musteri kartina YAZILMAZ, sari uyari gosterilir. Eskiden
    kayit aninda veritabani hatasi olusuyor, teklif hic kaydedilmiyor ve
    beyaz "Internal Server Error" sayfasi cikiyordu (hata kaydi da dusmuyordu)."""
    company_name = form.get('customer_company_name', '').strip()
    tax_id = form.get('customer_tax_id', '').strip()
    phone = form.get('customer_phone', '').strip()
    address = form.get('customer_address', '').strip()
    atlanan = []

    def _sigar(deger, etiket, sinir):
        if len(deger) > sinir:
            atlanan.append(f'{etiket} ({sinir} karakterden uzun)')
            return False
        return True

    if company_name and _sigar(company_name, 'Firma Ünvanı', 200):
        customer.company_name = company_name
    if tax_id and _sigar(tax_id, 'Vergi No', 30):
        customer.tax_id = tax_id
    if phone and _sigar(phone, 'Telefon', 50):
        customer.phone = phone
    if address:
        customer.address = address
    if atlanan:
        flash('Müşteri kartına yazılmadı: ' + ', '.join(atlanan) +
              '. Müşteri kartından kısaltarak girebilirsiniz.', 'warning')
    return atlanan

def _parse_odeme_sekli_form(form, deal_value):
    """2026-10-14 (Is 3): add_deal/edit_deal'deki yapisal 'Odeme Sekli'
    alanlarini (Vade/Pesinat tipi+deger/Bakiye zamani) form'dan okur,
    dogrular. Donus: (values_dict, errors_list). errors_list doluysa
    values_dict KULLANILMAMALI - cagiran taraf kaydetmeden flash+geri donmeli.
    deal_value: KDV DAHIL genel toplam (pesinat tutar/yuzde sinirlari icin)."""
    errors = []
    values = {}

    vade_raw = form.get('odeme_vade_gun', '').strip()
    if vade_raw:
        try:
            vade = int(vade_raw)
            if vade < 0:
                errors.append('Vade (gün) negatif olamaz.')
            values['odeme_vade_gun'] = vade
        except ValueError:
            errors.append('Vade (gün) geçerli bir sayı olmalıdır.')
    else:
        values['odeme_vade_gun'] = None

    pesinat_tipi = form.get('pesinat_tipi', 'yok').strip()
    if pesinat_tipi not in ('yok', 'yuzde', 'tutar'):
        pesinat_tipi = 'yok'
    values['pesinat_tipi'] = pesinat_tipi

    pesinat_deger_raw = form.get('pesinat_deger', '').strip()
    pesinat_deger = None
    if pesinat_tipi != 'yok':
        if not pesinat_deger_raw:
            errors.append('Peşinat değeri girilmelidir.')
        else:
            try:
                pesinat_deger = float(pesinat_deger_raw)
                if pesinat_deger < 0:
                    errors.append('Peşinat değeri negatif olamaz.')
                elif pesinat_tipi == 'yuzde' and pesinat_deger > 100:
                    errors.append('Peşinat oranı %100\'ü aşamaz.')
                elif pesinat_tipi == 'tutar' and deal_value is not None and pesinat_deger > deal_value + 0.01:
                    errors.append('Peşinat tutarı genel toplamdan büyük olamaz.')
            except ValueError:
                errors.append('Peşinat değeri geçerli bir sayı olmalıdır.')
    values['pesinat_deger'] = pesinat_deger

    bakiye_zamani = form.get('bakiye_zamani', '').strip()
    values['bakiye_zamani'] = bakiye_zamani if bakiye_zamani in ('yukleme_oncesi', 'teslimde', 'vade_sonunda') else None

    # Senkron: pesinat_orani (Is D'nin ONAY-ZAMANI zorunlu alani) - yeni
    # yapisal alanlar TEKLIF asamasinda doluysa, pesinat_tutari/Takip Modu/
    # otomatik odeme hatirlatmasi onaydan ONCE de dogru calissin diye
    # buradan BESLENIR. approve_deal() kendi zorunlu formuyla bunu HER
    # ZAMAN yeniden yazar - bu sadece bir ON-DOLDURMA/erken-besleme.
    if pesinat_tipi == 'yok':
        values['pesinat_orani_sync'] = 0.0
    elif pesinat_tipi == 'yuzde' and pesinat_deger is not None:
        values['pesinat_orani_sync'] = pesinat_deger
    elif pesinat_tipi == 'tutar' and pesinat_deger is not None and deal_value:
        values['pesinat_orani_sync'] = (pesinat_deger / deal_value) * 100
    else:
        values['pesinat_orani_sync'] = None

    return values, errors


def _parse_kalem_doviz_form(form, deal_para_birimi):
    """PAKET B Is B4 (Kalem bazli doviz, Asama 1). KARAR: bu ozellik SADECE
    teklif TL ise (deal_para_birimi 'TRY'/bos - teklif seviyesi doviz, yani
    para_birimi EUR/USD/GBP, zaten AYRI/eski bir mekanizma) aktif olur -
    boylece iki doviz mekanizmasi ayni teklifte cakismaz. deal_para_birimi
    TRY degilse kur_usd/kur_eur/kur_tarihi/kur_turu HER ZAMAN None doner,
    form'da ne gonderilmis olursa olsun (eski mekanizmanin alanlarina
    dokunulmaz). Donus: (kur_usd, kur_eur, kur_tarihi, kur_turu)."""
    if deal_para_birimi != 'TRY':
        return None, None, None, None
    kur_usd_raw = form.get('kur_usd', '').strip()
    kur_eur_raw = form.get('kur_eur', '').strip()
    kur_usd = float(kur_usd_raw.replace(',', '.')) if kur_usd_raw else None
    kur_eur = float(kur_eur_raw.replace(',', '.')) if kur_eur_raw else None
    kur_turu = form.get('kur_turu', '').strip() or None
    if kur_turu not in ('tcmb', 'manuel'):
        kur_turu = None
    kur_tarihi = None
    if kur_usd or kur_eur:
        kur_tarihi = datetime.now().date()
        if not kur_turu:
            kur_turu = 'manuel'
    return kur_usd, kur_eur, kur_tarihi, kur_turu


def _parse_pdf_kurlari(form, para_birimi):
    """2026-11-27 (Paket 45): dovizli teklifin PDF'inde USD/EUR/GBP fiyatlari
    icin formdaki diger kurlar (1 birim = ? TL). Teklif TL ise ya da kur
    teklifin kendi para birimininse None (o kur kullanilan_kur'dur).
    Bos/gecersiz/0 -> None. Donus: {'pdf_kur_usd': .., 'pdf_kur_eur': .., 'pdf_kur_gbp': ..}"""
    sonuc = {}
    for kod in ('USD', 'EUR', 'GBP'):
        alan = 'pdf_kur_' + kod.lower()
        deger = None
        if para_birimi != 'TRY' and kod != para_birimi:
            ham = (form.get(alan) or '').strip().replace(',', '.')
            try:
                deger = float(ham) if ham else None
            except ValueError:
                deger = None
            if deger is not None and deger <= 0:
                deger = None
        sonuc[alan] = deger
    return sonuc


def _parse_termin_gun(raw):
    """Termin (is gunu) kutusu - bos/gecersiz/0 veya negatif -> None (0 olarak
    KAYDEDILMEZ, 'girilmedi' anlami korunur)."""
    try:
        val = int(str(raw or '').strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _miktar_tr_basit(value):
    """/is-emirleri icin TR miktar bicimi ('1.500', '12,5')."""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return '-'
    if v == int(v):
        return f'{int(v):,}'.replace(',', '.')
    return f'{v:,.2f}'.rstrip('0').rstrip('.').replace(',', '§').replace('.', ',').replace('§', '.')


def _onay_odeme_onerisi(deal):
    """2026-10-27: Teklifte girilen yapisal odeme sekli (pesinat_tipi/deger,
    odeme_vade_gun, bakiye_zamani) varsa onay formunu ON-DOLDURUR - kullanici
    ayni bilgiyi ikinci kez yazmasin. Sadece oneri: alanlar duzenlenebilir,
    kayit yine approve_deal POST'unda yapilir. Teklifte bilgi yoksa None."""
    if not deal.pesinat_tipi and deal.pesinat_orani is None:
        return None
    from app.pdf_utils import _is_gunu_ekle
    bugun = datetime.now().date()
    oran = deal.pesinat_orani
    if oran is None and deal.pesinat_tipi == 'yok':
        oran = 0.0
    if oran is None and deal.pesinat_tipi == 'yuzde' and deal.pesinat_deger is not None:
        oran = float(deal.pesinat_deger)
    if oran is None and deal.pesinat_tipi == 'tutar' and deal.pesinat_deger is not None and deal.value:
        oran = float(deal.pesinat_deger) / deal.value * 100
    tutar = deal.value * oran / 100 if (oran is not None and deal.value) else None

    termin = None
    gunler = [i.termin_gun for i in deal.items if getattr(i, 'termin_gun', None)]
    termin_gun = max(gunler) if gunler else deal.varsayilan_termin_gun
    if termin_gun:
        termin = _is_gunu_ekle(bugun, int(termin_gun))
    elif deal.expected_close and deal.expected_close >= bugun:
        termin = deal.expected_close

    vade = deal.odeme_vade_gun or 0
    zaman = deal.bakiye_zamani
    if zaman == 'vade_sonunda':
        bakiye = (termin or bugun) + timedelta(days=vade)
        bakiye_kaynak = f'teslim + {vade} gün vade' if termin else f'bugün + {vade} gün vade'
    elif zaman in ('teslimde', 'yukleme_oncesi'):
        bakiye = termin
        bakiye_kaynak = 'termin (teslimde)' if zaman == 'teslimde' else 'termin (yükleme öncesi)'
    else:
        bakiye = (termin + timedelta(days=vade)) if termin else (bugun + timedelta(days=vade) if vade else None)
        bakiye_kaynak = 'termin' + (f' + {vade} gün' if vade else '') if termin else (f'bugün + {vade} gün' if vade else None)

    zaman_tr = {'vade_sonunda': 'vade sonunda', 'teslimde': 'teslimde', 'yukleme_oncesi': 'yükleme öncesi'}.get(zaman)
    if deal.pesinat_tipi == 'tutar' and deal.pesinat_deger is not None:
        pes_ozet = f"{format_price_tr(float(deal.pesinat_deger))} peşin"
    elif oran is not None:
        pes_ozet = f"%{oran:g} peşin" if oran else 'peşinatsız'
    else:
        pes_ozet = None
    ozet = ', '.join(x for x in [pes_ozet, f'bakiye {zaman_tr}' if zaman_tr else None,
                                 f'vade {vade} gün' if deal.odeme_vade_gun else None] if x)
    return {
        'pesinat_orani': (f'{oran:.2f}'.rstrip('0').rstrip('.') if oran is not None else ''),
        'pesinat_tutari': tutar,
        'pesinat_tarihi': bugun.strftime('%Y-%m-%d'),
        'bakiye_tarihi': bakiye.strftime('%Y-%m-%d') if bakiye else '',
        'bakiye_kaynak': bakiye_kaynak,
        'ozet': ozet,
    }


def _form_satir_indeksleri(form, alan='desc'):
    """2026-10-27: desc_0, desc_2, desc_5 gibi ARALI numaralari da toplar.
    Eski 'while desc_i in form' dongusu ortadan bir satir silinince (ya da
    secilmeyen satir gonderilmeyince) sonraki tum satirlari sessizce atliyordu."""
    idx = set()
    for k in form.keys():
        m = re.fullmatch(rf'{alan}_(\d+)', k)
        if m:
            idx.add(int(m.group(1)))
    return sorted(idx)


def _kdv_orani_oku(form, varsayilan):
    """2026-10-29: formdan KDV orani (0-100). Gecersiz/bos ise varsayilan."""
    try:
        v = float(str(form.get('vat_rate', '')).replace(',', '.'))
    except (TypeError, ValueError):
        return varsayilan
    return v if 0 <= v <= 100 else varsayilan


def _int_or_none(raw):
    try:
        v = int(str(raw or '').strip())
        return v if v > 0 else None
    except ValueError:
        return None


def _tr_bugun():
    """2026-12-24: Turkiye takvim gunu (UTC+3). Render sunucusu UTC'de calistigi
    icin gece 00:00-03:00 arasi date.today() bir onceki gunu verir - 'ileri
    tarih secilemez' kontrolu kullanicinin bugununu reddetmesin diye."""
    return (datetime.utcnow() + timedelta(hours=3)).date()


def _fatura_tarihi_oku(form, varsayilan):
    """2026-12-24: formdaki 'fatura_tarihi' (YYYY-MM-DD) -> (tarih, hata_metni).
    Bos/gelmemis -> varsayilan (eski davranis). Bugunden ileri tarih kabul
    edilmez (Serkan karari); vade / borc yasi / cari ekstre Invoice.date'i
    kullandigi icin ayrica bir alan yok."""
    raw = str(form.get('fatura_tarihi') or '').strip()
    if not raw:
        return varsayilan, None
    try:
        t = datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return None, 'Fatura tarihi geçersiz — hiçbir değişiklik kaydedilmedi.'
    if t.year < 2000:
        return None, 'Fatura tarihi geçersiz — hiçbir değişiklik kaydedilmedi.'
    if t > _tr_bugun():
        return None, 'Fatura tarihi bugünden ileri olamaz — hiçbir değişiklik kaydedilmedi.'
    return t, None


def _belge_no_temizle(raw):
    """2026-12-24: 'Bizim Hesap Belge No' - bosluklar sadelesir, en fazla 50
    karakter; bos -> None (bos olanlar mukerrer sayilmaz)."""
    s = ' '.join(str(raw or '').split())[:50]
    return s or None


def _belge_no_mukerrerleri(belge_no, haric_id=None):
    """2026-12-24: ayni Bizim Hesap Belge No'lu DIGER faturalar (irsaliyeler
    haric, buyuk/kucuk harf ve bas/son bosluk farki yok sayilir). Bos -> []."""
    belge_no = _belge_no_temizle(belge_no)
    if not belge_no:
        return []
    q = Invoice.query.filter(Invoice.type == 'fatura', Invoice.bizimhesap_belge_no.isnot(None),
                             db.func.lower(db.func.trim(Invoice.bizimhesap_belge_no)) == belge_no.lower())
    if haric_id:
        q = q.filter(Invoice.id != haric_id)
    return q.order_by(Invoice.id).all()


def _belge_no_uyari_flash(invoice):
    """Kayittan sonra: ayni belge no baska faturada da varsa UYARI (engellemez)."""
    if invoice.type != 'fatura' or not invoice.bizimhesap_belge_no:
        return
    digerleri = _belge_no_mukerrerleri(invoice.bizimhesap_belge_no, haric_id=invoice.id)
    if digerleri:
        flash(f'⚠ Bizim Hesap Belge No "{invoice.bizimhesap_belge_no}" başka faturada da kayıtlı: '
              + ', '.join(f.display_no for f in digerleri[:5]) + (' …' if len(digerleri) > 5 else '')
              + ' — aynı fatura iki kez girilmiş olabilir, kontrol edin. (Kayıt yapıldı.)', 'warning')


def _faturasiz_kazanilan_teklifler(customer_id, kullanici=None):
    """2026-12-24: manuel faturada 'Bagli Teklif' secenekleri - musterinin
    kazanilan ve henuz HIC 'fatura' tipi belgesi olmayan teklifleri (Cari
    Hesap Ozeti 'Faturalanmamis Kazanilan' ile ayni kural: Invoice.deal_id).
    Admin olmayan kullanici sadece kendi tekliflerini gorur
    (create_invoice_from_deal ile ayni yetki)."""
    faturali = db.session.query(Invoice.deal_id).filter(Invoice.type == 'fatura', Invoice.deal_id.isnot(None))
    q = Deal.query.filter(Deal.customer_id == customer_id, Deal.stage == 'kazanilan', ~Deal.id.in_(faturali))
    if kullanici is not None and not kullanici.is_admin:
        q = q.filter(Deal.user_id == kullanici.id)
    return q.order_by(Deal.id.desc()).all()


def _parse_kese_gramaj(raw):
    """2026-10-26: 'Kese numarasi' secimi (100/250/.../2000) - bos/gecersiz
    -> None ('Ozel olcu' secenegi de bos deger gonderir)."""
    try:
        val = int(str(raw or '').strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_koli_tipi(raw):
    """2026-10-26: 'baskisiz' -> 'baskisiz', 'baskili' -> 'baskili', diger
    her sey (bos, eski formdan gelmeyen alan) -> None (= firma baskili)."""
    val = str(raw or '').strip().lower()
    return val if val in ('baskili', 'baskisiz') else None


VADE_GUN_UST_SINIR = 999


def _parse_vade_gun(raw):
    """2026-12-13 (Paket 52): musteri vade gunu. Donus: (deger, gecerli_mi).
    Bos -> (None, True) = girilmemis; 0 = pesin; 0..999 tam sayi gecerli;
    diger her sey -> (None, False)."""
    val = str(raw or '').strip()
    if not val:
        return None, True
    try:
        gun = int(val)
    except ValueError:
        return None, False
    if gun < 0 or gun > VADE_GUN_UST_SINIR:
        return None, False
    return gun, True


def _kese_olcu_json():
    """Teklif formundaki 'Kese numarasi' secimi icin KeseGramajKatalog (Ayarlar >
    Teklif Yardimci'daki AYNI tablo) - kese-koli.js olcu otomatik doldurma ve
    ters esleme icin kullanir. Yardimci paneller kapali olsa da gonderilir."""
    return [{'gramaj': k.gramaj, 'en': k.olcu_en, 'boy': k.olcu_boy, 'korugu': k.olcu_korugu, 'aktif': k.aktif}
            for k in KeseGramajKatalog.query.order_by(KeseGramajKatalog.sira.asc(), KeseGramajKatalog.gramaj.asc()).all()]


def _parse_item_para_birimi(form, i, deal_para_birimi):
    """PAKET B Is B4 - bir kalemin para_birimi'ni form'dan okur. deal_para_birimi
    'TRY' degilse (teklif seviyesi doviz aktifse) HER ZAMAN None doner -
    kalem bazli doviz o durumda devre disi (bkz. _parse_kalem_doviz_form)."""
    if deal_para_birimi != 'TRY':
        return None
    val = form.get(f'para_birimi_{i}', '').strip().upper()
    return val if val in ('USD', 'EUR') else None


def _next_deal_no():
    """Bir sonraki teklif numarasini dondurur. MAX() SQL agregasyonu NULL
    degerleri otomatik yok sayar - Deal.query.order_by(deal_no.desc())
    kullanimi, deal_no NULL olan bir kayit varsa Postgres'in DESC'te
    NULL'lari basa koymasi yuzunden yanlislikla 1'e donup mevcut bir
    numarayla cakisabiliyordu (bkz. deal id=27 / revise_deal bug'i)."""
    max_no = db.session.query(db.func.max(Deal.deal_no)).scalar()
    return (max_no or 0) + 1

def _next_invoice_no():
    """Bir sonraki fatura/irsaliye numarasini dondurur. _next_deal_no() ile
    ayni NULL-guvenli mantik: db.func.max() NULL degerleri otomatik yok
    sayar, oysa Invoice.query.order_by(invoice_no.desc()) kullanimi,
    invoice_no NULL olan bir kayit varsa Postgres'in DESC'te NULL'lari
    basa koymasi yuzunden numaralamayi yanlislikla 1'e dondurup mevcut
    bir numarayla cakisabiliyordu (bkz. deal_no / revise_deal bug'i)."""
    max_no = db.session.query(db.func.max(Invoice.invoice_no)).scalar()
    return (max_no or 0) + 1

def _irsaliye_items_snapshot(items):
    """2026-10-14 (Paket B - Is B2): irsaliye/fatura kalemlerini karsilastirma
    ve log icin AYNI sekle (duz dict listesi) indirger."""
    return [{'description': i.description, 'quantity': i.quantity, 'unit': i.unit,
             'unit_price': round(i.unit_price or 0, 2)} for i in items]

def _invoice_items_snapshot(items):
    return [{'description': i.description, 'quantity': i.quantity, 'unit': i.unit,
             'unit_price': round(i.unit_price or 0, 2)} for i in items]

def _irsaliye_fatura_farkli_mi(irsaliye, invoice):
    """Bagli fatura yoksa 'farkli' sayilmaz - karsilastiralacak bir sey yok."""
    if not invoice:
        return False
    return _irsaliye_items_snapshot(irsaliye.items) != _invoice_items_snapshot(invoice.items)

def _invoice_locked(invoice):
    return bool(invoice and invoice.muhasebeye_gonderildi)

def _log_irsaliye_degisiklik(irsaliye, invoice, aciklama, onceki, sonraki):
    db.session.add(IrsaliyeDegisiklikLog(
        irsaliye_id=irsaliye.id, invoice_id=invoice.id if invoice else None,
        user_id=current_user.id, aciklama=aciklama,
        onceki_json=json.dumps(onceki, ensure_ascii=False, default=str),
        sonraki_json=json.dumps(sonraki, ensure_ascii=False, default=str),
    ))

def _on_odeme_tutar_oku(form):
    """2026-10-27: 'On Odeme Alindi' kutusu + tutar. TR bicimini de kabul
    eder ('10.000,01', '10000,01', '10000.01'). Donus: (isaretli, tutar|None).
    Eskiden tutar bos/gecersizse odeme SESSIZCE olusmuyordu - fatura
    'Odenmedi' gorunuyordu (FAT-00019)."""
    if form.get('on_odeme_alindi') != 'on':
        return False, None
    s = (form.get('on_odeme_tutari') or '').strip().replace(' ', '').replace('₺', '')
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    try:
        tutar = float(s)
    except ValueError:
        return True, None
    return True, (tutar if tutar > 0 else None)

def _create_prepayment_if_requested(invoice, form, user_id):
    """Is 2: fatura olusturma formunda 'On Odeme Alindi' isaretlenmisse,
    faturaya bagli ilk Payment kaydini ('Ön Ödeme' etiketiyle) otomatik
    olusturur - add_payment() route'undaki 'odendi' -> CustomerStatement
    'alacak' otomasyonuyla AYNI mantik burada tekrarlanir (ayri/ikinci bir
    hesaplama kaynagi olusturmamak icin invoice_detail'deki bakiye tablosu
    da dogrudan Payment kayitlarindan besleniyor)."""
    isaretli, amount = _on_odeme_tutar_oku(form)
    if not isaretli or not amount:
        return
    payment_date = datetime.strptime(form['on_odeme_tarihi'], '%Y-%m-%d').date() if form.get('on_odeme_tarihi') else datetime.now().date()
    payment = Payment(
        customer_id=invoice.customer_id,
        invoice_id=invoice.id,
        deal_id=invoice.deal_id,  # 2026-10-27: siparise de bagli (Takip Modu ayni odemeyi gorur)
        amount=amount,
        payment_date=payment_date,
        payment_method=form.get('on_odeme_yontemi') or None,
        notes='Ön Ödeme',
        status='odendi',
        user_id=user_id
    )
    db.session.add(payment)
    db.session.flush()
    statement = CustomerStatement(
        customer_id=payment.customer_id, payment_id=payment.id, type='alacak',
        amount=payment.amount, description=f'Tahsilat: {invoice.display_no} (Ön Ödeme)'
    )
    db.session.add(statement)

def _musteri_no_max():
    """Mevcut en buyuk musteri_no'nun sayisal kismini dondurur (Is 2).
    String siralama yerine SQL tarafinda gercek int max hesaplar - 4 haneyi
    astiginda (9999+) string siralamanin bozulmasindan etkilenmez.
    Performans: onceden TUM musteri_no degerlerini (1800+ satir) Python'a
    cekip dongude max hesapliyordu (Neon'a uzak RTT + veri transferi
    yuzunden tek basina ~900ms'e mal oluyordu) - artik MAX() SQL tarafinda,
    tek skaler deger olarak donuyor."""
    max_n = db.session.query(
        db.func.max(db.cast(db.func.substr(Customer.musteri_no, 3), db.Integer))
    ).filter(Customer.musteri_no.op('~')(r'^M-\d+$')).scalar()
    return max_n or 0

def _next_musteri_no():
    """Tekil musteri olusturma noktalari icin - toplu ice aktarimda (CSV/
    Excel/VCF) bunun yerine _musteri_no_max() bir kez cagrilip donen int
    dongude elle artirilmali (ayni flush icinde tekrar tekrar DB sorgulamak,
    hicbiri henuz commit olmadigi icin hep ayni degeri dondurur)."""
    return f'M-{_musteri_no_max() + 1:04d}'

_TR_LOWER_MAP = str.maketrans({
    'ş': 's', 'Ş': 's', 'ğ': 'g', 'Ğ': 'g', 'ı': 'i', 'I': 'i', 'İ': 'i',
    'ö': 'o', 'Ö': 'o', 'ü': 'u', 'Ü': 'u', 'ç': 'c', 'Ç': 'c',
})

def _normalize_tr(s):
    """Turkce karakterleri ASCII esdegerlerine indirger ve kucuk harfe cevirir.
    Postgres'in ILIKE'i 'saroglu' -> 'Şaroğlu' gibi diyakritiksiz aramalari
    yakalamiyordu (ş != s karakter bazinda), musteri aramasinda bazi
    isimlerin hic bulunamamasina sebep oluyordu."""
    if not s:
        return ''
    return s.translate(_TR_LOWER_MAP).lower()


def _login_rate_limit_key():
    """IP + kullanici adi birlesimi - sadece IP bazli limit, ayni ag/ofis
    arkasindaki farkli kullanicilari birbirini etkileyerek gereksiz yere
    kilitleyebilirdi; IP+kullanici adi kombinasyonu tek bir hesaba yonelik
    kaba kuvvet denemesini hedefler."""
    from flask_limiter.util import get_remote_address
    username = (request.form.get('username') or '').strip().lower()
    return f'{get_remote_address()}:{username}'

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_admin:
            flash('Bu işlem için yönetici yetkisi gereklidir.', 'danger')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated_function

def register_routes(app):

    # Is 1 (mega menu): sayfa-genelinde (kullaniciya ozel OLMAYAN) navbar
    # canli sayilari - her istekte DB'ye gitmek yerine 60 saniyelik basit
    # process-ici onbellek. Tek process'li (Render web servisi) bir kurulum
    # icin yeterli; birden fazla worker/instance'a olceklenirse paylasimli
    # bir cache (Redis vb.) gerekir.
    _navbar_cache = {'data': None, 'ts': 0}
    NAVBAR_CACHE_TTL = 60

    def _navbar_summary():
        now = time.time()
        if _navbar_cache['data'] is not None and (now - _navbar_cache['ts']) < NAVBAR_CACHE_TTL:
            return _navbar_cache['data']
        yesterday = date.today() - timedelta(days=1)
        row = db.session.query(
            db.session.query(db.func.count(Production.id)).filter_by(status='uretimde').scalar_subquery().label('uretimde_count'),
            db.session.query(db.func.count(Shipment.id)).filter(Shipment.status.notin_(['teslim_edildi'])).scalar_subquery().label('pending_shipments'),
            db.session.query(db.func.sum(DailyProductionOutput.toplam_kg)).filter(DailyProductionOutput.tarih == yesterday).scalar_subquery().label('yesterday_kg'),
            db.session.query(db.func.count(Product.id)).filter(Product.stock_quantity <= Product.min_stock).scalar_subquery().label('low_stock'),
            db.session.query(db.func.count(Commission.id)).filter_by(status='odenmedi').scalar_subquery().label('pending_commissions'),
            db.session.query(db.func.count(Reminder.id)).filter_by(is_read=False).scalar_subquery().label('unread_reminders'),
        ).one()
        data = {
            'uretimde_count': row.uretimde_count or 0,
            'pending_shipments': row.pending_shipments or 0,
            'yesterday_kg': row.yesterday_kg or 0,
            'low_stock': row.low_stock or 0,
            'pending_commissions': row.pending_commissions or 0,
            'unread_reminders': row.unread_reminders or 0,
        }
        _navbar_cache['data'] = data
        _navbar_cache['ts'] = now
        return data

    @app.context_processor
    def _inject_navbar_summary():
        """Her sablona (base.html mega menude kullanilir) navbar_summary
        dict'ini + kullaniciya ozel takip_gerekiyor sayisini enjekte eder -
        her route'un kendi render_template cagrisina ayni degiskeni elle
        eklemesine gerek kalmaz. Giris yapilmamissa (login sayfasi) bos
        deger donup DB'ye hic gitmez."""
        if not current_user.is_authenticated:
            return {'navbar_summary': {}, 'navbar_takip_gerekiyor_count': 0}
        summary = dict(_navbar_summary())
        summary['takip_gerekiyor_count'] = _takip_gerekiyor_query().count()
        # 2026-12-03 (Paket 49): zildeki okunmamis bildirim sayisi kullaniciya
        # ozel (bkz. _apply_bildirim_visibility) - genel sayi ezilir.
        summary['unread_reminders'] = _okunmamis_bildirim_sayisi()
        # 2026-12-03 (Paket 49): menudeki "Prim N odenmemis" - Prim sayfasiyla
        # AYNI kural: yonetici hepsini, normal kullanici SADECE kendisininkini.
        if not current_user.is_admin:
            summary['pending_commissions'] = _kendi_odenmemis_prim_sayisi()
        return {'navbar_summary': summary, 'navbar_takip_gerekiyor_count': summary['takip_gerekiyor_count']}

    _prim_sayac_cache = {}  # user_id -> (zaman, adet); 60 sn

    def _kendi_odenmemis_prim_sayisi():
        simdi = time.time()
        kayit = _prim_sayac_cache.get(current_user.id)
        if kayit and simdi - kayit[0] < NAVBAR_CACHE_TTL:
            return kayit[1]
        adet = Commission.query.filter_by(status='odenmedi', user_id=current_user.id).count()
        _prim_sayac_cache[current_user.id] = (simdi, adet)
        return adet

    _bildirim_sayac_cache = {}  # gorunurluk kapsami (None = herkes) -> (zaman, adet); 60 sn

    def _okunmamis_bildirim_sayisi():
        """2026-12-03 (Paket 49): zil rozeti - SADECE kullanicinin gorebildigi
        okunmamis bildirimler. Kapsam basina 60 sn bellek-ici onbellek (navbar
        ile ayni sure); 'Okundu' yapilinca temizlenir."""
        anahtar = _deal_visibility_user_id()
        simdi = time.time()
        kayit = _bildirim_sayac_cache.get(anahtar)
        if kayit and simdi - kayit[0] < NAVBAR_CACHE_TTL:
            return kayit[1]
        adet = _apply_bildirim_visibility(Reminder.query.filter(Reminder.is_read.is_(False))).count()
        _bildirim_sayac_cache[anahtar] = (simdi, adet)
        return adet

    @app.context_processor
    def _inject_siparisler_sidebar():
        """Is 2 (Komuta Merkezi, 2026-10-08): base.html'deki 'Siparişler'
        yan sekmesini TUM sayfalarda besler. Gorunurluk kullaniciya gore
        degistigi icin onbellek anahtari scope_user_id (bkz. app.siparisler.
        sidebar_siparis_summary - kullanici basina 60sn). HATA olursa
        (DB sorunu vb.) sekme SESSIZCE gorunmez - sayfayi BOZMAZ."""
        if not current_user.is_authenticated:
            return {'siparisler_sidebar': None}
        try:
            scope_user_id = _deal_visibility_user_id()
            data = siparisler.sidebar_siparis_summary(scope_user_id)
        except Exception:
            data = None
        return {'siparisler_sidebar': data}

    @app.errorhandler(429)
    def _rate_limit_exceeded(e):
        flash('Çok fazla giriş denemesi yaptınız. Lütfen bir dakika bekleyip tekrar deneyin.', 'danger')
        return render_template('login.html'), 429

    @app.route('/login', methods=['GET', 'POST'])
    @limiter.limit('5 per minute', key_func=_login_rate_limit_key, methods=['POST'])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for('index'))
        if request.method == 'POST':
            username = request.form.get('username')
            password = request.form.get('password')
            remember = request.form.get('remember')
            user = User.query.filter_by(username=username).first()
            if user and user.check_password(password):
                login_user(user, remember=bool(remember))
                user.last_login = datetime.utcnow()
                db.session.commit()
                flash('Hoş geldiniz!', 'success')
                return redirect(request.args.get('next') or url_for('index'))
            flash('Kullanıcı adı veya şifre hatalı.', 'danger')
        return render_template('login.html')

    @app.route('/logout')
    @login_required
    def logout():
        logout_user()
        flash('Çıkış yapıldı.', 'info')
        return redirect(url_for('login'))

    @app.route('/users')
    @admin_required
    def users():
        users = User.query.order_by(User.created_at.desc()).all()
        return render_template('users.html', users=users)

    @app.route('/users/add', methods=['GET', 'POST'])
    @admin_required
    def add_user():
        if request.method == 'POST':
            user = User(
                username=request.form['username'],
                email=request.form['email'],
                full_name=request.form.get('full_name'),
                role=request.form.get('role', 'user')
            )
            user.set_password(request.form['password'])
            db.session.add(user)
            db.session.commit()
            flash('Kullanıcı eklendi.', 'success')
            return redirect(url_for('users'))
        return render_template('add_user.html')

    @app.route('/users/<int:id>/edit', methods=['GET', 'POST'])
    @admin_required
    def edit_user(id):
        user = User.query.get_or_404(id)
        if request.method == 'POST':
            user.username = request.form['username']
            user.email = request.form['email']
            user.full_name = request.form.get('full_name')
            user.role = request.form.get('role', 'user')
            user.is_active = 'is_active' in request.form
            if request.form.get('password'):
                user.set_password(request.form['password'])
            db.session.commit()
            flash('Kullanıcı güncellendi.', 'success')
            return redirect(url_for('users'))
        return render_template('edit_user.html', user=user)

    @app.route('/')
    @login_required
    def index():
        """2026-10-08 (Komuta Merkezi): varsayilan YENI gorunum
        (index_komuta.html). ?gorunum=eski ile eski index.html'e gecilir,
        tercih session'da (cerez) kalici hatirlanir; ?gorunum=yeni ile geri
        donulur. ANASAYFA_YENI=0 ortam degiskeni TUM kullanicilar icin
        eski gorunumu zorunlu kilar (acil durum anahtari - kod degisikligi
        gerekmeden eski sayfaya donulebilsin diye)."""
        if request.args.get('gorunum') in ('eski', 'yeni'):
            session['anasayfa_gorunum'] = request.args.get('gorunum')
        gorunum = session.get('anasayfa_gorunum', 'yeni')
        if not ANASAYFA_YENI or gorunum == 'eski':
            return _index_eski()
        return _index_komuta()

    def _index_eski():
        today = datetime.now().date()

        # Performans: asagidaki 10 bagimsiz COUNT/SUM sorgusu Neon'a (uzak,
        # yuksek RTT'li) ayri ayri 10 round-trip yerine TEK bir sorguda
        # (her biri scalar_subquery olarak) calistirilir - dashboard'daki
        # olcumde bu sorgular RTT basina ~400-900ms'e mal oluyordu.
        # Is 1: deals/total_value/active_deals/customers_with_orders - hepsi
        # teklif gorunurluk kuralina tabi (_apply_deal_visibility) - eskiden
        # bu 4'u HICBIR kisitlama uygulamiyordu, normal bir kullanici
        # Dashboard'da "73 teklif" gorup /deals'ta sadece 12 tanesini
        # gorebiliyordu (tutarsizlik).
        stats = db.session.query(
            db.session.query(db.func.count(Customer.id)).scalar_subquery().label('customers'),
            _apply_deal_visibility(db.session.query(db.func.count(Deal.id))).scalar_subquery().label('deals'),
            _apply_deal_visibility(db.session.query(db.func.sum(Deal.value))).scalar_subquery().label('total_value'),
            _apply_deal_visibility(db.session.query(db.func.count(Deal.id)).filter(
                Deal.stage.notin_(['kazanilan', 'kaybedilen'])
            )).scalar_subquery().label('active_deals'),
            db.session.query(db.func.count(Production.id)).scalar_subquery().label('production_count'),
            db.session.query(db.func.count(Shipment.id)).filter(
                Shipment.status.notin_(['teslim_edildi'])
            ).scalar_subquery().label('pending_shipments'),
            db.session.query(db.func.count(Product.id)).scalar_subquery().label('product_count'),
            db.session.query(db.func.count(Reminder.id)).filter(
                Reminder.is_read == False
            ).scalar_subquery().label('unread_reminders'),
            db.session.query(db.func.count(Customer.id)).filter(
                Customer.company_name.isnot(None)
            ).scalar_subquery().label('customer_types'),
            db.session.query(db.func.count(CustomerVisit.id)).scalar_subquery().label('total_visits'),
            _apply_deal_visibility(
                db.session.query(db.func.count(db.distinct(Customer.id))).select_from(Customer).join(
                    Deal, Deal.customer_id == Customer.id
                ).filter(Deal.stage == 'kazanilan')
            ).scalar_subquery().label('customers_with_orders'),
        ).one()

        customers = stats.customers
        deals = stats.deals
        total_value = stats.total_value or 0
        active_deals = stats.active_deals
        production_count = stats.production_count
        pending_shipments = stats.pending_shipments
        product_count = stats.product_count
        unread_reminders = stats.unread_reminders
        customer_types = stats.customer_types
        total_visits = stats.total_visits
        customers_with_orders = stats.customers_with_orders

        low_stock_products = Product.query.filter(Product.stock_quantity <= Product.min_stock).order_by(Product.stock_quantity).all()
        low_stock = len(low_stock_products)

        pending_price_reports = DailyReport.query.filter_by(status='fiyat_verilecek').order_by(DailyReport.report_date.asc()).all()
        pending_price_list = [(r, (today - r.report_date).days) for r in pending_price_reports]

        expiring_deals = _apply_deal_visibility(Deal.query.filter(
            Deal.valid_until <= today + timedelta(days=2),
            Deal.valid_until >= today,
            Deal.stage.notin_(['kazanilan', 'kaybedilen', 'revize'])
        )).all()

        expired_deals = _apply_deal_visibility(Deal.query.filter(
            Deal.valid_until < today,
            Deal.stage.notin_(['kazanilan', 'kaybedilen', 'revize'])
        )).all()

        recent_deals = _apply_deal_visibility(Deal.query).order_by(Deal.created_at.desc()).limit(5).all()
        recent_customers = Customer.query.order_by(Customer.created_at.desc()).limit(5).all()
        
        upcoming_tasks = Task.query.filter(
            Task.due_date >= today,
            Task.status.notin_(['tamamlandi'])
        ).order_by(Task.due_date).limit(5).all()
        
        today_tasks = Task.query.filter(
            Task.due_date == today,
            Task.status.notin_(['tamamlandi'])
        ).all()
        
        monthly_sales_rows = _apply_deal_visibility(db.session.query(
            db.func.to_char(Deal.created_at, 'YYYY-MM').label('month'),
            db.func.sum(Deal.value).label('total')
        ).filter(Deal.stage == 'kazanilan')).group_by(db.func.to_char(Deal.created_at, 'YYYY-MM')).order_by(db.text('1 DESC')).limit(6).all()
        monthly_sales = [(r.month, r.total) for r in monthly_sales_rows]

        stage_stats = _apply_deal_visibility(db.session.query(
            Deal.stage,
            db.func.count(Deal.id)
        )).group_by(Deal.stage).all()
        
        individual_customers = customers - customer_types

        # Yeni müşteri istatistikleri
        recent_visits = CustomerVisit.query.order_by(CustomerVisit.visit_date.desc()).limit(5).all()
        
        # Ortalama sipariş dönüşümü (ilk siparişi olan müşteri / toplam müşteri)
        conversion_rate = (customers_with_orders / customers * 100) if customers > 0 else 0
        
        # Müşteri ortalama yaşı (ilk müşterinin eklenme tarihinden bugüne)
        first_customer = Customer.query.order_by(Customer.created_at.asc()).first()
        avg_customer_days = 0
        if first_customer:
            avg_customer_days = (today - first_customer.created_at.date()).days

        # Müşteri Takip Döngüsü: son siparişten itibaren siparis_dongusu_gun
        # kadar süre sonra yeni bir siparişin beklendiği, ve bu tarihe 30 gün
        # veya daha az kaldığı (ya da geçtiği) müşteriler.
        last_order_subq = db.session.query(
            Deal.customer_id,
            db.func.max(Deal.deal_date).label('last_order_date')
        ).filter(Deal.stage == 'kazanilan').group_by(Deal.customer_id).subquery()

        production_cycle_rows = db.session.query(Customer, last_order_subq.c.last_order_date).join(
            last_order_subq, Customer.id == last_order_subq.c.customer_id
        ).filter(Customer.status != 'musteri_degil').all()

        production_cycle_customers = []
        for cust, last_order_date in production_cycle_rows:
            if not last_order_date:
                continue
            next_expected = last_order_date + timedelta(days=cust.siparis_dongusu_gun)
            days_remaining = (next_expected - today).days
            if days_remaining <= 30:
                production_cycle_customers.append({
                    'customer': cust,
                    'last_order_date': last_order_date,
                    'next_expected': next_expected,
                    'days_remaining': days_remaining,
                })
        production_cycle_customers.sort(key=lambda x: x['days_remaining'])
        production_cycle_customers = production_cycle_customers[:10]

        # 60 gunluk takip dongusu (bkz. _takip_gerekiyor_query) - gercek
        # zamanli hesaplanir, her istekte guncel veriye gore calisir.
        takip_gerekiyor_count = _takip_gerekiyor_query().count()

        # Is 6: Dashboard sag panel - Prim ozeti (admin TUMUNU, normal
        # kullanici SADECE kendi odenmemis primini gorur - Commission.user_id).
        commission_query = Commission.query.filter_by(status='odenmedi')
        if not current_user.is_admin:
            commission_query = commission_query.filter_by(user_id=current_user.id)
        pending_commissions = commission_query.all()
        pending_commission_total = sum(c.amount for c in pending_commissions)
        pending_commission_count = len(pending_commissions)

        # Is 2 (sag panel): Gorevler (acik sayisi) + Uretim Raporu (Uretim
        # Listesi'yle AYNI _production_report_data() fonksiyonu - tek kaynak).
        open_tasks_count = Task.query.filter(Task.status != 'tamamlandi').count()
        production_report = _production_report_data()
        open_system_error_count = SystemError.query.filter_by(resolved=False).count() if current_user.is_admin else 0

        return render_template('index.html',
                             pending_commission_total=pending_commission_total,
                             pending_commission_count=pending_commission_count,
                             open_system_error_count=open_system_error_count,
                             takip_gerekiyor_count=takip_gerekiyor_count,
                             open_tasks_count=open_tasks_count,
                             production_report=production_report,
                             customers=customers, 
                             deals=deals,
                             total_value=total_value,
                             active_deals=active_deals,
                             production_count=production_count,
                             pending_shipments=pending_shipments,
                             product_count=product_count,
                             low_stock=low_stock,
                             low_stock_products=low_stock_products,
                             pending_price_reports=pending_price_reports,
                             pending_price_list=pending_price_list,
                             expiring_deals=expiring_deals,
                             expired_deals=expired_deals,
                             unread_reminders=unread_reminders,
                             recent_deals=recent_deals,
                             recent_customers=recent_customers,
                             upcoming_tasks=upcoming_tasks,
                             today_tasks=today_tasks,
                             monthly_sales=monthly_sales,
                             stage_stats=stage_stats,
                             customer_types=customer_types,
                             individual_customers=individual_customers,
                             total_visits=total_visits,
                             recent_visits=recent_visits,
                             conversion_rate=conversion_rate,
                             avg_customer_days=avg_customer_days,
                             production_cycle_customers=production_cycle_customers)

    def _index_komuta():
        """2026-10-08 (Komuta Merkezi): YENI varsayilan ana sayfa. Eski
        index.html'e (_index_eski) HIC DOKUNMADAN, tamamen EKLEMELI ayri
        bir sablon+veri seti. Gorunurluk _apply_deal_visibility/owner_user_id
        ile AYNEN eski sayfadaki kurallara uyar. Performans: tek scalar_
        subquery sorgusu (mevcut _navbar_summary/_index_eski desenindeki
        gibi) + birkac kucuk ek sorgu (N+1 yok - hepsi ya toplu ya da
        zaten az sayida satir donduren sorgular)."""
        today = date.today()
        scope_user_id = _deal_visibility_user_id()

        toplam_teklif, siparis_sayisi, donusum_pct = siparisler.teklif_siparis_sayilari(scope_user_id)
        siparis_ozet = siparisler.siparis_summary(scope_user_id, limit=5)
        ks = _kullanici_siparis_kart_verisi('')

        bugun_tahsilat = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)).filter(
            Payment.payment_date == today, Payment.status == 'odendi'
        ).scalar() or 0

        # ---- Bugun yapilacaklar (4 kaynaktan birlestirilmis, en fazla 4 satir) ----
        todo_items = []

        reminder_q = PaymentReminder.query.filter(PaymentReminder.status.notin_(HATIRLATMA_KAPALI)).options(joinedload(PaymentReminder.customer))
        if not current_user.is_admin:
            reminder_q = reminder_q.join(Customer, PaymentReminder.customer_id == Customer.id).filter(
                Customer.owner_user_id == current_user.id)
        for r in reminder_q.all():
            is_due = (r.status == 'soz_verildi' and r.promised_date and r.promised_date <= today) or \
                     (r.status != 'soz_verildi' and r.due_date <= today)
            if is_due:
                musteri_adi = r.customer.display_name if r.customer else '-'
                todo_items.append({
                    'renk': 'danger', 'oncelik': 0,
                    'text': f'{musteri_adi}: {format_price_tr(r.amount)} ödeme bekleniyor',
                    'link': url_for('takip_modu'),
                })

        expiring_today_soon = _apply_deal_visibility(Deal.query.filter(
            Deal.valid_until <= today + timedelta(days=2), Deal.valid_until >= today,
            Deal.stage.notin_(['kazanilan', 'kaybedilen', 'revize'])
        )).options(joinedload(Deal.customer)).all()
        for d in expiring_today_soon:
            gun_kalan = (d.valid_until - today).days
            todo_items.append({
                'renk': 'warning', 'oncelik': 1,
                'text': f'{d.customer.display_name if d.customer else d.title}: teklif süresi {"bugün" if gun_kalan == 0 else f"{gun_kalan} gün içinde"} doluyor',
                'link': url_for('deal_detail', id=d.id),
            })

        pending_price = DailyReport.query.filter_by(status='fiyat_verilecek').order_by(DailyReport.report_date.asc()).limit(5).all()
        for pr in pending_price:
            todo_items.append({
                'renk': 'warning', 'oncelik': 1,
                'text': f'{pr.customer_name}: fiyat verilecek',
                'link': url_for('daily_reports'),
            })

        outreach_today = DailyOutreachCount.query.filter_by(user_id=current_user.id, report_date=today).first()
        outreach_count = outreach_today.count if outreach_today else 0
        if outreach_count < GUNLUK_HEDEF_ILETISIM:
            todo_items.append({
                'renk': 'info', 'oncelik': 2,
                'text': f'Takip Modu: bugün {outreach_count}/{GUNLUK_HEDEF_ILETISIM} iletişim yapıldı',
                'link': url_for('takip_modu'),
            })

        todo_items.sort(key=lambda x: x['oncelik'])
        todo_items = todo_items[:4]

        # ---- Aylik teklif/siparis cubuklari + dunku/aylik uretim kg ----
        aylik_ozet = siparisler.aylik_teklif_siparis_ozet(scope_user_id, ay_sayisi=6)
        yesterday = today - timedelta(days=1)
        month_start = date(today.year, today.month, 1)
        uretim_row = db.session.query(
            db.session.query(db.func.coalesce(db.func.sum(DailyProductionOutput.toplam_kg), 0)).filter(
                DailyProductionOutput.tarih == yesterday
            ).scalar_subquery().label('dun_kg'),
            db.session.query(db.func.coalesce(db.func.sum(DailyProductionOutput.toplam_kg), 0)).filter(
                DailyProductionOutput.tarih >= month_start
            ).scalar_subquery().label('ay_kg'),
        ).one()

        # ---- Saga: Hizli Islemler sidebar (production_cycle + dusuk stok + komisyon) ----
        last_order_subq = db.session.query(
            Deal.customer_id, db.func.max(Deal.deal_date).label('last_order_date')
        ).filter(Deal.stage == 'kazanilan').group_by(Deal.customer_id).subquery()
        production_cycle_rows = db.session.query(Customer, last_order_subq.c.last_order_date).join(
            last_order_subq, Customer.id == last_order_subq.c.customer_id
        ).filter(Customer.status != 'musteri_degil').all()
        production_cycle_customers = []
        for cust, last_order_date in production_cycle_rows:
            if not last_order_date:
                continue
            next_expected = last_order_date + timedelta(days=cust.siparis_dongusu_gun)
            days_remaining = (next_expected - today).days
            if days_remaining <= 30:
                production_cycle_customers.append({'customer': cust, 'days_remaining': days_remaining})
        production_cycle_customers.sort(key=lambda x: x['days_remaining'])
        production_cycle_customers = production_cycle_customers[:5]

        low_stock_products = Product.query.filter(Product.stock_quantity <= Product.min_stock).order_by(Product.stock_quantity).limit(5).all()

        commission_query = Commission.query.filter_by(status='odenmedi')
        if not current_user.is_admin:
            commission_query = commission_query.filter_by(user_id=current_user.id)
        pending_commission_total = sum(c.amount for c in commission_query.all())

        greeting_hour = datetime.now().hour
        if greeting_hour < 12:
            greeting = 'Günaydın'
        elif greeting_hour < 18:
            greeting = 'İyi günler'
        else:
            greeting = 'İyi akşamlar'

        # 2026-11-17: alacak kutulari ARTIK sayfa acilisinda hesaplanmaz (ana
        # sayfayi ~8 sn yavaslatiyordu) - sayfa acildiktan sonra
        # /api/alacak-ozeti'nden ayrica yuklenir, 2 dk bellekte tutulur.
        alacak_ozet = True
        return render_template('index_komuta.html', alacak_ozet=alacak_ozet,
                                greeting=greeting, today=today,
                                toplam_teklif=toplam_teklif, siparis_sayisi=siparis_sayisi, donusum_pct=donusum_pct,
                                siparis_ozet=siparis_ozet, bugun_tahsilat=bugun_tahsilat,
                                todo_items=todo_items, aylik_ozet=aylik_ozet,
                                dun_kg=uretim_row.dun_kg, ay_kg=uretim_row.ay_kg,
                                production_cycle_customers=production_cycle_customers,
                                low_stock_products=low_stock_products,
                                pending_commission_total=pending_commission_total, ks=ks)

    def _kullanici_siparis_kart_verisi(ay_param):
        """C6: ana sayfa kullanici-bazli aylik siparis kartlari - gorunurluk
        _deal_visibility_user_id() (Komuta Merkezi ile AYNI kural); 'kisitli'
        rolu TL/kg'yi hic gormez (sunucu tarafinda uretilmez)."""
        scope = _deal_visibility_user_id()
        return siparisler.kullanici_aylik_siparisler(scope, ay_param, mali_gizle=(current_user.role == 'kisitli'))

    @app.route('/api/anasayfa/aylik-siparisler')
    @login_required
    def api_anasayfa_aylik_siparisler():
        veri = _kullanici_siparis_kart_verisi(request.args.get('ay', ''))
        return render_template('_km_kullanici_siparisleri.html', ks=veri)

    @app.route('/siparisler')
    @login_required
    def siparisler_sayfa():
        """Is 3 (2026-10-08, Komuta Merkezi): Aylik/Toplam iki sekme -
        tum hesap/filtre mantigi app/siparisler.py'de (tek kaynak, Komuta
        Merkezi + sidebar panel ile PAYLASILIR)."""
        scope_user_id = _deal_visibility_user_id()
        # C6: "tumunu gor" linki - SADECE kisitlamasiz gorunumdeki (admin)
        # kullanici belirli bir kullaniciya filtreleyebilir.
        kullanici_id = request.args.get('kullanici', type=int)
        if kullanici_id and scope_user_id is None:
            scope_user_id = kullanici_id
        mod = request.args.get('mod', 'aylik')
        if mod not in ('aylik', 'toplam'):
            mod = 'aylik'
        page = request.args.get('page', 1, type=int)
        ay_param = request.args.get('ay', '')
        data = siparisler.siparisler_sayfa_verisi(scope_user_id, mod, ay_param, page=page, per_page=50)
        return render_template('siparisler.html', mod=mod, **data)

    @app.route('/reminders')
    @login_required
    def reminders():
        """Performans (2026-10-05 denetimi): joinedload olmadan 109 satirda
        her birinin sablondaki reminder.customer erisimi kendi SELECT'ini
        tetikliyordu - Neon RTT'siyle sayfa 74 saniyede aciliyordu."""
        reminders = _apply_bildirim_visibility(Reminder.query.options(
            joinedload(Reminder.customer), joinedload(Reminder.deal)
        )).order_by(Reminder.remind_date.desc()).all()  # Paket 49: kullaniciya ozel
        return render_template('reminders.html', reminders=reminders)

    @app.route('/reminders/<int:id>/read', methods=['POST'])
    @login_required
    def mark_reminder_read(id):
        # Paket 49: sadece gorebildigi bildirimi okundu yapabilir
        reminder = _apply_bildirim_visibility(Reminder.query.filter(Reminder.id == id)).first_or_404()
        reminder.is_read = True
        db.session.commit()
        _bildirim_sayac_cache.clear()
        flash('Hatırlatma okundu.', 'success')
        return redirect(url_for('reminders'))

    @app.route('/customers')
    @login_required
    def customers():
        search = request.args.get('search', '')
        page = request.args.get('page', 1, type=int)
        created_this_week_filter = request.args.get('created_this_week') == '1'
        bilgi_eksik_filter = request.args.get('bilgi_eksik') == '1'
        query = _apply_customers_search_filter(
            Customer.query.filter(Customer.status != 'musteri_degil'), search
        )
        if bilgi_eksik_filter:
            query = query.filter(Customer.bilgi_eksik.is_(True))
        if created_this_week_filter:
            # Is B (sag panel linki): "Bu Hafta Eklenen" sayisiyla AYNI
            # pencere (bkz. asagidaki this_week_count hesaplamasi).
            week_start_for_filter = (datetime.utcnow() - timedelta(days=datetime.utcnow().weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            query = query.filter(Customer.created_at >= week_start_for_filter)
        pagination = query.order_by(Customer.created_at.desc()).paginate(page=page, per_page=200, error_out=False)
        customers = pagination.items

        dormant_cutoff = datetime.utcnow() - timedelta(days=90)
        last_deal_subq2 = db.session.query(
            Deal.customer_id,
            db.func.max(Deal.created_at).label('last_deal_at')
        ).group_by(Deal.customer_id).subquery()

        # Performans: bu 3 bagimsiz COUNT sorgusu (once ayri ayri 3
        # round-trip) tek sorguda (scalar_subquery) birlestirildi - bkz.
        # dashboard'daki (index()) ayni desen.
        list_stats = db.session.query(
            db.session.query(db.func.count(Customer.id)).filter_by(
                status='musteri_degil'
            ).scalar_subquery().label('not_customer_count'),
            db.session.query(db.func.count(Customer.id)).filter(
                Customer.status != 'musteri_degil',
                ~Customer.id.in_(_customers_with_activity_subquery())
            ).scalar_subquery().label('never_transacted_count'),
            db.session.query(db.func.count(Customer.id)).select_from(Customer).join(
                last_deal_subq2, Customer.id == last_deal_subq2.c.customer_id
            ).filter(
                Customer.status != 'musteri_degil',
                last_deal_subq2.c.last_deal_at < dormant_cutoff
            ).scalar_subquery().label('dormant_count'),
        ).one()
        not_customer_count = list_stats.not_customer_count
        never_transacted_count = list_stats.never_transacted_count
        dormant_count = list_stats.dormant_count

        takip_gerekiyor_count = _takip_gerekiyor_query().count()
        bilgi_eksik_count = Customer.query.filter(Customer.status != 'musteri_degil', Customer.bilgi_eksik.is_(True)).count()

        # Is 2 (sag panel): bu hafta eklenen + mukerrer kayit sayisi
        # (/customers/mukerrer ile AYNI _duplicate_phone_groups() - tek kaynak).
        week_start = (datetime.utcnow() - timedelta(days=datetime.utcnow().weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        this_week_count = Customer.query.filter(Customer.created_at >= week_start).count()
        duplicate_groups, suspicious_groups = _duplicate_phone_groups()
        duplicate_group_count = len(duplicate_groups)
        # Is 8: ekrandaki her satira "ayni numarada N kayit" rozeti icin -
        # customer_id -> grup boyutu haritasi (sadece bu sayfadaki musteriler
        # icin degil, TUM gruplar icin - zaten _duplicate_phone_groups()
        # tum musterileri tarıyor, ek sorgu gerekmez).
        duplicate_count_by_customer = {
            c.id: len(g['customers']) for g in duplicate_groups for c in g['customers']
        }

        # Is 3: 'Secilenleri su kullaniciya ata' dropdown'u SADECE admin
        # icin - normal kullaniciya ekstra sorgu yapilmaz.
        all_users = User.query.order_by(User.username).all() if current_user.is_admin else []

        return render_template('customers.html', customers=customers, search=search, pagination=pagination,
                                duplicate_count_by_customer=duplicate_count_by_customer,
                                not_customer_count=not_customer_count, never_transacted_count=never_transacted_count,
                                dormant_count=dormant_count, takip_gerekiyor_count=takip_gerekiyor_count,
                                this_week_count=this_week_count, duplicate_group_count=duplicate_group_count,
                                bilgi_eksik_count=bilgi_eksik_count, bilgi_eksik_filter=bilgi_eksik_filter,
                                all_users=all_users)

    def _customers_return_url():
        """Is 6: musteri listesindeki satir-ici islem formlari (sil/musteri
        degil/birlestir) sayfa/arama parametrelerini gizli alan olarak
        tasir - boylece islem sonrasi kullanici hep sayfa 1'e degil,
        islem yaptigi sayfaya geri doner."""
        page = request.form.get('page', '').strip()
        search = request.form.get('search', '').strip()
        kwargs = {}
        if page.isdigit():
            kwargs['page'] = int(page)
        if search:
            kwargs['search'] = search
        return url_for('customers', **kwargs)

    def _apply_customers_search_filter(query, search):
        """customers() ve toplu islem route'u (bulk_mark_not_customer) AYNI
        arama mantigini paylasir - 'Tumunu Sec (Filtrelenmis Tumu)' modunda
        toplu islemin GERCEKTEN ekrandaki filtreyle ayni satirlari
        kapsadigindan emin olmak icin (Is 1)."""
        if search:
            query = query.filter(
                db.or_(
                    Customer.first_name.ilike(f'%{search}%'),
                    Customer.last_name.ilike(f'%{search}%'),
                    Customer.company_name.ilike(f'%{search}%'),
                    Customer.email.ilike(f'%{search}%'),
                    Customer.tax_id.ilike(f'%{search}%'),
                    Customer.phone.ilike(f'%{search}%')
                )
            )
        return query

    @app.route('/customers/bulk/mark-not-customer', methods=['POST'])
    @login_required
    def bulk_mark_not_customer():
        """Is 1: 'Tumunu Sec' iki modu destekler - (a) sadece o an ekrandaki
        sayfa (customer_ids[] ile acik liste) veya (b) 'Filtrelenmis TUMU'
        (select_all_filtered=1 + search). (b) modunda 1716+ satir icin
        tek tek ID gondermek/Python'da donmek yerine, AYNI filtre kriteriyle
        TEK bir bulk UPDATE calistirilir - performans (zaman asimi riski
        olmadan) ve dogruluk (customers() ile ayni kaynak) birlikte saglanir."""
        select_all_filtered = request.form.get('select_all_filtered') == '1'
        search = request.form.get('search', '').strip()

        if select_all_filtered:
            query = _apply_customers_search_filter(
                Customer.query.filter(Customer.status != 'musteri_degil'), search
            )
            count = query.update({'status': 'musteri_degil'}, synchronize_session=False)
            db.session.commit()
            flash(f'{count} müşteri "Müşteri Değil" olarak işaretlendi.', 'success')
        else:
            ids = request.form.getlist('customer_ids')
            if not ids:
                flash('Hiçbir kayıt seçmediniz.', 'warning')
                return redirect(_customers_return_url())
            count = Customer.query.filter(Customer.id.in_(ids)).update(
                {'status': 'musteri_degil'}, synchronize_session=False
            )
            db.session.commit()
            flash(f'{count} müşteri "Müşteri Değil" olarak işaretlendi.', 'success')

        return redirect(_customers_return_url())

    @app.route('/customers/bulk/assign-owner', methods=['POST'])
    @login_required
    @admin_required
    def bulk_assign_owner():
        """Is 3: 'Secilenleri su kullaniciya ata' - bulk_mark_not_customer
        ile AYNI iki mod (secili ID'ler / filtrelenmis TUMU, tek UPDATE).
        SADECE admin - route seviyesinde de korunuyor (sadece sablonda
        butonu gizlemek yetmez)."""
        owner_id = request.form.get('owner_user_id', type=int)
        if not owner_id or not User.query.get(owner_id):
            flash('Geçerli bir kullanıcı seçmelisiniz.', 'danger')
            return redirect(_customers_return_url())

        select_all_filtered = request.form.get('select_all_filtered') == '1'
        search = request.form.get('search', '').strip()

        if select_all_filtered:
            query = _apply_customers_search_filter(
                Customer.query.filter(Customer.status != 'musteri_degil'), search
            )
            count = query.update({'owner_user_id': owner_id}, synchronize_session=False)
        else:
            ids = request.form.getlist('customer_ids')
            if not ids:
                flash('Hiçbir kayıt seçmediniz.', 'warning')
                return redirect(_customers_return_url())
            count = Customer.query.filter(Customer.id.in_(ids)).update(
                {'owner_user_id': owner_id}, synchronize_session=False
            )
        db.session.commit()
        owner = User.query.get(owner_id)
        flash(f'{count} müşteri "{owner.username}" kullanıcısına atandı.', 'success')
        return redirect(_customers_return_url())

    @app.route('/customers/<int:id>/mark-not-customer', methods=['POST'])
    @login_required
    def mark_not_customer(id):
        customer = Customer.query.get_or_404(id)
        customer.status = 'musteri_degil'
        db.session.commit()
        flash(f'"{customer.display_name}" "Müşteri Değil" olarak işaretlendi ve listeden gizlendi.', 'success')
        return redirect(_customers_return_url())

    @app.route('/customers/not-customer')
    @login_required
    def not_customer_list():
        items = Customer.query.filter_by(status='musteri_degil').order_by(Customer.updated_at.desc()).all()
        return render_template('customers_not_customer.html', customers=items)

    @app.route('/customers/not-customer/restore', methods=['POST'])
    @login_required
    def restore_not_customer():
        ids = request.form.getlist('customer_ids')
        if not ids:
            flash('Hiçbir kayıt seçmediniz.', 'warning')
            return redirect(url_for('not_customer_list'))
        customers = Customer.query.filter(Customer.id.in_(ids), Customer.status == 'musteri_degil').all()
        for c in customers:
            c.status = 'aktif'
        db.session.commit()
        flash(f'{len(customers)} kayıt geri alındı, tekrar normal müşteri listesinde görünecek.', 'success')
        return redirect(url_for('not_customer_list'))

    @app.route('/customers/not-customer/delete', methods=['POST'])
    @login_required
    def delete_not_customer():
        ids = request.form.getlist('customer_ids')
        if not ids:
            flash('Hiçbir kayıt seçmediniz.', 'warning')
            return redirect(url_for('not_customer_list'))

        customers = Customer.query.filter(Customer.id.in_(ids), Customer.status == 'musteri_degil').all()
        deleted = 0
        blocked = []
        for c in customers:
            has_deps = (Deal.query.filter_by(customer_id=c.id).first()
                        or Payment.query.filter_by(customer_id=c.id).first()
                        or CustomerStatement.query.filter_by(customer_id=c.id).first())
            if has_deps:
                blocked.append(c.display_name)
                continue
            db.session.delete(c)
            deleted += 1
        db.session.commit()

        msg = f'{deleted} kayıt kalıcı olarak silindi.'
        if blocked:
            msg += f' {len(blocked)} kayıt bağlı teklif/ödeme/ekstre kaydı olduğu için silinemedi: {", ".join(blocked[:5])}'
            if len(blocked) > 5:
                msg += ' ...'
        flash(msg, 'warning' if blocked else 'success')
        return redirect(url_for('not_customer_list'))

    @app.route('/customers/never-transacted')
    @login_required
    def never_transacted_customers():
        page = request.args.get('page', 1, type=int)
        query = Customer.query.filter(
            Customer.status != 'musteri_degil',
            ~Customer.id.in_(_customers_with_activity_subquery())
        ).order_by(Customer.created_at.desc())
        pagination = query.paginate(page=page, per_page=50, error_out=False)
        return render_template('customers_never_transacted.html', customers=pagination.items, pagination=pagination)

    @app.route('/customers/dormant')
    @login_required
    def dormant_customers():
        page = request.args.get('page', 1, type=int)
        cutoff = datetime.utcnow() - timedelta(days=90)

        last_deal_subq = db.session.query(
            Deal.customer_id,
            db.func.max(Deal.created_at).label('last_deal_at')
        ).group_by(Deal.customer_id).subquery()

        query = db.session.query(Customer, last_deal_subq.c.last_deal_at).join(
            last_deal_subq, Customer.id == last_deal_subq.c.customer_id
        ).filter(
            Customer.status != 'musteri_degil',
            last_deal_subq.c.last_deal_at < cutoff
        ).order_by(last_deal_subq.c.last_deal_at.asc())

        pagination = query.paginate(page=page, per_page=50, error_out=False)
        rows = [{'customer': c, 'last_deal_at': d, 'days_inactive': (datetime.utcnow() - d).days}
                for c, d in pagination.items]
        return render_template('customers_dormant.html', rows=rows, pagination=pagination)

    @app.route('/customers/takip-gerekiyor')
    @login_required
    def takip_gerekiyor_customers():
        """60 gunluk takip dongusu (bkz. _takip_gerekiyor_query) - Gunluk
        Rapor/Teklif/Odeme'den hicbirinde son TAKIP_GEREKEN_GUN gun icinde
        irtibat kaydi olmayan musteriler. Hic irtibat kaydi olmayanlar en
        basta (NULL'lar once), sonra en eski irtibat once siralanir."""
        page = request.args.get('page', 1, type=int)
        today = date.today()
        pagination = _takip_gerekiyor_query().paginate(page=page, per_page=50, error_out=False)
        rows = [{
            'customer': customer,
            'last_contact': last_contact,
            'days_since': (today - last_contact).days if last_contact else None,
        } for customer, last_contact in pagination.items]
        return render_template('customers_takip_gerekiyor.html', rows=rows, pagination=pagination,
                                takip_gereken_gun=TAKIP_GEREKEN_GUN)

    @app.route('/customers/mukerrer')
    @login_required
    def duplicate_customers():
        """Is 8: telefon numarasi normalize edilerek ayni numaraya sahip
        musteri gruplarini listeler - SADECE TESPIT, hicbir otomatik
        birlestirme yapilmaz (kullanici her grubu kendisi, modal'dan
        secerek birlestirir - bkz. merge_duplicate_customers()). Her
        kayit yaninda teklif sayisi + son irtibat tarihi TOPLU sorguyla
        (N+1 yok) gosterilir.

        PAKET B Is B6 (2026-10-14): asagiya AYRI/EK bir kaynak olarak
        isim benzerligiyle tespit edilen ciftler (name_groups) eklendi -
        telefon bazli tespitin YERINE DEGIL, YANINA. Ayni merge modal'i/
        merge_duplicate_customers() route'u kullanilir (MERGE_GROUPS JS
        dizisi iki kaynagi da ardisik indeksler ile tasir)."""
        duplicate_groups, suspicious_groups = _duplicate_phone_groups()
        name_pairs = _similar_name_pairs()
        all_ids = list({c.id for g in duplicate_groups for c in g['customers']} |
                        {p['customer1'].id for p in name_pairs} | {p['customer2'].id for p in name_pairs})

        deal_counts = dict(db.session.query(
            Deal.customer_id, db.func.count(Deal.id)
        ).filter(Deal.customer_id.in_(all_ids)).group_by(Deal.customer_id).all()) if all_ids else {}

        last_contact = _last_contact_subquery()
        last_contact_rows = db.session.query(
            Customer.id, last_contact.c.last_contact
        ).outerjoin(last_contact, Customer.id == last_contact.c.customer_id).filter(
            Customer.id.in_(all_ids)
        ).all() if all_ids else []
        last_contact_map = dict(last_contact_rows)

        def _row_for(c):
            return {'customer': c, 'deal_count': deal_counts.get(c.id, 0), 'last_contact': last_contact_map.get(c.id)}

        groups = []
        for g in duplicate_groups:
            groups.append({'phone': g['phone'], 'rows': [_row_for(c) for c in g['customers']]})

        name_groups = []
        for p in name_pairs:
            name_groups.append({
                'score': p['score'],
                'rows': [_row_for(p['customer1']), _row_for(p['customer2'])],
            })

        return render_template('customers_duplicate.html', groups=groups,
                                suspicious_groups=suspicious_groups, name_groups=name_groups)

    @app.route('/customers/mukerrer/birlestir', methods=['POST'])
    @login_required
    def merge_duplicate_customers():
        """Is 8: kullanicinin MODAL'DAN sectigi TEK bir grubu birlestirir -
        main_customer_id (kalacak) + duplicate_ids[] (silinecekler, ana
        kayda tasinacak). TOPLU OTOMATIK BIRLESTIRME YOK - bu route her
        cagrida SADECE kullanicinin o an sectigi grubu isler. Tek
        transaction: _merge_customers() icindeki herhangi bir adim hata
        verirse TUM degisiklikler geri alinir."""
        main_id = request.form.get('main_customer_id', type=int)
        duplicate_ids = [int(x) for x in request.form.getlist('duplicate_ids') if x]
        if not main_id or not duplicate_ids:
            flash('Birleştirme için ana müşteri ve en az bir tekrar eden kayıt seçilmelidir.', 'danger')
            return redirect(url_for('duplicate_customers'))

        try:
            merged_names = _merge_customers(main_id, duplicate_ids, current_user)
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('Birleştirme sırasında bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(url_for('duplicate_customers'))

        flash(f'{len(merged_names)} kayıt birleştirildi: {", ".join(merged_names)}', 'success')
        return redirect(url_for('duplicate_customers'))

    @app.route('/hizli-iletisim')
    @login_required
    def hizli_iletisim():
        """Is 2: Sehir bazli hizli iletisim - kullanicinin (admin icin
        TUMUNUN) 60+ gun sessiz musterilerini Yakin Bolge (Konya+Aksaray,
        ilceler dahil - tek grup) ve Diger Iller (il bazinda ayri gruplu)
        olarak gosterir. Telefonu olmayan musteriler WhatsApp gonderilemedigi
        icin listelenmez. Sehri cikarilamayan musteriler (adres/isimde il adi
        gecmeyen) hicbir gruba girmez - bu CRM'de musterilerin buyuk kismi
        boyle (bkz. extract_customer_city docstring)."""
        rows = _takip_gerekiyor_query().all()
        today = date.today()
        near_region = []
        other_cities = {}
        for customer, last_contact in rows:
            if not customer.phone:
                continue
            city = extract_customer_city(customer)
            item = {
                'customer': customer,
                'last_contact': last_contact,
                'days_since': (today - last_contact).days if last_contact else None,
            }
            if city in ('Konya', 'Aksaray'):
                near_region.append(item)
            elif city:
                other_cities.setdefault(city, []).append(item)
        other_cities_sorted = sorted(other_cities.items(), key=lambda kv: kv[0])
        # Is 8: "ayni numarada N kayit" rozeti icin.
        duplicate_groups, _ = _duplicate_phone_groups()
        duplicate_count_by_customer = {
            c.id: len(g['customers']) for g in duplicate_groups for c in g['customers']
        }
        return render_template('hizli_iletisim.html', near_region=near_region,
                                other_cities=other_cities_sorted,
                                takip_gereken_gun=TAKIP_GEREKEN_GUN,
                                duplicate_count_by_customer=duplicate_count_by_customer)

    _DEAL_HATIRLATMA_KAYNAK = ('deal_pesinat', 'deal_bakiye', 'deal_odeme')

    def _sync_payment_reminders_for_today(customer_ids=None, deal_ids=None, kaydet=True):
        """2026-10-27 (Odeme paketi) - SIPARIS BASINA TEK HATIRLATMA.

        Eskiden pesinat ve bakiye icin IKI ayri hatirlatma acilir, bakiye
        satirina pesinat da dahil yazildigi icin ayni para iki kez sayilirdi;
        siparise donmemis tekliflerde de hatirlatma acilirdi (MEVLANA) ve
        faturaya bagli odemeler hic gorulmezdi (BEREKET).

        Simdi her siparis icin Deal.odeme_plani() tek kaynak:
          - vadesi gelen (vadesi gecmis taksitler - odenen) > 0 ise siparisin
            TEK bir acik hatirlatmasi olur; tutari ve vadesi her senkronda
            guncellenir. Ayni siparisin fazladan acik satirlari 'birlesti'
            olur (silinmez). Soz verilmis satir varsa o ana satir kalir.
          - vadesi gelen 0 ise acik satirlar 'odendi' olarak kapanir. Odeme
            silinirse bir sonraki senkronda yeni satir ('deal_odeme') acilir.
          - siparis olmayan (kazanilan disi) tekliflerin acik satirlari
            'askida' olur - listede gorunmez, siparise donerse geri acilir.
        'manuel' hatirlatmalara DOKUNULMAZ. Payment tablosuna YAZILMAZ.
        kaydet=False: hicbir sey yazmadan sadece ne olacagini sayar (dry-run).
        Donus: {'acilan', 'guncellenen', 'kapanan', 'birlesen', 'askiya'}.

        2026-12-17 (Paket 53): teslim proformasi kesilmis (faturasiz) sipariste
        odeme takibi PROFORMA hatirlatmalarindan yapilir ('proforma', source_id =
        proforma/sevkiyat id): siparisin 'deal_odeme' satiri acilmaz, acik olanlar
        'birlesti' olur. Proforma satirinin tutari/vadesi Tahsilat Listesi'nin
        hesabindan (acik_kalem) guncellenir; kalan bitince 'odendi' kapanir, odeme
        silinip borc geri gelirse yeniden acilir. Proforma hic kesilmemisse bu
        bolum hicbir sey yapmaz."""
        today = date.today()
        simdi = datetime.utcnow()
        sayac = {'acilan': 0, 'guncellenen': 0, 'kapanan': 0, 'birlesen': 0, 'askiya': 0}
        detay = []  # (islem, deal_id, customer_id, tutar) - dry-run raporu icin

        rq = PaymentReminder.query.filter(
            PaymentReminder.source_type.in_(_DEAL_HATIRLATMA_KAYNAK),
            PaymentReminder.status.notin_(('odendi', 'birlesti')),
        )
        if customer_ids is not None:
            rq = rq.filter(PaymentReminder.customer_id.in_(customer_ids))
        if deal_ids is not None:
            rq = rq.filter(PaymentReminder.source_id.in_(deal_ids))
        acik = {}
        for r in rq.all():
            acik.setdefault(r.source_id, []).append(r)

        vadeli = db.and_(Deal.stage == 'kazanilan',
                         db.or_(Deal.pesinat_tarihi <= today, Deal.bakiye_tarihi <= today))
        dq = Deal.query.filter(db.or_(Deal.id.in_(list(acik.keys()) or [0]), vadeli))
        if customer_ids is not None:
            dq = dq.filter(Deal.customer_id.in_(customer_ids))
        if deal_ids is not None:
            dq = dq.filter(Deal.id.in_(deal_ids))
        deals = dq.options(selectinload(Deal.payments),
                           selectinload(Deal.invoices).selectinload(Invoice.payments)).all()
        bulunan = {d.id for d in deals}
        # 2026-12-17 (Paket 53): proformasi olan faturasiz siparisler (tek sorgu)
        from app.proforma import proformali_deal_subq
        _prf_deal_ids = set()
        if deals:
            _prf_deal_ids = {did for (did,) in proformali_deal_subq().filter(
                Production.deal_id.in_([d.id for d in deals])).distinct().all()}
            _prf_deal_ids -= {d.id for d in deals if any(i.type == 'fatura' for i in d.invoices)}

        oncelik = {'soz_verildi': 0, 'hatirlatildi': 1, 'bekliyor': 2, 'askida': 3}
        for d in deals:
            mevcut = acik.get(d.id, [])
            if d.stage != 'kazanilan':
                for r in mevcut:
                    if r.status != 'askida':
                        sayac['askiya'] += 1
                        detay.append(('askiya', d.id, d.customer_id, r.amount))
                        if kaydet:
                            r.status = 'askida'
                continue
            if d.id in _prf_deal_ids:
                for r in mevcut:
                    sayac['birlesen'] += 1
                    detay.append(('birlesen', d.id, d.customer_id, r.amount))
                    if kaydet:
                        r.status = 'birlesti'
                        r.resolved_at = simdi
                continue
            plan = d.odeme_plani(today)
            vg = round(plan['vadesi_gelen'], 2)
            if vg <= 0.01:
                for r in mevcut:
                    sayac['kapanan'] += 1
                    detay.append(('kapanan', d.id, d.customer_id, r.amount))
                    if kaydet:
                        r.status = 'odendi'
                        r.resolved_at = simdi
                continue
            if not mevcut:
                sayac['acilan'] += 1
                detay.append(('acilan', d.id, d.customer_id, vg))
                if kaydet:
                    db.session.add(PaymentReminder(
                        customer_id=d.customer_id, source_type='deal_odeme', source_id=d.id,
                        amount=vg, due_date=plan['en_eski_vade'] or today))
                continue
            mevcut.sort(key=lambda r: (oncelik.get(r.status, 2), r.created_at or simdi, r.id))
            ana = mevcut[0]
            for r in mevcut[1:]:
                sayac['birlesen'] += 1
                detay.append(('birlesen', d.id, d.customer_id, r.amount))
                if kaydet:
                    r.status = 'birlesti'
                    r.resolved_at = simdi
            vade = plan['en_eski_vade'] or ana.due_date
            if ana.status == 'askida' or abs((ana.amount or 0) - vg) > 0.009 or ana.due_date != vade:
                sayac['guncellenen'] += 1
                detay.append(('guncellenen', d.id, d.customer_id, f'{ana.amount} -> {vg}'))
                if kaydet:
                    if ana.status == 'askida':
                        ana.status = 'bekliyor'
                    ana.amount = vg
                    ana.due_date = vade

        # Kaynak teklifi silinmis acik satirlar (sadece tam senkronda).
        if customer_ids is None and deal_ids is None:
            for sid, liste in acik.items():
                if sid not in bulunan:
                    for r in liste:
                        if r.status != 'askida':
                            sayac['askiya'] += 1
                            detay.append(('askiya', sid, r.customer_id, r.amount))
                            if kaydet:
                                r.status = 'askida'

        # 2026-12-17 (Paket 53): teslim proformasi hatirlatmalari
        prq = PaymentReminder.query.filter(PaymentReminder.source_type == 'proforma')
        if customer_ids is not None:
            prq = prq.filter(PaymentReminder.customer_id.in_(customer_ids))
        prf_satirlar = prq.all()
        if prf_satirlar and deal_ids is not None:
            _sh_deal = dict(db.session.query(Shipment.id, Production.deal_id).join(
                Production, Shipment.production_id == Production.id).filter(
                Shipment.id.in_({r.source_id for r in prf_satirlar})).all())
            prf_satirlar = [r for r in prf_satirlar if _sh_deal.get(r.source_id) in set(deal_ids)]
        if prf_satirlar:
            from app.acik_kalem import hesapla as _acik_kalem_hesapla
            _hesap = _acik_kalem_hesapla({r.customer_id for r in prf_satirlar}, bugun=today)
            _kmap = {k['belge_id']: k for _s in _hesap.values() for k in _s['tum_kalemler'] if k['tur'] == 'proforma'}
            _var = {sid for (sid,) in db.session.query(Shipment.id).filter(
                Shipment.id.in_({r.source_id for r in prf_satirlar})).all()}
            _grup = {}
            for r in prf_satirlar:
                _grup.setdefault(r.source_id, []).append(r)
            for sid, liste in _grup.items():
                acik_r = [r for r in liste if r.status not in ('odendi', 'birlesti')]
                k = _kmap.get(sid)
                if k is None:
                    # proforma silinmis -> askida; siparise fatura kesilmis -> takip faturadan (birlesti)
                    yeni = 'birlesti' if sid in _var else 'askida'
                    for r in acik_r:
                        if r.status == yeni:
                            continue
                        sayac['birlesen' if yeni == 'birlesti' else 'askiya'] += 1
                        detay.append(('birlesen' if yeni == 'birlesti' else 'askiya', sid, r.customer_id, r.amount))
                        if kaydet:
                            r.status = yeni
                            if yeni == 'birlesti':
                                r.resolved_at = simdi
                    continue
                kalan = round(float(k['kalan']), 2)
                vade = k['vade'] or today
                if kalan <= 0.01:
                    for r in acik_r:
                        sayac['kapanan'] += 1
                        detay.append(('kapanan', sid, r.customer_id, r.amount))
                        if kaydet:
                            r.status = 'odendi'
                            r.resolved_at = simdi
                    continue
                if not acik_r:
                    # daha once kalan bittigi icin kapanmisti, odeme silindi/degisti -> yeniden ac
                    if any(r.status == 'odendi' for r in liste):
                        sayac['acilan'] += 1
                        detay.append(('acilan', sid, liste[0].customer_id, kalan))
                        if kaydet:
                            db.session.add(PaymentReminder(customer_id=liste[0].customer_id, source_type='proforma',
                                                           source_id=sid, amount=kalan, due_date=vade))
                    continue
                acik_r.sort(key=lambda r: (oncelik.get(r.status, 2), r.created_at or simdi, r.id))
                ana = acik_r[0]
                for r in acik_r[1:]:
                    sayac['birlesen'] += 1
                    detay.append(('birlesen', sid, r.customer_id, r.amount))
                    if kaydet:
                        r.status = 'birlesti'
                        r.resolved_at = simdi
                if ana.status == 'askida' or abs((ana.amount or 0) - kalan) > 0.009 or ana.due_date != vade:
                    sayac['guncellenen'] += 1
                    detay.append(('guncellenen', sid, ana.customer_id, f'{ana.amount} -> {kalan}'))
                    if kaydet:
                        if ana.status == 'askida':
                            ana.status = 'bekliyor'
                        ana.amount = kalan
                        ana.due_date = vade

        if kaydet and any(sayac.values()):
            db.session.commit()
        return dict(sayac, detay=detay)

    # 2026-10-27: dry-run / bakim betikleri icin disaridan erisim
    # (ornek: app.odeme_senkron(kaydet=False) - hicbir sey yazmaz).
    app.odeme_senkron = _sync_payment_reminders_for_today

    def _auto_close_paid_reminders(customer_ids=None):
        """Eski ad korunur (cagiranlar bozulmasin) - artik tek senkron
        fonksiyonuna yonlendirir (bkz. _sync_payment_reminders_for_today)."""
        return _sync_payment_reminders_for_today(customer_ids=customer_ids)

    def _hatirlatma_odeme_bilgisi(reminders):
        """Takip Modu icin: siparis kaynakli her hatirlatmanin canli odeme
        plani (toplam/odenen/taksitler). {reminder_id: {'deal', 'plan'}}."""
        deal_ids = {r.source_id for r in reminders if r.source_type in _DEAL_HATIRLATMA_KAYNAK and r.source_id}
        if not deal_ids:
            return {}
        deals = {d.id: d for d in Deal.query.filter(Deal.id.in_(deal_ids)).options(
            selectinload(Deal.payments), selectinload(Deal.invoices).selectinload(Invoice.payments)).all()}
        bugun = date.today()
        planlar = {did: d.odeme_plani(bugun) for did, d in deals.items()}
        return {r.id: {'deal': deals[r.source_id], 'plan': planlar[r.source_id]}
                for r in reminders if r.source_id in deals and r.source_type in _DEAL_HATIRLATMA_KAYNAK}

    def _hatirlatma_proforma_bilgisi(reminders):
        """2026-12-17 (Paket 53): Takip Modu icin proforma hatirlatmalarinin belge
        bilgisi. {reminder_id: {'no', 'shipment_id', 'deal'}} - SADECE OKUR."""
        sids = {r.source_id for r in reminders if r.source_type == 'proforma' and r.source_id}
        if not sids:
            return {}
        shs = {s.id: s for s in Shipment.query.options(
            joinedload(Shipment.production).joinedload(Production.deal)).filter(Shipment.id.in_(sids)).all()}
        return {r.id: {'no': f'PRF-{r.source_id:05d}', 'shipment_id': r.source_id, 'deal': shs[r.source_id].production.deal}
                for r in reminders if r.source_type == 'proforma' and r.source_id in shs}

    def _baglanmamis_odemeler(customer_ids):
        """Siparise de, siparisi olan bir faturaya da bagli OLMAYAN 'odendi'
        odemeler (genel tahsilat) - Takip Modu'nda 'bu siparise bagla'
        onerisi icin. Son 180 gun. {customer_id: [Payment]}."""
        if not customer_ids:
            return {}
        sinir = date.today() - timedelta(days=180)
        rows = Payment.query.outerjoin(Invoice, Payment.invoice_id == Invoice.id).filter(
            Payment.customer_id.in_(customer_ids), Payment.status == 'odendi',
            Payment.deal_id.is_(None), Invoice.deal_id.is_(None), Payment.payment_date >= sinir,
        ).order_by(Payment.payment_date.desc()).all()
        sonuc = {}
        for p in rows:
            sonuc.setdefault(p.customer_id, []).append(p)
        return sonuc

    def _takip_modu_kartlari(today, show_all):
        """2026-12-01 (Paket 47): takip_modu() icindeki kart listesi (siralama kurallari
        1-10, bkz. CLAUDE.md 'Takip Modu kurallari') AYNEN buraya tasindi - hicbir kural
        degismedi; gunluk gorusme formu PDF'i de AYNI listeyi kullanir (ikinci bir
        hesaplama yolu yok). Doner: (cards, customers, reminder_by_customer)."""
        base_q = Customer.query.filter(
            Customer.status != 'musteri_degil',
            # 2026-10-07 (Is 2): bilgi_eksik=True + telefonsuz musteri
            # aranamaz, kart listesinde gorunmez (telefon girilince gorunur).
            db.not_(db.and_(Customer.bilgi_eksik.is_(True), db.or_(Customer.phone.is_(None), Customer.phone == '')))
        )
        if not show_all:
            base_q = base_q.filter(Customer.owner_user_id == current_user.id)
        customers = base_q.all()

        skipped_today = set(cid for (cid,) in db.session.query(TakipModuAtla.customer_id).filter(
            TakipModuAtla.user_id == current_user.id, TakipModuAtla.skip_date == today
        ).all())
        if skipped_today:
            customers = [c for c in customers if c.id not in skipped_today]
        customer_ids = [c.id for c in customers]

        if not customer_ids:
            return [], customers, {}

        # TOPLU sorgular (N+1 yok) - Deal varligi/kazanilan var mi/son siparis.
        deal_rows = db.session.query(
            Deal.customer_id, Deal.stage, Deal.deal_date, Deal.created_at
        ).filter(Deal.customer_id.in_(customer_ids)).all()
        has_deal = set()
        has_won = set()
        last_order_date = {}
        for cid, stage, deal_date, created_at in deal_rows:
            has_deal.add(cid)
            if stage == 'kazanilan':
                has_won.add(cid)
                d = deal_date or (created_at.date() if created_at else None)
                if d and (cid not in last_order_date or d > last_order_date[cid]):
                    last_order_date[cid] = d

        last_contact_sub = _last_contact_subquery()
        last_contact_map = dict(db.session.query(Customer.id, last_contact_sub.c.last_contact).outerjoin(
            last_contact_sub, Customer.id == last_contact_sub.c.customer_id
        ).filter(Customer.id.in_(customer_ids)).all())

        tekrar_ara_rows = db.session.query(DailyReport.customer_id, db.func.max(DailyReport.tekrar_ara_tarihi)).filter(
            DailyReport.customer_id.in_(customer_ids), DailyReport.tekrar_ara_tarihi.isnot(None)
        ).group_by(DailyReport.customer_id).all()
        tekrar_ara_map = dict(tekrar_ara_rows)

        reminders = PaymentReminder.query.filter(
            PaymentReminder.customer_id.in_(customer_ids), PaymentReminder.status.notin_(HATIRLATMA_KAPALI)
        ).all()
        reminder_by_customer = {}
        for r in reminders:
            is_due = (r.status == 'soz_verildi' and r.promised_date and r.promised_date <= today) or \
                     (r.status != 'soz_verildi' and r.due_date <= today)
            if is_due:
                reminder_by_customer.setdefault(r.customer_id, []).append(r)

        cards = []
        for c in customers:
            days_silent = (today - last_contact_map[c.id]).days if last_contact_map.get(c.id) else None
            tekrar_ara = tekrar_ara_map.get(c.id)
            payment_due = reminder_by_customer.get(c.id)

            if payment_due:
                priority, priority_label = 0, 'Ödeme Günü'
            elif tekrar_ara and tekrar_ara <= today:
                priority, priority_label = 1, 'Tekrar Ara'
            elif tekrar_ara and tekrar_ara > today:
                # Kural 8: gelecek tarihli tekrar_ara_tarihi - o tarih
                # gelene kadar 3/4/5. gruplarda HIC gosterilmez.
                continue
            elif c.id in has_won:
                if days_silent is not None and days_silent < TAKIP_SIPARIS_VERMIS_GUN:
                    continue  # kural 7: yakin zamanda gorusulmus - girmez
                priority, priority_label = 2, (f'{days_silent} gün sessiz' if days_silent is not None else 'Sessiz')
            elif c.id in has_deal:
                if days_silent is not None and days_silent < TAKIP_TEKLIF_ALMIS_GUN:
                    continue
                priority, priority_label = 3, 'Teklif aldı, sipariş yok'
            else:
                if days_silent is not None:
                    # Hic deal'i olmayan ama en az bir kere gercek irtibati
                    # OLMUS musteri - 'hic islem yok' grubuna girmez (kural
                    # 7: yakin zamanda girilen not gibi durumlar dahil).
                    continue
                priority, priority_label = 4, 'Hiç işlem yok'

            city = extract_customer_city(c)
            if priority in (2, 3):
                # Kural 6: ayni grup icinde days_silent AZALAN (en uzun
                # sessiz en ustte). days_silent None (teorik - deal'i olan
                # musteride normalde olusmaz) 'sonsuz sessizlik' sayilir,
                # en basa gelir.
                tie = -(days_silent if days_silent is not None else 10**9)
            elif priority == 4:
                # Kural 5: 'hic islem yok' grubu EN SONDA, en eskiden
                # yeniye (musteri kayit tarihine gore).
                tie = c.created_at.timestamp() if c.created_at else 0.0
            else:
                tie = days_silent or 0  # 0/1. gruplarda mevcut davranis korunur

            cards.append({
                'customer': c, 'priority': priority, 'priority_label': priority_label,
                'days_silent': days_silent, 'last_order_date': last_order_date.get(c.id),
                'city': city, 'payment_reminders': payment_due or [],
                'sort_key': (priority, -(payment_due[0].amount if payment_due else 0), tie),
            })

        cards.sort(key=lambda x: x['sort_key'])
        return cards, customers, reminder_by_customer

    @app.route('/takip-modu')
    @login_required
    def takip_modu():
        """Is 1: gunluk 40 iletisim hedefli musteri takip sayfasi. Siralama
        (a->e): odeme gunu gelmis/gecmis > tekrar-ara bugun > 60+ gun
        sessiz (siparisi olan) > teklif almis-siparis vermemis > hic
        islemi olmayan. Sadece current_user'in musterileri (owner_user_id) -
        admin icin ?tumu=1 ile tum musteriler.

        2026-10-06 mantik duzeltmesi (bulgu A/B/C/E): 3/4/5. gruplar artik
        gun esigi VE gelecek tarihli tekrar_ara_tarihi'ne gore filtrelenir
        (bkz. asagidaki for dongusu); ayni grup icinde days_silent AZALAN
        (en uzun sessiz en ustte) siralanir; o gun 'Atla' denen musteriler
        (TakipModuAtla) listeye hic girmez."""
        _sync_payment_reminders_for_today()
        today = date.today()
        show_all = current_user.is_admin and request.args.get('tumu') == '1'

        cards, customers, reminder_by_customer = _takip_modu_kartlari(today, show_all)
        if not customers:
            outreach_count = DailyOutreachCount.query.filter_by(user_id=current_user.id, report_date=today).first()
            # 2026-12-01 (Paket 47): today eklendi - sablondaki 'Odeme Alindi' penceresi
            # today.strftime kullaniyor; musterisi olmayan kullanicida sayfa 500 veriyordu.
            return render_template('takip_modu.html', cards=[], today_payments=[], today_payment_total=0,
                                    outreach_count=outreach_count.count if outreach_count else 0,
                                    outreach_goal=GUNLUK_HEDEF_ILETISIM, show_all=show_all, today=today)

        today_payments = [r for cid_list in reminder_by_customer.values() for r in cid_list]
        # 2026-10-27 (Odeme paketi): siparis satirlarinin canli plani +
        # musterinin siparise baglanmamis odemeleri ('bu siparise bagla').
        odeme_bilgi = _hatirlatma_odeme_bilgisi(today_payments)
        proforma_bilgi = _hatirlatma_proforma_bilgisi(today_payments)  # 2026-12-17 (Paket 53)
        baglanmamis = _baglanmamis_odemeler(list(reminder_by_customer.keys()))
        today_payment_total = sum(r.amount for r in today_payments)

        outreach_count = DailyOutreachCount.query.filter_by(user_id=current_user.id, report_date=today).first()
        all_users = User.query.order_by(User.username).all()

        return render_template('takip_modu.html', cards=cards,
                                today_payments=[(r.customer_id, r) for r in today_payments],
                                today_payment_total=today_payment_total,
                                outreach_count=outreach_count.count if outreach_count else 0,
                                outreach_goal=GUNLUK_HEDEF_ILETISIM, show_all=show_all,
                                customers_by_id={c.id: c for c in customers}, all_users=all_users,
                                today=today, odeme_bilgi=odeme_bilgi, baglanmamis=baglanmamis,
                                proforma_bilgi=proforma_bilgi)

    def _gorusme_formu_satiri(kart, today):
        """Takip Modu kartindan form satiri: firma, yetkili, telefon, aranma nedeni."""
        c = kart['customer']
        yetkili = ' '.join(filter(None, [c.first_name, c.last_name])) if c.company_name else None
        firma = c.company_name or c.display_name
        oncelik = kart['priority']
        if oncelik == 0:
            toplam = sum(r.amount or 0 for r in kart['payment_reminders'])
            neden = f"Ödeme günü · {format_price_tr(toplam).replace('₺', ' TL')}"
        elif oncelik == 1:
            neden = 'Tekrar ara'
        elif oncelik == 2:
            neden = kart['priority_label']
            if kart.get('last_order_date'):
                neden += f" · son sipariş {kart['last_order_date'].strftime('%d.%m.%Y')}"
        elif oncelik == 3:
            neden = 'Teklif aldı, sipariş yok' + (f" · {kart['days_silent']} gün" if kart.get('days_silent') is not None else '')
        else:
            neden = 'Hiç işlem yok' + (f" · kayıt {c.created_at.strftime('%d.%m.%Y')}" if c.created_at else '')
        return {'firma': firma, 'yetkili': yetkili, 'telefon': c.phone, 'neden': neden}

    @app.route('/gunluk-gorusme-formu')
    @login_required
    def gunluk_gorusme_formu():
        """2026-12-01 (Paket 47): A4 yatay gunluk gorusme formu (PDF, tarayicida acilir,
        yazdirilir). Varsayilan: Takip Modu'ndaki ilk 20 musteri (AYNI liste ve sira,
        _takip_modu_kartlari) basili gelir; ?bos=1 bos form. ?tumu=1 sadece yonetici icin
        (Takip Modu'ndaki 'Tumu' gibi)."""
        today = date.today()
        hazirlayan = current_user.full_name or current_user.username
        satirlar = []
        if request.args.get('bos') != '1':
            _sync_payment_reminders_for_today()
            show_all = current_user.is_admin and request.args.get('tumu') == '1'
            cards, _, _ = _takip_modu_kartlari(today, show_all)
            satirlar = [_gorusme_formu_satiri(k, today) for k in cards[:20]]
        pdf = generate_gorusme_formu_pdf(satirlar, today, hazirlayan)
        return send_file(pdf, mimetype='application/pdf', as_attachment=False,
                         download_name=f'gorusme_formu_{today.strftime("%Y%m%d")}.pdf')

    @app.route('/bos-not-kagidi')
    @login_required
    def bos_not_kagidi():
        """2026-12-25 (Paket 59): bos gunluk gorusme notlari kagidi (A4 dikey PDF,
        tarayicida acilir, yazdirilir). Varsayilan 8 bolme; ?bolme=6 / 10 da acilir.
        Veritabanina hicbir sey yazmaz (Takip Modu senkronu da calismaz)."""
        try:
            bolme = int(request.args.get('bolme', 8))
        except (TypeError, ValueError):
            bolme = 8
        pdf = generate_bos_not_kagidi_pdf(bolme)
        return send_file(pdf, mimetype='application/pdf', as_attachment=False,
                         download_name='bos_gorusme_notlari.pdf')

    _TEKRAR_ARA_GUN = {'3gun': 3, '1hafta': 7, '1ay': 30}

    @app.route('/takip-modu/not-ekle', methods=['POST'])
    @login_required
    def takip_modu_not_ekle():
        """Is 1 - 'Arandi + not': MEVCUT DailyReport tablosuna yazar (kopya
        mantik yok). Hizli secenekler + serbest metin birlesik notes'a
        yazilir. 'Ulasilamadi' secilirse status='ulasilamadi' - sayaç
        ARTMAZ, 60 gunluk sayaç sifirlanmaz (_last_contact_subquery zaten
        bu status'u haric tutuyor), ama 3 gun sonra tekrar siraya gelsin
        diye tekrar_ara_tarihi=bugun+3 otomatik set edilir."""
        customer_id = request.form.get('customer_id', type=int)
        customer = Customer.query.get_or_404(customer_id)
        hizli_secenekler = request.form.getlist('hizli_secenek')
        serbest_not = request.form.get('not_metni', '').strip()
        tekrar_ara = request.form.get('tekrar_ara', '')

        if not hizli_secenekler and not serbest_not:
            flash('Not seçilmeden veya yazılmadan kaydedilemez.', 'danger')
            return redirect(url_for('takip_modu'))

        is_ulasilamadi = 'Ulaşılamadı' in hizli_secenekler
        notes_parts = hizli_secenekler + ([serbest_not] if serbest_not else [])
        notes = ' | '.join(notes_parts)

        if is_ulasilamadi:
            tekrar_ara_tarihi = date.today() + timedelta(days=3)
            status = 'ulasilamadi'
        else:
            tekrar_ara_tarihi = date.today() + timedelta(days=_TEKRAR_ARA_GUN[tekrar_ara]) if tekrar_ara in _TEKRAR_ARA_GUN else None
            status = 'tamamlandi'

        report = DailyReport(
            report_date=date.today(), customer_name=customer.display_name, phone=customer.phone,
            notes=notes, status=status, user_id=current_user.id, customer_id=customer.id,
            tekrar_ara_tarihi=tekrar_ara_tarihi
        )
        db.session.add(report)

        if not is_ulasilamadi:
            _increment_daily_outreach(current_user.id)

        reminder_id = request.form.get('payment_reminder_id', type=int)
        if reminder_id and not is_ulasilamadi:
            reminder = PaymentReminder.query.get(reminder_id)
            if reminder and reminder.customer_id == customer.id and reminder.status != 'odendi':
                reminder.status = 'hatirlatildi'

        db.session.commit()
        flash(f'{customer.display_name} için not kaydedildi.', 'success')
        return redirect(url_for('takip_modu'))

    @app.route('/takip-modu/sonra-ara', methods=['POST'])
    @login_required
    def takip_modu_sonra_ara():
        """Is 1 - 'Sonra ara': SAYACA ISLEMEZ (gunluk 40 VE 60 gunluk
        sayaç ikisi de etkilenmez) - DailyReport.status='sonra_ara' ile
        (_last_contact_subquery tarafindan HARIC tutulur) sadece
        tekrar_ara_tarihi=bugun+30 kaydedilir, musteri o tarihte tekrar
        normal siraya girer."""
        customer_id = request.form.get('customer_id', type=int)
        customer = Customer.query.get_or_404(customer_id)
        report = DailyReport(
            report_date=date.today(), customer_name=customer.display_name, phone=customer.phone,
            notes='Sonra ara (30 gün)', status='sonra_ara', user_id=current_user.id,
            customer_id=customer.id, tekrar_ara_tarihi=date.today() + timedelta(days=30)
        )
        db.session.add(report)
        db.session.commit()
        return redirect(url_for('takip_modu'))

    @app.route('/takip-modu/atla', methods=['POST'])
    @login_required
    def takip_modu_atla():
        """Is 1 (bulgu E duzeltmesi, 2026-10-06): 'Atla' artik KALICI -
        bugun icin current_user+customer kombinasyonu TakipModuAtla'ya
        yazilir (DailyReport YAZILMAZ, 40/gunluk ve 60/30 gunluk sayaçlar
        ETKILENMEZ). Sayfa yenilense/kapatilip acilsa da musteri bugun
        icin listede tekrar gorunmez; ertesi gun otomatik geri gelir.
        JS tarafinda mevcut showNext() (client-side siradaki karti
        gosterme) davranisi degismez - bu route arka planda fetch ile
        cagrilir, hata olursa JS sessizce mevcut davranisa duser."""
        customer_id = request.form.get('customer_id', type=int)
        customer = Customer.query.get_or_404(customer_id)
        today = date.today()
        existing = TakipModuAtla.query.filter_by(
            user_id=current_user.id, customer_id=customer.id, skip_date=today
        ).first()
        if not existing:
            db.session.add(TakipModuAtla(user_id=current_user.id, customer_id=customer.id, skip_date=today))
            db.session.commit()
        return jsonify({'ok': True})

    @app.route('/takip-modu/devret', methods=['POST'])
    @login_required
    def takip_modu_devret():
        """Is 1 - 'Devret': tek musteri icin MEVCUT bulk_assign_owner ile
        AYNI mantik (owner_user_id degistirme) - kopya yazmamak icin
        dogrudan customer.owner_user_id atanir (bulk route select_all/
        customer_ids[] formu bekledigi icin burada tek-satir esdegeri)."""
        customer_id = request.form.get('customer_id', type=int)
        new_owner_id = request.form.get('owner_user_id', type=int)
        customer = Customer.query.get_or_404(customer_id)
        owner = User.query.get(new_owner_id) if new_owner_id else None
        if not owner:
            flash('Geçerli bir kullanıcı seçmelisiniz.', 'danger')
            return redirect(url_for('takip_modu'))
        customer.owner_user_id = owner.id
        db.session.commit()
        flash(f'{customer.display_name}, {owner.username} kullanıcısına devredildi.', 'success')
        return redirect(url_for('takip_modu'))

    @app.route('/takip-modu/odeme-iste', methods=['POST'])
    @login_required
    def takip_modu_odeme_iste():
        """Is 1.6 ELLE odeme hatirlatma - musteri detayi/fatura detayi/
        Takip Modu'nun hepsi BU route'u kullanir (tek kaynak)."""
        customer_id = request.form.get('customer_id', type=int)
        customer = Customer.query.get_or_404(customer_id)
        amount = request.form.get('amount', type=float)
        due_date_raw = request.form.get('due_date', '')
        if not amount or amount <= 0 or not due_date_raw:
            flash('Tutar ve tarih gereklidir.', 'danger')
            return redirect(request.referrer or url_for('takip_modu'))
        db.session.add(PaymentReminder(
            customer_id=customer.id, source_type='manuel', source_id=None,
            amount=amount, due_date=datetime.strptime(due_date_raw, '%Y-%m-%d').date(),
            notes=request.form.get('notes', '').strip() or None, created_by_user_id=current_user.id
        ))
        db.session.commit()
        flash(f'{customer.display_name} için ödeme hatırlatması oluşturuldu.', 'success')
        return redirect(request.referrer or url_for('takip_modu'))

    @app.route('/takip-modu/soz-verdi', methods=['POST'])
    @login_required
    def takip_modu_soz_verdi():
        """Is 1.6 - 'Odeme sozu verdi': hatirlatma KAPANMAZ, sadece yeni
        tarihe (promised_date) tasinir, o gun tekrar en uste gelir."""
        reminder_id = request.form.get('payment_reminder_id', type=int)
        new_date_raw = request.form.get('promised_date', '')
        reminder = PaymentReminder.query.get_or_404(reminder_id)
        if not new_date_raw:
            flash('Yeni tarih gereklidir.', 'danger')
            return redirect(url_for('takip_modu'))
        reminder.status = 'soz_verildi'
        reminder.promised_date = datetime.strptime(new_date_raw, '%Y-%m-%d').date()
        db.session.commit()
        flash('Ödeme sözü kaydedildi.', 'success')
        return redirect(url_for('takip_modu'))

    @app.route('/gecmis-kayit-duzeltme')
    @login_required
    def gecmis_kayit_duzeltme():
        """Is 2: program tam kullanilmadan once acik kalmis eski teklif
        (stage='teklif') ve eski uretimler (status in uretimde/hazir,
        her biri zaten stage='kazanilan' bir Deal'e bagli - 'teklif'
        kumesiyle CAKISMAZ) kart olarak, EN ESKIDEN YENIYE listelenir.
        Zaten bir karar verilmis (HistoricalClosureLog, GERI ALINMAMIS)
        olanlar listeye hic girmez."""
        closed_deal_ids = db.session.query(HistoricalClosureLog.deal_id).filter(
            HistoricalClosureLog.reverted_at.is_(None)
        )
        today = datetime.now().date()

        old_deals = Deal.query.options(joinedload(Deal.customer)).filter(
            Deal.stage == 'teklif', ~Deal.id.in_(closed_deal_ids)
        ).order_by(Deal.created_at.asc()).all()
        old_productions = Production.query.options(
            joinedload(Production.deal).joinedload(Deal.customer)
        ).filter(
            Production.status.in_(['uretimde', 'hazir']), ~Production.deal_id.in_(closed_deal_ids)
        ).order_by(Production.created_at.asc()).all()

        cards = []
        for d in old_deals:
            cards.append({
                'deal': d, 'production': None, 'durum_label': 'Teklif',
                'gun': (today - d.created_at.date()).days
            })
        for p in old_productions:
            cards.append({
                'deal': p.deal, 'production': p, 'durum_label': p.stage_label,
                'gun': (today - p.created_at.date()).days
            })
        cards.sort(key=lambda x: x['gun'], reverse=True)

        return render_template('gecmis_kayit_duzeltme.html', cards=cards)

    @app.route('/gecmis-kayit-duzeltme/<int:deal_id>/tamamlandi', methods=['POST'])
    @login_required
    def gecmis_kayit_tamamlandi(deal_id):
        """Is 2 secenek 1 - 'Uretildi, gonderildi': sevkiyat/irsaliye/kargo
        kaydi OLUSTURMAZ (kullanici talebi). Odeme tam degilse girilen
        KALAN BORC tutari kadar, mevcut bakiye mantigina (Invoice.total -
        Payment toplami - calculate_customer_balance ile AYNI tek kaynak)
        uygun sekilde bir 'gecmis kapanis' dahili fatura+odeme ciftiyle
        kurulur - ayri bir bakiye hesaplama yolu ACILMAZ."""
        deal = Deal.query.get_or_404(deal_id)
        production = Production.query.filter_by(deal_id=deal.id).first()
        odeme_durumu = request.form.get('odeme_durumu')  # 'tam' / 'kismi' / 'hic'
        kalan_borc_raw = request.form.get('kalan_borc', '').strip()
        kalan_borc = float(kalan_borc_raw) if kalan_borc_raw else 0.0

        try:
            eski_deal_stage = deal.stage
            eski_production_status = production.status if production else None

            deal.stage = 'kazanilan'
            if production:
                production.status = 'sevkiyat'

            invoice = Invoice(
                invoice_no=_next_invoice_no(), type='fatura', deal_id=deal.id,
                customer_id=deal.customer_id, user_id=current_user.id, date=datetime.now().date(),
                vat_rate=20, notes='Geçmiş kapanış - program tam kullanılmadan önce açık kalmış kayıt.'
            )
            db.session.add(invoice)
            db.session.flush()
            db.session.add(InvoiceItem(
                invoice_id=invoice.id, description=f'{deal.title} (geçmiş kapanış)',
                quantity=1, unit='adet', unit_price=deal.value, total_price=deal.value
            ))
            db.session.flush()
            invoice.calculate_totals()

            created_payment_id = None
            if odeme_durumu == 'tam':
                payment = Payment(customer_id=deal.customer_id, invoice_id=invoice.id, amount=invoice.total,
                                   payment_date=datetime.now().date(), status='odendi', user_id=current_user.id,
                                   notes='Geçmiş kapanış - tam ödeme')
                db.session.add(payment)
                db.session.flush()
                created_payment_id = payment.id
            elif odeme_durumu == 'kismi' and kalan_borc > 0:
                odenen = max(invoice.total - kalan_borc, 0)
                if odenen > 0.01:
                    payment = Payment(customer_id=deal.customer_id, invoice_id=invoice.id, amount=odenen,
                                       payment_date=datetime.now().date(), status='odendi', user_id=current_user.id,
                                       notes='Geçmiş kapanış - kısmi ödeme')
                    db.session.add(payment)
                    db.session.flush()
                    created_payment_id = payment.id
            # 'hic' ise hicbir Payment olusturulmaz - tam borc gorunur.

            db.session.add(HistoricalClosureLog(
                deal_id=deal.id, action='tamamlandi', eski_deal_stage=eski_deal_stage,
                eski_production_status=eski_production_status, created_invoice_id=invoice.id,
                created_payment_id=created_payment_id, kalan_borc=kalan_borc if odeme_durumu != 'tam' else 0,
                user_id=current_user.id
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('İşlem sırasında bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(url_for('gecmis_kayit_duzeltme'))

        flash(f'{deal.title} tamamlandı/gönderildi olarak kapatıldı.', 'success')
        return redirect(url_for('gecmis_kayit_duzeltme'))

    @app.route('/gecmis-kayit-duzeltme/<int:deal_id>/kontrol-edildi', methods=['POST'])
    @login_required
    def gecmis_kayit_kontrol_edildi(deal_id):
        """Is 2 secenek 2 - 'Uretimde, devam ediyor': HICBIR Deal/Production
        alani degismez, sadece loglanip listeden dusurulur."""
        deal = Deal.query.get_or_404(deal_id)
        production = Production.query.filter_by(deal_id=deal.id).first()
        db.session.add(HistoricalClosureLog(
            deal_id=deal.id, action='kontrol_edildi', eski_deal_stage=deal.stage,
            eski_production_status=production.status if production else None, user_id=current_user.id
        ))
        db.session.commit()
        flash(f'{deal.title} kontrol edildi olarak işaretlendi.', 'success')
        return redirect(url_for('gecmis_kayit_duzeltme'))

    @app.route('/gecmis-kayit-duzeltme/<int:deal_id>/iptal', methods=['POST'])
    @login_required
    def gecmis_kayit_iptal(deal_id):
        """Is 2 secenek 3 - 'Reddedildi/iptal': cariye borc YAZILMAZ (zaten
        kaybedilen Deal'ler 'faturalanmamis kazanilan' hesaplamasina
        girmiyor - Customer.total_uninvoiced_won sadece stage='kazanilan'
        bakar)."""
        deal = Deal.query.get_or_404(deal_id)
        production = Production.query.filter_by(deal_id=deal.id).first()
        eski_deal_stage = deal.stage
        eski_production_status = production.status if production else None
        deal.stage = 'kaybedilen'
        if production:
            production.status = 'iptal'
        db.session.add(HistoricalClosureLog(
            deal_id=deal.id, action='iptal', eski_deal_stage=eski_deal_stage,
            eski_production_status=eski_production_status,
            neden=request.form.get('neden', '').strip() or None, user_id=current_user.id
        ))
        db.session.commit()
        flash(f'{deal.title} reddedildi/iptal olarak işaretlendi.', 'success')
        return redirect(url_for('gecmis_kayit_duzeltme'))

    @app.route('/gecmis-kayit-duzeltme/geri-al/<int:log_id>', methods=['POST'])
    @login_required
    def gecmis_kayit_geri_al(log_id):
        """Is 2 - 'Geri al': SADECE son 24 saat icinde alinan kararlar
        icin. Deal/Production eski durumuna donuyor, olusturulan Invoice/
        Payment (varsa) SILINIYOR - cari bakiye otomatik (tek merkezi
        hesaplamadan) eski haline doner."""
        log = HistoricalClosureLog.query.get_or_404(log_id)
        if log.reverted_at is not None:
            flash('Bu işlem zaten geri alınmış.', 'warning')
            return redirect(url_for('gecmis_kayit_duzeltme'))
        if datetime.utcnow() - log.created_at > timedelta(hours=24):
            flash('Bu işlem 24 saatten eski olduğu için geri alınamaz.', 'danger')
            return redirect(url_for('gecmis_kayit_duzeltme'))

        try:
            deal = Deal.query.get(log.deal_id)
            production = Production.query.filter_by(deal_id=deal.id).first()
            deal.stage = log.eski_deal_stage
            if production and log.eski_production_status:
                production.status = log.eski_production_status

            if log.created_payment_id:
                payment = Payment.query.get(log.created_payment_id)
                if payment:
                    CustomerStatement.query.filter_by(payment_id=payment.id).delete()
                    db.session.delete(payment)
            if log.created_invoice_id:
                invoice = Invoice.query.get(log.created_invoice_id)
                if invoice:
                    db.session.delete(invoice)

            log.reverted_at = datetime.utcnow()
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('Geri alma sırasında bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(url_for('gecmis_kayit_duzeltme'))

        flash('İşlem geri alındı.', 'success')
        return redirect(url_for('gecmis_kayit_duzeltme'))

    @app.route('/cari-hesap-ozeti')
    @login_required
    def cari_hesap_ozeti():
        """Is F: musteri bazli cari hesap ozeti. Performans icin (1600+ musteri)
        Customer.total_invoiced/total_uninvoiced_won/total_collected
        property'lerini tek tek her musteride cagirmak yerine (N+1 sorgu),
        toplam tutarlari 3 GROUP BY sorgusuyla topluca cekip Python
        tarafinda esler - sonuc matematiksel olarak Customer property'leriyle
        (ve dolayisiyla Musteri Detayi sayfasiyla) birebir ayni (ayni Invoice/
        Deal/Payment kayitlarindan, canli hesaplanir, onbelleklenmez).

        Cari Hesap Birlestirme duzeltmesi: Bakiye artik sadece faturalanmis
        tutarlari degil, kazanilmis (stage='kazanilan') ama HENUZ fatura
        kesilmemis tekliflerin degerini de iceriyor - onceden bu tutar hic
        gorunmuyordu, oysa canli veride kazanilan tekliflerin buyuk kismi
        henuz faturalanmamisti (bkz. Customer.total_uninvoiced_won).

        Is 7: profesyonel gelistirmeler - borc yaslandirma (en eski acik
        fatura/faturalanmamis kazanilan teklif tarihinden bugune gun sayisi),
        sehir/temsilci filtresi + Benim Musterilerim/Tumu (admin), son
        WhatsApp mesaji bilgisi. Hepsi TOPLU sorgularla (N+1 YOK - RTT-bound
        Neon'da 1700+ musteri icin tek tek sorgu pratik degil)."""
        filter_type = request.args.get('filter', '')
        city_filter = request.args.get('city', '')
        owner_filter = request.args.get('owner', type=int)
        sort = request.args.get('sort', '')

        rows, available_cities, cari_own_only = _cari_hesap_rows()

        if city_filter:
            rows = [r for r in rows if r['city'] == city_filter]
        if owner_filter:
            rows = [r for r in rows if r['customer'].owner_user_id == owner_filter]

        if filter_type == 'borclu':
            rows = [r for r in rows if r['balance'] > 0.01]
        elif filter_type == 'alacakli':
            rows = [r for r in rows if r['balance'] < -0.01]
        elif filter_type == 'sifir':
            rows = [r for r in rows if -0.01 <= r['balance'] <= 0.01]

        if sort == 'balance_asc':
            rows.sort(key=lambda r: r['balance'])
        elif sort == 'balance_desc':
            rows.sort(key=lambda r: r['balance'], reverse=True)
        else:
            rows.sort(key=lambda r: abs(r['balance']), reverse=True)

        all_users = User.query.order_by(User.username).all()

        return render_template('cari_hesap_ozeti.html', rows=rows, filter_type=filter_type,
                                city_filter=city_filter, owner_filter=owner_filter, sort=sort,
                                available_cities=available_cities, all_users=all_users,
                                cari_own_only=cari_own_only)

    def _cari_hesap_rows():
        """Cari Hesap Ozeti'nin TUM satir verisini (bakiye + Is 7 ek
        alanlari: sehir, borc yasi, son whatsapp mesaji) toplu sorgularla
        hazirlar - /cari-hesap-ozeti, Excel/PDF disa aktarim route'lari
        ayni fonksiyonu kullanir (ekranda gorunenle disa aktarilan HER ZAMAN
        birebir ayni satirlari icerir, bkz. Uretim Listesi'ndeki ayni desen).
        Admin icin oturum bazli 'Sadece Benim Musterilerim' tercihini de
        uygular (_admin_deals_own_only ile ayni desen)."""
        invoiced_rows = db.session.query(
            Invoice.customer_id, db.func.sum(Invoice.total)
        ).filter(Invoice.type == 'fatura').group_by(Invoice.customer_id).all()
        invoiced_map = {cid: total or 0 for cid, total in invoiced_rows}

        oldest_invoice_rows = db.session.query(
            Invoice.customer_id, db.func.min(Invoice.created_at)
        ).filter(Invoice.type == 'fatura').group_by(Invoice.customer_id).all()
        oldest_invoice_map = dict(oldest_invoice_rows)

        invoiced_deal_ids_subq = db.session.query(Invoice.deal_id).filter(
            Invoice.type == 'fatura', Invoice.deal_id.isnot(None)
        )
        # Is 5A: Customer.total_uninvoiced_won ile AYNI kural (tek kaynak) -
        # sadece Production'i 'hazir'/'sevkiyat' asamasina gelmis tekliflerin
        # degeri "faturalanmamis kazanilan" bakiyesine dahil edilir.
        uninvoiced_won_rows = db.session.query(
            Deal.customer_id, db.func.sum(Deal.value)
        ).join(Production, Production.deal_id == Deal.id).filter(
            Deal.stage == 'kazanilan', ~Deal.id.in_(invoiced_deal_ids_subq),
            Production.status.in_(['hazir', 'sevkiyat'])
        ).group_by(Deal.customer_id).all()
        uninvoiced_won_map = {cid: total or 0 for cid, total in uninvoiced_won_rows}

        oldest_uninvoiced_deal_rows = db.session.query(
            Deal.customer_id, db.func.min(Deal.created_at)
        ).join(Production, Production.deal_id == Deal.id).filter(
            Deal.stage == 'kazanilan', ~Deal.id.in_(invoiced_deal_ids_subq),
            Production.status.in_(['hazir', 'sevkiyat'])
        ).group_by(Deal.customer_id).all()
        oldest_uninvoiced_deal_map = dict(oldest_uninvoiced_deal_rows)

        collected_rows = db.session.query(
            Payment.customer_id, db.func.sum(Payment.amount)
        ).filter(Payment.status == 'odendi').group_by(Payment.customer_id).all()
        collected_map = {cid: total or 0 for cid, total in collected_rows}

        # Is 7 madde 5: son WhatsApp mesaji tarihi - musteri_whatsapp_send()
        # her gonderimde 'WhatsApp mesajı gönderildi:' notuyla bir DailyReport
        # olusturuyor (bkz. customer_whatsapp_send), o yuzden bu kayitlarin
        # customer_id bazinda EN SON report_date'i yeterli.
        last_whatsapp_rows = db.session.query(
            DailyReport.customer_id, db.func.max(DailyReport.report_date)
        ).filter(
            DailyReport.customer_id.isnot(None),
            DailyReport.notes.ilike('WhatsApp mesajı gönderildi:%')
        ).group_by(DailyReport.customer_id).all()
        last_whatsapp_map = dict(last_whatsapp_rows)

        today = date.today()

        customers_query = Customer.query.filter(Customer.status != 'musteri_degil')
        cari_own_only = bool(session.get('cari_hesap_own_only'))
        if not current_user.is_admin:
            customers_query = customers_query.filter(Customer.owner_user_id == current_user.id)
        elif cari_own_only:
            customers_query = customers_query.filter(Customer.owner_user_id == current_user.id)
        customers = customers_query.all()

        # 2026-11-14: dovizli (USD/EUR) fatura / siparis / odemeler TL karsiligiyla
        # sayilir - Customer.total_invoiced / total_uninvoiced_won / total_collected
        # ile AYNI kural. Yukaridaki SQL toplamlari ham tutari topluyor; burada
        # sadece dovizli kayitlarin farki (TL karsiligi - ham tutar) eklenir.
        for inv in Invoice.query.filter(Invoice.type == 'fatura', Invoice.para_birimi.isnot(None),
                                        Invoice.para_birimi != 'TRY').all():
            invoiced_map[inv.customer_id] = invoiced_map.get(inv.customer_id, 0) + (inv.total_tl - (inv.total or 0))
        for d in Deal.query.join(Production, Production.deal_id == Deal.id).filter(
                Deal.stage == 'kazanilan', ~Deal.id.in_(invoiced_deal_ids_subq),
                Production.status.in_(['hazir', 'sevkiyat']),
                Deal.para_birimi.isnot(None), Deal.para_birimi != 'TRY').all():
            uninvoiced_won_map[d.customer_id] = uninvoiced_won_map.get(d.customer_id, 0) + (d.deger_tl - (d.value or 0))
        # 2026-12-17 (Paket 53): teslim proformasi kesilmis faturasiz sipariste borc =
        # proformalarin toplami - Customer.total_uninvoiced_won ile AYNI kural
        # (app/proforma.py). Proforma yoksa bos sozluk, hesap aynen.
        from app.proforma import faturasiz_siparis_duzeltmesi
        _prf_fark, _prf_en_eski = faturasiz_siparis_duzeltmesi()
        for _cid, _fark in _prf_fark.items():
            uninvoiced_won_map[_cid] = uninvoiced_won_map.get(_cid, 0) + _fark
        for _cid, _t in _prf_en_eski.items():  # borc yasi: en eski proforma tarihi de dikkate alinir
            _m = oldest_uninvoiced_deal_map.get(_cid)
            _m = _m.date() if isinstance(_m, datetime) else _m
            oldest_uninvoiced_deal_map[_cid] = min(_m, _t) if _m else _t
        for p in Payment.query.filter(Payment.status == 'odendi', db.or_(
                Payment.kur_orani.isnot(None), Payment.deal_id.isnot(None), Payment.invoice_id.isnot(None))).all():
            _fark = p.tutar_tl - (p.amount or 0)
            if abs(_fark) > 0.005:
                collected_map[p.customer_id] = collected_map.get(p.customer_id, 0) + _fark

        # 2026-11-16: muhasebeden gelen eski devir - Customer.balance ile AYNI
        # kural (Customer.eski_devir). Sadece pdf_import kaydi olan musteriler
        # icin hesaplanir (az sayida), digerlerinde sifir.
        eski_ids = {cid for (cid,) in db.session.query(CustomerStatement.customer_id).filter(
            CustomerStatement.source == 'pdf_import').distinct().all()}

        rows = []
        cities = set()
        for c in customers:
            invoiced = invoiced_map.get(c.id, 0)
            uninvoiced_won = uninvoiced_won_map.get(c.id, 0)
            collected = collected_map.get(c.id, 0)
            eski = c.eski_devir() if c.id in eski_ids else {'borc': 0.0, 'tahsilat': 0.0, 'ilk_tarih': None}
            balance = round(invoiced + uninvoiced_won + eski['borc'] - collected - eski['tahsilat'], 2)

            oldest_dates = [d.date() if isinstance(d, datetime) else d for d in
                            [oldest_invoice_map.get(c.id), oldest_uninvoiced_deal_map.get(c.id),
                             eski['ilk_tarih'] if eski['borc'] > 0 else None] if d]
            debt_age_days = (today - min(oldest_dates)).days if (oldest_dates and balance > 0.01) else None

            last_whatsapp_date = last_whatsapp_map.get(c.id)
            last_whatsapp_days = (today - last_whatsapp_date).days if last_whatsapp_date else None

            city = extract_customer_city(c)
            if city:
                cities.add(city)

            rows.append({
                'customer': c, 'invoiced': invoiced, 'uninvoiced_won': uninvoiced_won,
                'collected': collected + eski['tahsilat'], 'collected_crm': collected,
                'eski_borc': eski['borc'], 'eski_tahsilat': eski['tahsilat'],
                'balance': balance, 'debt_age_days': debt_age_days,
                'last_whatsapp_days': last_whatsapp_days, 'city': city,
            })
        return rows, sorted(cities), cari_own_only

    @app.route('/cari-hesap-ozeti/view-toggle', methods=['POST'])
    @login_required
    def cari_hesap_view_toggle():
        """Is 7: SADECE admin icin - 'Tumu' / 'Benim Musterilerim' gecis
        anahtari (deals_view_toggle ile AYNI desen), oturum boyunca
        hatirlanir."""
        if current_user.is_admin:
            session['cari_hesap_own_only'] = request.form.get('mode') == 'own'
        return redirect(url_for('cari_hesap_ozeti'))

    @app.route('/cari-hesap-ozeti/export/excel')
    @login_required
    def cari_hesap_export_excel():
        rows, _, _ = _cari_hesap_rows()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Cari Hesap Özeti'
        ws.append(['Müşteri', 'Şehir', 'Faturalanmış', 'Faturalanmamış Kazanılan', 'Eski Borç (muhasebe)',
                   'Tahsil Edilen (toplam)', 'Muhasebe Tahsilatı', 'CRM Tahsilatı', 'Toplam Bakiye', 'Borç Yaşı (gün)'])
        for r in rows:
            ws.append([
                r['customer'].display_name, r['city'] or '-', r['invoiced'], r['uninvoiced_won'],
                r['eski_borc'], r['collected'], r['eski_tahsilat'], r['collected_crm'],
                r['balance'], r['debt_age_days'] if r['debt_age_days'] is not None else '-',
            ])
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f'cari_hesap_ozeti_{datetime.now().strftime("%Y%m%d")}.xlsx',
                          mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    @app.route('/cari-hesap-ozeti/export/pdf')
    @login_required
    def cari_hesap_export_pdf():
        rows, _, _ = _cari_hesap_rows()
        pdf = generate_cari_hesap_pdf(rows)
        return send_file(pdf, as_attachment=True, download_name=f'cari_hesap_ozeti_{datetime.now().strftime("%Y%m%d")}.pdf')

    _alacak_ozet_cache = {}

    @app.route('/api/alacak-ozeti')
    @login_required
    def api_alacak_ozeti():
        """Ana sayfadaki 'Toplam Alacak' / 'Vadesi Gecen' kutulari - Tahsilat
        Listesi ile AYNI hesap ve gorunurluk. Kullanici basina 120 sn bellek-ici
        onbellek (siparisler._sidebar_cache deseni). SADECE okur."""
        import time as _time
        anahtar = current_user.id
        kayit = _alacak_ozet_cache.get(anahtar)
        if kayit and _time.time() - kayit[0] < 120:
            return jsonify(kayit[1])
        try:
            from app.acik_kalem import tahsilat_listesi as _tl
            satirlar, _ = _tl()
            satirlar = [x for x in satirlar if x['customer'].status != 'musteri_degil'
                        and (current_user.is_admin or x['customer'].owner_user_id == current_user.id)]
            veri = {
                'toplam': format_price_tr(round(sum(x['toplam_borc'] for x in satirlar), 2)),
                'musteri': len(satirlar),
                'gecen': format_price_tr(round(sum(x['vadesi_gecen'] for x in satirlar), 2)),
                'gecen_var': any(x['vadesi_gecen'] > 0.01 for x in satirlar),
                'gecen_musteri': sum(1 for x in satirlar if x['vadesi_gecen'] > 0.01),
            }
        except Exception:
            db.session.rollback()
            app.logger.exception('alacak ozeti hesaplanamadi')
            return jsonify({'hata': True}), 200
        _alacak_ozet_cache[anahtar] = (_time.time(), veri)
        return jsonify(veri)

    def _musteri_acik_kalem_guvenli(customer):
        """Musteri kartindaki 'Açık kalemler' blogu - hata olursa kart BOZULMAZ."""
        try:
            from app.acik_kalem import musteri_acik_kalemleri
            return musteri_acik_kalemleri(customer)
        except Exception:
            db.session.rollback()
            app.logger.exception('musteri acik kalemleri hesaplanamadi')
            return None

    def _tahsilat_listesi_satirlari():
        """2026-11-16 Tahsilat Listesi: acik borcu olan musteriler (app/acik_kalem.py).
        Gorunurluk Cari Hesap Ozeti ile AYNI: 'musteri_degil' haric, admin
        olmayan sadece kendi musterilerini gorur. Ekran/Excel/PDF ayni
        fonksiyonu kullanir. Donus: (satirlar, ozet, filtre, sirala, arama)."""
        from app.acik_kalem import tahsilat_listesi
        from app import tahsilat_ek
        satirlar, ozet = tahsilat_listesi()
        satirlar = [s for s in satirlar if s['customer'].status != 'musteri_degil'
                    and (current_user.is_admin or s['customer'].owner_user_id == current_user.id)]
        # 2026-12-13 (Paket 52): Temsilci = musterinin owner_user_id kullanicisi.
        # Temsilci filtresi SADECE admin'e (gorunurluk kurali aynen: admin
        # olmayan zaten sadece kendi musterilerini gorur). Filtre secilince
        # ozet kutulari da o temsilcinin musterilerinden hesaplanir.
        kullanicilar = {u.id: u for u in User.query.all()}
        for s in satirlar:
            _u = kullanicilar.get(s['customer'].owner_user_id)
            s['temsilci'] = (_u.full_name or _u.username) if _u else None
        temsilci = (request.args.get('temsilci') or '').strip() if current_user.is_admin else ''
        temsilci_secenekleri = []
        if current_user.is_admin:
            _sahipler = {s['customer'].owner_user_id for s in satirlar}
            temsilci_secenekleri = sorted(
                ((str(u.id), u.full_name or u.username) for u in kullanicilar.values()
                 if u.is_active or u.id in _sahipler),
                key=lambda x: x[1].casefold())
            if any(s['temsilci'] is None for s in satirlar):
                temsilci_secenekleri.append(('yok', 'Temsilci atanmamış'))
        if temsilci == 'yok':
            satirlar = [s for s in satirlar if s['temsilci'] is None]
        elif temsilci.isdigit():
            satirlar = [s for s in satirlar if s['customer'].owner_user_id == int(temsilci)]
        else:
            temsilci = ''
        # Ozet kutulari HER ZAMAN gorunen musterilerden hesaplanir (musteri_degil /
        # baskasinin musterisi kutulara da girmez - liste ile kutular ayni rakam).
        ozet = dict(ozet)
        if True:
            ozet['toplam'] = round(sum(s['toplam_borc'] for s in satirlar), 2)
            ozet['musteri_sayisi'] = len(satirlar)
            ozet['vadesi_gecen'] = round(sum(s['vadesi_gecen'] for s in satirlar), 2)
            ozet['vadesi_gecen_musteri'] = sum(1 for s in satirlar if s['vadesi_gecen'] > 0.01)
            ozet['yas'] = {k: round(sum(s['yas'][k] for s in satirlar), 2) for k in ozet['yas']}
            _bugun = date.today()
            _yakin = [k for s in satirlar for k in s['kalemler']
                      if k['vade'] and 0 <= (k['vade'] - _bugun).days <= ozet['yakin_gun']]
            ozet['yakin_tutar'] = round(sum(k['kalan'] for k in _yakin), 2)
            ozet['yakin_kalem'] = len(_yakin)
        if not current_user.is_admin:
            ozet['bu_ay_tahsilat'] = None
        elif temsilci:
            ozet['bu_ay_tahsilat'], ozet['bu_ay_odeme_sayisi'] = tahsilat_ek.bu_ay_tahsilat_temsilci(
                None if temsilci == 'yok' else int(temsilci), date.today())
        for s in satirlar:
            s['city'] = extract_customer_city(s['customer'])
            # 2026-12-13 (Paket 52): satir butonlari - Ara (tel:) linki
            s['tel_link'] = tahsilat_ek.tel_linki(s['customer'].phone, s['customer'].contact_phone,
                                                  s['customer'].company_phone)
        # 2026-12-13 (Paket 52): son arama notu, odeme sozu, 'Bugun aranacak'
        # (sabit sayida sorgu) + dovizli acik tutarlarin kirilimi
        ozet['bugun_aranacak'], ozet['bugun_soz'], ozet['bugun_tekrar'] = tahsilat_ek.ek_bilgileri_ekle(
            satirlar, date.today())
        ozet['doviz'] = tahsilat_ek.doviz_toplami(satirlar)
        ozet['temsilci'] = temsilci
        ozet['temsilci_secenekleri'] = temsilci_secenekleri
        filtre = request.args.get('filtre', 'tumu')
        sirala = request.args.get('sirala', 'gecikme')
        arama = (request.args.get('q') or '').strip()
        if filtre == 'gecen':
            satirlar = [s for s in satirlar if s['vadesi_gecen'] > 0.01]
        elif filtre == 'yakin':
            _b = date.today()
            satirlar = [s for s in satirlar if any(
                k['vade'] and 0 <= (k['vade'] - _b).days <= ozet['yakin_gun'] for k in s['kalemler'])]
        elif filtre == 'bugun':  # 2026-12-13 (Paket 52): 'Bugun aranacak' kutusu
            satirlar = [s for s in satirlar if s['bugun_aranacak']]
        if arama:
            _a = arama.casefold()
            satirlar = [s for s in satirlar if _a in (s['customer'].display_name or '').casefold()]
        if sirala == 'borc':
            satirlar.sort(key=lambda s: -s['toplam_borc'])
        elif sirala == 'ad':
            satirlar.sort(key=lambda s: (s['customer'].display_name or '').casefold())
        else:
            satirlar.sort(key=lambda s: (-(s['en_eski_gecikme'] or 0), -s['vadesi_gecen'], -s['toplam_borc']))
        return satirlar, ozet, filtre, sirala, arama

    @app.route('/tahsilat-listesi')
    @login_required
    def tahsilat_listesi_sayfa():
        from app.acik_kalem import YAS_DILIMLERI
        satirlar, ozet, filtre, sirala, arama = _tahsilat_listesi_satirlari()
        return render_template('tahsilat_listesi.html', satirlar=satirlar, ozet=ozet, filtre=filtre,
                               sirala=sirala, arama=arama, yas_dilimleri=YAS_DILIMLERI, today=date.today())

    @app.route('/tahsilat-listesi/export/excel')
    @login_required
    def tahsilat_listesi_export_excel():
        satirlar, ozet, _, _, _ = _tahsilat_listesi_satirlari()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Tahsilat Listesi'
        # 2026-12-13 (Paket 52): sona Temsilci / Vade günü / Son arama tarihi /
        # Söz tarihi eklendi (mevcut sütunların sırası değişmedi).
        ws.append(['Müşteri', 'Şehir', 'Telefon', 'Açık Borç', 'Vadesi Geçen', 'En Eski Gecikme (gün)',
                   'Son Ödeme Tarihi', 'Son Ödeme Tutarı', 'Temsilci', 'Vade Günü', 'Son Arama Tarihi', 'Söz Tarihi'])
        for s in satirlar:
            so = s['son_odeme']
            _vg = s['customer'].vade_gun
            ws.append([s['customer'].display_name, s['city'] or '-', s['customer'].phone or '-',
                       s['toplam_borc'], s['vadesi_gecen'], s['en_eski_gecikme'] if s['en_eski_gecikme'] else 0,
                       so['tarih'].strftime('%d.%m.%Y') if so else '-', so['tutar'] if so else 0,
                       s.get('temsilci') or '-',
                       ('Peşin' if _vg == 0 else _vg) if _vg is not None else 'girilmemiş',
                       s['son_arama']['tarih'].strftime('%d.%m.%Y') if s.get('son_arama') else '-',
                       s['soz_tarihi'].strftime('%d.%m.%Y') if s.get('soz_tarihi') else '-'])
        ws2 = wb.create_sheet('Açık Kalemler')
        ws2.append(['Müşteri', 'Belge', 'Tür', 'Tarih', 'Vade', 'Tutar', 'Ödenen', 'Kalan', 'Gecikme (gün)'])
        _tur = {'fatura': 'Fatura', 'siparis': 'Faturasız teslim', 'eski': 'Eski borç (muhasebe)',
                'proforma': 'Teslim proforması'}
        for s in satirlar:
            for k in s['kalemler']:
                ws2.append([s['customer'].display_name, k['belge'], _tur.get(k['tur'], k['tur']),
                            k['tarih'].strftime('%d.%m.%Y') if k['tarih'] else '-',
                            k['vade'].strftime('%d.%m.%Y') if k['vade'] else '-',
                            round(k['tutar'], 2), round(k['odenen'], 2), k['kalan'],
                            k['gecikme'] if (k['gecikme'] or 0) > 0 else 0])
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f'tahsilat_listesi_{datetime.now().strftime("%Y%m%d")}.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    @app.route('/tahsilat-listesi/export/pdf')
    @login_required
    def tahsilat_listesi_export_pdf():
        satirlar, ozet, _, _, _ = _tahsilat_listesi_satirlari()
        pdf = generate_tahsilat_listesi_pdf(satirlar, ozet)
        return send_file(pdf, as_attachment=True, download_name=f'tahsilat_listesi_{datetime.now().strftime("%Y%m%d")}.pdf')

    @app.route('/customers/add', methods=['GET', 'POST'])
    @login_required
    def add_customer():
        if request.method == 'POST':
            first_name = request.form.get('first_name') or ''
            last_name = request.form.get('last_name') or ''
            
            # Aynı isimden varsa engelle
            existing = Customer.query.filter_by(first_name=first_name, last_name=last_name).first()
            if existing:
                flash(f'"{first_name} {last_name}" adında bir müşteri zaten kayıtlı!', 'danger')
                return render_template('add_customer.html')
            
            customer = Customer(
                musteri_no=_next_musteri_no(),
                first_name=first_name or None,
                last_name=last_name or None,
                email=request.form.get('email') or None,
                phone=request.form.get('phone'),
                company_name=request.form.get('company_name'),
                tax_office=request.form.get('tax_office'),
                tax_id=request.form.get('tax_id'),
                trade_registry=request.form.get('trade_registry'),
                company_phone=request.form.get('company_phone'),
                company_address=request.form.get('company_address'),
                company_email=request.form.get('company_email'),
                company_website=request.form.get('company_website'),
                contact_person=request.form.get('contact_person'),
                contact_title=request.form.get('contact_title'),
                contact_phone=request.form.get('contact_phone'),
                contact_email=request.form.get('contact_email'),
                address=request.form.get('address'),
                notes=request.form.get('notes'),
                varsayilan_koli=_parse_koli_tipi(request.form.get('varsayilan_koli')),
                owner_user_id=current_user.id
            )
            # 2026-12-13 (Paket 52): musteri vade gunu - gecersizse bos kaydedilir, uyari verilir
            customer.vade_gun, _vade_gecerli = _parse_vade_gun(request.form.get('vade_gun'))
            # PAKET B Is B6 (2026-10-14): isim benzerligi - NON-BLOCKING
            # uyari. Yukaridaki first_name+last_name TAM esleme kontrolunden
            # FARKLI - burada company_name de dahil, YAZIM FARKLI/benzer
            # isimler de yakalanir ama kayit OLUSTURULMAYA DEVAM EDER,
            # sadece sarı (warning) flash ile bildirilir.
            new_display_name = _customer_display_name_for_dup(Customer(
                first_name=first_name or None, last_name=last_name or None,
                company_name=request.form.get('company_name')))
            similar = _similar_name_matches_for(new_display_name) if new_display_name else []

            db.session.add(customer)
            db.session.commit()
            flash('Müşteri eklendi!', 'success')
            if not _vade_gecerli:
                flash('Vade günü geçersizdi (0-999 arası tam sayı olmalı) - boş bırakıldı, müşteri kartından düzeltebilirsiniz.', 'warning')
            if similar:
                names = ', '.join(f"{c.display_name} (#{c.id})" for c, _ in similar)
                flash(f'⚠ Benzer isimli kayıt(lar) zaten var, mükerrer olabilir: {names}', 'warning')
            return redirect(url_for('customers'))
        return render_template('add_customer.html')

    @app.route('/customers/import', methods=['GET', 'POST'])
    @login_required
    def import_customers():
        if request.method == 'POST':
            file = request.files.get('file')
            if not file or file.filename == '':
                flash('Lütfen bir dosya seçin.', 'danger')
                return render_template('import_customers.html')
            
            added = 0
            skipped = 0
            errors = []
            
            if file.filename.endswith('.csv'):
                import csv
                import io
                stream = io.StringIO(file.stream.read().decode('utf-8-sig'))
                reader = csv.DictReader(stream)
                next_musteri_n = _musteri_no_max()
                for i, row in enumerate(reader, 1):
                    try:
                        first_name = (row.get('Ad') or row.get('ad') or row.get('first_name') or '').strip()
                        last_name = (row.get('Soyad') or row.get('soyad') or row.get('last_name') or '').strip()
                        phone = (row.get('Telefon') or row.get('telefon') or row.get('phone') or row.get('GSM') or '').strip()

                        if not first_name and not last_name and not phone:
                            continue

                        existing = Customer.query.filter_by(first_name=first_name, last_name=last_name).first()
                        if existing:
                            skipped += 1
                            continue

                        next_musteri_n += 1
                        customer = Customer(
                            musteri_no=f'M-{next_musteri_n:04d}',
                            first_name=first_name or None,
                            last_name=last_name or None,
                            phone=phone or None,
                            email=(row.get('E-posta') or row.get('email') or row.get('Mail') or '').strip() or None,
                            owner_user_id=current_user.id
                        )
                        db.session.add(customer)
                        added += 1
                    except Exception as e:
                        errors.append(f'Satır {i}: {str(e)}')
                
                db.session.commit()
                msg = f'{added} müşteri eklendi.'
                if skipped:
                    msg += f' {skipped} kayıt (aynı isim) atlandı.'
                if errors:
                    msg += f' {len(errors)} hata oluştu.'
                flash(msg, 'success' if added > 0 else 'info')
                if errors:
                    for e in errors[:5]:
                        flash(e, 'warning')
                        
            elif file.filename.endswith(('.xls', '.xlsx')):
                import openpyxl
                wb = openpyxl.load_workbook(file)
                ws = wb.active
                headers = [cell.value for cell in ws[1]]
                next_musteri_n = _musteri_no_max()
                for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
                    try:
                        row_dict = dict(zip(headers, [str(v or '') for v in row]))
                        first_name = (row_dict.get('Ad') or row_dict.get('ad') or row_dict.get('first_name') or '').strip()
                        last_name = (row_dict.get('Soyad') or row_dict.get('soyad') or row_dict.get('last_name') or '').strip()
                        phone = (row_dict.get('Telefon') or row_dict.get('telefon') or row_dict.get('phone') or row_dict.get('GSM') or '').strip()

                        if not first_name and not last_name and not phone:
                            continue

                        existing = Customer.query.filter_by(first_name=first_name, last_name=last_name).first()
                        if existing:
                            skipped += 1
                            continue

                        next_musteri_n += 1
                        customer = Customer(
                            musteri_no=f'M-{next_musteri_n:04d}',
                            first_name=first_name or None,
                            last_name=last_name or None,
                            phone=phone or None,
                            email=(row_dict.get('E-posta') or row_dict.get('email') or row_dict.get('Mail') or '').strip() or None,
                            owner_user_id=current_user.id
                        )
                        db.session.add(customer)
                        added += 1
                    except Exception as e:
                        errors.append(f'Satır {i}: {str(e)}')
                
                db.session.commit()
                msg = f'{added} müşteri eklendi.'
                if skipped:
                    msg += f' {skipped} kayıt (aynı isim) atlandı.'
                if errors:
                    msg += f' {len(errors)} hata oluştu.'
                flash(msg, 'success' if added > 0 else 'info')
                if errors:
                    for e in errors[:5]:
                        flash(e, 'warning')
            else:
                flash('Yalnızca CSV veya Excel (.xls/.xlsx) dosyaları desteklenir.', 'danger')
                return render_template('import_customers.html')
            
            return redirect(url_for('customers'))
        
        return render_template('import_customers.html')

    @app.route('/customers/<int:id>/whatsapp-send', methods=['POST'])
    @login_required
    def customer_whatsapp_send(id):
        """Is 5: WhatsApp modalindaki 'WhatsApp'ta Ac' butonu bu endpoint'e
        AJAX POST atar - telefonu normallestirip wa.me linkini doner VE
        AYNI ANDA otomatik bir DailyReport kaydi olusturur ('WhatsApp mesaji
        gonderildi: ...' notuyla), boylece 60 gunluk takip sayaci
        (_last_contact_subquery DailyReport.report_date'i de kaynak olarak
        kullanir) sifirlanmis olur - ayri bir 'son irtibat' alani/mantigi
        ACILMAZ, mevcut takip mekanizmasi otomatik faydalanir.
        Is 1 (Takip Modu): form'da from_takip_modu=1 geldiyse GUNLUK
        gercek-iletisim sayacini (+1) artirir - sadece Takip Modu'ndan
        gelen cagrilarda, diger sayfalardaki (Hizli Iletisim vb.) normal
        WhatsApp gonderimleri sayaci ETKILEMEZ. payment_reminder_id
        geldiyse ilgili odeme hatirlatmasini 'hatirlatildi' yapar."""
        customer = Customer.query.get_or_404(id)
        message = request.form.get('message', '').strip()
        if not message:
            return jsonify({'error': 'Mesaj boş olamaz.'}), 400
        normalized = _normalize_phone_for_whatsapp(customer.phone)
        if not normalized:
            return jsonify({'error': 'Bu müşterinin telefon numarası kayıtlı değil.'}), 400

        report = DailyReport(
            report_date=datetime.now().date(),
            customer_name=customer.display_name,
            phone=customer.phone,
            notes=f'WhatsApp mesajı gönderildi: {message[:50]}',
            status='tamamlandi',
            user_id=current_user.id,
            customer_id=customer.id,
        )
        db.session.add(report)

        if request.form.get('from_takip_modu') == '1':
            _increment_daily_outreach(current_user.id)

        reminder_id = request.form.get('payment_reminder_id', type=int)
        if reminder_id:
            reminder = PaymentReminder.query.get(reminder_id)
            if reminder and reminder.customer_id == customer.id and reminder.status != 'odendi':
                reminder.status = 'hatirlatildi'

        db.session.commit()

        wa_url = f'https://wa.me/{normalized}?text={_url_quote(message)}'
        return jsonify({'wa_url': wa_url})

    @app.route('/customers/<int:id>')
    @login_required
    def customer_detail(id):
        customer = Customer.query.get_or_404(id)
        balance_info = calculate_customer_balance(customer)
        deals = Deal.query.filter_by(customer_id=id).options(
            joinedload(Deal.production).joinedload(Production.shipments)
        ).order_by(Deal.created_at.desc()).all()
        statements = CustomerStatement.query.filter_by(customer_id=id).order_by(CustomerStatement.created_at.desc()).all()
        total_debit = sum(s.amount for s in statements if s.type == 'borc')
        total_credit = sum(s.amount for s in statements if s.type == 'alacak')
        
        # Günlük raporları ekle - önce customer_id ile, sonra isim/telefon ile eşleşenleri bul
        daily_reports = DailyReport.query.filter(
            db.or_(
                DailyReport.customer_id == customer.id,
                DailyReport.customer_name.ilike(f'%{customer.display_name}%'),
                DailyReport.phone == customer.phone
            )
        ).order_by(DailyReport.report_date.desc()).all()

        # Bekleyen iş emirleri: bu müşterinin tekliflerinden doğan, henüz
        # teslim edilmemiş üretim kayıtları (Madde 1 - Üretim İş Emri Otomasyonu).
        # 'sevkiyat' aşaması kargoya verilmiş ama henüz teslim edilmemiş demektir,
        # bu yuzden gercek teslimat (Shipment.status == 'teslim_edildi') olana
        # kadar hala "bekleyen" sayilir (Madde 3 - Sevkiyat Modulu).
        def _is_pending(p):
            if p.status == 'iptal':
                return False
            latest = p.latest_shipment
            # 2026-10-31: fatura ile 'Gonderildi'ye gecen (sevkiyat kaydi
            # olmayan) is emri artik bekleyen sayilmaz.
            if p.status == 'sevkiyat' and latest is None:
                return False
            # 2026-12-17 (Paket 53): kismi teslim proformasi is emrini kapatmaz -
            # tum kalemler teslim edilip uretim 'sevkiyat'a gecene kadar bekleyen sayilir.
            if latest is not None and latest.proforma_tarihi and p.status in ('uretimde', 'hazir'):
                return True
            return not (latest and latest.status == 'teslim_edildi')
        pending_productions = sorted(
            [d.production for d in deals if d.production and _is_pending(d.production)],
            key=lambda p: p.due_date or date.max
        )

        # Son gorusme tarihi: gunluk rapor / teklif / musteri ziyareti
        # kayitlarindan en guncel olani (Is 2).
        contact_dates = [r.report_date for r in daily_reports]
        contact_dates += [d.deal_date or d.created_at.date() for d in deals]
        contact_dates += [v.visit_date for v in customer.visits]
        last_contact_date = max(contact_dates) if contact_dates else None
        days_since_contact = (date.today() - last_contact_date).days if last_contact_date else None

        # Is 8: bu musteriyle AYNI telefon numarasina sahip baska musteri(ler)
        # var mi - "ayni numarada N kayit" rozeti icin.
        duplicate_siblings = []
        if customer.phone:
            norm_phone = _normalize_phone_for_whatsapp(customer.phone)
            if norm_phone:
                candidates = Customer.query.filter(Customer.phone.isnot(None), Customer.id != customer.id).all()
                duplicate_siblings = [c for c in candidates if _normalize_phone_for_whatsapp(c.phone) == norm_phone]

        # 2026-10-29: musteri sayfasinda "Faturalar" sekmesi - bu musterinin
        # TUM faturalari/irsaliyeleri (SADECE OKUR). Cari Hesap'taki
        # 'Faturalanmis' rakami buradaki fatura tipindekilerin toplamidir.
        musteri_faturalari = Invoice.query.filter_by(customer_id=customer.id).options(
            joinedload(Invoice.payments), joinedload(Invoice.deal)
        ).order_by(Invoice.date.desc(), Invoice.id.desc()).all()
        fatura_toplami = sum(float(i.total_tl or 0) for i in musteri_faturalari if i.type == 'fatura')  # 2026-11-14: TL karsiligi

        # 2026-11-03: musteri sayfasinda 'Gunluk Uretim' sekmesi - bu musteriye
        # (customer_id) ya da musterinin siparislerinin is emrine (production_id)
        # bagli gunluk uretim kayitlari. SADECE OKUR.
        _prod_ids = [d.production.id for d in deals if d.production]
        _gu_kosul = DailyProductionOutput.customer_id == customer.id
        if _prod_ids:
            _gu_kosul = db.or_(_gu_kosul, DailyProductionOutput.production_id.in_(_prod_ids))
        gunluk_uretimler = DailyProductionOutput.query.filter(_gu_kosul).options(
            joinedload(DailyProductionOutput.production_item), joinedload(DailyProductionOutput.user),
            joinedload(DailyProductionOutput.production)
        ).order_by(DailyProductionOutput.tarih.desc(), DailyProductionOutput.id.desc()).limit(300).all()
        _sira = {}
        for _p in {g.production for g in gunluk_uretimler if g.production}:
            for _n, _it in enumerate(sorted(_p.items, key=lambda x: x.id or 0), 1):
                _sira[_it.id] = _n
        gunluk_uretim_satirlari = [{
            'g': g,
            'ie': (f"IE-{g.production_id:05d}" + (f"-{_sira[g.production_item_id]}" if g.production_item_id in _sira else '')) if g.production_id else None,
            'siparis': g.production.deal if g.production else None,
            'urun': g.production_item.description if g.production_item else None,
        } for g in gunluk_uretimler]
        gunluk_uretim_toplam_kg = sum(float(g.toplam_kg or 0) for g in gunluk_uretimler)

        return render_template('customer_detail.html', customer=customer, deals=deals,
                             statements=statements, total_debit=total_debit, total_credit=total_credit,
                             balance_info=balance_info, acik_kalem=_musteri_acik_kalem_guvenli(customer),
                             daily_reports=daily_reports, pending_productions=pending_productions,
                             last_contact_date=last_contact_date, days_since_contact=days_since_contact,
                             duplicate_siblings=duplicate_siblings,
                             musteri_faturalari=musteri_faturalari, fatura_toplami=fatura_toplami,
                             gunluk_uretim_satirlari=gunluk_uretim_satirlari, gunluk_uretim_toplam_kg=gunluk_uretim_toplam_kg)

    @app.route('/customers/<int:id>/import-statement-pdf', methods=['POST'])
    @login_required
    def import_statement_pdf(id):
        """Is 1: eski cari ekstre PDF'ini (Tarih/Aciklama/Borc/Alacak/Bakiye
        tablosu) dogrudan CustomerStatement'a isler - onizleme ekrani yok.
        Mukerrer (ayni musteri+tarih+tutar+tur) satirlar atlanir."""
        customer = Customer.query.get_or_404(id)
        file = request.files.get('statement_pdf')
        if not file or not file.filename:
            flash('Lütfen bir PDF dosyası seçin.', 'danger')
            return redirect(url_for('customer_detail', id=id))
        if not file.filename.lower().endswith('.pdf'):
            flash('Sadece PDF dosyası yükleyebilirsiniz.', 'danger')
            return redirect(url_for('customer_detail', id=id))

        try:
            rows, pdf_last_balance = parse_statement_pdf(file.stream)
        except Exception as e:
            flash(f'PDF okunamadı: {e}', 'danger')
            return redirect(url_for('customer_detail', id=id))

        if not rows:
            flash('PDF içinde Tarih/Borç/Alacak sütunlarına sahip bir tablo bulunamadı.', 'warning')
            return redirect(url_for('customer_detail', id=id))

        added = 0
        skipped = 0
        for r in rows:
            row_dt = datetime.combine(r['date'], datetime.min.time())
            duplicate = CustomerStatement.query.filter(
                CustomerStatement.customer_id == id,
                CustomerStatement.type == r['type'],
                db.func.abs(CustomerStatement.amount - r['amount']) < 0.01,
                db.func.date(CustomerStatement.created_at) == r['date']
            ).first()
            if duplicate:
                skipped += 1
                continue
            stmt = CustomerStatement(
                customer_id=id, type=r['type'], amount=r['amount'],
                description=r['description'] or ('Borç (PDF)' if r['type'] == 'borc' else 'Alacak (PDF)'),
                created_at=row_dt, source='pdf_import'
            )
            db.session.add(stmt)
            added += 1
        db.session.commit()

        all_statements = CustomerStatement.query.filter_by(customer_id=id).all()
        total_debit = sum(s.amount for s in all_statements if s.type == 'borc')
        total_credit = sum(s.amount for s in all_statements if s.type == 'alacak')
        computed_balance = total_debit - total_credit

        flash(f'{added} satır eklendi, {skipped} satır mükerrer olduğu için atlandı.',
              'success' if added else 'info')

        if pdf_last_balance is not None and abs(computed_balance - pdf_last_balance) > 1.0:
            flash(
                f"Dikkat: PDF'teki son bakiye ({pdf_last_balance:,.2f} ₺) ile sistemin "
                f"hesapladığı bakiye ({computed_balance:,.2f} ₺) arasında fark var - "
                f"PDF formatını veya mevcut ekstre kayıtlarını kontrol edin.", 'warning'
            )

        return redirect(url_for('customer_detail', id=id))

    @app.route('/customers/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_customer(id):
        customer = Customer.query.get_or_404(id)
        if request.method == 'POST':
            # 2026-10-28: SADECE formda gelen alanlar yazilir; bos birakilan alan
            # gercekten silinir (eskiden eski deger kaliyordu). Ad/soyad bos
            # gelirse eski deger korunur. E-posta istege bagli: bos ya da "None"
            # -> NULL; baska musteride kayitliysa 500 yerine uyari.
            eposta = (request.form.get('email') or '').strip()
            if eposta.lower() == 'none':
                eposta = ''
            if 'email' in request.form and eposta:
                cakisan = Customer.query.filter(db.func.lower(Customer.email) == eposta.lower(), Customer.id != customer.id).first()
                if cakisan:
                    flash(f'Bu e-posta "{cakisan.display_name}" müşterisinde kayıtlı — değişiklikler kaydedilmedi.', 'danger')
                    return render_template('edit_customer.html', customer=customer)
            for field in ['first_name', 'last_name', 'email', 'phone', 'company_name', 'tax_office', 'tax_id',
                         'trade_registry', 'company_phone', 'company_address', 'company_email', 'company_website',
                         'contact_person', 'contact_title', 'contact_phone', 'contact_email', 'address', 'notes', 'status']:
                if field not in request.form:
                    continue
                deger = eposta if field == 'email' else (request.form.get(field) or '').strip()
                if field in ('first_name', 'last_name', 'status') and not deger:
                    continue
                setattr(customer, field, deger or None)
            siparis_dongusu = request.form.get('siparis_dongusu_gun')
            if siparis_dongusu:
                customer.siparis_dongusu_gun = int(siparis_dongusu)
            # 2026-10-26: varsayilan koli - alan formda varsa (radio) yazilir;
            # eski formdan/baska yerden gelen POST'ta hic dokunulmaz.
            if 'varsayilan_koli' in request.form:
                customer.varsayilan_koli = _parse_koli_tipi(request.form.get('varsayilan_koli'))
            # 2026-12-13 (Paket 52): vade gunu - alan formda varsa yazilir (bos = girilmemis);
            # gecersizse eski deger korunur, uyari verilir.
            if 'vade_gun' in request.form:
                _vg, _vade_gecerli = _parse_vade_gun(request.form.get('vade_gun'))
                if _vade_gecerli:
                    customer.vade_gun = _vg
                else:
                    flash('Vade günü geçersiz (0-999 arası tam sayı olmalı) - eski değer korundu.', 'warning')

            tasarim_file = request.files.get('tasarim_gorseli')
            if tasarim_file and tasarim_file.filename:
                path, error = _save_uploaded_image(tasarim_file, 'tasarimlar')
                if error:
                    flash(error, 'danger')
                    return redirect(url_for('edit_customer', id=id))
                customer.tasarim_gorseli = path

            db.session.commit()
            flash('Müşteri güncellendi!', 'success')
            return redirect(url_for('customer_detail', id=id))
        return render_template('edit_customer.html', customer=customer)

    @app.route('/customers/merge-by-phone', methods=['POST'])
    @login_required
    def merge_customers_by_phone():
        """Aynı telefon numarasına sahip müşterileri birleştir"""
        phone = request.form.get('phone', '').strip()
        if not phone:
            flash('Telefon numarası gereklidir.', 'danger')
            return redirect(_customers_return_url())

        # Aynı telefona sahip tüm müşterileri bul
        customers = Customer.query.filter_by(phone=phone).all()

        if len(customers) <= 1:
            flash('Bu telefon numarası ile tekrar eden müşteri bulunamadı.', 'info')
            return redirect(_customers_return_url())
        
        # En eski müşteriyi ana müşteri olarak seç
        main_customer = sorted(customers, key=lambda x: x.id)[0]
        duplicate_customers = [c for c in customers if c.id != main_customer.id]
        
        # Tekrarlayan müşterilerin ilişkilerini ana müşteriye aktar
        try:
            for dup in duplicate_customers:
                # Teklifleri aktar
                Deal.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})
                # Ekstreleri aktar
                CustomerStatement.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})
                # Günlük raporları güncelle
                DailyReport.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})
                # Ziyaretleri aktar
                CustomerVisit.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})
                # Görevleri aktar
                Task.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})
                # Hatırlatıcıları aktar
                Reminder.query.filter_by(customer_id=dup.id).update({'customer_id': main_customer.id})

                # Tekrarlayan müşteriyi sil
                db.session.delete(dup)

            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('Müşteriler birleştirilirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(_customers_return_url())

        flash(f'{len(duplicate_customers)} tekrar eden müşteri birleştirildi! Ana müşteri: {main_customer.display_name}', 'success')
        return redirect(_customers_return_url())

    @app.route('/customers/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_customer(id):
        customer = Customer.query.get_or_404(id)
        db.session.delete(customer)
        db.session.commit()
        flash('Müşteri silindi!', 'success')
        return redirect(_customers_return_url())

    @app.route('/customers/<int:id>/statement/pdf')
    @login_required
    def customer_statement_pdf(id):
        customer = Customer.query.get_or_404(id)
        if request.args.get('klasik') == '1':
            # Eski ekstre (sadece CustomerStatement tablosu) - yedek olarak duruyor.
            statements = CustomerStatement.query.filter_by(customer_id=id).order_by(CustomerStatement.created_at.desc()).all()
            total_debit = sum(s.amount for s in statements if s.type == 'borc')
            total_credit = sum(s.amount for s in statements if s.type == 'alacak')
            pdf = generate_statement_pdf(customer, statements, total_debit, total_credit)
            return send_file(pdf, as_attachment=True, download_name=f'ekstre_{customer.last_name}_{datetime.now().strftime("%Y%m%d")}.pdf')

        # 2026-10-28: YENI cari ekstre - bakiye musteri detayindaki Cari Hesap
        # ile ayni kaynaktan (faturalar + faturasiz siparisler - tahsilatlar).
        # Secimler (customer_detail'deki pencereden): donem, sistem/eski
        # kayitlar, devir, kalem detayi, imza alani. Parametresiz eski link:
        # tum donem, sistem + eski kayitlar.
        from app.cari_ekstre import ekstre_olustur
        a = request.args
        secimli = a.get('secim') == '1'
        acik = lambda ad, vars_: (a.get(ad) == '1') if secimli else vars_
        bugun = date.today()
        donem = a.get('donem', 'tumu')
        bas = bit = None
        if donem == 'yil':
            bas = date(bugun.year, 1, 1)
        elif donem == '3ay':
            y, m = bugun.year, bugun.month - 2
            if m <= 0:
                y, m = y - 1, m + 12
            bas = date(y, m, 1)
        elif donem == 'ay':
            bas = date(bugun.year, bugun.month, 1)
        elif donem == 'ozel':
            try:
                bas = datetime.strptime(a.get('bas', ''), '%Y-%m-%d').date() if a.get('bas') else None
                bit = datetime.strptime(a.get('bit', ''), '%Y-%m-%d').date() if a.get('bit') else None
            except ValueError:
                flash('Tarih aralığı okunamadı.', 'danger')
                return redirect(url_for('customer_detail', id=id))
            if bas and bit and bas > bit:
                bas, bit = bit, bas
        sistem, eski = acik('sistem', True), acik('eski', True)
        if not sistem and not eski:
            flash('Ekstre için en az bir kayıt türü seçin (sistem hareketleri / eski cari kayıtlar).', 'warning')
            return redirect(url_for('customer_detail', id=id))
        ekstre = ekstre_olustur(customer, bas=bas, bit=bit, sistem=sistem, eski=eski, devir=acik('devir', True))
        if bas or bit:
            donem_metni = f"{bas.strftime('%d.%m.%Y') if bas else 'Başlangıç'} – {(bit or bugun).strftime('%d.%m.%Y')}"
        else:
            donem_metni = 'Tüm hareketler'
        if not sistem:
            donem_metni += ' · sadece eski cari kayıtlar'
        elif not eski:
            donem_metni += ' · sadece sistem hareketleri'
        # 2026-11-16: acik kalem ozeti sadece TUM hareketleri iceren ekstrede
        # (donem ya da tur filtresi yokken) eklenir - filtreli ekstrede bakiye
        # ile acik kalemler birbirini tutmaz.
        _acik_kalem = None
        if not bas and not bit and sistem and eski:
            try:
                from app.acik_kalem import musteri_acik_kalemleri
                _acik_kalem = musteri_acik_kalemleri(customer)
            except Exception:
                db.session.rollback()
                app.logger.exception('ekstre acik kalem ozeti hesaplanamadi')
        pdf = generate_cari_ekstre_pdf(customer, ekstre, detay=acik('detay', False), imza=acik('imza', False),
                                       donem_metni=donem_metni, acik_kalem=_acik_kalem)
        ad = re.sub(r'[^A-Za-z0-9]+', '_', unicodedata.normalize('NFKD', customer.display_name or 'musteri').encode('ascii', 'ignore').decode()).strip('_')[:40]
        return send_file(pdf, as_attachment=True, download_name=f'cari_ekstre_{ad}_{bugun.strftime("%Y%m%d")}.pdf')

    @app.route('/customers/export/excel')
    @login_required
    def customers_export_excel():
        customers = Customer.query.all()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Müşteriler'
        headers = ['Ad', 'Soyad', 'Firma', 'E-posta', 'Telefon', 'Vergi No', 'Yetkili', 'Durum']
        ws.append(headers)
        for c in customers:
            ws.append([c.first_name, c.last_name, c.company_name or '', c.email, c.phone or '', 
                       c.tax_id or '', c.contact_person or '', c.status])
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f'musteriler_{datetime.now().strftime("%Y%m%d")}.xlsx')

    @app.route('/deals')
    @login_required
    def deals():
        search = request.args.get('search', '')
        stage_filter = request.args.get('stage', '')
        tab = request.args.get('tab', 'aktif')
        page = request.args.get('page', 1, type=int)

        base_query = _apply_deal_visibility(Deal.query)

        RESOLVED_STAGES = ('kazanilan', 'kaybedilen', 'revize')

        def apply_tab(q, t):
            if t == 'aktif':
                return q.filter(~Deal.stage.in_(RESOLVED_STAGES))
            if t == 'kazanilan':
                return q.filter(Deal.stage == 'kazanilan')
            if t == 'kaybedilen':
                return q.filter(Deal.stage == 'kaybedilen')
            return q  # 'tumu'

        # Performans: 4 bagimsiz .count() sorgusu (Neon RTT'si nedeniyle 4
        # ayri round-trip) yerine scalar_subquery ile TEK sorguda (bkz.
        # dashboard/musteri listesi/uretim listesi - ayni desen).
        tab_count_filters = {
            'aktif': ~Deal.stage.in_(RESOLVED_STAGES),
            'kazanilan': Deal.stage == 'kazanilan',
            'kaybedilen': Deal.stage == 'kaybedilen',
        }

        def count_query(t):
            q = _apply_deal_visibility(db.session.query(db.func.count(Deal.id)).select_from(Deal))
            if t in tab_count_filters:
                q = q.filter(tab_count_filters[t])
            return q.scalar_subquery()

        row = db.session.query(
            count_query('aktif').label('aktif'),
            count_query('kazanilan').label('kazanilan'),
            count_query('kaybedilen').label('kaybedilen'),
            count_query('tumu').label('tumu'),
        ).one()
        tab_counts = {'aktif': row.aktif, 'kazanilan': row.kazanilan,
                      'kaybedilen': row.kaybedilen, 'tumu': row.tumu}

        query = apply_tab(base_query, tab)
        if search:
            query = query.filter(db.or_(
                Deal.title.ilike(f'%{search}%'),
                Customer.first_name.ilike(f'%{search}%'),
                Customer.last_name.ilike(f'%{search}%'),
                Customer.company_name.ilike(f'%{search}%')
            )).join(Customer)
        if stage_filter:
            query = query.filter(Deal.stage == stage_filter)

        # Is B (sag panel linkleri): Ozet Panel'deki "Suresi Dolan"/
        # "Suresi Dolmak Uzere"/"Bu Ay Kazanilan" sayilarina tiklayinca
        # BURAYA ayni filtrelerle gelinir - panel VE bu route AYNI tarih
        # pencerelerini kullanir (tek kaynak, panelde gosterilen sayiyla
        # listedeki kayit sayisi HER ZAMAN tutar).
        today_for_filter = datetime.now().date()
        expired_filter = request.args.get('expired') == '1'
        expiring_soon_filter = request.args.get('expiring_soon') == '1'
        this_month_filter = request.args.get('this_month') == '1'
        if expired_filter:
            query = query.filter(Deal.valid_until < today_for_filter)
        if expiring_soon_filter:
            query = query.filter(
                Deal.valid_until <= today_for_filter + timedelta(days=2),
                Deal.valid_until >= today_for_filter
            )
        if this_month_filter:
            query = query.filter(Deal.created_at >= today_for_filter.replace(day=1))

        # Is 2: sablon her satirda deal.seller (olusturan kullanici)
        # gosteriyor - joinedload olmadan N+1'e mal olurdu.
        query = query.options(joinedload(Deal.customer), joinedload(Deal.seller))
        pagination = query.order_by(Deal.created_at.desc()).paginate(page=page, per_page=50, error_out=False)
        deals = pagination.items

        # Is 6: Teklifler paneli - suresi dolan uyarisi + bu ay kazanilan toplami.
        today = datetime.now().date()
        month_start = today.replace(day=1)
        expired_deals_count = _apply_deal_visibility(db.session.query(db.func.count(Deal.id)).select_from(Deal)).filter(
            Deal.valid_until < today, ~Deal.stage.in_(RESOLVED_STAGES)
        ).scalar()
        this_month_won_total = _apply_deal_visibility(db.session.query(db.func.sum(Deal.value)).select_from(Deal)).filter(
            Deal.stage == 'kazanilan', Deal.created_at >= month_start
        ).scalar() or 0
        # Is 2 (sag panel): "suresi dolacak" - Dashboard'daki expiring_deals
        # ile AYNI pencere (2 gun).
        expiring_soon_count = _apply_deal_visibility(db.session.query(db.func.count(Deal.id)).select_from(Deal)).filter(
            Deal.valid_until <= today + timedelta(days=2), Deal.valid_until >= today,
            ~Deal.stage.in_(RESOLVED_STAGES)
        ).scalar()

        return render_template('deals.html', deals=deals, search=search, stage_filter=stage_filter,
                                tab=tab, tab_counts=tab_counts, pagination=pagination,
                                admin_deals_own_only=_admin_deals_own_only(),
                                expired_deals_count=expired_deals_count,
                                expiring_soon_count=expiring_soon_count,
                                this_month_won_total=this_month_won_total,
                                expired_filter=expired_filter, expiring_soon_filter=expiring_soon_filter,
                                this_month_filter=this_month_filter)

    @app.route('/deals/view-toggle', methods=['POST'])
    @login_required
    def deals_view_toggle():
        """Is 3: SADECE admin icin - 'Tum Teklifler' / 'Sadece Benim
        Tekliflerim' gecis anahtari, oturum (session) boyunca hatirlanir.
        Normal kullanici bu route'a POST atarsa (ornegin dogrudan URL ile)
        hicbir etkisi olmaz - _deal_visibility_user_id() zaten admin
        olmayanlar icin bu session degerini hic okumuyor, ama yine de
        yaniltici olmasin diye admin degilse sessizce yok sayilir."""
        if current_user.is_admin:
            session['admin_deals_own_only'] = request.form.get('mode') == 'own'
        return redirect(url_for('deals', tab=request.form.get('tab', 'aktif'), page=request.form.get('page', 1)))

    @app.route('/deals/add', methods=['GET', 'POST'])
    @login_required
    def add_deal():
        if request.method == 'POST':
            today = datetime.now().date()
            # Otomatik sıralı teklif numarası
            next_no = _next_deal_no()

            # 2026-10-27: musteri secilmeden gelirse 500 yerine anlasilir uyari
            customer_id_raw = (request.form.get('customer_id') or '').strip()
            if not customer_id_raw.isdigit():
                flash('Teklif kaydedilmedi: listeden bir müşteri seçilmedi. Lütfen müşteriyi seçip tekrar deneyin.', 'danger')
                return redirect(url_for('add_deal'))
            customer = Customer.query.get_or_404(int(customer_id_raw))
            _apply_customer_updates_from_form(customer, request.form)
            # Is 3: teklif basligi artik her zaman musterinin tam (temizlenmis)
            # adi - eski kisaltma+tarih+sirano mantigi (orn. "MEHMET-01.07-1")
            # tamamen kaldirildi.
            # 2026-12-23 (Paket 54): Deal.title en fazla 100 karakter - uzun
            # firma adi + yetkili adinda teklif kaydi veritabani hatasiyla dusuyordu.
            title = _customer_full_name(customer)[:100]

            # Cift-tiklama korumasi: ayni musteri icin birkac saniye once
            # zaten bir teklif olusmussa (gercek testte "Teklif Oluştur"
            # butonuna hizli cift tiklamanin mukerrer teklif actigi
            # dogrulandi) yeni kayit acmak yerine mevcut olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = Deal.query.filter(
                Deal.customer_id == customer.id, Deal.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash(f'{recent_duplicate.display_no} az önce zaten oluşturuldu.', 'info')
                return redirect(url_for('deal_detail', id=recent_duplicate.id))

            para_birimi = request.form.get('para_birimi', 'TRY').strip().upper()
            if para_birimi not in ('TRY', 'EUR', 'USD', 'GBP'):
                para_birimi = 'TRY'
            kullanilan_kur_raw = request.form.get('kullanilan_kur', '').strip()
            kullanilan_kur = float(kullanilan_kur_raw) if kullanilan_kur_raw and para_birimi != 'TRY' else None
            odeme_yontemi = ','.join(request.form.getlist('odeme_yontemi')) or None
            kur_usd, kur_eur, kur_tarihi, kur_turu = _parse_kalem_doviz_form(request.form, para_birimi)
            # 2026-11-27 (Paket 45): PDF'teki USD/EUR/GBP fiyatlari icin diger kurlar + kurun gunu
            pdf_kurlari = _parse_pdf_kurlari(request.form, para_birimi)
            pdf_kurlari['pdf_kur_tarihi'] = today if para_birimi != 'TRY' else None
            # 2026-11-27 (Paket 45): ihracat kutucugu isaretliyse KDV %0
            ihracat = request.form.get('ihracat') == '1'

            try:
                deal = Deal(
                    deal_no=next_no,
                    title=title,
                    stage=request.form.get('stage', 'yeni'),
                    probability=int(request.form.get('probability', 0)),
                    deal_date=today,
                    expected_close=datetime.strptime(request.form['expected_close'], '%Y-%m-%d').date() if request.form.get('expected_close') else None,
                    valid_until=today + timedelta(days=7),
                    vat_rate=0.0 if ihracat else float(request.form.get('vat_rate', 20)),
                    ihracat=ihracat,
                    notes=request.form.get('notes'),
                    ic_not=request.form.get('ic_not', '').strip() or None,
                    vade_gun=request.form.get('vade_gun', '').strip() or None,
                    pesinat=request.form.get('pesinat', '').strip() or None,
                    bakiye_odemesi=request.form.get('bakiye_odemesi', '').strip() or None,
                    odeme_yontemi=odeme_yontemi,
                    pesinat_tarihi=datetime.strptime(request.form['pesinat_tarihi'], '%Y-%m-%d').date() if request.form.get('pesinat_tarihi') else None,
                    bakiye_tarihi=datetime.strptime(request.form['bakiye_tarihi'], '%Y-%m-%d').date() if request.form.get('bakiye_tarihi') else None,
                    para_birimi=para_birimi,
                    kullanilan_kur=kullanilan_kur,
                    kur_usd=kur_usd,
                    kur_eur=kur_eur,
                    kur_tarihi=kur_tarihi,
                    kur_turu=kur_turu,
                    **pdf_kurlari,
                    varsayilan_termin_gun=_parse_termin_gun(request.form.get('varsayilan_termin_gun')),
                    customer_id=customer.id,
                    user_id=current_user.id
                )
                db.session.add(deal)
                db.session.flush()

                i = 0
                new_items = []
                numune_errors = []
                for i in _form_satir_indeksleri(request.form):  # 2026-11-02: silinen satirdan sonrakiler kaybolmasin
                    qty = float(request.form[f'qty_{i}'])
                    price = float(request.form[f'price_{i}'])
                    teslim_tarihi_raw = request.form.get(f'teslim_tarihi_{i}', '').strip()
                    # Is 3: kalem bazli numune gorseli - opsiyonel, gecersiz/
                    # cok buyuk dosya yuklenirse teklifin tamamini iptal
                    # etmez, sadece o kalem icin gorsel bos kalir.
                    numune_path, numune_error = _save_uploaded_image(
                        request.files.get(f'numune_gorseli_{i}'), 'numune'
                    )
                    if numune_error:
                        numune_errors.append(f'{i + 1}. kalem: {numune_error}')
                    item = DealItem(
                        description=request.form[f'desc_{i}'],
                        quantity=qty,
                        unit=request.form.get(f'unit_{i}', 'adet'),
                        unit_price=price,
                        total_price=qty * price,
                        urun_tipi=request.form.get(f'urun_tipi_{i}', 'uretim'),
                        kagit_cinsi=metin_temiz(request.form.get(f'kagit_cinsi_{i}')),
                        boy=metin_temiz(request.form.get(f'boy_{i}')),
                        en=metin_temiz(request.form.get(f'en_{i}')),
                        korugu=metin_temiz(request.form.get(f'korugu_{i}')),
                        renk=metin_temiz(request.form.get(f'renk_{i}')),
                        teslim_tarihi=datetime.strptime(teslim_tarihi_raw, '%Y-%m-%d').date() if teslim_tarihi_raw else None,
                        numune_gorseli=numune_path,
                        para_birimi=_parse_item_para_birimi(request.form, i, para_birimi),
                        termin_gun=_parse_termin_gun(request.form.get(f'termin_gun_{i}')),
                        kese_gramaj=_parse_kese_gramaj(request.form.get(f'kese_gramaj_{i}')),
                        koli_tipi=_parse_koli_tipi(request.form.get(f'koli_tipi_{i}')),
                        deal_id=deal.id
                    )
                    db.session.add(item)
                    new_items.append(item)

                if not new_items:
                    # 2026-11-02: kalemsiz (0 TL) teklif kaydedilmez
                    db.session.rollback()
                    flash('Teklifte en az bir kalem olmalı — teklif kaydedilmedi.', 'danger')
                    return redirect(url_for('add_deal'))
                db.session.flush()
                # new_items burada explicit veriliyor - deal.items (henuz
                # yuklenmemis bir iliski) okumak, Neon'a gereksiz bir
                # SELECT round-trip'i (~300-450ms) daha acardi.
                deal.calculate_totals(items=new_items)

                # Is 3: yapisal Odeme Sekli - deal.value hesaplandiktan SONRA
                # dogrulanir (tutar tipi pesinat, genel toplami asamaz).
                odeme_values, odeme_errors = _parse_odeme_sekli_form(request.form, deal.value)
                if odeme_errors:
                    db.session.rollback()
                    for err in odeme_errors:
                        flash(err, 'danger')
                    return redirect(url_for('add_deal'))
                deal.odeme_vade_gun = odeme_values['odeme_vade_gun']
                deal.pesinat_tipi = odeme_values['pesinat_tipi']
                deal.pesinat_deger = odeme_values['pesinat_deger']
                deal.bakiye_zamani = odeme_values['bakiye_zamani']
                deal.pesinat_orani = odeme_values['pesinat_orani_sync']

                reminder = Reminder(
                    customer_id=deal.customer_id,
                    deal_id=deal.id,
                    title=f'Teklif Süresi Doluyor: {deal.title}',
                    message=f'{deal.display_no} teklifinin geçerlilik süresi {deal.valid_until.strftime("%d.%m.%Y")} tarihinde doluyor.',
                    remind_date=deal.valid_until - timedelta(days=1)
                )
                db.session.add(reminder)
                db.session.commit()
            except Exception:
                db.session.rollback()
                _sessiz_hata_kaydet()  # 2026-12-23 (Paket 54): artik iz birakir
                flash('Teklif oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('add_deal'))

            flash(f'Teklif oluşturuldu! KDV dahil: {deal.value:,.2f} {deal.para_birimi_sembol}', 'success')
            if numune_errors:
                flash('Bazı numune görselleri kaydedilemedi: ' + '; '.join(numune_errors), 'warning')
            return redirect(url_for('deal_detail', id=deal.id))
        # Not: customers listesi burada kasitli olarak cekilmiyor - form
        # merkezi musteri arama bilesenini (customer-search.js) kullaniyor,
        # 1690+ satirlik bir <select> hic render edilmiyor (performans).
        teklif_yardimci = _get_teklif_yardimci_config()
        return render_template('add_deal.html', today=datetime.now().date(),
                             expire_date=datetime.now().date() + timedelta(days=7),
                             teklif_yardimci_enabled=teklif_yardimci.enabled,
                             teklif_yardimci_katalog=_teklif_yardimci_catalog_json(),
                             kese_olcu=_kese_olcu_json(),
                             company_settings=_get_company_settings())

    @app.route('/deals/<int:id>')
    @login_required
    def deal_detail(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi görüntüleme yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))
        return render_template('deal_detail.html', deal=deal, company_settings=_get_company_settings())

    @app.route('/deals/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_deal(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi düzenleme yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))
        if deal.stage == 'kazanilan':
            flash('Bu teklif onaylanmış ve üretime aktarılmış, kalemleri artık düzenlenemez.', 'danger')
            return redirect(url_for('deal_detail', id=id))
        if request.method == 'POST':
            # Is 3: title artik musteri adindan otomatik geldigi icin
            # duzenleme formundan degistirilmiyor.
            deal.stage = request.form['stage']
            deal.probability = int(request.form.get('probability', 0))
            # 2026-11-27 (Paket 45): ihracat kutucugu isaretliyse KDV %0
            deal.ihracat = request.form.get('ihracat') == '1'
            deal.vat_rate = 0.0 if deal.ihracat else float(request.form.get('vat_rate', 20))
            deal.expected_close = datetime.strptime(request.form['expected_close'], '%Y-%m-%d').date() if request.form.get('expected_close') else None
            deal.valid_until = datetime.strptime(request.form['valid_until'], '%Y-%m-%d').date() if request.form.get('valid_until') else None
            deal.notes = request.form.get('notes')
            deal.ic_not = request.form.get('ic_not', '').strip() or None
            deal.vade_gun = request.form.get('vade_gun', '').strip() or None
            deal.pesinat = request.form.get('pesinat', '').strip() or None
            deal.bakiye_odemesi = request.form.get('bakiye_odemesi', '').strip() or None
            deal.odeme_yontemi = ','.join(request.form.getlist('odeme_yontemi')) or None
            # B7: isteğe bağlı Peşinat/Bakiye tarihi - mevcut pesinat_tarihi/
            # bakiye_tarihi kolonlari (İş D'de eklenmişti) teklif asamasinda
            # da doldurulabilsin diye - approve_deal() zaten zorunlu kiliyor,
            # burada SADECE erken/istege bagli giris icin.
            pesinat_tarihi_raw = request.form.get('pesinat_tarihi', '').strip()
            bakiye_tarihi_raw = request.form.get('bakiye_tarihi', '').strip()
            if pesinat_tarihi_raw:
                deal.pesinat_tarihi = datetime.strptime(pesinat_tarihi_raw, '%Y-%m-%d').date()
            if bakiye_tarihi_raw:
                deal.bakiye_tarihi = datetime.strptime(bakiye_tarihi_raw, '%Y-%m-%d').date()

            para_birimi = request.form.get('para_birimi', 'TRY').strip().upper()
            if para_birimi not in ('TRY', 'EUR', 'USD', 'GBP'):
                para_birimi = 'TRY'
            kullanilan_kur_raw = request.form.get('kullanilan_kur', '').strip()
            _eski_kurlar = (deal.para_birimi, deal.kullanilan_kur, deal.pdf_kur_usd, deal.pdf_kur_eur, deal.pdf_kur_gbp)
            deal.para_birimi = para_birimi
            deal.kullanilan_kur = float(kullanilan_kur_raw) if kullanilan_kur_raw and para_birimi != 'TRY' else None
            deal.kur_usd, deal.kur_eur, deal.kur_tarihi, deal.kur_turu = _parse_kalem_doviz_form(request.form, para_birimi)
            # 2026-11-27 (Paket 45): PDF'teki USD/EUR/GBP fiyatlari icin diger kurlar;
            # kurlardan biri degistiyse kurun gunu bugun olur.
            for _alan, _deger in _parse_pdf_kurlari(request.form, para_birimi).items():
                setattr(deal, _alan, _deger)
            if para_birimi == 'TRY':
                deal.pdf_kur_tarihi = None
            elif deal.pdf_kur_tarihi is None or _eski_kurlar != (deal.para_birimi, deal.kullanilan_kur, deal.pdf_kur_usd,
                                                                  deal.pdf_kur_eur, deal.pdf_kur_gbp):
                deal.pdf_kur_tarihi = datetime.now().date()
            deal.varsayilan_termin_gun = _parse_termin_gun(request.form.get('varsayilan_termin_gun'))

            DealItem.query.filter_by(deal_id=id).delete()
            i = 0
            new_items = []
            numune_errors = []
            for i in _form_satir_indeksleri(request.form):  # 2026-11-02: silinen satirdan sonrakiler kaybolmasin
                qty = float(request.form[f'qty_{i}'])
                price = float(request.form[f'price_{i}'])
                teslim_tarihi_raw = request.form.get(f'teslim_tarihi_{i}', '').strip()
                # Is 3: yeni dosya yuklendiyse onu kullan; yuklenmediyse
                # (kalem duzenlemede daha once yuklenmis olabilir) mevcut
                # yolu (existing_numune_gorseli_i hidden alani) koru - kalemler
                # her duzenlemede silinip yeniden olusturuldugu icin bu
                # alan olmadan mevcut gorsel sessizce kaybolurdu.
                numune_path, numune_error = _save_uploaded_image(
                    request.files.get(f'numune_gorseli_{i}'), 'numune'
                )
                if numune_error:
                    numune_errors.append(f'{i + 1}. kalem: {numune_error}')
                elif not numune_path:
                    numune_path = request.form.get(f'existing_numune_gorseli_{i}', '').strip() or None
                item = DealItem(description=request.form[f'desc_{i}'], quantity=qty, unit=request.form.get(f'unit_{i}', 'adet'),
                               unit_price=price, total_price=qty * price,
                               urun_tipi=request.form.get(f'urun_tipi_{i}', 'uretim'),
                               kagit_cinsi=metin_temiz(request.form.get(f'kagit_cinsi_{i}')),
                               boy=metin_temiz(request.form.get(f'boy_{i}')),
                               en=metin_temiz(request.form.get(f'en_{i}')),
                               korugu=metin_temiz(request.form.get(f'korugu_{i}')),
                               renk=metin_temiz(request.form.get(f'renk_{i}')),
                               teslim_tarihi=datetime.strptime(teslim_tarihi_raw, '%Y-%m-%d').date() if teslim_tarihi_raw else None,
                               numune_gorseli=numune_path,
                               para_birimi=_parse_item_para_birimi(request.form, i, para_birimi),
                               termin_gun=_parse_termin_gun(request.form.get(f'termin_gun_{i}')),
                               kese_gramaj=_parse_kese_gramaj(request.form.get(f'kese_gramaj_{i}')),
                               koli_tipi=_parse_koli_tipi(request.form.get(f'koli_tipi_{i}')),
                               deal_id=deal.id)
                db.session.add(item)
                new_items.append(item)

            if not new_items:
                # 2026-11-02: duzenlemede kalemler sifirlanmasin (eski kalemler korunur)
                db.session.rollback()
                flash('Teklifte en az bir kalem olmalı — değişiklikler kaydedilmedi, eski kalemler korundu.', 'danger')
                return redirect(url_for('edit_deal', id=id))
            db.session.flush()
            # new_items explicit veriliyor - performans denetimi (bkz. add_deal,
            # commit 153bc85): self.items okumak gereksiz bir SELECT daha acardi.
            deal.calculate_totals(items=new_items)

            # Is 3: yapisal Odeme Sekli - bkz. add_deal'daki ayni mantik.
            odeme_values, odeme_errors = _parse_odeme_sekli_form(request.form, deal.value)
            if odeme_errors:
                db.session.rollback()
                for err in odeme_errors:
                    flash(err, 'danger')
                return redirect(url_for('edit_deal', id=id))
            deal.odeme_vade_gun = odeme_values['odeme_vade_gun']
            deal.pesinat_tipi = odeme_values['pesinat_tipi']
            deal.pesinat_deger = odeme_values['pesinat_deger']
            deal.bakiye_zamani = odeme_values['bakiye_zamani']
            deal.pesinat_orani = odeme_values['pesinat_orani_sync']

            db.session.commit()
            flash('Teklif güncellendi!', 'success')
            if numune_errors:
                flash('Bazı numune görselleri kaydedilemedi: ' + '; '.join(numune_errors), 'warning')
            return redirect(url_for('deal_detail', id=id))
        teklif_yardimci = _get_teklif_yardimci_config()
        return render_template('edit_deal.html', deal=deal,
                             teklif_yardimci_enabled=teklif_yardimci.enabled,
                             teklif_yardimci_katalog=_teklif_yardimci_catalog_json(),
                             kese_olcu=_kese_olcu_json(),
                             company_settings=_get_company_settings())

    @app.route('/deals/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_deal(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi silme yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))

        blockers = []
        if deal.production:
            blockers.append('üretim')
        if Commission.query.filter_by(deal_id=id).first():
            blockers.append('prim')
        if deal.invoices:
            blockers.append('fatura')
        if deal.statements:
            blockers.append('cari ekstre')

        if blockers:
            flash(
                'Bu teklife bağlı ' + ', '.join(blockers) + ' kaydı var, '
                'önce onları silin veya bu teklifi silemezsiniz.', 'danger'
            )
            return redirect(url_for('deal_detail', id=id))

        Reminder.query.filter_by(deal_id=id).delete()
        Task.query.filter_by(deal_id=id).delete()
        db.session.delete(deal)
        db.session.commit()
        flash('Teklif silindi!', 'success')
        return redirect(url_for('deals'))

    @app.route('/deals/<int:id>/onaylanmadi', methods=['POST'])
    @login_required
    def deal_onaylanmadi(id):
        """2026-12-01 (Paket 47): teklif listesinden, teklifi acmadan 'Onaylanmadi'.
        Duzenle > Durum: Kaybedilen ile AYNI sonuc - sadece stage='kaybedilen' olur,
        baska alan degismez. Sadece acik teklifler (yeni/iletisim/teklif/muzakere);
        onaylanmis (kazanilan), zaten kaybedilen ve revize edilmis teklif degismez.
        Geri almak icin: Duzenle > Durum."""
        deal = Deal.query.get_or_404(id)
        geri = dict(tab=request.form.get('tab') or 'aktif', page=request.form.get('page') or 1)
        for anahtar in ('search', 'stage'):
            if request.form.get(anahtar):
                geri[anahtar] = request.form.get(anahtar)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi değiştirme yetkiniz yok.', 'danger')
            return redirect(url_for('deals', **geri))
        if deal.stage in ('kazanilan', 'kaybedilen', 'revize'):
            flash(f'{deal.display_no} açık bir teklif değil, durumu değiştirilmedi.', 'warning')
            return redirect(url_for('deals', **geri))
        deal.stage = 'kaybedilen'
        db.session.commit()
        flash(f'{deal.display_no} ({deal.title}) onaylanmadı olarak işaretlendi, Kaybedilen sekmesine taşındı. '
              f'Geri almak için teklifi Düzenle > Durum\'dan değiştirebilirsiniz.', 'success')
        return redirect(url_for('deals', **geri))

    @app.route('/deals/<int:id>/pdf')
    @login_required
    def deal_pdf(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifin PDF\'ini görüntüleme yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))
        # PAKET B Is B5 (2026-10-14): ?lang=en ile Ingilizce PDF - SADECE
        # yeni tasarimda calisir (generate_deal_pdf icindeki KARAR: Klasik
        # secilmisse lang yok sayilir, hep TR basilir).
        lang = request.args.get('lang', 'tr')
        if lang not in ('tr', 'en'):
            lang = 'tr'
        pdf = generate_deal_pdf(deal, lang=lang)

        # Teklifler klasörünü oluştur (yoksa)
        teklifler_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'Teklifler')
        os.makedirs(teklifler_dir, exist_ok=True)

        # Dosya adını teklif başlığından oluştur (Türkçe karakterleri temizle)
        safe_title = deal.title.replace(' ', '_').replace('ı', 'i').replace('ğ', 'g').replace('ü', 'u').replace('ş', 's').replace('ö', 'o').replace('ç', 'c')
        lang_suffix = '_EN' if lang == 'en' else ''
        filename = f'teklif_{safe_title}{lang_suffix}_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'
        filepath = os.path.join(teklifler_dir, filename)
        
        # PDF'i dosyaya kaydet
        with open(filepath, 'wb') as f:
            f.write(pdf.read())
        pdf.seek(0)
        
        # Dosyayı kullanıcıya gönder (indir)
        return send_file(filepath, as_attachment=True, download_name=filename)

    @app.route('/deals/<int:id>/revise', methods=['POST'])
    @login_required
    def revise_deal(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi revize etme yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))

        # delete_deal'daki ayni kontrol: bagli Production/Commission/Invoice/
        # CustomerStatement varken teklif revize edilirse, bu kayitlar eski
        # (artik stage='revize' olan, "kazanilan" filtresine girmeyen)
        # deal_id'ye sessizce bagli kalirdi - prim/rapor sorgularinda
        # gorunmez hale gelirlerdi. Bu durumda revizyon engellenir.
        blockers = []
        if deal.production:
            blockers.append('üretim')
        if Commission.query.filter_by(deal_id=id).first():
            blockers.append('prim')
        if deal.invoices:
            blockers.append('fatura')
        if deal.statements:
            blockers.append('cari ekstre')
        if blockers:
            flash(
                'Bu teklife bağlı ' + ', '.join(blockers) + ' kaydı var, '
                'bu yüzden revize edilemez (bağlı kayıtlar eski tekliften kopar). '
                'Gerekirse önce bu kayıtları inceleyin.', 'danger'
            )
            return redirect(url_for('deal_detail', id=id))

        today = datetime.now().date()
        # Is 3: revize teklif ayni (temizlenmis) musteri adiyla devam eder,
        # eski karisik "(Revize N)" suffix mantigi kaldirildi - tekilligi
        # artik deal_no sagliyor.
        new_deal = Deal(
            deal_no=_next_deal_no(),
            title=deal.title, stage='teklif', probability=deal.probability,
            deal_date=today, expected_close=deal.expected_close, valid_until=today + timedelta(days=7),
            vat_rate=deal.vat_rate, notes=f"Revize. Orijinal: {deal.display_no}. {deal.notes or ''}".strip(),
            para_birimi=deal.para_birimi, kullanilan_kur=deal.kullanilan_kur,
            kur_usd=deal.kur_usd, kur_eur=deal.kur_eur,
            kur_tarihi=deal.kur_tarihi, kur_turu=deal.kur_turu,
            pdf_kur_usd=deal.pdf_kur_usd, pdf_kur_eur=deal.pdf_kur_eur, pdf_kur_gbp=deal.pdf_kur_gbp,
            pdf_kur_tarihi=deal.pdf_kur_tarihi, ihracat=deal.ihracat,  # 2026-11-27 (Paket 45)
            varsayilan_termin_gun=deal.varsayilan_termin_gun,
            customer_id=deal.customer_id,
            user_id=deal.user_id
        )
        db.session.add(new_deal)
        db.session.flush()
        for item in deal.items:
            db.session.add(DealItem(description=item.description, quantity=item.quantity, unit=item.unit,
                                   unit_price=item.unit_price, total_price=item.total_price,
                                   urun_tipi=item.urun_tipi,
                                   kagit_cinsi=metin_temiz(item.kagit_cinsi), boy=metin_temiz(item.boy),
                                   en=metin_temiz(item.en), renk=metin_temiz(item.renk),
                                   para_birimi=item.para_birimi, termin_gun=item.termin_gun,
                                   # 2026-10-26: korugu ve numune gorseli revizede
                                   # kayboluyordu - kese no/koli ile birlikte tasiniyor.
                                   korugu=metin_temiz(item.korugu), numune_gorseli=item.numune_gorseli,
                                   kese_gramaj=item.kese_gramaj, koli_tipi=item.koli_tipi,
                                   teslim_tarihi=item.teslim_tarihi, deal_id=new_deal.id))
        db.session.flush()
        new_deal.calculate_totals()
        deal.stage = 'revize'
        db.session.commit()
        flash(f'Revize teklif oluşturuldu! KDV dahil: {new_deal.value:,.2f} ₺', 'success')
        return redirect(url_for('deal_detail', id=new_deal.id))

    _TEKRAR_ISARET = re.compile(r"Tekrar sipariş: TKL-\d+'den kopyalandı \(#(\d+)\)")

    @app.route('/deals/<int:id>/tekrar-siparis', methods=['POST'])
    @login_required
    def tekrar_siparis(id):
        """2026-10-27 (Tekrar Siparis): kazanilan bir siparisin kopyasini YENI
        TEKLIF olarak acar (eski siparis DEGISMEZ). Kopyalanan: musteri,
        kalemler (miktar, fiyat, olcu, kagit, kese no, koli, termin, numune
        gorseli), odeme SEKLI (pesinat orani/vade). Kopyalanmayan: odeme
        TARIHLERI (yeni siparis daha acilmadan 'gecikmis' gorunmesin), kalem
        teslim tarihi, beklenen kapanis. Dovizli tekliflerde kur bugunun
        TCMB kuruyla yenilenir (alinamazsa eski kur + uyari). Kaynak, ic
        nota '(#id)' isaretiyle yazilir - onayda eski uretimin tasarim
        gorseli yeni uretime bu isaretle tasinir. Yeni teklif teklif olarak
        kalir; duzenleme ekrani acilir."""
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu sipariş için tekrar sipariş açma yetkiniz yok.', 'danger')
            return redirect(request.referrer or url_for('siparisler_sayfa'))
        if deal.stage != 'kazanilan':
            flash('Tekrar sipariş sadece onaylanmış (kazanılan) siparişlerden açılabilir.', 'warning')
            return redirect(request.referrer or url_for('siparisler_sayfa'))
        # cift tiklama korumasi
        son = Deal.query.filter(Deal.customer_id == deal.customer_id,
                                Deal.created_at >= datetime.utcnow() - timedelta(seconds=30)).first()
        if son and son.id != deal.id:
            flash(f'{son.display_no} az önce zaten oluşturuldu.', 'info')
            return redirect(url_for('edit_deal', id=son.id))

        today = datetime.now().date()
        uyarilar = []
        kullanilan_kur, kur_usd, kur_eur, kur_tarihi, kur_turu = (deal.kullanilan_kur, deal.kur_usd, deal.kur_eur,
                                                                   deal.kur_tarihi, deal.kur_turu)
        if deal.para_birimi and deal.para_birimi != 'TRY':
            k = fetch_tcmb_rate(deal.para_birimi)
            if k:
                kullanilan_kur = k
            else:
                uyarilar.append(f'{deal.para_birimi} kuru TCMB\'den alınamadı — eski kur kaldı, kontrol edin.')
        kalem_dovizleri = {i.para_birimi for i in deal.items if i.para_birimi and i.para_birimi != 'TRY'}
        if kalem_dovizleri:
            yeni_usd = fetch_tcmb_rate('USD') if 'USD' in kalem_dovizleri else kur_usd
            yeni_eur = fetch_tcmb_rate('EUR') if 'EUR' in kalem_dovizleri else kur_eur
            if ('USD' in kalem_dovizleri and not yeni_usd) or ('EUR' in kalem_dovizleri and not yeni_eur):
                uyarilar.append('Kalem dövizi kuru TCMB\'den alınamadı — eski kur kaldı, kontrol edin.')
            else:
                kur_usd, kur_eur, kur_tarihi, kur_turu = yeni_usd, yeni_eur, today, 'tcmb'

        # 2026-11-27 (Paket 45): PDF'teki diger para birimi kurlari da bugunun
        # TCMB kuruyla yenilenir (alinamazsa eskisi kalir).
        pdf_kurlari = {f'pdf_kur_{k.lower()}': getattr(deal, f'pdf_kur_{k.lower()}') for k in ('USD', 'EUR', 'GBP')}
        pdf_kurlari['pdf_kur_tarihi'] = deal.pdf_kur_tarihi
        if deal.para_birimi and deal.para_birimi != 'TRY':
            for k in ('USD', 'EUR', 'GBP'):
                if k != deal.para_birimi:
                    yeni_k = fetch_tcmb_rate(k)
                    if yeni_k:
                        pdf_kurlari[f'pdf_kur_{k.lower()}'] = yeni_k
            pdf_kurlari['pdf_kur_tarihi'] = today

        # Odeme sekli: yapisal alan yoksa (eski onaylilar) orandan uretilir.
        pesinat_tipi, pesinat_deger = deal.pesinat_tipi, deal.pesinat_deger
        if not pesinat_tipi and deal.pesinat_orani is not None:
            pesinat_tipi = 'yok' if deal.pesinat_orani == 0 else 'yuzde'
            pesinat_deger = None if deal.pesinat_orani == 0 else deal.pesinat_orani
        isaret = f"Tekrar sipariş: {deal.display_no}'den kopyalandı (#{deal.id})."
        try:
            yeni = Deal(
                deal_no=_next_deal_no(), title=_customer_full_name(deal.customer) if deal.customer else deal.title,
                stage='teklif', probability=deal.probability, deal_date=today, expected_close=None,
                valid_until=today + timedelta(days=7), vat_rate=deal.vat_rate, notes=deal.notes,
                ic_not=(isaret + (f' {deal.ic_not}' if deal.ic_not else '')),
                vade_gun=deal.vade_gun, pesinat=deal.pesinat, bakiye_odemesi=deal.bakiye_odemesi,
                odeme_vade_gun=deal.odeme_vade_gun, pesinat_tipi=pesinat_tipi, pesinat_deger=pesinat_deger,
                bakiye_zamani=deal.bakiye_zamani, odeme_yontemi=deal.odeme_yontemi,
                pesinat_tarihi=None, bakiye_tarihi=None,
                para_birimi=deal.para_birimi or 'TRY', kullanilan_kur=kullanilan_kur,
                kur_usd=kur_usd, kur_eur=kur_eur, kur_tarihi=kur_tarihi, kur_turu=kur_turu,
                **pdf_kurlari, ihracat=deal.ihracat,
                varsayilan_termin_gun=deal.varsayilan_termin_gun,
                customer_id=deal.customer_id, user_id=current_user.id,
            )
            db.session.add(yeni)
            db.session.flush()
            yeni_kalemler = []
            for item in sorted(deal.items, key=lambda x: x.id):
                k = DealItem(description=item.description, quantity=item.quantity, unit=item.unit,
                             unit_price=item.unit_price, total_price=(item.quantity or 0) * (item.unit_price or 0),
                             urun_tipi=item.urun_tipi, kagit_cinsi=metin_temiz(item.kagit_cinsi),
                             boy=metin_temiz(item.boy), en=metin_temiz(item.en),
                             korugu=metin_temiz(item.korugu), renk=metin_temiz(item.renk), teslim_tarihi=None,
                             numune_gorseli=item.numune_gorseli, para_birimi=item.para_birimi,
                             termin_gun=item.termin_gun, kese_gramaj=item.kese_gramaj, koli_tipi=item.koli_tipi,
                             deal_id=yeni.id)
                db.session.add(k)
                yeni_kalemler.append(k)
            db.session.flush()
            yeni.calculate_totals(items=yeni_kalemler)
            # pesinat_orani teklif asamasinda yapisal alandan senkronlanir
            if pesinat_tipi == 'yok':
                yeni.pesinat_orani = 0.0
            elif pesinat_tipi == 'yuzde' and pesinat_deger is not None:
                yeni.pesinat_orani = float(pesinat_deger)
            elif pesinat_tipi == 'tutar' and pesinat_deger is not None and yeni.value:
                yeni.pesinat_orani = float(pesinat_deger) / yeni.value * 100
            db.session.add(Reminder(
                customer_id=yeni.customer_id, deal_id=yeni.id, title=f'Teklif Süresi Doluyor: {yeni.title}',
                message=f'{yeni.display_no} teklifinin geçerlilik süresi {yeni.valid_until.strftime("%d.%m.%Y")} tarihinde doluyor.',
                remind_date=yeni.valid_until - timedelta(days=1)))
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('Tekrar sipariş oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(request.referrer or url_for('siparisler_sayfa'))

        eski_tarih = (deal.deal_date or (deal.created_at.date() if deal.created_at else None))
        flash(f'{yeni.display_no} tekrar sipariş teklifi oluşturuldu ({deal.display_no} kopyası). '
              f'Fiyatlar {eski_tarih.strftime("%d.%m.%Y") if eski_tarih else "eski"} tarihli siparişten alındı — '
              f'güncel mi kontrol edip kaydedin. Ödeme tarihleri onayda sorulacak.', 'warning')
        for u in uyarilar:
            flash(u, 'warning')
        return redirect(url_for('edit_deal', id=yeni.id))

    @app.route('/deals/<int:id>/approve', methods=['GET', 'POST'])
    @login_required
    def approve_deal(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklifi onaylama yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))

        if request.method == 'POST':
            # Is D: odeme takvimi zorunlu - pesinat orani, pesinat tarihi ve
            # bakiye tarihi girilmeden teklif uretime aktarilamaz.
            pesinat_orani_raw = request.form.get('pesinat_orani', '').strip()
            pesinat_tarihi_raw = request.form.get('pesinat_tarihi', '').strip()
            bakiye_tarihi_raw = request.form.get('bakiye_tarihi', '').strip()
            # 2026-10-27 (Odeme paketi): pesinat durumu - 'alindi' (odeme
            # siparise bagli kaydedilir, hatirlatma acilmaz), 'alinacak'
            # (beklenen tarih, eski davranis), 'yok' (oran 0).
            pesinat_durumu = request.form.get('pesinat_durumu', '').strip()

            form_errors = []
            if pesinat_durumu not in ('alindi', 'alinacak', 'yok'):
                form_errors.append('Peşinat durumu seçilmelidir (Alındı / Alınacak / Peşinat yok).')
            if pesinat_durumu == 'yok':
                pesinat_orani_raw = '0'
                if not pesinat_tarihi_raw:
                    pesinat_tarihi_raw = bakiye_tarihi_raw
            pesinat_orani = None
            if not pesinat_orani_raw:
                form_errors.append('Peşinat oranı girilmelidir.')
            else:
                try:
                    pesinat_orani = float(pesinat_orani_raw)
                    if not (0 <= pesinat_orani <= 100):
                        form_errors.append('Peşinat oranı 0-100 arasında olmalıdır.')
                except ValueError:
                    form_errors.append('Peşinat oranı geçerli bir sayı olmalıdır.')
            if not pesinat_tarihi_raw:
                form_errors.append('Peşinat ödeme tarihi girilmelidir.')
            if not bakiye_tarihi_raw:
                form_errors.append('Bakiye ödeme tarihi girilmelidir.')

            if form_errors:
                for err in form_errors:
                    flash(err, 'danger')
                prev_sales = Deal.query.filter(Deal.customer_id == deal.customer_id, Deal.stage == 'kazanilan', Deal.id != deal.id).count()
                suggested_rate = 1.5 if prev_sales == 0 else 1.0
                return render_template('approve_deal.html', deal=deal, suggested_rate=suggested_rate,
                                        form_data=request.form, kayitli_odeme=deal.paid_amount)

            try:
                deal.pesinat_orani = pesinat_orani
                deal.pesinat_tarihi = datetime.strptime(pesinat_tarihi_raw, '%Y-%m-%d').date()
                deal.bakiye_tarihi = datetime.strptime(bakiye_tarihi_raw, '%Y-%m-%d').date()

                deal.stage = 'kazanilan'
                deal.user_id = current_user.id

                production = Production(deal_id=deal.id, status='uretimde', start_date=datetime.now().date(),
                                         due_date=deal.expected_close)
                # 2026-10-27 (Tekrar Siparis): kaynak siparisin uretimindeki
                # ozel tasarim gorseli (override) yeni uretime tasinir.
                _m = _TEKRAR_ISARET.search(deal.ic_not or '')
                if _m:
                    _kaynak = Deal.query.get(int(_m.group(1)))
                    if _kaynak and _kaynak.production and _kaynak.production.tasarim_gorseli_override:
                        production.tasarim_gorseli_override = _kaynak.production.tasarim_gorseli_override
                db.session.add(production)
                db.session.flush()

                # Teklif kalemlerinden ProductionItem'ları oluştur. Teklifte zaten
                # girilmis kagit_cinsi/boy/en/renk varsa is emrine on-doldurma
                # olarak kopyalanir (atolyenin ayni bilgiyi elden tekrar girmesi
                # gerekmesin diye) - yine de is emri sayfasindan duzenlenebilir.
                from app.kalem_belge import _hizmet_mi
                is_emri_kalem_sayisi = 0
                for item in deal.items:
                    # 2026-11-02: klise bedeli / nakliye / kargo is emrine
                    # GIRMEZ - sadece faturaya gelir (fatura formunda duzenlenebilir).
                    if _hizmet_mi(item.description):
                        continue
                    # 2026-11-27 (Paket 45): eski kayitlardaki 'None' metni is emrine tasinmaz
                    _boy, _en = metin_temiz(item.boy), metin_temiz(item.en)
                    olcu = None
                    if _boy and _en:
                        olcu = f'{_boy}x{_en}'
                    elif _boy or _en:
                        olcu = _boy or _en
                    prod_item = ProductionItem(
                        production_id=production.id,
                        deal_item_id=item.id,
                        description=item.description,
                        planned_quantity=item.quantity,
                        produced_quantity=0,
                        unit=item.unit,
                        status='bekleniyor',
                        urun_tipi=item.urun_tipi,
                        ticaret_durumu='siparis_edildi' if item.urun_tipi == 'ticaret' else None,
                        kagit_tipi=metin_temiz(item.kagit_cinsi),
                        olcu=olcu,
                        baski_bilgisi=metin_temiz(item.renk)
                    )
                    db.session.add(prod_item)
                    is_emri_kalem_sayisi += 1
                if is_emri_kalem_sayisi == 0:
                    # siparisin tamami hizmet (or. sadece klise) - atolyeye dusmez
                    production.status = 'hazir'

                statement = CustomerStatement(customer_id=deal.customer_id, deal_id=deal.id, type='borc', amount=deal.value,
                                             description=f'Satış: {deal.title} (KDV Dahil: {deal.value:,.2f} ₺)')
                db.session.add(statement)

                # 2026-10-27 (Odeme paketi): 'Alindi' - pesinat siparise bagli
                # odeme olarak kaydedilir; daha once (teklif asamasinda)
                # girilmis odeme varsa SADECE eksik kismi eklenir, tamamsa
                # yeni kayit ACILMAZ (cift sayim olmasin).
                pesinat_odeme = None
                if pesinat_durumu == 'alindi' and pesinat_orani:
                    pes_tutar = round(deal.value * pesinat_orani / 100, 2)
                    eksik = round(pes_tutar - deal.paid_amount, 2)
                    if eksik > 0.01:
                        pesinat_odeme = Payment(
                            customer_id=deal.customer_id, deal_id=deal.id, amount=eksik,
                            payment_date=deal.pesinat_tarihi, status='odendi',
                            payment_method=request.form.get('pesinat_yontemi') or None,
                            notes='Onay sırasında alınan peşinat', user_id=current_user.id)
                        db.session.add(pesinat_odeme)
                        db.session.flush()
                        db.session.add(CustomerStatement(
                            customer_id=deal.customer_id, payment_id=pesinat_odeme.id, type='alacak',
                            amount=eksik, description=f'Tahsilat: {deal.display_no} (Peşinat - onay)'))

                # Manuel prim oranını al
                manual_rate = request.form.get('commission_rate')
                if manual_rate:
                    rate = float(manual_rate)
                    customer_type = 'manuel'
                else:
                    prev_sales = Deal.query.filter(Deal.customer_id == deal.customer_id, Deal.stage == 'kazanilan', Deal.id != deal.id).count()
                    is_new = prev_sales == 0
                    rate = 1.5 if is_new else 1.0
                    customer_type = 'yeni' if is_new else 'eski'

                commission_amount = deal.subtotal * (rate / 100)

                commission = Commission(
                    user_id=current_user.id,
                    deal_id=deal.id,
                    sale_amount=deal.subtotal,
                    rate=rate,
                    amount=commission_amount,
                    customer_type=customer_type,
                    status='odenmedi',
                    manual_rate=rate if manual_rate else None
                )
                db.session.add(commission)
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Teklif onaylanırken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('approve_deal', id=id))

            _sync_payment_reminders_for_today(deal_ids=[deal.id])
            flash(f'Teklif onaylandı! Üretime aktarıldı. Prim: %{rate} = {commission_amount:,.2f} ₺', 'success')
            if pesinat_odeme:
                flash(f'Peşinat {format_price_tr(pesinat_odeme.amount)} ödeme olarak kaydedildi ve siparişe bağlandı.', 'success')
            return redirect(url_for('production_detail', id=production.id))
        
        # GET isteği - onay formu göster
        prev_sales = Deal.query.filter(Deal.customer_id == deal.customer_id, Deal.stage == 'kazanilan', Deal.id != deal.id).count()
        is_new = prev_sales == 0
        suggested_rate = 1.5 if is_new else 1.0
        
        return render_template('approve_deal.html', deal=deal, suggested_rate=suggested_rate,
                               oneri=_onay_odeme_onerisi(deal), kayitli_odeme=deal.paid_amount)

    @app.route('/api/customers/<int:customer_id>/uretim-oneri')
    @login_required
    def customer_uretim_oneri(customer_id):
        """Is 8 madde 1: musterinin AKTIF (henuz teslim edilmemis) Production
        kayitlarina bagli Gunluk Uretim (DailyProductionOutput) kayitlarinin
        TOPLAM kg'sini doner - Fatura olusturma formunda kalemin miktar
        alanina otomatik ONERI olarak doldurulur (elle degistirilebilir).
        Hic veri yoksa total=0 doner, JS bu durumda hicbir alani doldurmaz."""
        customer = Customer.query.get_or_404(customer_id)
        active_production_ids = [
            p.id for p in Production.query.join(Deal).filter(Deal.customer_id == customer.id).all()
            if not p.is_delivered
        ]
        if not active_production_ids:
            return jsonify({'total_kg': 0})
        total_kg = db.session.query(db.func.sum(DailyProductionOutput.toplam_kg)).filter(
            DailyProductionOutput.production_id.in_(active_production_ids)
        ).scalar() or 0
        return jsonify({'total_kg': total_kg})

    @app.route('/api/customers/summary')
    @login_required
    def customers_summary():
        """Is 6: Aninda Musteri Arama - tarayicida TUTULACAK hafif musteri
        ozeti. Arama artik sunucuya her tus basisinda istek atmiyor, bu
        endpoint sayfa acilisinda (ve versiyon degisince) BIR KEZ cekilir.
        ETag = musteri sayisi + en son updated_at hash'i - herhangi bir
        musteri eklenince/degisince/silinince (Is 8 birlestirme dahil,
        cunku birlestirme de customer.updated_at'i veya sayisini degistirir)
        otomatik degisir, tarayici bir sonraki fetch'te yeniden indirir."""
        # Performans: ilk yuklemede (tarayicida henuz onbellek yok, yani
        # If-None-Match gelmiyor) versiyon kontrol sorgusu ATLANIR - zaten
        # karsilastirilacak bir etag olmadigindan bu sorgu bos yere 1 Neon
        # round-trip'i (olcum: ~1.1s) harcar. Etag, SONRASINDA asil veriden
        # (ekstra sorgu gerekmeden) hesaplanir. If-None-Match GELDIYSE (ikinci+
        # yuklemeler) once bu ucuz sorguyla 304 donulebilsin diye kontrol edilir -
        # boylece veri degismemisse 400KB'lik payload hic cekilmez/aktarilmaz.
        if_none_match = request.headers.get('If-None-Match')
        etag = None
        if if_none_match:
            version_row = db.session.query(
                db.func.count(Customer.id), db.func.max(Customer.updated_at)
            ).filter(Customer.status != 'musteri_degil').one()
            etag = hashlib.md5(f'{version_row[0]}-{version_row[1]}'.encode()).hexdigest()
            if if_none_match == etag:
                return '', 304

        # Performans: sadece gereken sutunlar cekiliyor (notes/created_at
        # gibi kullanilmayan alanlar yok) - 1582 satirda tam Customer
        # objesi yerine bu, veri transferini onemli olcude azaltiyor.
        customers = Customer.query.with_entities(
            Customer.id, Customer.first_name, Customer.last_name, Customer.company_name,
            Customer.phone, Customer.email, Customer.tax_id, Customer.musteri_no,
            Customer.owner_user_id, Customer.address, Customer.company_address, Customer.updated_at
        ).filter(Customer.status != 'musteri_degil').all()
        if etag is None:
            max_updated = max((c.updated_at for c in customers), default=None)
            etag = hashlib.md5(f'{len(customers)}-{max_updated}'.encode()).hexdigest()
        old_names_map = {}
        for cid, name in db.session.query(CustomerOldName.customer_id, CustomerOldName.eski_ad).all():
            old_names_map.setdefault(cid, []).append(name)

        data = []
        for c in customers:
            name_part = ' '.join(filter(None, [c.first_name, c.last_name]))
            display_name = (f'{c.company_name} - {name_part}' if name_part else c.company_name) if c.company_name else (name_part or 'İsimsiz Müşteri')
            data.append({
                'id': c.id, 'name': display_name, 'company_name': c.company_name or '',
                'phone': c.phone or '', 'email': c.email or '', 'tax_id': c.tax_id or '',
                'musteri_no': c.musteri_no or '', 'city': extract_customer_city(c) or '',
                'owner_user_id': c.owner_user_id, 'old_names': old_names_map.get(c.id, []),
            })
        resp = jsonify(data)
        resp.headers['ETag'] = etag
        resp.headers['Cache-Control'] = 'no-cache'
        return resp

    @app.route('/api/deals/summary')
    @login_required
    def deals_summary():
        """Is 6 madde 3: ust menu genel aramasinda musterilerin altinda
        teklifler de cikabilsin diye - AYNI ETag onbellekleme deseni."""
        version_row = db.session.query(
            db.func.count(Deal.id), db.func.max(Deal.created_at)
        ).one()
        etag = hashlib.md5(f'deals-{version_row[0]}-{version_row[1]}'.encode()).hexdigest()
        if request.headers.get('If-None-Match') == etag:
            return '', 304

        deals = _apply_deal_visibility(Deal.query).options(joinedload(Deal.customer)).all()
        data = [{
            'id': d.id, 'display_no': d.display_no, 'title': d.title,
            'customer_name': d.customer.display_name if d.customer else '',
        } for d in deals]
        resp = jsonify(data)
        resp.headers['ETag'] = etag
        resp.headers['Cache-Control'] = 'no-cache'
        return resp

    @app.route('/api/customers/search')
    @login_required
    def search_customers():
        """Site genelinde TEK musteri arama endpoint'i (Is 1). Turkce karakter
        normalizasyonu (_normalize_tr) kullanir, isim/telefon/firma icinde
        arar, sayisal sorguda dogrudan ID ile de eslesir."""
        query = request.args.get('q', '').strip()
        if len(query) < 2:
            return jsonify([])

        if query.isdigit():
            by_id = Customer.query.get(int(query))
            if by_id:
                return jsonify([{
                    'id': by_id.id, 'name': by_id.display_name,
                    'phone': by_id.phone or '', 'email': by_id.email or '',
                    'company_name': by_id.company_name or '',
                    'tax_id': by_id.tax_id or '',
                    'address': by_id.company_address or by_id.address or ''
                }])

        norm_q = _normalize_tr(query)
        rows = Customer.query.with_entities(
            Customer.id, Customer.first_name, Customer.last_name,
            Customer.company_name, Customer.phone, Customer.email,
            Customer.tax_id, Customer.address, Customer.company_address
        ).all()

        starts_with, contains = [], []
        for r in rows:
            haystack = _normalize_tr(' '.join(filter(None, [r.first_name, r.last_name, r.company_name, r.phone])))
            if norm_q not in haystack:
                continue
            (starts_with if haystack.startswith(norm_q) else contains).append(r)

        result = []
        for r in (starts_with + contains)[:20]:
            name = ' '.join(filter(None, [r.first_name, r.last_name]))
            name = f"{r.company_name} - {name}" if r.company_name and name else (r.company_name or name or 'İsimsiz Müşteri')
            result.append({
                'id': r.id,
                'name': name,
                'phone': r.phone or '',
                'email': r.email or '',
                'company_name': r.company_name or '',
                'tax_id': r.tax_id or '',
                'address': r.company_address or r.address or ''
            })
        return jsonify(result)

    @app.route('/api/csrf-token')
    @login_required
    def api_csrf_token():
        """Uzun sure acik kalan sayfalardaki (orn. Dashboard'daki 'Bugun
        Kiminle Gorustun?' kutusu) AJAX formlari icin taze bir CSRF token
        dondurur. WTF_CSRF_TIME_LIMIT varsayilan 1 saat - sayfa yuklendiginde
        gomulen token bu sureden sonra gecersiz kalip POST'lari sessizce
        (HTML hata sayfasi donerek) reddediyordu; submit aninda bu endpoint'ten
        taze token cekmek bu sorunu ortadan kaldirir."""
        return jsonify({'csrf_token': generate_csrf()})

    @app.route('/api/tcmb-rate')
    @login_required
    def api_tcmb_rate():
        """Coklu Para Birimi - teklif formunda para birimi EUR/USD secilince
        veya odeme formunda dovizli bir teklif/fatura secilince, o gunun
        TCMB efektif satis kurunu doner. Kullanici bu degeri elle de
        degistirebilir - burasi sadece otomatik on-doldurma icindir."""
        currency = request.args.get('currency', 'EUR').upper()
        if currency not in ('TRY', 'EUR', 'USD', 'GBP'):
            return jsonify({'error': 'Desteklenmeyen para birimi.'}), 400
        rate = fetch_tcmb_rate(currency)
        if rate is None:
            return jsonify({'error': 'TCMB kuru şu an alınamadı, elle girebilirsiniz.'}), 502
        return jsonify({'currency': currency, 'rate': rate})

    @app.route('/api/customers/quick-add', methods=['POST'])
    @login_required
    def quick_add_customer():
        """Musteri aramasi sonuc bulamadiginda (Is 3), ayri sayfaya gitmeden
        isim VE/VEYA telefon ile minimal bir musteri kaydi olusturur. Diger
        alanlar bos birakilir, sonra edit_customer'dan tamamlanabilir.
        Ayni telefona ya da ayni ad-soyad'a (unique_customer_name kisiti)
        sahip bir musteri zaten varsa, yeni kayit acmak yerine mevcut
        musteriyi dondurur - boylece kaza ile duplikasyon olusmaz.

        2026-10-07 (Gunluk Uretim Isi 2): opsiyonel 'source' parametresi -
        gelmezse davranis AYNEN oncekiyle BIREBIR aynidir. source=
        'gunluk_uretim' ile cagrilirsa (SADECE Gunluk Uretim formundan),
        YENI olusturulan musteri bilgi_eksik=True isaretlenir (mevcut/
        reuse edilen musterilere DOKUNULMAZ)."""
        data = request.get_json(silent=True) or request.form
        name = (data.get('name') or '').strip()
        phone = (data.get('phone') or '').strip()
        source = (data.get('source') or '').strip()

        if not name and not phone:
            return jsonify({'error': 'İsim veya telefon numarasından en az biri gerekli.'}), 400

        if phone:
            existing = Customer.query.filter_by(phone=phone).first()
            if existing:
                return jsonify({
                    'id': existing.id, 'name': existing.display_name, 'phone': existing.phone or '',
                    'email': existing.email or '', 'company_name': existing.company_name or '',
                    'tax_id': existing.tax_id or '', 'address': existing.company_address or existing.address or '',
                    'reused_existing': True,
                }), 200

        first_name, last_name = None, None
        if name:
            parts = name.split(None, 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else None

        # PAKET B Is B6 (2026-10-14): isim benzerligi - NON-BLOCKING uyari.
        # Kayit OLUSTURULMAYA/kullanilmaya devam eder (quick-add akisinin
        # amaci hiz - engellemek yanlis olur), sadece JSON cevaba eklenen
        # bu alanla cagiran tarafa (customer-search.js) "dikkat, benzer bir
        # kayit zaten var" bilgisi verilir.
        possible_dup = None
        if name:
            similar = _similar_name_matches_for(name, limit=1)
            if similar:
                possible_dup = {'id': similar[0][0].id, 'name': similar[0][0].display_name}

        customer = Customer(musteri_no=_next_musteri_no(), first_name=first_name, last_name=last_name, phone=phone or None, status='aktif', owner_user_id=current_user.id,
                             bilgi_eksik=True if source == 'gunluk_uretim' else None)
        db.session.add(customer)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing = Customer.query.filter_by(first_name=first_name, last_name=last_name).first()
            if existing:
                return jsonify({
                    'id': existing.id, 'name': existing.display_name, 'phone': existing.phone or '',
                    'email': existing.email or '', 'company_name': existing.company_name or '',
                    'tax_id': existing.tax_id or '', 'address': existing.company_address or existing.address or '',
                    'reused_existing': True,
                }), 200
            return jsonify({'error': 'Bu isimde bir müşteri zaten var. Lütfen arayarak seçin veya telefon numarası ekleyin.'}), 409

        return jsonify({
            'id': customer.id, 'name': customer.display_name, 'phone': customer.phone or '',
            'email': '', 'company_name': '', 'tax_id': '', 'address': '',
            'reused_existing': False,
            'possible_duplicate': possible_dup,
        }), 201

    @app.route('/api/daily-reports/quick-add', methods=['POST'])
    @login_required
    def quick_add_daily_report():
        """Dashboard'daki 'Bugun Kiminle Gorustun?' kutusu icin - secilen
        (veya /api/customers/quick-add ile az once olusturulan) musteri
        icin bugunun tarihiyle tek satirlik bir Gunluk Rapor kaydi acar.
        Bu kayit, TAKIP_GEREKEN_GUN dongusunde o musterinin son irtibat
        tarihini otomatik sifirlar (bkz. _last_contact_subquery)."""
        data = request.get_json(silent=True) or {}
        customer_id = data.get('customer_id')
        notes = (data.get('notes') or '').strip()

        if not customer_id:
            return jsonify({'error': 'Müşteri seçilmelidir.'}), 400
        customer = Customer.query.get(customer_id)
        if not customer:
            return jsonify({'error': 'Müşteri bulunamadı.'}), 404

        report = DailyReport(
            report_date=date.today(),
            customer_name=customer.display_name,
            phone=customer.phone,
            notes=notes,
            status='tamamlandi',
            user_id=current_user.id,
            customer_id=customer.id,
        )
        db.session.add(report)
        db.session.commit()

        return jsonify({'success': True, 'id': report.id, 'customer_name': customer.display_name}), 201

    @app.route('/deals/export/excel')
    @login_required
    def deals_export_excel():
        # Is 1: eskiden TUM tekliflerin (baskalarininkiler dahil) disa
        # aktarilmasina izin veriyordu - liste sayfasindaki gorunurluk
        # kuraliyla tutarsizdi. Artik ayni gorunurluk kaynagini kullanir.
        deals = _apply_deal_visibility(Deal.query).all()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Teklifler'
        headers = ['Teklif No', 'Başlık', 'Müşteri', 'Ara Toplam', 'KDV Oranı', 'KDV', 'Toplam', 'Durum', 'Tarih']
        ws.append(headers)
        for d in deals:
            ws.append([d.display_no, d.title, d.customer.display_name, d.subtotal, f'%{d.vat_rate}', 
                       d.vat_amount, d.value, d.stage, d.deal_date.strftime('%d.%m.%Y') if d.deal_date else ''])
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f'teklifler_{datetime.now().strftime("%Y%m%d")}.xlsx')

    def _apply_production_tab(query, tab, latest_status_subq=None, joined=False):
        """query uzerinde verilen sekme filtresini uygular. Is 17 (2026-10-05
        denetimi) - sekmeler 4'e sadelestirildi: Uretimde / Tamamlandi
        (eski 'hazir' - gonderilmeyi bekliyor) / Gonderildi (eski 'sevkiyat'
        durumundaki TUM kayitlar, teslim edilmis/edilmemis ayrimi sekme
        seviyesinde artik yok - her satirda sevkiyat durumu rozeti olarak
        gorunmeye devam ediyor) / Tumu. latest_status_subq artik KULLANILMIYOR
        (eski delivered/undelivered ayrimi icindi) - geriye donuk cagiri
        bozmamak icin parametre hala kabul ediliyor."""
        if tab == 'uretimde':
            return query.filter(Production.status == 'uretimde')
        if tab == 'tamamlandi':
            return query.filter(Production.status == 'hazir')
        if tab == 'gonderildi':
            return query.filter(Production.status == 'sevkiyat')
        return query  # 'tumu'

    def _production_tab_counts():
        """4 sekmenin sayacini TEK round-trip'te (scalar_subquery) hesaplar -
        Neon'a ayri ayri 4 COUNT sorgusu atmak yerine (bkz. dashboard'daki
        ayni performans deseni, commit 153bc85)."""
        def count_subq(tab):
            q = _apply_production_tab(
                db.session.query(db.func.count(Production.id)).select_from(Production), tab
            )
            return q.scalar_subquery()

        row = db.session.query(
            count_subq('uretimde').label('uretimde'),
            count_subq('tamamlandi').label('tamamlandi'),
            count_subq('gonderildi').label('gonderildi'),
            count_subq('tumu').label('tumu'),
        ).one()
        return {'uretimde': row.uretimde, 'tamamlandi': row.tamamlandi,
                'gonderildi': row.gonderildi, 'tumu': row.tumu}

    def _filtered_productions(tab, overdue_only=False):
        """Uretim Listesi + Excel/PDF disa aktarma routelarinin UCU: ayni
        sekme filtresini paylasirlar, boylece ekranda gorunen ile
        aktarilan HER ZAMAN birebir ayni satirlari icerir (Is 2).
        Is B (sag panel linki): overdue_only=True ise tab yok sayilir,
        _production_report_data() ile AYNI 'termin asmis' tanimi
        (due_date < bugun, status uretimde/hazir) uygulanir - panelde
        gosterilen sayiyla listedeki kayit sayisi HER ZAMAN tutar."""
        # Performans: production.items (specs_missing/uretim_items/gecen_gun
        # gibi sablon icinde HER satirda okunan property'ler icin) burada
        # joinedload edilmezse her satir kendi ayri SELECT'ini tetikliyordu
        # (N+1 - 25 satirlik bir listede +25 round-trip'e mal oluyordu).
        query = Production.query.options(
            joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(Production.items),
            joinedload(Production.shipments),
        )
        if overdue_only:
            today = datetime.now().date()
            return query.filter(
                Production.due_date < today, Production.status.in_(['uretimde', 'hazir'])
            ).order_by(Production.due_date.asc()).all()
        query = _apply_production_tab(query, tab)
        return query.order_by(Production.created_at.desc()).all()

    def _production_report_data():
        """Is 2 (sag panel): 'Uretim Raporu' kartinin verisi - Dashboard
        VE Uretim Listesi sayfalarinda AYNI kart/partial (_uretim_rapor_card.html)
        ile gosterilir, mantik burada TEK yerde (modul cakismasi olmasin diye)."""
        tab_counts = _production_tab_counts()
        today = datetime.now().date()
        overdue_count = Production.query.filter(
            Production.due_date < today, Production.status.in_(['uretimde', 'hazir'])
        ).count()
        today_output_total_kg = db.session.query(db.func.sum(DailyProductionOutput.toplam_kg)).filter(
            DailyProductionOutput.tarih == today
        ).scalar() or 0
        return {'tab_counts': tab_counts, 'overdue_count': overdue_count, 'today_output_total_kg': today_output_total_kg}

    @app.route('/production')
    @login_required
    def production_list():
        tab = request.args.get('tab', 'uretimde')
        if tab not in ('uretimde', 'tamamlandi', 'gonderildi', 'tumu'):
            tab = 'uretimde'
        overdue_filter = request.args.get('overdue') == '1'
        productions = _filtered_productions(tab, overdue_only=overdue_filter)
        tab_counts = _production_tab_counts()
        production_report = _production_report_data()

        return render_template('production_list.html', productions=productions, tab=tab, tab_counts=tab_counts,
                                production_report=production_report, overdue_filter=overdue_filter)

    @app.route('/production/export/excel')
    @login_required
    def production_export_excel():
        tab = request.args.get('tab', 'uretimde')
        if tab not in ('uretimde', 'tamamlandi', 'gonderildi', 'tumu'):
            tab = 'uretimde'
        productions = _filtered_productions(tab)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Üretim Listesi'
        headers = ['#', 'Fırsat', 'Müşteri', 'Durum', 'Başlangıç', 'Bitiş', 'Geçen Gün', 'İş Emri']
        ws.append(headers)
        for p in productions:
            ws.append([
                p.id,
                p.deal.title if p.deal else '',
                p.deal.customer.display_name if p.deal and p.deal.customer else '',
                p.stage_label,
                p.start_date.strftime('%d.%m.%Y') if p.start_date else '',
                p.end_date.strftime('%d.%m.%Y') if p.end_date else '',
                p.gecen_gun,
                'Eksik Bilgi' if p.specs_missing else 'Tam',
            ])
        for col_idx in range(1, len(headers) + 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = 22

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True,
                          download_name=f'uretim_listesi_{tab}_{datetime.now().strftime("%Y%m%d")}.xlsx')

    @app.route('/production/export/pdf')
    @login_required
    def production_export_pdf():
        tab = request.args.get('tab', 'uretimde')
        if tab not in ('uretimde', 'tamamlandi', 'gonderildi', 'tumu'):
            tab = 'uretimde'
        productions = _filtered_productions(tab)
        tab_label = {'uretimde': 'Üretimde', 'tamamlandi': 'Tamamlandı',
                     'gonderildi': 'Gönderildi', 'tumu': 'Tümü'}.get(tab, tab)
        pdf = generate_production_list_pdf(productions, tab_label)
        return send_file(pdf, as_attachment=True, download_name=f'uretim_listesi_{tab}_{datetime.now().strftime("%Y%m%d")}.pdf')

    @app.route('/uretim-plani')
    @login_required
    def uretim_plani():
        """B8: SADECE kullanicinin takip ekrani - makine/baski adimi takibi
        YOK, Production.status'u HICBIR SEKILDE degistirmez. 'Uretimde'
        durumundaki is emirlerini mevcut siraya (yoksa olusturma tarihine
        gore) listeler, her is icin son 30 gunluk GENEL ortalama uretim
        hizina (kg/gun) gore kumulatif (kuyruktaki onceki islerin de
        kalan kg'si dahil) bir tahmini bitis tarihi hesaplar."""
        productions = Production.query.filter_by(status='uretimde').options(
            joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(Production.deal).joinedload(Deal.items),
            joinedload(Production.plan_order),
        ).all()

        existing_orders = {p.id: p.plan_order.sira for p in productions if p.plan_order}
        next_sira = (max(existing_orders.values()) + 1) if existing_orders else 1
        for p in sorted(productions, key=lambda p: p.created_at):
            if p.id not in existing_orders:
                db.session.add(ProductionPlanOrder(production_id=p.id, sira=next_sira))
                existing_orders[p.id] = next_sira
                next_sira += 1
        db.session.commit()

        productions.sort(key=lambda p: existing_orders.get(p.id, 0))

        thirty_days_ago = datetime.now().date() - timedelta(days=30)
        total_kg_30 = db.session.query(db.func.sum(DailyProductionOutput.toplam_kg)).filter(
            DailyProductionOutput.tarih >= thirty_days_ago
        ).scalar() or 0
        avg_daily_kg = total_kg_30 / 30

        actual_kg_by_production = dict(db.session.query(
            DailyProductionOutput.production_id, db.func.sum(DailyProductionOutput.toplam_kg)
        ).filter(DailyProductionOutput.production_id.isnot(None)).group_by(DailyProductionOutput.production_id).all())

        today = datetime.now().date()
        rows = []
        cumulative_remaining = 0.0
        total_remaining_kg = 0.0
        for p in productions:
            planned_kg = sum(
                item.quantity for item in p.deal.items if item.unit == 'kg' and item.urun_tipi == 'uretim'
            ) if p.deal else 0
            actual_kg = actual_kg_by_production.get(p.id, 0) or 0
            remaining_kg = max(planned_kg - actual_kg, 0)
            cumulative_remaining += remaining_kg
            total_remaining_kg += remaining_kg

            estimated_finish = None
            if avg_daily_kg > 0.01:
                estimated_finish = today + timedelta(days=round(cumulative_remaining / avg_daily_kg))

            termin_override = p.plan_order.termin_override if p.plan_order else None
            termin = termin_override or p.due_date or (p.deal.expected_close if p.deal else None)

            if estimated_finish and termin:
                if estimated_finish > termin:
                    renk = 'danger'
                elif (termin - estimated_finish).days <= 2:
                    renk = 'warning'
                else:
                    renk = 'success'
            else:
                renk = 'secondary'

            baski_etiketi = 'Baskısız'
            if p.deal:
                # 2026-12-01 (Paket 47): eski 'None' metni rozette 'None' yaziyordu
                renkler = [uretim_metni_temiz(item.renk) for item in p.deal.items if uretim_metni_temiz(item.renk)]
                if renkler:
                    baski_etiketi = renkler[0]

            rows.append({
                'production': p,
                'sira': existing_orders.get(p.id, 0),
                'musteri': p.deal.customer.display_name if p.deal and p.deal.customer else '-',
                'urun': p.deal.title if p.deal else '-',
                'baski_etiketi': baski_etiketi,
                'planned_kg': planned_kg,
                'actual_kg': actual_kg,
                'estimated_finish': estimated_finish,
                'termin': termin,
                'termin_override': termin_override,
                'renk': renk,
            })

        estimated_total_days = round(total_remaining_kg / avg_daily_kg) if avg_daily_kg > 0.01 else None
        return render_template('uretim_plani.html', rows=rows, avg_daily_kg=avg_daily_kg,
                                total_remaining_kg=total_remaining_kg, job_count=len(rows),
                                estimated_total_days=estimated_total_days, today=today)

    @app.route('/uretim-plani/reorder', methods=['POST'])
    @login_required
    def uretim_plani_reorder():
        """B8: surukle-birak sonrasi yeni sira - JSON {"production_ids": [id, id, ...]}
        (yukaridan asagiya yeni sira). Production.status'a DOKUNMAZ."""
        data = request.get_json(silent=True) or {}
        ids = data.get('production_ids', [])
        for index, pid in enumerate(ids):
            po = ProductionPlanOrder.query.filter_by(production_id=pid).first()
            if po:
                po.sira = index + 1
        db.session.commit()
        return jsonify({'ok': True})

    @app.route('/uretim-plani/<int:id>/termin', methods=['POST'])
    @login_required
    def uretim_plani_termin(id):
        po = ProductionPlanOrder.query.filter_by(production_id=id).first()
        if not po:
            po = ProductionPlanOrder(production_id=id, sira=0)
            db.session.add(po)
        termin_raw = request.form.get('termin_override', '').strip()
        po.termin_override = datetime.strptime(termin_raw, '%Y-%m-%d').date() if termin_raw else None
        db.session.commit()
        flash('Termin güncellendi.', 'success')
        return redirect(url_for('uretim_plani'))

    def _planning_group_key(item):
        """Gramaj bazli gruplama - gramaj yoksa daha once elle girilmis
        taban_olcusu'ne, o da yoksa ham olcu metnine dusulur (Is 2)."""
        # 2026-12-01 (Paket 47): eski 'NonexNone' olcusuyle ayri grup olusmasin
        return item.gramaj or item.taban_olcusu or uretim_metni_temiz(item.olcu, olcu=True) or None

    @app.route('/uretim-planlama')
    @login_required
    def uretim_planlama():
        """Su an 'Uretimde' durumundaki TUM is emri kalemlerini (ticaret haric)
        gramaj (yoksa olcu) degerine gore gruplar; ayni gruba, sistemde
        formal bir teklifi olmayan ManuelPlanningEntry kayitlari da eklenir.
        Her grubun toplam adedi ve baski ustasina yazdirilacak bos satirlar
        gosterilir (Is 2)."""
        items = ProductionItem.query.join(Production).options(
            joinedload(ProductionItem.production).joinedload(Production.deal).joinedload(Deal.customer)
        ).filter(
            Production.status == 'uretimde',
            ProductionItem.urun_tipi != 'ticaret',
            # 2026-12-17 (Paket 53): teslim proformasiyla kapanan kalem plandan duser
            db.or_(ProductionItem.status.is_(None), ProductionItem.status != 'teslim_edildi')
        ).all()
        manual_entries = ManualPlanningEntry.query.options(joinedload(ManualPlanningEntry.customer)) \
            .order_by(ManualPlanningEntry.created_at.asc()).all()

        groups = {}
        for item in items:
            key = _planning_group_key(item) or 'Belirtilmemiş'
            row = {
                'kind': 'production',
                'customer_name': item.production.deal.customer.display_name,
                'deal_no': item.production.deal.display_no,
                'description': item.description,
                'quantity': item.planned_quantity,
                'unit': item.unit,
                'delivery_date': item.production.due_date,
                'production_id': item.production_id,
            }
            groups.setdefault(key, []).append(row)

        for entry in manual_entries:
            key = entry.group_key or 'Belirtilmemiş'
            row = {
                'kind': 'manual',
                'customer_name': entry.customer.display_name if entry.customer else entry.customer_name,
                'deal_no': None,
                'description': entry.urun,
                'quantity': entry.quantity,
                'unit': entry.unit,
                'delivery_date': entry.delivery_date,
                'manual_id': entry.id,
            }
            groups.setdefault(key, []).append(row)

        # Belirtilmemiş her zaman en sonda, digerleri alfabetik
        sorted_keys = sorted(k for k in groups if k != 'Belirtilmemiş')
        if 'Belirtilmemiş' in groups:
            sorted_keys.append('Belirtilmemiş')

        grouped = []
        for k in sorted_keys:
            rows = groups[k]
            # Bir grup icinde birim karisik olabilir (orn. bazi kalemler kg,
            # bazilari adet) - tek bir toplamda birlestirmek yaniltici olur,
            # bu yuzden birim basina ayri toplam hesaplanir.
            totals_by_unit = {}
            for r in rows:
                totals_by_unit[r['unit']] = totals_by_unit.get(r['unit'], 0) + r['quantity']
            totals_display = ', '.join(f"{qty:,.0f} {unit}" for unit, qty in totals_by_unit.items())
            grouped.append({'key': k, 'rows': rows, 'totals_display': totals_display})

        existing_group_keys = sorted(k for k in groups if k != 'Belirtilmemiş')

        return render_template('uretim_planlama.html', grouped=grouped,
                                today=datetime.now().date(), total_items=len(items) + len(manual_entries),
                                existing_group_keys=existing_group_keys)

    @app.route('/uretim-planlama/manuel-ekle', methods=['GET', 'POST'])
    @login_required
    def add_manual_planning_entry():
        """Is 2 - sistemde formal bir teklifi olmayan (orn. telefonla gelen)
        bir siparisi elle uretim planina ekler."""
        if request.method == 'POST':
            group_key = request.form.get('group_key', '').strip()
            customer_name = request.form.get('customer_name', '').strip()
            customer_id = request.form.get('customer_id') or None
            urun = request.form.get('urun', '').strip()
            quantity_raw = request.form.get('quantity', '').strip()
            unit = request.form.get('unit', 'adet').strip() or 'adet'
            delivery_date_raw = request.form.get('delivery_date', '').strip()

            errors = []
            if not group_key:
                errors.append('Gramaj/Ölçü grubu girilmelidir.')
            if not customer_name and not customer_id:
                errors.append('Müşteri adı girilmeli veya mevcut bir müşteri seçilmelidir.')
            if not urun:
                errors.append('Ürün girilmelidir.')
            quantity = None
            if not quantity_raw:
                errors.append('Adet girilmelidir.')
            else:
                try:
                    quantity = float(quantity_raw)
                    if quantity <= 0:
                        errors.append('Adet 0\'dan büyük olmalıdır.')
                except ValueError:
                    errors.append('Adet geçerli bir sayı olmalıdır.')

            if errors:
                for err in errors:
                    flash(err, 'danger')
                return redirect(url_for('add_manual_planning_entry'))

            customer = Customer.query.get(int(customer_id)) if customer_id else None
            entry = ManualPlanningEntry(
                group_key=group_key,
                customer_name=customer.display_name if customer else customer_name,
                customer_id=customer.id if customer else None,
                urun=urun,
                quantity=quantity,
                unit=unit,
                delivery_date=datetime.strptime(delivery_date_raw, '%Y-%m-%d').date() if delivery_date_raw else None,
                notes=request.form.get('notes', '').strip() or None,
                user_id=current_user.id
            )
            db.session.add(entry)
            db.session.commit()
            flash('Manuel kayıt üretim planına eklendi!', 'success')
            return redirect(url_for('uretim_planlama'))

        existing_group_keys = sorted({
            _planning_group_key(item) for item in
            ProductionItem.query.join(Production).filter(
                Production.status == 'uretimde',
                ProductionItem.urun_tipi != 'ticaret'
            ).all() if _planning_group_key(item)
        })
        return render_template('add_manual_planning_entry.html', today=datetime.now().date(),
                                existing_group_keys=existing_group_keys)

    @app.route('/uretim-planlama/manuel/<int:id>/sil', methods=['POST'])
    @login_required
    def delete_manual_planning_entry(id):
        entry = ManualPlanningEntry.query.get_or_404(id)
        db.session.delete(entry)
        db.session.commit()
        flash('Manuel kayıt silindi!', 'success')
        return redirect(url_for('uretim_planlama'))

    @app.route('/production/<int:id>')
    @login_required
    def production_detail(id):
        production = Production.query.get_or_404(id)
        shipments = Shipment.query.filter_by(production_id=id).order_by(Shipment.created_at.desc()).all()
        # Is 3: bu uretim isine baglanmis Gunluk Uretim kayitlari (bkz.
        # DailyProductionOutput.production_id).
        daily_outputs = DailyProductionOutput.query.filter_by(production_id=id) \
            .order_by(DailyProductionOutput.tarih.desc(), DailyProductionOutput.created_at.desc()).all()
        daily_outputs_total_kg = sum(o.toplam_kg for o in daily_outputs)
        # 2026-10-27 (Veri akisi 1): Hazir formunda uretilen miktar Gunluk
        # Uretim'den on-dolsun (is emri/takip ekraniyla AYNI hesap).
        gunluk_oneri = {}
        try:
            _kalemler = is_emri_kalemleri(production)
            for _n, _it in enumerate(_kalemler, 1):
                if _it.urun_tipi == 'ticaret':
                    continue
                _b = is_emri_kalem_bilgisi(production, _it, _n, len(_kalemler))
                if _b['gerceklesen']:
                    gunluk_oneri[_it.id] = _b['gerceklesen']
        except Exception:
            gunluk_oneri = {}
        try:
            from app.kalem_belge import siparis_kalem_durumu
            kalem_belge = siparis_kalem_durumu(production.deal, production)
        except Exception:
            kalem_belge = []
        # 2026-12-17 (Paket 53): 'Teslim ve Proforma' karti - SADECE OKUR.
        try:
            from app.proforma import proforma_ozetleri, teslim_engeli
            proformalar = proforma_ozetleri(production)
            proforma_engeli = teslim_engeli(production)
        except Exception:
            proformalar, proforma_engeli = [], 'Proforma bilgisi okunamadı.'
        return render_template('production_detail.html', production=production, shipments=shipments, gunluk_oneri=gunluk_oneri, kalem_belge=kalem_belge,
                                proformalar=proformalar, proforma_engeli=proforma_engeli, yeni_prf=request.args.get('prf', type=int),
                                today=datetime.now().date(), stages=PRODUCTION_STAGES,
                                ticaret_stages=TICARET_STAGES, daily_outputs=daily_outputs,
                                daily_outputs_total_kg=daily_outputs_total_kg, carriers=CARRIER_OPTIONS)

    # ===== 2026-12-17 (Paket 53): Teslim proformasi =====
    def _proforma_yetkisi(deal):
        """Fatura olusturma ile AYNI kural: yonetici ya da siparisin sahibi."""
        return current_user.is_admin or (deal is not None and deal.user_id == current_user.id)

    def _proforma_miktar(deger):
        try:
            v = float(str(deger or '').strip().replace(',', '.'))
        except ValueError:
            return None
        return v if v >= 0 else None

    def _proforma_hatirlatmasi_ac(shipment):
        """Proformanin kalani icin odeme hatirlatmasi (Takip Modu). Kalan yoksa
        acilmaz. Siparisin acik 'deal_odeme' satirlari senkronda birlesir."""
        from app.proforma import proforma_verisi
        v = proforma_verisi(shipment)
        if v['faturali'] or not v['kalan_tl'] or v['kalan_tl'] <= 0.01:
            return None
        deal = v['deal']
        r = PaymentReminder(customer_id=deal.customer_id, source_type='proforma', source_id=shipment.id,
                            amount=round(v['kalan_tl'], 2), due_date=v['vade'] or shipment.proforma_tarihi,
                            created_by_user_id=current_user.id)
        db.session.add(r)
        db.session.commit()
        return r

    @app.route('/production/<int:id>/teslim-proforma', methods=['GET', 'POST'])
    @login_required
    def teslim_proforma(id):
        """Teslim et ve proforma kes (Paket 53): sayilan adetler + teklif fiyatiyla
        PROFORMA FATURA (Shipment + ShipmentItem, proforma_tarihi dolu). Teslim
        edilen kalem uretimden duser ('kalani sonra gonderilecek' isaretli kalem
        acik kalir); tum kalemler kapaninca uretim 'sevkiyat' olur. Irsaliye
        aranmaz. Odeme/Payment tablosuna YAZILMAZ."""
        from app.proforma import (teslim_satirlari, teslim_engeli, onizleme_on_odeme, deal_pb, proforma_no,
                                  KALEM_KAPALI)
        production = Production.query.get_or_404(id)
        deal = production.deal
        if not _proforma_yetkisi(deal):
            flash('Bu sipariş için proforma kesme yetkiniz yok (yönetici ya da siparişin sahibi).', 'danger')
            return redirect(url_for('production_detail', id=id))
        engel = teslim_engeli(production)
        if engel:
            flash(engel, 'warning')
            return redirect(url_for('production_detail', id=id))
        satirlar = teslim_satirlari(production)
        pb = deal_pb(deal)
        bugun = datetime.now().date()

        def _form(hata_data=None):
            from app.pdf_utils import _birim_fiyat_tr
            return render_template('teslim_proforma.html', production=production, deal=deal, satirlar=satirlar,
                                   pb=pb, kdv_orani=float(deal.vat_rate or 0), bugun=bugun,
                                   on_odeme_tahmini=onizleme_on_odeme(deal), form_data=hata_data,
                                   miktar_tr=_miktar_tr_basit, fiyat_tr=_birim_fiyat_tr)

        if request.method == 'GET':
            return _form()

        recent = Shipment.query.filter(Shipment.production_id == id, Shipment.proforma_tarihi.isnot(None),
                                       Shipment.created_at >= datetime.utcnow() - timedelta(seconds=30)).first()
        if recent:
            flash(f'{proforma_no(recent)} az önce zaten oluşturuldu.', 'info')
            return redirect(url_for('production_detail', id=id, prf=recent.id))
        try:
            tarih = datetime.strptime(request.form.get('teslim_tarihi') or '', '%Y-%m-%d').date()
        except ValueError:
            tarih = bugun
        secilen = []
        for r in satirlar:
            it = r['item']
            if not r['secilebilir'] or request.form.get(f'teslim_{it.id}') != 'on':
                continue
            miktar = _proforma_miktar(request.form.get(f'miktar_{it.id}'))
            if not miktar:
                continue
            secilen.append((r, miktar, request.form.get(f'acik_{it.id}') == 'on'))
        if not secilen:
            flash('Teslim edilen en az bir kalemi seçip sayılan adedini girin — proforma kesilmedi.', 'danger')
            return _form(request.form)
        try:
            shipment = Shipment(
                production_id=id, ship_date=tarih, actual_delivery_date=tarih, status='teslim_edildi',
                faturasiz_cikis=True, notes=(request.form.get('notlar') or '').strip() or None,
                proforma_tarihi=tarih, proforma_kdv_orani=float(deal.vat_rate or 0),
                proforma_kur=(deal.kullanilan_kur if pb != 'TRY' else None))
            db.session.add(shipment)
            db.session.flush()
            for r, miktar, acik_kalsin in secilen:
                it = r['item']
                db.session.add(ShipmentItem(
                    shipment_id=shipment.id, production_item_id=it.id, description=it.description,
                    quantity=miktar, unit=it.unit, unit_price=r['fiyat'], total_price=round(miktar * r['fiyat'], 2)))
                if not acik_kalsin:
                    it.status = KALEM_KAPALI
            if all(i.status == KALEM_KAPALI for i in production.items):
                production.status = 'sevkiyat'
                if not production.end_date:
                    production.end_date = tarih
            db.session.commit()
        except Exception:
            db.session.rollback()
            _sessiz_hata_kaydet()  # Paket 54 kurali: yakalanan hata da Sistem Hatalari'na duser
            flash('Proforma kaydedilirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(url_for('production_detail', id=id))
        no = proforma_no(shipment)
        mesaj = f'{no} kesildi — {len(secilen)} kalem teslim edildi.'
        if request.form.get('hatirlatma') == 'on':
            try:
                if _proforma_hatirlatmasi_ac(shipment):
                    mesaj += ' Kalan için ödeme hatırlatması açıldı.'
                _sync_payment_reminders_for_today(deal_ids=[deal.id])
            except Exception:
                db.session.rollback()
                _sessiz_hata_kaydet()
                flash('Proforma kesildi ama ödeme hatırlatması açılamadı.', 'warning')
        else:
            try:
                _sync_payment_reminders_for_today(deal_ids=[deal.id])
            except Exception:
                db.session.rollback()
        if production.status == 'sevkiyat':
            mesaj += ' Tüm kalemler teslim edildi, iş emri Sevkiyat aşamasına geçti.'
        flash(mesaj, 'success')
        return redirect(url_for('production_detail', id=id, prf=shipment.id))

    @app.route('/proforma/<int:id>/pdf')
    @login_required
    def proforma_pdf(id):
        from app.pdf_utils import generate_proforma_pdf
        shipment = Shipment.query.get_or_404(id)
        if not shipment.proforma_tarihi:
            flash('Bu sevkiyat bir proforma değil.', 'warning')
            return redirect(url_for('shipment_detail', id=id))
        deal = shipment.production.deal
        if not _proforma_yetkisi(deal):
            flash('Bu proformayı indirme yetkiniz yok.', 'danger')
            return redirect(url_for('production_detail', id=shipment.production_id))
        pdf = generate_proforma_pdf(shipment)
        return send_file(pdf, mimetype='application/pdf', as_attachment=request.args.get('indir') == '1',
                         download_name=f'PRF-{shipment.id:05d}.pdf')

    @app.route('/production/<int:id>/row-detail')
    @login_required
    def production_row_detail(id):
        """Is 4: Uretim Listesi'nde satira tiklaninca AJAX ile yuklenen
        acilir bolum - Siparis Bilgisi + Gunluk Uretim (AYNI
        DailyProductionOutput/add_daily_production_output() - İş 3 ile
        cakisma yok) + Hizli Islemler (mark_production_ready/edit_production
        ile AYNI route'lar, kopya mantik yok)."""
        production = Production.query.get_or_404(id)
        daily_outputs = DailyProductionOutput.query.filter_by(production_id=id) \
            .order_by(DailyProductionOutput.tarih.desc()).all()
        daily_outputs_total_kg = sum(o.toplam_kg for o in daily_outputs)
        return render_template('_production_row_detail.html', production=production,
                                daily_outputs=daily_outputs, daily_outputs_total_kg=daily_outputs_total_kg,
                                today=datetime.now().date())

    @app.route('/production/<int:id>/update-specs', methods=['POST'])
    @login_required
    def update_production_item_specs(id):
        production = Production.query.get_or_404(id)
        for item in production.items:
            # 2026-12-01 (Paket 47): kutuda kalmis eski 'None' metni geri yazilmaz
            item.olcu = uretim_metni_temiz(request.form.get(f'olcu_{item.id}', ''), olcu=True)
            item.baski_bilgisi = uretim_metni_temiz(request.form.get(f'baski_{item.id}', ''))
            item.kagit_tipi = uretim_metni_temiz(request.form.get(f'kagit_{item.id}', ''))
            item.gramaj = request.form.get(f'gramaj_{item.id}', '').strip() or None
            item.kac_kg = request.form.get(f'kackg_{item.id}', '').strip() or None
            if f'taban_olcusu_{item.id}' in request.form:
                item.taban_olcusu = request.form.get(f'taban_olcusu_{item.id}', '').strip() or None
        db.session.commit()
        flash('İş emri bilgileri kaydedildi!', 'success')
        return redirect(url_for('production_detail', id=id))

    @app.route('/production/item/<int:item_id>/ticaret-durumu', methods=['POST'])
    @login_required
    def update_ticaret_durumu(item_id):
        """'ticaret' tipi kalemler icin 3 durumlu takip (Siparis Edildi ->
        Tedarik Edildi -> Teslime Hazir) - uretim is emri surecine dahil
        edilmez. Ayni TICARET_STAGE_KEYS /tedarik-takip sayfasinda da
        kullanilir, ikisi senkron kalir (tek kaynak: bu alan)."""
        item = ProductionItem.query.get_or_404(item_id)
        if item.urun_tipi != 'ticaret':
            flash('Bu kalem ticaret tipi değil.', 'danger')
            return redirect(url_for('production_detail', id=item.production_id))
        new_status = request.form.get('ticaret_durumu')
        if new_status not in TICARET_STAGE_KEYS:
            flash('Geçersiz durum.', 'danger')
            return redirect(url_for('production_detail', id=item.production_id))
        item.ticaret_durumu = new_status
        db.session.commit()
        flash('Ticaret ürünü durumu güncellendi!', 'success')
        return redirect(url_for('production_detail', id=item.production_id))

    @app.route('/tedarik-takip')
    @login_required
    def tedarik_takip():
        """Ticaret tipi (hazir alinip satilan) TUM urun kalemlerini merkezi
        bir sayfada listeler - production_detail'deki gomulu takipten farkli
        olarak tum musteri/teklifler tek yerde gorulur. Ayni ticaret_durumu
        alanini kullandigi icin durum degisiklikleri iki sayfada da senkron
        gorunur (tek kaynak - ayri bir kopya alan yok)."""
        items = ProductionItem.query.join(Production).options(
            joinedload(ProductionItem.production).joinedload(Production.deal).joinedload(Deal.customer)
        ).filter(
            ProductionItem.urun_tipi == 'ticaret'
        ).order_by(Production.created_at.desc()).all()
        manual_entries = ManualTedarikEntry.query.options(joinedload(ManualTedarikEntry.customer)) \
            .order_by(ManualTedarikEntry.created_at.desc()).all()

        def _next_stage(durum):
            try:
                idx = TICARET_STAGE_KEYS.index(durum)
            except ValueError:
                idx = -1
            if idx < 0 or idx >= len(TICARET_STAGE_KEYS) - 1:
                return None
            next_key = TICARET_STAGE_KEYS[idx + 1]
            return {'key': next_key, 'label': TICARET_STAGE_LABELS[next_key]}

        rows = []
        for item in items:
            durum = item.ticaret_durumu or 'siparis_edildi'
            rows.append({
                'kind': 'production',
                'customer_name': item.production.deal.customer.display_name,
                'deal_no': item.production.deal.display_no,
                'urun': item.description,
                'quantity': item.planned_quantity,
                'unit': item.unit,
                'delivery_date': item.production.due_date,
                'durum': durum,
                'durum_label': TICARET_STAGE_LABELS.get(durum, durum),
                'next_stage': _next_stage(durum),
                'item_id': item.id,
                'production_id': item.production_id,
            })
        for entry in manual_entries:
            rows.append({
                'kind': 'manual',
                'customer_name': entry.customer.display_name if entry.customer else entry.customer_name,
                'deal_no': None,
                'urun': entry.urun,
                'quantity': entry.quantity,
                'unit': entry.unit,
                'delivery_date': entry.delivery_date,
                'durum': entry.durum,
                'durum_label': TICARET_STAGE_LABELS.get(entry.durum, entry.durum),
                'next_stage': _next_stage(entry.durum),
                'manual_id': entry.id,
            })

        return render_template('tedarik_takip.html', rows=rows, stages=TICARET_STAGES,
                                today=datetime.now().date())

    @app.route('/tedarik-takip/manuel-ekle', methods=['GET', 'POST'])
    @login_required
    def add_manual_tedarik_entry():
        """Sistemde formal bir teklifi olmayan bir tedarik kalemini elle
        /tedarik-takip listesine ekler."""
        if request.method == 'POST':
            customer_name = request.form.get('customer_name', '').strip()
            customer_id = request.form.get('customer_id') or None
            urun = request.form.get('urun', '').strip()
            quantity_raw = request.form.get('quantity', '').strip()
            unit = request.form.get('unit', 'adet').strip() or 'adet'
            delivery_date_raw = request.form.get('delivery_date', '').strip()

            errors = []
            if not customer_name and not customer_id:
                errors.append('Müşteri adı girilmeli veya mevcut bir müşteri seçilmelidir.')
            if not urun:
                errors.append('Ürün girilmelidir.')
            quantity = None
            if not quantity_raw:
                errors.append('Adet girilmelidir.')
            else:
                try:
                    quantity = float(quantity_raw)
                    if quantity <= 0:
                        errors.append('Adet 0\'dan büyük olmalıdır.')
                except ValueError:
                    errors.append('Adet geçerli bir sayı olmalıdır.')

            if errors:
                for err in errors:
                    flash(err, 'danger')
                return redirect(url_for('add_manual_tedarik_entry'))

            customer = Customer.query.get(int(customer_id)) if customer_id else None
            entry = ManualTedarikEntry(
                customer_name=customer.display_name if customer else customer_name,
                customer_id=customer.id if customer else None,
                urun=urun,
                quantity=quantity,
                unit=unit,
                delivery_date=datetime.strptime(delivery_date_raw, '%Y-%m-%d').date() if delivery_date_raw else None,
                durum='siparis_edildi',
                notes=request.form.get('notes', '').strip() or None,
                user_id=current_user.id
            )
            db.session.add(entry)
            db.session.commit()
            flash('Manuel kayıt tedarik takibine eklendi!', 'success')
            return redirect(url_for('tedarik_takip'))

        return render_template('add_manual_tedarik_entry.html', today=datetime.now().date())

    @app.route('/tedarik-takip/manuel/<int:id>/durum', methods=['POST'])
    @login_required
    def update_manual_tedarik_durum(id):
        entry = ManualTedarikEntry.query.get_or_404(id)
        new_status = request.form.get('durum')
        if new_status not in TICARET_STAGE_KEYS:
            flash('Geçersiz durum.', 'danger')
            return redirect(url_for('tedarik_takip'))
        entry.durum = new_status
        db.session.commit()
        flash('Durum güncellendi!', 'success')
        return redirect(url_for('tedarik_takip'))

    @app.route('/tedarik-takip/manuel/<int:id>/sil', methods=['POST'])
    @login_required
    def delete_manual_tedarik_entry(id):
        entry = ManualTedarikEntry.query.get_or_404(id)
        db.session.delete(entry)
        db.session.commit()
        flash('Manuel kayıt silindi!', 'success')
        return redirect(url_for('tedarik_takip'))

    # 2026-10-07 (gorsel is - Serkan'in onayladigi taslak): kagit cinsi
    # basina SABIT renk, sadece Aylik Ozet'teki dokum cubuklarinda kullanilir.
    KAGIT_RENKLERI = {
        'Esmer Recycle': '#BA7517', 'Esmer Virjin': '#854F0B', 'Beyaz Kraft': '#888780',
        'Beyaz Virjin': '#378ADD', 'Kuşe': '#7F77DD', 'Belirtilmemiş': '#cccccc',
    }

    _TR_ARAMA_CEVIR = str.maketrans({'ş': 's', 'ç': 'c', 'ğ': 'g', 'ü': 'u', 'ö': 'o', 'ı': 'i'})

    def _tr_arama(metin):
        """2026-12-25 (Paket 58): Turkce harf/buyuk-kucuk farkini yok sayan
        arama anahtari ('DOĞAN' / 'dogan' / 'Doğan' ayni)."""
        return (metin or '').replace('İ', 'i').replace('I', 'ı').lower().translate(_TR_ARAMA_CEVIR)

    def _ebat_etiketi(b):
        """2026-12-25 (Paket 58): is_emri_kalem_bilgisi() sonucundan ebat etiketi -
        kese gramaji varsa '500 gr', yoksa is emrindeki olcu ('16 × 27 cm'), o da yoksa ''.
        Form tablosu, siparis ozeti ve musteri aramasi AYNI etiketi gosterir."""
        if not b:
            return ''
        return f"{b['kese_gramaj']} gr" if b.get('kese_gramaj') else (b.get('olcu') or '')

    def _kalem_ebat(production, pitem, katalog):
        """2026-12-25 (Paket 58): uretim kaleminin ebat etiketi (bkz. _ebat_etiketi).
        Is emri / takip ekrani ile AYNI hesap (is_emri_kalem_bilgisi). Bulunamazsa ''."""
        if production is None or pitem is None or production.deal is None:
            return ''
        try:
            return _ebat_etiketi(is_emri_kalem_bilgisi(production, pitem, 1, 1, katalog))
        except Exception:
            return ''

    def _tek_uretim_kalemi(production):
        """Uretimin tek uretim (ticaret olmayan) kalemi varsa onu doner - kalem
        secilmeden girilen kayit o kaleme sayilir (is_emri_kalem_bilgisi ayni kural)."""
        if production is None:
            return None
        kalemler = [x for x in is_emri_kalemleri(production) if (getattr(x, 'urun_tipi', None) or 'uretim') != 'ticaret']
        return kalemler[0] if len(kalemler) == 1 else None

    def _sevk_tarihi(production):
        son = production.latest_shipment if production is not None else None
        if son is None:
            return None
        return son.ship_date or (son.created_at.date() if son.created_at else None)

    def _gunluk_uretim_arama_satirlari(entries):
        """2026-12-25 (Paket 58): musteri aramasi - secilen musterinin TUM
        uretim kayitlari tek tabloda: uretim tarihi, ebat, kagit, koli, toplam,
        siparis, sevk tarihi. SADECE OKUR."""
        try:
            katalog = KeseGramajKatalog.query.all()
        except Exception:
            katalog = []
        ebat_cache = {}
        satirlar = []
        for e in entries:
            p = e.production
            pitem = e.production_item or _tek_uretim_kalemi(p)
            anahtar = pitem.id if pitem is not None else None
            if anahtar not in ebat_cache:
                ebat_cache[anahtar] = _kalem_ebat(p, pitem, katalog) if pitem is not None else ''
            satirlar.append({
                'tarih': e.tarih, 'musteri': e.musteri_adi, 'ebat': ebat_cache[anahtar],
                'urun': pitem.description if pitem is not None else ('Kalem seçilmemiş' if p is not None else ''),
                'kagit': e.kagit_cinsi or '', 'koli_adedi': e.koli_adedi, 'koli_basi_kg': e.koli_basi_kg,
                'toplam_kg': e.toplam_kg, 'siparis': p.deal.display_no if p is not None and p.deal else '',
                'sevk_tarihi': _sevk_tarihi(p),
            })
        return satirlar

    def _gunluk_uretim_siparis_ozeti(ay_start, ay_end, ay_toplam):
        """2026-12-25 (Paket 58): Aylik ozete SIPARIS BAZINDA tablo + EBATA gore
        dokum. O ay uretim girilen her siparis kalemi icin: musteri, ebat, kagit,
        siparis / uretilen / kalan (uretilen /is-emirleri ile AYNI kural:
        is_emri_kalem_bilgisi, tum zamanlar), siparis ve sevk tarihi. Siparise
        bagli olmayan kayitlar musteri bazinda ayri satir (sadece o ayin kg'si).
        Veritabanina YAZMAZ."""
        entries = DailyProductionOutput.query.options(
            joinedload(DailyProductionOutput.production).joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(DailyProductionOutput.production_item),
        ).filter(DailyProductionOutput.tarih >= ay_start, DailyProductionOutput.tarih < ay_end).all()
        try:
            katalog = KeseGramajKatalog.query.all()
        except Exception:
            katalog = []
        kalem_satir = {}
        kalemsiz_satir = {}
        bagsiz_satir = {}
        ebat_kg = {}
        for e in entries:
            kg = e.toplam_kg or 0
            p = e.production
            pitem = e.production_item or _tek_uretim_kalemi(p)
            if p is not None and pitem is not None:
                row = kalem_satir.get(pitem.id)
                if row is None:
                    kalemler = is_emri_kalemleri(p)
                    sira = next((i for i, x in enumerate(kalemler, 1) if x.id == pitem.id), 1)
                    try:
                        b = is_emri_kalem_bilgisi(p, pitem, sira, len(kalemler), katalog)
                    except Exception:
                        b = {}
                    plan = float(b.get('planlanan') or 0)
                    uretilen = float(b.get('gerceklesen') or 0)
                    row = {
                        'musteri': p.deal.customer.display_name if p.deal and p.deal.customer else e.musteri_adi,
                        'ebat': _ebat_etiketi(b), 'urun': pitem.description,
                        'kagit': b.get('kagit') or e.kagit_cinsi or '', 'birim': b.get('birim') or 'kg',
                        'siparis': plan, 'uretilen': uretilen, 'kalan': max(plan - uretilen, 0),
                        'siparis_no': p.deal.display_no if p.deal else '',
                        'siparis_tarihi': p.start_date or (p.created_at.date() if p.created_at else None),
                        'sevk_tarihi': _sevk_tarihi(p), 'bagli': True, 'sira': sira,
                    }
                    kalem_satir[pitem.id] = row
                ebat_anahtar = row['ebat'] or 'Belirtilmemiş'
            elif p is not None:
                row = kalemsiz_satir.get(p.id)
                if row is None:
                    row = {
                        'musteri': p.deal.customer.display_name if p.deal and p.deal.customer else e.musteri_adi,
                        'ebat': '', 'urun': 'Kalem seçilmemiş', 'kagit': e.kagit_cinsi or '', 'birim': 'kg',
                        'siparis': None, 'uretilen': 0.0, 'kalan': None,
                        'siparis_no': p.deal.display_no if p.deal else '',
                        'siparis_tarihi': p.start_date or (p.created_at.date() if p.created_at else None),
                        'sevk_tarihi': _sevk_tarihi(p), 'bagli': True, 'sira': 9999,
                    }
                    kalemsiz_satir[p.id] = row
                row['uretilen'] += kg
                ebat_anahtar = 'Belirtilmemiş'
            else:
                row = bagsiz_satir.get(e.musteri_adi)
                if row is None:
                    row = {
                        'musteri': e.musteri_adi, 'ebat': '', 'urun': '', 'kagit': e.kagit_cinsi or '',
                        'birim': 'kg', 'siparis': None, 'uretilen': 0.0, 'kalan': None,
                        'siparis_no': '', 'siparis_tarihi': None, 'sevk_tarihi': None, 'bagli': False, 'sira': 0,
                    }
                    bagsiz_satir[e.musteri_adi] = row
                row['uretilen'] += kg
                ebat_anahtar = 'Belirtilmemiş'
            ebat_kg[ebat_anahtar] = ebat_kg.get(ebat_anahtar, 0) + kg

        # musteri -> siparis -> is emri kalem sirasi; 'Kalem secilmemis' siparisin en altinda
        siparis_ozet = sorted(list(kalem_satir.values()) + list(kalemsiz_satir.values()),
                              key=lambda r: (_tr_arama(r['musteri']), r['siparis_no'], r['sira']))
        siparis_ozet += sorted(bagsiz_satir.values(), key=lambda r: _tr_arama(r['musteri']))
        ebat_dokum = [{'ebat': k, 'kg': v, 'pct': (v / ay_toplam * 100) if ay_toplam > 0 else 0}
                      for k, v in sorted(ebat_kg.items(), key=lambda x: (x[0] == 'Belirtilmemiş', -x[1]))]
        return siparis_ozet, ebat_dokum

    def _gunluk_uretim_aylik_ozet(ay_param):
        """Is 4 (2026-10-07): Aylik Ozet + kagit dokumu + mini analiz.
        TEK sorguyla (join YOK, N+1 YOK) o ayin satirlarini (tarih,
        kagit_cinsi, musteri_adi, toplam_kg) ceker, TUM gruplamalar
        (gunluk toplam, kagit dokumu, en cok uretilen musteriler) Python
        tarafinda bu kucuk liste uzerinde yapilir; onceki ay icin ayrica
        TEK bir SUM sorgusu (sadece 1 sayi) atilir. Ay adi icin strftime
        '%B' KULLANILMAZ - sunucunun locale'i Turkce olmayabilir (Render'da
        genelde degil), bu yuzden sabit _TR_AYLAR listesi kullanilir."""
        today_d = datetime.now().date()
        try:
            ay_year, ay_month = map(int, ay_param.split('-'))
            ay_start = date(ay_year, ay_month, 1)
        except (ValueError, TypeError, AttributeError):
            ay_start = date(today_d.year, today_d.month, 1)
        ay_str = ay_start.strftime('%Y-%m')
        ay_end = date(ay_start.year + 1, 1, 1) if ay_start.month == 12 else date(ay_start.year, ay_start.month + 1, 1)
        prev_ay_start = date(ay_start.year - 1, 12, 1) if ay_start.month == 1 else date(ay_start.year, ay_start.month - 1, 1)
        next_ay_start = ay_end

        rows = db.session.query(
            DailyProductionOutput.tarih, DailyProductionOutput.kagit_cinsi,
            DailyProductionOutput.musteri_adi, DailyProductionOutput.toplam_kg
        ).filter(DailyProductionOutput.tarih >= ay_start, DailyProductionOutput.tarih < ay_end).all()

        ay_toplam = sum(r.toplam_kg for r in rows)
        gun_toplamlari = {}
        kagit_toplamlari = {}
        musteri_toplamlari = {}
        kagitsiz_satir = 0
        for r in rows:
            gun_toplamlari[r.tarih] = gun_toplamlari.get(r.tarih, 0) + r.toplam_kg
            kagit_key = r.kagit_cinsi or 'Belirtilmemiş'
            kagit_toplamlari[kagit_key] = kagit_toplamlari.get(kagit_key, 0) + r.toplam_kg
            musteri_toplamlari[r.musteri_adi] = musteri_toplamlari.get(r.musteri_adi, 0) + r.toplam_kg
            if not r.kagit_cinsi:
                kagitsiz_satir += 1

        calisilan_gun_sayisi = len(gun_toplamlari)
        gunluk_ortalama = (ay_toplam / calisilan_gun_sayisi) if calisilan_gun_sayisi else 0

        prev_toplam = db.session.query(db.func.sum(DailyProductionOutput.toplam_kg)).filter(
            DailyProductionOutput.tarih >= prev_ay_start, DailyProductionOutput.tarih < ay_start
        ).scalar() or 0
        fark_kg = ay_toplam - prev_toplam
        fark_pct = (fark_kg / prev_toplam * 100) if prev_toplam > 0 else None

        kagit_dokum = []
        for cins in DailyProductionOutput.KAGIT_CINSLERI + ['Belirtilmemiş']:
            kg = kagit_toplamlari.get(cins, 0)
            kagit_dokum.append({'cins': cins, 'kg': kg, 'pct': (kg / ay_toplam * 100) if ay_toplam > 0 else 0})

        musteri_siralı = sorted(musteri_toplamlari.items(), key=lambda x: -x[1])
        top_musteriler = [{'ad': ad, 'kg': kg, 'pct': (kg / ay_toplam * 100) if ay_toplam > 0 else 0}
                           for ad, kg in musteri_siralı[:5]]
        diger_musteri_sayisi = max(0, len(musteri_siralı) - 5)
        diger_musteri_kg = sum(kg for _, kg in musteri_siralı[5:])

        gunluk_bar = [{'tarih': d, 'kg': kg} for d, kg in sorted(gun_toplamlari.items())]

        en_yogun = max(gunluk_bar, key=lambda x: x['kg']) if gunluk_bar else None
        en_dusuk = min(gunluk_bar, key=lambda x: x['kg']) if gunluk_bar else None
        esmer_kg = kagit_toplamlari.get('Esmer Recycle', 0) + kagit_toplamlari.get('Esmer Virjin', 0)
        esmer_pct = (esmer_kg / ay_toplam * 100) if ay_toplam > 0 else 0
        top3_kg = sum(kg for _, kg in musteri_siralı[:3])
        top3_pct = (top3_kg / ay_toplam * 100) if ay_toplam > 0 else 0
        kagitsiz_pct = (kagitsiz_satir / len(rows) * 100) if rows else 0

        monthly = {
            'ay_toplam': ay_toplam, 'calisilan_gun_sayisi': calisilan_gun_sayisi,
            'gunluk_ortalama': gunluk_ortalama, 'fark_kg': fark_kg, 'fark_pct': fark_pct,
            'prev_toplam': prev_toplam, 'kagit_dokum': kagit_dokum, 'top_musteriler': top_musteriler,
            'diger_musteri_sayisi': diger_musteri_sayisi, 'diger_musteri_kg': diger_musteri_kg,
            'gunluk_bar': gunluk_bar, 'en_yogun': en_yogun, 'en_dusuk': en_dusuk,
            'esmer_pct': esmer_pct, 'top3_pct': top3_pct, 'kagitsiz_pct': kagitsiz_pct,
            'kayit_sayisi': len(rows), 'ay_baslik': f'{TR_AYLAR[ay_start.month - 1]} {ay_start.year}',
            'prev_ay_baslik': TR_AYLAR[prev_ay_start.month - 1],
        }
        # 2026-12-25 (Paket 58): siparis bazinda tablo + ebata gore dokum (eklendi,
        # yukaridaki hesaplar degismedi). Hata olursa ozet yine acilir, bu iki kart bos kalir.
        try:
            monthly['siparis_ozet'], monthly['ebat_dokum'] = _gunluk_uretim_siparis_ozeti(ay_start, ay_end, ay_toplam)
        except Exception:
            monthly['siparis_ozet'], monthly['ebat_dokum'] = [], []
        return monthly, ay_str, prev_ay_start.strftime('%Y-%m'), next_ay_start.strftime('%Y-%m')

    @app.route('/gunluk-uretim')
    @login_required
    def gunluk_uretim():
        """Is 3: atolyenin gun icinde elle doldurdugu uretim takip
        kagidinin dijital karsiligi - tarihe gore gruplanmis, her gunun
        altinda o gune ait TUM girisler + gun sonu TOPLAM kg. Musteri/Firma
        alani MERKEZI musteri arama bilesenini kullanir (customer-search.js) -
        TUM musterilerde arar, sistemde olmayan bir firma serbest metin
        olarak da girilebilir; production_id tamamen opsiyonel baglantidir
        (bkz. customer_active_productions()/add_daily_production_output()).
        2026-12-25 (Paket 58): gun listesi artik SADECE secili ayi gosterir (varsayilan
        bu ay, ?ay=YYYY-MM - aylik ozetle ayni parametre); ?musteri=... verilirse o
        musterinin TUM aylardaki kayitlari tek tabloda (_gunluk_uretim_arama_satirlari)."""
        monthly, ay_str, prev_ay_str, next_ay_str = _gunluk_uretim_aylik_ozet(request.args.get('ay', ''))
        try:
            ay_start = datetime.strptime(ay_str, '%Y-%m').date()
        except ValueError:  # ?ay=5-1 gibi anlamsiz deger - liste bu aya duser
            _bugun = datetime.now().date()
            ay_start = date(_bugun.year, _bugun.month, 1)
        ay_end = date(ay_start.year + 1, 1, 1) if ay_start.month == 12 else date(ay_start.year, ay_start.month + 1, 1)
        musteri_q = (request.args.get('musteri') or '').strip()

        entries_q = DailyProductionOutput.query.options(
            joinedload(DailyProductionOutput.customer),
            joinedload(DailyProductionOutput.production).joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(DailyProductionOutput.production_item),
        )
        arama_satirlari = None
        if len(musteri_q) >= 2:
            anahtar = _tr_arama(musteri_q)
            tum = entries_q.order_by(DailyProductionOutput.tarih.desc(), DailyProductionOutput.created_at.desc()).all()
            eslesen = [e for e in tum if anahtar in _tr_arama(e.musteri_adi)
                       or (e.customer is not None and anahtar in _tr_arama(e.customer.display_name))]
            arama_satirlari = _gunluk_uretim_arama_satirlari(eslesen)
            entries = []
        else:
            entries = entries_q.filter(
                DailyProductionOutput.tarih >= ay_start, DailyProductionOutput.tarih < ay_end
            ).order_by(DailyProductionOutput.tarih.desc(), DailyProductionOutput.created_at.asc()).all()
        photos = DailyProductionPhoto.query.filter(
            DailyProductionPhoto.tarih >= ay_start, DailyProductionPhoto.tarih < ay_end
        ).order_by(DailyProductionPhoto.tarih.desc(), DailyProductionPhoto.created_at.asc()).all()

        photos_by_date = {}
        for p in photos:
            photos_by_date.setdefault(p.tarih, []).append(p)

        groups = {}
        for e in entries:
            groups.setdefault(e.tarih, []).append(e)

        day_groups = []
        for d in sorted(groups.keys(), reverse=True):
            rows = groups[d]
            day_groups.append({
                'tarih': d,
                'rows': rows,
                'total_kg': sum(r.toplam_kg for r in rows),
                'photos': photos_by_date.get(d, []),
            })

        return render_template('gunluk_uretim.html', day_groups=day_groups, today=datetime.now().date(),
                                kagit_cinsleri=DailyProductionOutput.KAGIT_CINSLERI,
                                kagit_renkleri=KAGIT_RENKLERI,
                                monthly=monthly, ay=ay_str, prev_ay=prev_ay_str, next_ay=next_ay_str,
                                musteri_q=musteri_q, arama_satirlari=arama_satirlari)

    @app.route('/gunluk-uretim/bos-form-pdf')
    @login_required
    def gunluk_uretim_bos_form_pdf():
        """Is 5: veritabanindan veri cekmeyen, atolyede elle doldurulacak
        BOS form PDF'i - her gun yeniden basilabilsin diye buradan
        indirilir."""
        pdf = generate_gunluk_uretim_form_pdf()
        return send_file(pdf, as_attachment=True,
                          download_name=f'gunluk_uretim_takip_formu_{datetime.now().strftime("%Y%m%d")}.pdf')

    @app.route('/api/customers/<int:id>/active-productions')
    @login_required
    def customer_active_productions(id):
        """Gunluk Uretim formu - bir musteri secildiginde, o musterinin
        AKTIF (henuz teslim edilmemis) Production kayitlarini doner; form
        birden fazlaysa kullaniciya hangisine baglanacagini sectirir, hic
        yoksa (ya da kullanici baglamak istemezse) kayit production_id'siz
        (sadece musteri adi/customer_id ile) de eklenebilir - bkz.
        add_daily_production_output()."""
        customer = Customer.query.get_or_404(id)
        productions = [p for p in Production.query.filter(
            Production.deal_id.in_(db.session.query(Deal.id).filter(Deal.customer_id == customer.id))
        ).all() if not p.is_delivered]
        # 2026-10-26: her uretimin kalemleri de doner - form birden fazla
        # kalem varsa hangi kaleme yazilacagini sectirebilsin (opsiyonel).
        # 2026-12-25 (Paket 58): kalem satirlarina siparis / uretilen / kalan,
        # ebat ve kagit onerisi eklendi (form tabloda gosterir, kalem secilince
        # kagit cinsini doldurur). Uretilen /is-emirleri ile AYNI kuralla
        # (is_emri_kalem_bilgisi) hesaplanir - ikinci bir hesap yolu YOK. SADECE OKUR.
        try:
            katalog = KeseGramajKatalog.query.all()
        except Exception:
            katalog = []

        def _kalem(p, n, toplam, it):
            satir = {'id': it.id, 'label': f'IE-{p.id:05d}-{n} · {it.description}'}
            try:
                b = is_emri_kalem_bilgisi(p, it, n, toplam, katalog)
                planlanan = float(b.get('planlanan') or 0)
                uretilen = float(b.get('gerceklesen') or 0)
                satir.update({
                    'urun': b.get('urun') or it.description,
                    'ebat': _ebat_etiketi(b),
                    'kagit': b.get('kagit') or '',
                    'kagit_secim': DailyProductionOutput.kagit_tahmin(b.get('kagit'), it.description) or '',
                    'birim': b.get('birim') or 'adet',
                    'planlanan': round(planlanan, 2),
                    'uretilen': round(uretilen, 2),
                    'kalan': round(max(planlanan - uretilen, 0), 2),
                })
            except Exception:
                pass
            return satir

        sonuc = []
        for p in productions:
            kalemler = is_emri_kalemleri(p)
            sonuc.append({'id': p.id, 'label': f'{p.deal.title} - {p.stage_label}',
                          'items': [_kalem(p, n, len(kalemler), it)
                                    for n, it in enumerate(kalemler, 1) if it.urun_tipi != 'ticaret']})
        return jsonify(sonuc)

    def _sevk_fatura_uyarilari(deal):
        """2026-10-27 (Sevk/fatura korumalari): kayit SONRASI uyarilar (engel
        degil) - (1) gonderilen > gunluk uretim kaydi: gunluk uretim eksik,
        (2) faturalanan > gonderilen/uretilen: fazla faturalama."""
        from app.kalem_belge import siparis_kalem_durumu, gonderilen_cache_temizle
        mesajlar = []
        try:
            gonderilen_cache_temizle()
            for k in siparis_kalem_durumu(deal):
                if k.get('gunluk_eksik'):
                    mesajlar.append(f"{k['aciklama']}: {_miktar_tr_basit(k['gonderilen'])} {k['birim']} gönderildi ama günlük üretimde "
                                    f"{_miktar_tr_basit(k['uretim_kaydi'] or 0)} {k['birim']} kayıtlı — günlük üretimi girin "
                                    "(gönderilen koliler dahil).")
                if k['fatura'] > (k['fatura_ust'] or 0) + 0.0005 and k['fatura_ust_kaynak'] != 'sipariş':
                    mesajlar.append(f"{k['aciklama']}: toplam {_miktar_tr_basit(k['fatura'])} {k['birim']} faturalandı, "
                                    f"{k['fatura_ust_kaynak']} {_miktar_tr_basit(k['fatura_ust'])} {k['birim']} — fazla faturalama olabilir, kontrol edin.")
        except Exception:
            pass
        return mesajlar

    def _acik_siparis_dealleri(customer_id):
        """Musterinin teslim edilmemis (acik) siparisleri - manuel irsaliye
        paneli ve 'siparis secimi zorunlu' kontrolu AYNI listeyi kullanir."""
        q = Deal.query.filter(Deal.customer_id == customer_id, Deal.stage == 'kazanilan')
        if not current_user.is_admin:
            q = q.filter(Deal.user_id == current_user.id)
        sonuc = []
        for d in q.order_by(Deal.id.desc()).limit(20).all():
            p = d.production
            if p is None or p.is_delivered or p.status == 'iptal':
                continue
            sonuc.append((d, p))
        return sonuc

    @app.route('/api/customers/<int:id>/acik-siparisler')
    @login_required
    def customer_acik_siparisler(id):
        """2026-10-27 (Veri akisi 2): manuel irsaliye formu - musterinin
        teslim edilmemis siparisleri ve kalemleri (siparis / hazir / irsaliyesi
        kesilen / onerilen miktar, fiyat). Sadece okur."""
        from app.kalem_belge import siparis_kalem_durumu
        customer = Customer.query.get_or_404(id)
        sonuc = []
        for d, p in _acik_siparis_dealleri(customer.id):
            kalemler = []
            for k in siparis_kalem_durumu(d, p):
                di = k['deal_item']
                tl_fiyat = di.unit_price if (d.para_birimi or 'TRY') == 'TRY' and not di.para_birimi else None
                kalemler.append({
                    'deal_item_id': di.id, 'aciklama': di.description, 'birim': di.unit,
                    'siparis': k['siparis'], 'hazir': k['hazir'], 'irsaliye': k['irsaliye'],
                    'oneri': k['oneri_irsaliye'], 'fiyat': tl_fiyat,
                })
            sonuc.append({'deal_id': d.id, 'no': d.display_no,
                          'tarih': (p.start_date or d.deal_date).strftime('%d.%m.%Y') if (p.start_date or d.deal_date) else '',
                          'durum': p.stage_label, 'kdv': d.vat_rate, 'kalemler': kalemler})
        return jsonify(sonuc)

    @app.route('/api/customers/<int:id>/varsayilan-koli')
    @login_required
    def customer_varsayilan_koli(id):
        """2026-10-26: teklif formu - musteri secilince yeni kalemlere on-secili
        gelecek koli tipi ('baskili'/'baskisiz'). Sadece bu tek alani doner."""
        customer = Customer.query.get_or_404(id)
        return jsonify({'varsayilan_koli': customer.varsayilan_koli or 'baskili'})

    @app.route('/gunluk-uretim/add', methods=['POST'])
    @login_required
    def add_daily_production_output():
        """AJAX (JSON) endpoint - sayfa yenilenmeden art arda kalem
        eklenebilsin diye fetch() ile cagrilir (Is 3). Musteri/Firma:
        MERKEZI musteri arama bileseni (customer-search.js) ile sistemdeki
        HERHANGI bir musteri secilebilir (sadece aktif uretimi olanlarla
        sinirli DEGIL - onceki surumun gercek bug'i buydu, bir musterinin
        tek aktif uretimi teslim edilince o musteri bir daha hic
        secilemiyordu), ya da sistemde olmayan bir firma serbest metin
        olarak girilebilir. production_id TAMAMEN OPSIYONEL - sadece
        musterinin birden fazla aktif uretimi varsa ayrim icin kullanilir,
        hicbiri secilmeden de kayit eklenebilir (customer_id/production_id
        zorunlu degil, DailyProductionOutput.musteri_adi disindaki tum
        baglantilar nullable)."""
        tarih_raw = request.form.get('tarih', '').strip()
        production_id_raw = request.form.get('production_id', '').strip()
        production_item_id_raw = request.form.get('production_item_id', '').strip()
        customer_id_raw = request.form.get('customer_id', '').strip()
        musteri_adi_raw = request.form.get('musteri_adi', '').strip()
        koli_basi_kg_raw = request.form.get('koli_basi_kg', '').strip()
        koli_adedi_raw = request.form.get('koli_adedi', '').strip()
        toplam_kg_raw = request.form.get('toplam_kg', '').strip()
        aciklama = request.form.get('aciklama', '').strip() or None
        kagit_cinsi = request.form.get('kagit_cinsi', '').strip() or None

        if not tarih_raw:
            return jsonify({'error': 'Tarih girilmelidir.'}), 400
        if kagit_cinsi and kagit_cinsi not in DailyProductionOutput.KAGIT_CINSLERI:
            return jsonify({'error': 'Geçersiz kağıt cinsi.'}), 400

        production = None
        if production_id_raw:
            production = Production.query.get(int(production_id_raw))
            if not production:
                return jsonify({'error': 'Seçilen üretim kaydı bulunamadı.'}), 400

        production_item = None
        if production_item_id_raw and production:
            try:
                production_item = ProductionItem.query.get(int(production_item_id_raw))
            except ValueError:
                production_item = None
            if not production_item or production_item.production_id != production.id:
                return jsonify({'error': 'Seçilen iş emri kalemi bu üretime ait değil.'}), 400

        customer = None
        if customer_id_raw:
            customer = Customer.query.get(int(customer_id_raw))
            if not customer:
                return jsonify({'error': 'Seçilen müşteri bulunamadı.'}), 400
        elif production and production.deal:
            customer = production.deal.customer

        if not customer and not musteri_adi_raw:
            return jsonify({'error': 'Müşteri/Firma girilmelidir.'}), 400

        try:
            koli_basi_kg = float(koli_basi_kg_raw)
            koli_adedi = float(koli_adedi_raw)
        except ValueError:
            return jsonify({'error': 'Koli Başı Kg ve Koli Adedi geçerli bir sayı olmalıdır.'}), 400
        if koli_basi_kg <= 0 or koli_adedi <= 0:
            return jsonify({'error': "Koli Başı Kg ve Koli Adedi 0'dan büyük olmalıdır."}), 400

        if toplam_kg_raw:
            try:
                toplam_kg = float(toplam_kg_raw)
            except ValueError:
                return jsonify({'error': 'Toplam Kg geçerli bir sayı olmalıdır.'}), 400
        else:
            toplam_kg = koli_basi_kg * koli_adedi

        musteri_adi = customer.display_name if customer else musteri_adi_raw

        try:
            entry = DailyProductionOutput(
                tarih=datetime.strptime(tarih_raw, '%Y-%m-%d').date(),
                musteri_adi=musteri_adi,
                customer_id=customer.id if customer else None,
                production_id=production.id if production else None,
                production_item_id=production_item.id if production_item else None,
                koli_basi_kg=koli_basi_kg,
                koli_adedi=koli_adedi,
                toplam_kg=toplam_kg,
                kagit_cinsi=kagit_cinsi,
                aciklama=aciklama,
                user_id=current_user.id,
            )
            db.session.add(entry)
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({'error': 'Kayıt eklenirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.'}), 500

        return jsonify({
            'id': entry.id,
            'tarih': entry.tarih.strftime('%Y-%m-%d'),
            'tarih_display': entry.tarih.strftime('%d.%m.%Y'),
            'musteri_adi': entry.musteri_adi,
            'kagit_cinsi': entry.kagit_cinsi or '',
            'koli_basi_kg': entry.koli_basi_kg,
            'koli_adedi': entry.koli_adedi,
            'toplam_kg': entry.toplam_kg,
            'aciklama': entry.aciklama or '',
            # 2026-12-25 (Paket 58): gun tablosundaki 'Urun / Siparis' sutunu icin
            'kalem': production_item.description if production_item else '',
            'siparis': production.deal.display_no if production and production.deal else '',
        }), 201

    @app.route('/gunluk-uretim/<int:id>/kagit', methods=['POST'])
    @login_required
    def update_daily_production_output_kagit(id):
        """Is 3 (2026-10-07): bir satirin kagit_cinsi'ni SONRADAN secip/
        degistirip/bosaltabilmek icin - baska hicbir alana dokunmaz."""
        entry = DailyProductionOutput.query.get_or_404(id)
        data = request.get_json(silent=True) or {}
        kagit_cinsi = (data.get('kagit_cinsi') or '').strip() or None
        if kagit_cinsi and kagit_cinsi not in DailyProductionOutput.KAGIT_CINSLERI:
            return jsonify({'error': 'Geçersiz kağıt cinsi.'}), 400
        entry.kagit_cinsi = kagit_cinsi
        db.session.commit()
        return jsonify({'id': entry.id, 'kagit_cinsi': entry.kagit_cinsi or ''})

    @app.route('/gunluk-uretim/<int:id>/sil', methods=['POST'])
    @login_required
    def delete_daily_production_output(id):
        entry = DailyProductionOutput.query.get_or_404(id)
        db.session.delete(entry)
        db.session.commit()
        flash('Kayıt silindi!', 'success')
        return redirect(url_for('gunluk_uretim'))

    @app.route('/gunluk-uretim/foto-ekle', methods=['POST'])
    @login_required
    def add_daily_production_photo():
        """Is 4: SADECE arsivleme - hicbir OCR/okuma yapilmaz. foto_turu
        'form' (elle doldurulan kagidin fotografi) veya 'urun' (uretilen
        malin gorseli) olabilir, TARIHE baglidir (tekil satira degil)."""
        tarih_raw = request.form.get('tarih', '').strip()
        foto_turu = request.form.get('foto_turu', '').strip()
        photo_file = request.files.get('foto')

        if foto_turu not in ('form', 'urun'):
            flash('Geçersiz fotoğraf türü.', 'danger')
            return redirect(url_for('gunluk_uretim'))
        if not tarih_raw:
            flash('Tarih girilmelidir.', 'danger')
            return redirect(url_for('gunluk_uretim'))

        path, error = _save_uploaded_image(photo_file, 'gunluk_uretim')
        if error:
            flash(error, 'danger')
            return redirect(url_for('gunluk_uretim'))
        if not path:
            flash('Bir fotoğraf seçmediniz.', 'warning')
            return redirect(url_for('gunluk_uretim'))

        photo = DailyProductionPhoto(
            tarih=datetime.strptime(tarih_raw, '%Y-%m-%d').date(),
            foto_turu=foto_turu,
            dosya_yolu=path,
            user_id=current_user.id,
        )
        db.session.add(photo)
        db.session.commit()
        flash('Fotoğraf eklendi!', 'success')
        return redirect(url_for('gunluk_uretim'))

    @app.route('/production/<int:id>/tasarim-yukle', methods=['POST'])
    @login_required
    def upload_production_tasarim(id):
        production = Production.query.get_or_404(id)
        tasarim_file = request.files.get('tasarim_gorseli')
        path, error = _save_uploaded_image(tasarim_file, 'tasarimlar')
        if error:
            flash(error, 'danger')
        else:
            production.tasarim_gorseli_override = path
            db.session.commit()
            flash('Bu iş emri için tasarım görseli kaydedildi!', 'success')
        return redirect(url_for('production_detail', id=id))

    @app.route('/production/<int:id>/is-emri')
    @login_required
    def production_is_emri_pdf(id):
        production = Production.query.get_or_404(id)
        nusha = request.args.get('nusha')
        copy_labels = {'baski': 'Baskı Ustası', 'makine': 'Makine Ustası'}
        copy_label = copy_labels.get(nusha)
        customer_name = _customer_full_name(production.deal.customer)
        safe_name = _safe_filename_part(customer_name)
        # 2026-10-26: YENI yatay, kalem bazli tasarim varsayilan. Eski dikey
        # tasarim silinmedi: ?klasik=1 ile hala alinabilir (geri donus yolu).
        if request.args.get('klasik') == '1':
            pdf = generate_is_emri_pdf(production, copy_label=copy_label)
            filename = f'IsEmri_{safe_name}_IE{production.id:05d}.pdf'
            return send_file(pdf, as_attachment=True, download_name=filename)
        kalem_id = request.args.get('kalem', type=int)
        item_ids = None
        filename = f'IsEmri_{safe_name}_IE{production.id:05d}.pdf'
        if kalem_id:
            ids = [i.id for i in is_emri_kalemleri(production)]
            if kalem_id in ids:
                item_ids = [kalem_id]
                filename = f'IsEmri_{safe_name}_IE{production.id:05d}-{ids.index(kalem_id) + 1}.pdf'
        pdf = generate_is_emri_pdf_yatay(production, copy_label=copy_label, item_ids=item_ids)
        return send_file(pdf, as_attachment=True, download_name=filename)

    @app.route('/production/<int:id>/siparis-dosyasi')
    @login_required
    def production_siparis_dosyasi_pdf(id):
        """2026-10-26 (2): Siparis dosyasi - kapak + onayli teklif + tum is
        emirleri (uretim + tedarik) TEK PDF. Arsiv nushasi; sadece okur."""
        production = Production.query.get_or_404(id)
        if not current_user.is_admin and production.deal.user_id != current_user.id:
            flash('Bu siparişi görme yetkiniz yok.', 'danger')
            return redirect(url_for('production_list'))
        pdf = generate_siparis_dosyasi_pdf(production)
        safe_name = _safe_filename_part(_customer_full_name(production.deal.customer))
        return send_file(pdf, as_attachment=True,
                         download_name=f'SiparisDosyasi_{safe_name}_{production.deal.display_no}_IE{production.id:05d}.pdf')

    def _acik_uretimler_toplu():
        """Acik (uretimde/hazir) uretimler, eski -> yeni; toplu PDF icin tum
        iliskiler TEK seferde yuklenir (Neon gecikmesi - sorgu sayisi az olsun)."""
        return _apply_deal_visibility(Production.query.join(Deal, Production.deal_id == Deal.id)).options(
            joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(Production.deal).joinedload(Deal.items),
            joinedload(Production.deal).joinedload(Deal.seller),
            joinedload(Production.items).joinedload(ProductionItem.daily_outputs),
            joinedload(Production.daily_outputs),
        ).filter(Production.status.in_(['uretimde', 'hazir'])).order_by(Production.created_at.asc(), Production.id.asc()).all()

    @app.route('/is-emirleri/kontrol-listesi-pdf')
    @login_required
    def is_emirleri_kontrol_listesi_pdf():
        """2026-10-27: acik siparislerin TUM is emirleri icin sadece kontrol
        listesi (hizli, gorselsiz)."""
        pdf = generate_is_emri_kontrol_listesi_pdf(_acik_uretimler_toplu())
        return send_file(pdf, as_attachment=True,
                         download_name=f"Is_Emri_Kontrol_Listesi_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf")

    @app.route('/is-emirleri/toplu-pdf')
    @login_required
    def is_emirleri_toplu_pdf():
        """2026-10-27: acik siparislerin is emirleri, TOPLU_PARCA'lik paketler
        halinde (?parca=1,2,...) - canli 30 sn istek sinirini asmamak icin.
        Her paketin basinda o paketin kontrol listesi. Sadece okur."""
        prods = _acik_uretimler_toplu()
        parca = max(1, request.args.get('parca', 1, type=int))
        bas = (parca - 1) * TOPLU_PARCA
        secim = prods[bas:bas + TOPLU_PARCA]
        if not secim:
            flash('Bu pakette sipariş yok.', 'info')
            return redirect(url_for('is_emirleri'))
        son = bas + len(secim)
        pdf = generate_toplu_is_emri_pdf(secim, ek_baslik=f' · Paket {parca} (sipariş {bas + 1}–{son} / {len(prods)})')
        return send_file(pdf, as_attachment=True,
                         download_name=f"Is_Emirleri_Paket{parca}_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf")

    @app.route('/is-emirleri')
    @login_required
    def is_emirleri():
        """2026-10-26: KALEM BAZLI is emri takip ekrani - her satir bir uretim
        kalemi (IE-00127-1, -2...). SADECE OKUR: durum/gerceklesen,
        is_emri_kalem_bilgisi() ile PDF'teki AYNI kuralla hesaplanir
        (Gunluk Uretim'deki kalem baglantili kg + uretim detayindaki elle
        girilen uretilen miktar). Guncelleme mevcut uretim detay sayfasindan
        yapilir - yeni bir yazma yolu acilmadi. Gorunurluk: _apply_deal_visibility."""
        sekme = request.args.get('durum', 'aktif')
        q = (request.args.get('q') or '').strip()
        prod_q = _apply_deal_visibility(Production.query.join(Deal, Production.deal_id == Deal.id)).options(
            joinedload(Production.deal).joinedload(Deal.customer),
            joinedload(Production.deal).joinedload(Deal.items),
            joinedload(Production.items),
            joinedload(Production.daily_outputs),
        )
        if sekme == 'aktif':
            prod_q = prod_q.filter(Production.status.in_(['uretimde', 'hazir']))
        productions = prod_q.order_by(Production.created_at.desc()).limit(400).all()
        try:
            katalog = KeseGramajKatalog.query.all()
        except Exception:
            katalog = []
        bugun = datetime.now().date()
        satirlar = []
        try:
            from app.kalem_belge import gonderilen_onyukle
            gonderilen_onyukle(productions)
        except Exception:
            pass
        for p in productions:
            items = is_emri_kalemleri(p)
            for sira, it in enumerate(items, 1):
                b = is_emri_kalem_bilgisi(p, it, sira, len(items), katalog)
                musteri = p.deal.customer.display_name if p.deal and p.deal.customer else '-'
                if q and q.casefold() not in f"{b['no']} {musteri} {b['urun']}".casefold():
                    continue
                termin_renk = None
                if b['termin'] and b['durum'] not in ('Sevk edildi', 'İptal', 'Teslime Hazır'):
                    kalan_gun = (b['termin'] - bugun).days
                    termin_renk = 'danger' if kalan_gun < 0 else ('warning' if kalan_gun <= 3 else None)
                satirlar.append({'p': p, 'it': it, 'b': b, 'musteri': musteri, 'termin_renk': termin_renk})
        # 2026-11-03: kalem bazli gonderim takibi (parca parca kargo) -
        # gonderilen / kalan + hangi irsaliyelerle gittigi. Tek sorgu, SADECE OKUR.
        try:
            from app.kalem_belge import kalem_belge_ozeti
            _belge = kalem_belge_ozeti([s['b']['deal_item'] for s in satirlar if s['b'].get('deal_item') is not None])
        except Exception:
            _belge = {}
        for s in satirlar:
            b = s['b']
            di = b.get('deal_item')
            gond = float(b.get('gonderilen') or 0)
            plan = float(b.get('planlanan') or 0)
            s['gonderim_belgeler'] = (_belge.get(di.id) or {}).get('irsaliye_belgeler', []) if di is not None else []
            s['gonderim_kalan'] = max(plan - gond, 0)
            s['kismi_gonderim'] = gond > 0.0005 and gond < plan - 0.0005
            # 2026-12-17 (Paket 53): teslim proformasiyla kapanan kalem kismi sayilmaz, kalani yok
            if getattr(s['it'], 'status', None) == 'teslim_edildi':
                s['gonderim_kalan'] = 0
                s['kismi_gonderim'] = False
        kismi_sayi = sum(1 for s in satirlar if s['kismi_gonderim'])
        sayac = {}
        for s in satirlar:
            sayac[s['b']['durum']] = sayac.get(s['b']['durum'], 0) + 1
        filtre = request.args.get('kalem_durum', '')
        if filtre == 'kismi':
            satirlar = [s for s in satirlar if s['kismi_gonderim']]
        elif filtre:
            satirlar = [s for s in satirlar if s['b']['durum'] == filtre]
        acik_sayi = len({p.id for p in productions if p.status in ('uretimde', 'hazir')}) if sekme == 'aktif' else 0
        paketler = [(i + 1, i * TOPLU_PARCA + 1, min((i + 1) * TOPLU_PARCA, acik_sayi))
                    for i in range((acik_sayi + TOPLU_PARCA - 1) // TOPLU_PARCA)]
        return render_template('is_emirleri.html', satirlar=satirlar, sekme=sekme, q=q,
                               sayac=sayac, filtre=filtre, miktar_tr=_miktar_tr_basit, kismi_sayi=kismi_sayi,
                               acik_siparis_sayisi=acik_sayi, paketler=paketler)

    @app.route('/production/<int:id>/mark-ready', methods=['POST'])
    @login_required
    def mark_production_ready(id):
        production = Production.query.get_or_404(id)
        if production.status != 'uretimde':
            flash('Sadece "Üretimde" durumundaki iş emirleri Hazır olarak işaretlenebilir.', 'danger')
            return redirect(url_for('production_detail', id=id))

        # Her kalem icin gercek uretilen adet (fiyat/kg istenmez - Is C)
        for item in production.uretim_items:
            produced_str = request.form.get(f'produced_{item.id}', '').strip()
            if produced_str != '':
                try:
                    item.produced_quantity = float(produced_str)
                except ValueError:
                    pass
            # 2026-12-17 (Paket 53): teslim proformasiyla kapanmis kalemin durumu korunur
            if item.status != 'teslim_edildi':
                item.status = 'uretilen' if item.produced_quantity > 0 else 'bekleniyor'

        # Is 4: karma (Uretim + Ticaret) is emirlerinde eskiden bu buton
        # TUM kalemler degil sadece uretim kalemlerini kontrol ederek
        # durumu 'hazir'a geciriyordu - Ticaret kalemleri henuz "Teslime
        # Hazir" olmasa bile genel durum degisiyor, bu da Sevkiyat'in
        # eksik/gelmemis ticaret urunuyle acilmasina izin veriyordu. Artik
        # TUM kalemler (uretim.is_produced icin gercek uretilen miktar,
        # ticaret.is_produced icin ticaret_durumu='teslime_hazir') hazir
        # olmadan durum degismiyor, kullaniciya net bir ilerleme mesaji
        # gosteriliyor.
        if not production.all_items_produced:
            flash(
                f'Tüm kalemler henüz hazır değil ({production.produced_items_count}/'
                f'{production.total_items_count} kalem hazır) - Ticaret ürünlerinin '
                f'"Teslime Hazır" durumuna gelmesini bekleyin, ya da Üretim kalemlerinin '
                f'tamamı için gerçek üretilen adedi girin.', 'danger'
            )
            db.session.commit()  # girilen uretilen adetler kaybolmasin
            return redirect(url_for('production_detail', id=id))

        production.status = 'hazir'
        production.end_date = datetime.now().date()
        db.session.commit()
        flash('Üretim "Hazır" olarak işaretlendi!', 'success')
        return redirect(url_for('production_detail', id=id))

    def _sevk_kalan_miktar(production):
        """2026-10-27 (Sevk korumasi): {production_item_id: (bu sevkiyatta
        sayilacak, daha once gonderilen)}. Daha once manuel irsaliyeyle ya da
        onceki sevkiyatla giden mal tekrar gonderilmis SAYILMAZ - sadece
        'uretilen - onceden gonderilen' kadar."""
        from app.kalem_belge import gonderilen_ozeti
        oz = gonderilen_ozeti([it.deal_item_id for it in production.items if it.deal_item_id])
        sonuc = {}
        for it in production.items:
            o = oz.get(it.deal_item_id) if it.deal_item_id else None
            onceden = (o['manuel'] + o['sevkiyat']) if o else 0.0
            sonuc[it.id] = (max((it.produced_quantity or 0) - onceden, 0.0), onceden)
        return sonuc

    @app.route('/production/<int:id>/gonderildi-isaretle', methods=['POST'])
    @login_required
    def production_gonderildi_isaretle(id):
        """Is 17 (2026-10-05 denetimi, ONCEKI 'tamamla-gonder' akisinin
        DUZELTILMIS hali - onceki surum kullaniciyla netlesmemis bir
        karara dayanarak HER ZAMAN bedelsiz bir irsaliye otomatik
        olusturuyordu, kullanici bunun ISTENMEDIGINI acikca belirtti).
        Artik: irsaliye/kargo bilgisi TAMAMEN opsiyonel - form hic
        doldurulmazsa HICBIR Invoice(irsaliye) olusturulmaz, sadece
        production 'sevkiyat' (Gonderildi) durumuna gecer ve bos bir
        sevkiyat kaydi acilir. 'irsaliye_ekle' checkbox'i isaretlenip
        form gonderilirse (kargo bilgisiyle birlikte veya ayri) bedelsiz
        bir irsaliye de olusturulur. Fatura/odeme/cari HICBIR SEKILDE bu
        akistan etkilenmez (irsaliyenin cariye etkisi yoktur); detayli
        sevkiyat akisi (create_shipment_from_production) DEGISTIRILMEDI."""
        production = Production.query.get_or_404(id)
        if production.status != 'hazir':
            flash('Bu işlem için üretim "Tamamlandı" (hazır) aşamasında olmalı.', 'danger')
            return redirect(url_for('production_detail', id=id))

        recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
        recent_duplicate = Shipment.query.filter(
            Shipment.production_id == id, Shipment.created_at >= recent_cutoff
        ).first()
        if recent_duplicate:
            flash(f'SVN-{recent_duplicate.id:05d} sevkiyatı az önce zaten oluşturuldu.', 'info')
            return redirect(url_for('shipment_detail', id=recent_duplicate.id))

        deal = production.deal
        carrier = request.form.get('carrier', '').strip() or None
        tracking_number = request.form.get('tracking_number', '').strip() or None
        estimated_delivery_date_raw = request.form.get('estimated_delivery_date', '').strip()
        create_irsaliye = request.form.get('irsaliye_ekle') == 'on'
        kalan_sevk = _sevk_kalan_miktar(production)
        onceden_toplam = sum(v[1] for v in kalan_sevk.values())

        try:
            today = datetime.now().date()
            has_invoice = Invoice.query.filter_by(deal_id=deal.id, type='fatura').first() is not None
            shipment = Shipment(
                production_id=id, ship_date=today,
                estimated_delivery_date=datetime.strptime(estimated_delivery_date_raw, '%Y-%m-%d').date() if estimated_delivery_date_raw else None,
                actual_delivery_date=None if (carrier or tracking_number or estimated_delivery_date_raw) else today,
                carrier=carrier, tracking_number=tracking_number,
                status='kargoya_verildi' if (carrier or tracking_number or estimated_delivery_date_raw) else 'teslim_edildi',
                faturasiz_cikis=not has_invoice,
                notes='Sade üretim akışı - "Gönderildi" ile oluşturuldu.'
            )
            db.session.add(shipment)
            db.session.flush()
            for item in production.items:
                miktar = kalan_sevk.get(item.id, (item.produced_quantity or 0, 0))[0]
                if miktar and miktar > 0:
                    db.session.add(ShipmentItem(
                        shipment_id=shipment.id, production_item_id=item.id,
                        description=item.description, quantity=miktar, unit=item.unit
                    ))

            if create_irsaliye:
                irsaliye = Invoice.query.filter_by(deal_id=deal.id, type='irsaliye').first()
                if not irsaliye:
                    irsaliye = Invoice(
                        invoice_no=_next_invoice_no(), type='irsaliye', deal_id=deal.id,
                        customer_id=deal.customer_id, user_id=current_user.id, date=today,
                        vat_rate=deal.vat_rate, notes='Sade üretim akışı - "İrsaliye ekle" seçeneğiyle oluşturuldu.'
                    )
                    db.session.add(irsaliye)
                    db.session.flush()
                    for item in production.items:
                        miktar = kalan_sevk.get(item.id, (item.produced_quantity or 0, 0))[0]
                        if miktar and miktar > 0:
                            db.session.add(InvoiceItem(
                                invoice_id=irsaliye.id, description=item.description,
                                quantity=miktar, unit=item.unit,
                                unit_price=0, total_price=0
                            ))
                    db.session.flush()
                    irsaliye.calculate_totals()

            production.status = 'sevkiyat'
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('İşlem sırasında bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
            return redirect(url_for('production_detail', id=id))

        flash('Üretim gönderildi olarak işaretlendi!', 'success')
        if onceden_toplam > 0.0005:
            flash(f'Bu siparişten daha önce {_miktar_tr_basit(onceden_toplam)} irsaliyeyle/sevkiyatla gönderilmişti — '
                  'bu sevkiyata sadece kalan miktar yazıldı (aynı mal iki kez sayılmadı).', 'info')
        return redirect(url_for('production_detail', id=id))

    @app.route('/production/<int:id>/create-shipment', methods=['GET', 'POST'])
    @login_required
    def create_shipment_from_production(id):
        production = Production.query.get_or_404(id)

        if production.status != 'hazir':
            flash('Sevkiyat oluşturmak için üretim "Hazır" aşamasında olmalı.', 'danger')
            return redirect(url_for('production_detail', id=id))

        # Is D / Is 4: irsaliye HER DURUMDA zorunlu; fatura ise "Faturasiz Cikis"
        # onay kutusu isaretlenmeden atlanamaz.
        deal_id = production.deal_id
        has_invoice = Invoice.query.filter_by(deal_id=deal_id, type='fatura').first() is not None
        has_irsaliye = Invoice.query.filter_by(deal_id=deal_id, type='irsaliye').first() is not None
        if not has_irsaliye:
            flash('Sevkiyat oluşturmadan önce bu iş emrine bağlı bir irsaliye oluşturmalısınız.', 'danger')
            return redirect(url_for('deal_detail', id=deal_id))

        if request.method == 'POST':
            faturasiz_cikis_checked = request.form.get('faturasiz_cikis') == 'on'
            if not has_invoice and not faturasiz_cikis_checked:
                flash('Sevkiyat oluşturmadan önce fatura oluşturmalı ya da "Faturasız Çıkış" seçeneğini işaretlemelisiniz.', 'danger')
                return redirect(url_for('deal_detail', id=deal_id))

            # Cift-tiklama korumasi: ayni production icin birkac saniye once
            # zaten bir Shipment olusmussa (status='hazir' kontrolu, iki
            # istek DB'ye commit edilmeden once neredeyse ayni anda gelirse
            # ikisini de gecirebiliyordu - gercek veride bu sekilde mukerrer
            # sevkiyat olustugu tespit edildi) yeni kayit acmak yerine mevcut
            # olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = Shipment.query.filter(
                Shipment.production_id == id, Shipment.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash(f'SVN-{recent_duplicate.id:05d} sevkiyatı az önce zaten oluşturuldu.', 'info')
                return redirect(url_for('shipment_detail', id=recent_duplicate.id))

            try:
                shipment = Shipment(
                    production_id=id,
                    ship_date=datetime.strptime(request.form['ship_date'], '%Y-%m-%d').date() if request.form.get('ship_date') else datetime.now().date(),
                    estimated_delivery_date=datetime.strptime(request.form['estimated_delivery_date'], '%Y-%m-%d').date() if request.form.get('estimated_delivery_date') else None,
                    carrier=request.form.get('carrier') or None,
                    tracking_number=request.form.get('tracking_number') or None,
                    status='hazirlaniyor',
                    faturasiz_cikis=not has_invoice,
                    notes=request.form.get('notes', '')
                )
                db.session.add(shipment)
                db.session.flush()

                # Sevkiyat kalemleri, uretimde kaydedilen gercek uretilen adetten
                # otomatik olusturulur - fiyat/kg tekrar sorulmaz (Is C).
                # 2026-10-27: daha once (manuel irsaliye / onceki sevkiyat) giden
                # miktar dusulur - ayni mal iki kez gonderilmis sayilmaz.
                kalan_sevk = _sevk_kalan_miktar(production)
                for item in production.items:
                    miktar = kalan_sevk.get(item.id, (item.produced_quantity or 0, 0))[0]
                    if miktar and miktar > 0:
                        db.session.add(ShipmentItem(
                            shipment_id=shipment.id,
                            production_item_id=item.id,
                            description=item.description,
                            quantity=miktar,
                            unit=item.unit
                        ))

                production.status = 'sevkiyat'
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Sevkiyat oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('create_shipment_from_production', id=id))

            flash(f'SVN-{shipment.id:05d} sevkiyatı oluşturuldu!', 'success')
            return redirect(url_for('shipment_detail', id=shipment.id))

        return render_template('create_shipment_from_production.html', production=production, carriers=CARRIER_OPTIONS,
                                today=datetime.now().date(), has_invoice=has_invoice)

    @app.route('/shipments/<int:id>/mark-delivered', methods=['POST'])
    @login_required
    def mark_shipment_delivered(id):
        shipment = Shipment.query.get_or_404(id)
        shipment.actual_delivery_date = datetime.now().date()
        shipment.status = 'teslim_edildi'
        db.session.commit()
        flash('Sevkiyat "Teslim Edildi" olarak işaretlendi.', 'success')
        return redirect(url_for('shipment_detail', id=id))

    @app.route('/shipments/<int:id>/irsaliye')
    @login_required
    def shipment_irsaliye_pdf(id):
        shipment = Shipment.query.get_or_404(id)
        pdf = generate_irsaliye_pdf(shipment)
        return send_file(pdf, as_attachment=True, download_name=f'irsaliye_SVN-{shipment.id:05d}.pdf')

    @app.route('/shipments/<int:id>')
    @login_required
    def shipment_detail(id):
        shipment = Shipment.query.get_or_404(id)
        return render_template('shipment_detail.html', shipment=shipment)

    @app.route('/production/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_production(id):
        production = Production.query.get_or_404(id)
        if request.method == 'POST':
            new_status = request.form['status']
            # 'Sevkiyat' durumuna GECIS burada elle yapilamaz - bu asama
            # sadece create_shipment_from_production uzerinden, irsaliye/
            # fatura zorunlulugu kontrol edilerek gecilebilir. Aksi halde
            # (daha once tam olarak boyle bir kayitta - Production #33 -
            # gorulduugu gibi) hicbir Shipment/irsaliye kaydi olmadan
            # 'sevkiyat' durumuna gecilebiliyordu. Zaten 'sevkiyat'
            # durumundaki bir kaydin diger alanlarini (not vb.) duzenlemek
            # hala serbest - engellenen sadece YENI bir gecis.
            if new_status == 'sevkiyat' and production.status != 'sevkiyat':
                flash('Üretim durumu buradan doğrudan "Sevkiyat" olarak değiştirilemez. '
                      'Sevkiyat oluşturmak için üretim detayındaki "Sevkiyat Oluştur" akışını kullanın '
                      '(irsaliye/fatura kontrolü orada yapılır).', 'danger')
                return redirect(url_for('edit_production', id=id))
            production.status = new_status
            production.start_date = datetime.strptime(request.form['start_date'], '%Y-%m-%d').date() if request.form.get('start_date') else None
            production.end_date = datetime.strptime(request.form['end_date'], '%Y-%m-%d').date() if request.form.get('end_date') else None
            production.due_date = datetime.strptime(request.form['due_date'], '%Y-%m-%d').date() if request.form.get('due_date') else None
            production.notes = request.form.get('notes')
            db.session.commit()
            flash('Üretim güncellendi!', 'success')
            return redirect(url_for('production_detail', id=id))
        return render_template('edit_production.html', production=production, stages=PRODUCTION_STAGES)

    @app.route('/production/<int:id>/shipment/add', methods=['GET', 'POST'])
    @login_required
    def add_shipment(id):
        production = Production.query.get_or_404(id)
        if request.method == 'POST':
            shipment = Shipment(
                production_id=id, quantity=float(request.form['quantity']),
                unit=request.form.get('unit', 'adet'),
                weight_kg=float(request.form['weight_kg']) if request.form.get('weight_kg') else None,
                ship_date=datetime.strptime(request.form['ship_date'], '%Y-%m-%d').date() if request.form.get('ship_date') else datetime.now().date(),
                tracking_number=request.form.get('tracking_number'), carrier=request.form.get('carrier'),
                status=request.form.get('status', 'hazirlaniyor'), notes=request.form.get('notes')
            )
            db.session.add(shipment)
            db.session.commit()
            flash('Sevkiyat eklendi!', 'success')
            return redirect(url_for('production_detail', id=id))
        return render_template('add_shipment.html', production=production)

    @app.route('/shipments')
    @login_required
    def shipment_list():
        shipments = Shipment.query.options(
            joinedload(Shipment.production).joinedload(Production.deal).joinedload(Deal.customer)
        ).order_by(Shipment.created_at.desc()).all()
        for s in shipments:
            s.is_manual = False

        # Is 1: bagimsiz manuel irsaliyeler, ayri bir liste sayfasi acmadan
        # bu mevcut sevkiyat listesine "Manuel" etiketiyle karisik gosterilir.
        manual_irsaliyeler = ManualIrsaliye.query.options(
            joinedload(ManualIrsaliye.customer)
        ).order_by(ManualIrsaliye.created_at.desc()).all()
        for m in manual_irsaliyeler:
            m.is_manual = True

        rows = sorted(shipments + manual_irsaliyeler, key=lambda r: r.created_at, reverse=True)
        return render_template('shipment_list.html', rows=rows)

    @app.route('/irsaliye/manuel-olustur', methods=['GET', 'POST'])
    @login_required
    def manual_irsaliye_add():
        if request.method == 'POST':
            customer_id = request.form.get('customer_id')
            if not customer_id:
                flash('Lütfen bir müşteri seçin.', 'danger')
                return render_template('manual_irsaliye_add.html', carriers=CARRIER_OPTIONS, today=datetime.now().date())
            # 2026-10-27 (Sevk korumasi): musterinin acik siparisi varsa irsaliye
            # "Bu siparisten doldur" ya da bilincli "Siparise ait degil" secilmeden
            # kaydedilmez (Gunluk Uretim'deki zorunlu secimle ayni mantik).
            if not _int_or_none(request.form.get('deal_id')) and request.form.get('siparis_karari') != 'siparissiz' \
                    and str(customer_id).isdigit() and _acik_siparis_dealleri(int(customer_id)):
                flash('Bu müşterinin açık siparişi var: "Bu siparişten doldur" ya da "Siparişe ait değil" seçin — irsaliye oluşturulmadı.', 'danger')
                return render_template('manual_irsaliye_add.html', carriers=CARRIER_OPTIONS, today=datetime.now().date())

            # Cift-tiklama korumasi: ayni musteri icin birkac saniye once
            # zaten bir ManualIrsaliye olusmussa yeni kayit acmak yerine
            # mevcut olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = ManualIrsaliye.query.filter(
                ManualIrsaliye.customer_id == int(customer_id), ManualIrsaliye.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash(f'{recent_duplicate.display_no} irsaliyesi az önce zaten oluşturuldu.', 'info')
                return redirect(url_for('manual_irsaliye_detail', id=recent_duplicate.id))

            try:
                manual_irsaliye = ManualIrsaliye(
                    customer_id=int(customer_id),
                    ship_date=datetime.strptime(request.form['ship_date'], '%Y-%m-%d').date() if request.form.get('ship_date') else datetime.now().date(),
                    estimated_delivery_date=datetime.strptime(request.form['estimated_delivery_date'], '%Y-%m-%d').date() if request.form.get('estimated_delivery_date') else None,
                    carrier=request.form.get('carrier') or None,
                    tracking_number=request.form.get('tracking_number') or None,
                    koli_adedi=_int_or_none(request.form.get('koli_adedi')),
                    notes=request.form.get('notes', ''),
                    user_id=current_user.id,
                    vat_rate=float(request.form.get('vat_rate', 20)),
                    status='sevk_edildi'
                )
                # 2026-10-27 (Veri akisi 2): "Bu siparisten doldur" ile gelindiyse
                # siparis ve kalem baglantisi (musterinin kendi siparisi olmali).
                bagli_deal = None
                siparis_raw = _int_or_none(request.form.get('deal_id'))
                if siparis_raw:
                    bagli_deal = Deal.query.get(siparis_raw)
                    if not bagli_deal or bagli_deal.customer_id != int(customer_id):
                        bagli_deal = None
                manual_irsaliye.deal_id = bagli_deal.id if bagli_deal else None
                gecerli_kalem_idleri = {di.id for di in bagli_deal.items} if bagli_deal else set()
                kalem_birimleri = {di.id: di.unit for di in bagli_deal.items} if bagli_deal else {}
                db.session.add(manual_irsaliye)
                db.session.flush()

                for i in _form_satir_indeksleri(request.form):
                    desc = request.form.get(f'desc_{i}', '').strip()
                    qty = request.form.get(f'qty_{i}', '').strip()
                    price_raw = request.form.get(f'price_{i}', '').strip()
                    did = _int_or_none(request.form.get(f'deal_item_id_{i}'))
                    if desc and qty:
                        db.session.add(ManualIrsaliyeItem(
                            manual_irsaliye_id=manual_irsaliye.id,
                            description=desc,
                            quantity=float(qty),
                            # 2026-10-27: siparis kalemine bagli satirda birim
                            # kalemden gelir (3 koli -> 3 kg karisikligi olmasin)
                            unit=(kalem_birimleri.get(did) if did in gecerli_kalem_idleri and kalem_birimleri.get(did)
                                  else request.form.get(f'unit_{i}', 'adet')),
                            unit_price=float(price_raw) if price_raw else 0,
                            deal_item_id=did if did in gecerli_kalem_idleri else None
                        ))

                db.session.flush()

                # Is 5 madde 2+4: fiyat GIRILMIS kalem varsa (en az biri)
                # otomatik dahili takip faturasi olustur, irsaliyeye bagla
                # (invoice_id) - borc bu sayede Cari Hesap'a (Invoice.
                # customer_id uzerinden, mevcut tek merkezi hesaplama)
                # otomatik duser. Hic fiyat girilmediyse (eski davranis)
                # hicbir fatura olusmaz.
                if manual_irsaliye.is_priced:
                    auto_invoice = Invoice(
                        invoice_no=_next_invoice_no(),
                        type='fatura',
                        deal_id=manual_irsaliye.deal_id,
                        customer_id=manual_irsaliye.customer_id,
                        user_id=current_user.id,
                        date=manual_irsaliye.ship_date or datetime.now().date(),
                        vat_rate=manual_irsaliye.vat_rate,
                        notes=f'{manual_irsaliye.display_no} irsaliyesinden otomatik oluşturuldu.'
                    )
                    db.session.add(auto_invoice)
                    db.session.flush()
                    for item in manual_irsaliye.items:
                        db.session.add(InvoiceItem(
                            invoice_id=auto_invoice.id,
                            description=item.description,
                            quantity=item.quantity,
                            unit=item.unit,
                            unit_price=item.unit_price or 0,
                            total_price=item.total_price,
                            deal_item_id=item.deal_item_id
                        ))
                    db.session.flush()
                    auto_invoice.calculate_totals()
                    manual_irsaliye.invoice_id = auto_invoice.id

                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('İrsaliye oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('manual_irsaliye_add'))

            if manual_irsaliye.invoice_id:
                flash(f'{manual_irsaliye.display_no} manuel irsaliyesi oluşturuldu ve {auto_invoice.display_no} dahili fatura otomatik oluşturuldu!', 'success')
            else:
                flash(f'{manual_irsaliye.display_no} manuel irsaliyesi oluşturuldu!', 'success')
            if manual_irsaliye.deal_id:
                for m in _sevk_fatura_uyarilari(Deal.query.get(manual_irsaliye.deal_id)):
                    flash('⚠ ' + m, 'warning')
            return redirect(url_for('manual_irsaliye_detail', id=manual_irsaliye.id))

        return render_template('manual_irsaliye_add.html', carriers=CARRIER_OPTIONS, today=datetime.now().date())

    @app.route('/irsaliye/manuel/<int:id>')
    @login_required
    def manual_irsaliye_detail(id):
        manual_irsaliye = ManualIrsaliye.query.get_or_404(id)
        fark_var_mi = _irsaliye_fatura_farkli_mi(manual_irsaliye, manual_irsaliye.invoice)
        loglar = IrsaliyeDegisiklikLog.query.filter_by(irsaliye_id=id).order_by(IrsaliyeDegisiklikLog.tarih.desc()).all()
        return render_template('manual_irsaliye_detail.html', manual_irsaliye=manual_irsaliye,
                                fark_var_mi=fark_var_mi, loglar=loglar,
                                kilitli=_invoice_locked(manual_irsaliye.invoice))

    @app.route('/irsaliye/manuel/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def manual_irsaliye_edit(id):
        """Paket B - Is B2: manuel irsaliye duzenleme + (istege bagli) bagli
        faturayi da esitleme. Muhasebeye gonderilmis bir faturaya bagliysa
        KILITLI - duzenlemeye izin verilmez."""
        manual_irsaliye = ManualIrsaliye.query.get_or_404(id)
        if _invoice_locked(manual_irsaliye.invoice):
            flash(f'🔒 {manual_irsaliye.invoice.display_no} muhasebeye gönderildi, düzenleme kapalı. Önce işareti kaldırın.', 'danger')
            return redirect(url_for('manual_irsaliye_detail', id=id))

        if request.method == 'POST':
            onceki_irs = _irsaliye_items_snapshot(manual_irsaliye.items)
            try:
                manual_irsaliye.ship_date = datetime.strptime(request.form['ship_date'], '%Y-%m-%d').date() if request.form.get('ship_date') else manual_irsaliye.ship_date
                manual_irsaliye.estimated_delivery_date = datetime.strptime(request.form['estimated_delivery_date'], '%Y-%m-%d').date() if request.form.get('estimated_delivery_date') else None
                manual_irsaliye.carrier = request.form.get('carrier') or None
                manual_irsaliye.tracking_number = request.form.get('tracking_number') or None
                manual_irsaliye.koli_adedi = _int_or_none(request.form.get('koli_adedi'))
                manual_irsaliye.notes = request.form.get('notes', '')
                manual_irsaliye.vat_rate = float(request.form.get('vat_rate', 20))

                ManualIrsaliyeItem.query.filter_by(manual_irsaliye_id=id).delete()
                new_irs_items = []
                i = 0
                for i in _form_satir_indeksleri(request.form):  # 2026-11-02: silinen satirdan sonrakiler kaybolmasin
                    desc = request.form.get(f'desc_{i}', '').strip()
                    qty = request.form.get(f'qty_{i}', '').strip()
                    price_raw = request.form.get(f'price_{i}', '').strip()
                    if desc and qty:
                        new_item = ManualIrsaliyeItem(
                            manual_irsaliye_id=id, description=desc, quantity=float(qty),
                            unit=request.form.get(f'unit_{i}', 'adet'),
                            unit_price=float(price_raw) if price_raw else 0
                        )
                        db.session.add(new_item)
                        new_irs_items.append(new_item)
                db.session.flush()

                sync_requested = request.form.get('esitle_fatura') == 'on'
                synced = False
                if sync_requested and manual_irsaliye.invoice_id:
                    invoice = manual_irsaliye.invoice
                    onceki_fat = _invoice_items_snapshot(invoice.items)
                    InvoiceItem.query.filter_by(invoice_id=invoice.id).delete()
                    db.session.flush()
                    for item in new_irs_items:
                        db.session.add(InvoiceItem(
                            invoice_id=invoice.id, description=item.description, quantity=item.quantity,
                            unit=item.unit, unit_price=item.unit_price or 0, total_price=item.total_price
                        ))
                    db.session.flush()
                    invoice.vat_rate = manual_irsaliye.vat_rate
                    db.session.expire(invoice, ['items'])  # 2026-10-29: eski kalemlerle toplama hatasi
                    invoice.calculate_totals()
                    invoice.updated_by_user_id = current_user.id
                    invoice.updated_at = datetime.utcnow()
                    _log_irsaliye_degisiklik(
                        manual_irsaliye, invoice,
                        f'İrsaliye düzenlendi, bağlı fatura {invoice.display_no} eşitlendi.',
                        {'irsaliye': onceki_irs, 'fatura': onceki_fat},
                        {'irsaliye': _irsaliye_items_snapshot(new_irs_items), 'fatura': _invoice_items_snapshot(invoice.items)},
                    )
                    synced = True
                else:
                    _log_irsaliye_degisiklik(
                        manual_irsaliye, manual_irsaliye.invoice, 'İrsaliye düzenlendi (fatura eşitlenmedi).',
                        {'irsaliye': onceki_irs}, {'irsaliye': _irsaliye_items_snapshot(new_irs_items)},
                    )
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('İrsaliye düzenlenirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
                return redirect(url_for('manual_irsaliye_edit', id=id))

            flash(f'{manual_irsaliye.display_no} güncellendi!' + (' Bağlı fatura da eşitlendi.' if synced else ''), 'success')
            return redirect(url_for('manual_irsaliye_detail', id=id))

        return render_template('manual_irsaliye_edit.html', manual_irsaliye=manual_irsaliye, carriers=CARRIER_OPTIONS)

    @app.route('/irsaliye/manuel/<int:id>/esitle/<yon>', methods=['GET', 'POST'])
    @login_required
    def manual_irsaliye_esitle(id, yon):
        """Paket B - Is B2: fark uyarisi kutusundaki iki esitleme dugmesi.
        GET: 'ara onay' sayfasi (ne degisecek). POST: onayli uygulama.
        yon: 'faturadan_irsaliyeye' veya 'irsaliyeden_faturaya'."""
        if yon not in ('faturadan_irsaliyeye', 'irsaliyeden_faturaya'):
            flash('Geçersiz yön.', 'danger')
            return redirect(url_for('manual_irsaliye_detail', id=id))
        manual_irsaliye = ManualIrsaliye.query.get_or_404(id)
        invoice = manual_irsaliye.invoice
        if not invoice:
            flash('Bu irsaliyeye bağlı fatura yok.', 'danger')
            return redirect(url_for('manual_irsaliye_detail', id=id))
        if _invoice_locked(invoice):
            flash(f'🔒 {invoice.display_no} muhasebeye gönderildi, eşitleme kapalı. Önce işareti kaldırın.', 'danger')
            return redirect(url_for('manual_irsaliye_detail', id=id))

        if request.method == 'POST':
            onceki_irs = _irsaliye_items_snapshot(manual_irsaliye.items)
            onceki_fat = _invoice_items_snapshot(invoice.items)
            if yon == 'faturadan_irsaliyeye':
                ManualIrsaliyeItem.query.filter_by(manual_irsaliye_id=id).delete()
                db.session.flush()
                for item in invoice.items:
                    db.session.add(ManualIrsaliyeItem(
                        manual_irsaliye_id=id, description=item.description, quantity=item.quantity,
                        unit=item.unit, unit_price=item.unit_price
                    ))
                manual_irsaliye.vat_rate = invoice.vat_rate
                aciklama = f'Faturaya ({invoice.display_no}) göre irsaliye güncellendi.'
            else:
                InvoiceItem.query.filter_by(invoice_id=invoice.id).delete()
                db.session.flush()
                for item in manual_irsaliye.items:
                    db.session.add(InvoiceItem(
                        invoice_id=invoice.id, description=item.description, quantity=item.quantity,
                        unit=item.unit, unit_price=item.unit_price or 0, total_price=item.total_price
                    ))
                invoice.vat_rate = manual_irsaliye.vat_rate
                invoice.updated_by_user_id = current_user.id
                invoice.updated_at = datetime.utcnow()
                aciklama = f'İrsaliyeye göre fatura ({invoice.display_no}) güncellendi.'
            db.session.flush()
            # 2026-10-29: toplu silme oturumdaki kalem listelerini guncellemiyor -
            # toplam ve log ESKI kalemlerden hesaplaniyordu.
            db.session.expire(invoice, ['items'])
            db.session.expire(manual_irsaliye, ['items'])
            invoice.calculate_totals()
            _log_irsaliye_degisiklik(
                manual_irsaliye, invoice, aciklama,
                {'irsaliye': onceki_irs, 'fatura': onceki_fat},
                {'irsaliye': _irsaliye_items_snapshot(manual_irsaliye.items), 'fatura': _invoice_items_snapshot(invoice.items)},
            )
            db.session.commit()
            flash('Eşitleme tamamlandı.', 'success')
            return redirect(url_for('manual_irsaliye_detail', id=id))

        # GET: ara onay sayfasi
        kaynak = invoice.items if yon == 'faturadan_irsaliyeye' else manual_irsaliye.items
        hedef_once = manual_irsaliye.items if yon == 'faturadan_irsaliyeye' else invoice.items
        return render_template('irsaliye_esitle_onay.html', manual_irsaliye=manual_irsaliye, invoice=invoice,
                                yon=yon, kaynak_kalemler=kaynak, hedef_kalemler_once=hedef_once)

    @app.route('/irsaliye/manuel/<int:id>/pdf')
    @login_required
    def manual_irsaliye_pdf(id):
        """Is 5 madde 3: ?priced=1 ile fiyatli PDF (yalnizca irsaliye
        fiyatliysa anlamli - generate_manual_irsaliye_pdf fiyatsizsa zaten
        sessizce fiyatsiz tabloya duser), varsayilan fiyatsiz."""
        manual_irsaliye = ManualIrsaliye.query.get_or_404(id)
        show_prices = request.args.get('priced') == '1'
        pdf = generate_manual_irsaliye_pdf(manual_irsaliye, show_prices=show_prices)
        suffix = '_fiyatli' if show_prices and manual_irsaliye.is_priced else ''
        return send_file(pdf, as_attachment=True, download_name=f'irsaliye_{manual_irsaliye.display_no}{suffix}.pdf')

    @app.route('/irsaliye/manuel/<int:id>/mark-delivered', methods=['POST'])
    @login_required
    def mark_manual_irsaliye_delivered(id):
        manual_irsaliye = ManualIrsaliye.query.get_or_404(id)
        manual_irsaliye.actual_delivery_date = datetime.now().date()
        manual_irsaliye.status = 'teslim_edildi'
        db.session.commit()
        flash(f'{manual_irsaliye.display_no} "Teslim Edildi" olarak işaretlendi.', 'success')
        # 2026-10-27: sevkiyat listesindeki hizli butondan gelindiyse listeye don
        if request.form.get('donus') == 'liste':
            return redirect(url_for('shipment_list'))
        return redirect(url_for('manual_irsaliye_detail', id=id))

    @app.route('/shipments/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_shipment(id):
        shipment = Shipment.query.get_or_404(id)
        if request.method == 'POST':
            shipment.ship_date = datetime.strptime(request.form['ship_date'], '%Y-%m-%d').date() if request.form.get('ship_date') else None
            shipment.estimated_delivery_date = datetime.strptime(request.form['estimated_delivery_date'], '%Y-%m-%d').date() if request.form.get('estimated_delivery_date') else None
            shipment.tracking_number = request.form.get('tracking_number') or None
            shipment.carrier = request.form.get('carrier') or None
            shipment.status = request.form['status']
            if shipment.status == 'teslim_edildi' and not shipment.actual_delivery_date:
                shipment.actual_delivery_date = datetime.now().date()
            shipment.notes = request.form.get('notes')
            db.session.commit()
            flash('Sevkiyat güncellendi!', 'success')
            return redirect(url_for('production_detail', id=shipment.production_id))
        return render_template('edit_shipment.html', shipment=shipment, carriers=CARRIER_OPTIONS, statuses=SHIPMENT_STATUSES)

    @app.route('/products')
    @login_required
    def products():
        search = request.args.get('search', '')
        low_stock_filter = request.args.get('low_stock') == '1'
        query = Product.query
        if search:
            query = query.filter(db.or_(
                Product.name.ilike(f'%{search}%'), Product.sku.ilike(f'%{search}%'),
                Product.category.ilike(f'%{search}%')
            ))
        if low_stock_filter:
            # Is B (sag panel linki): Dashboard'daki "N urun kritik seviyede"
            # ile AYNI tanim (bkz. index() route'u).
            query = query.filter(Product.stock_quantity <= Product.min_stock)
        products = query.order_by(Product.name).all()
        return render_template('products.html', products=products, search=search, low_stock_filter=low_stock_filter)

    @app.route('/products/add', methods=['GET', 'POST'])
    @login_required
    def add_product():
        if request.method == 'POST':
            product = Product(
                name=request.form['name'], sku=request.form.get('sku'),
                description=request.form.get('description'), unit=request.form.get('unit', 'adet'),
                stock_quantity=float(request.form.get('stock_quantity', 0)),
                min_stock=float(request.form.get('min_stock', 0)),
                cost_price=float(request.form.get('cost_price', 0)),
                sell_price=float(request.form.get('sell_price', 0)),
                category=request.form.get('category')
            )
            db.session.add(product)
            db.session.commit()
            flash('Ürün eklendi!', 'success')
            return redirect(url_for('products'))
        return render_template('add_product.html')

    @app.route('/products/<int:id>')
    @login_required
    def product_detail(id):
        product = Product.query.get_or_404(id)
        return render_template('product_detail.html', product=product)

    @app.route('/products/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_product(id):
        product = Product.query.get_or_404(id)
        if request.method == 'POST':
            product.name = request.form['name']
            product.sku = request.form.get('sku')
            product.description = request.form.get('description')
            product.unit = request.form.get('unit', 'adet')
            product.stock_quantity = float(request.form.get('stock_quantity', 0))
            product.min_stock = float(request.form.get('min_stock', 0))
            product.cost_price = float(request.form.get('cost_price', 0))
            product.sell_price = float(request.form.get('sell_price', 0))
            product.category = request.form.get('category')
            product.status = request.form.get('status', 'aktif')
            db.session.commit()
            flash('Ürün güncellendi!', 'success')
            return redirect(url_for('product_detail', id=id))
        return render_template('edit_product.html', product=product)

    @app.route('/products/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_product(id):
        product = Product.query.get_or_404(id)
        db.session.delete(product)
        db.session.commit()
        flash('Ürün silindi!', 'success')
        return redirect(url_for('products'))

    @app.route('/products/export/excel')
    @login_required
    def products_export_excel():
        products = Product.query.all()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Ürünler'
        headers = ['SKU', 'Ürün Adı', 'Kategori', 'Birim', 'Stok', 'Min Stok', 'Maliyet', 'Satış Fiyatı', 'Durum']
        ws.append(headers)
        for p in products:
            ws.append([p.sku or '', p.name, p.category or '', p.unit, p.stock_quantity, p.min_stock, 
                       p.cost_price, p.sell_price, 'Düşük Stok' if p.is_low_stock else p.status])
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f'urunler_{datetime.now().strftime("%Y%m%d")}.xlsx')

    @app.route('/tasks')
    @login_required
    def tasks():
        status_filter = request.args.get('status', '')
        query = Task.query
        # Is B (sag panel linki): 'acik' ozel degeri - Ozet Panel'deki
        # "N acik gorev" sayisiyla AYNI tanim (tamamlanmamis TUM gorevler,
        # tek bir status degerine indirgenemeyen bir kume).
        if status_filter == 'acik':
            query = query.filter(Task.status != 'tamamlandi')
        elif status_filter:
            query = query.filter(Task.status == status_filter)
        tasks = query.order_by(Task.due_date).all()
        return render_template('tasks.html', tasks=tasks, status_filter=status_filter)

    @app.route('/tasks/add', methods=['GET', 'POST'])
    @login_required
    def add_task():
        if request.method == 'POST':
            # Cift-tiklama korumasi: ayni kullanici, ayni baslikla 30 saniye
            # icinde tekrar gorev eklemeye calisirsa mevcut olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = Task.query.filter(
                Task.user_id == current_user.id, Task.title == request.form['title'],
                Task.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash('Bu görev az önce zaten eklendi.', 'info')
                return redirect(url_for('tasks'))

            task = Task(
                title=request.form['title'], description=request.form.get('description'),
                due_date=datetime.strptime(request.form['due_date'], '%Y-%m-%d').date() if request.form.get('due_date') else None,
                due_time=datetime.strptime(request.form['due_time'], '%H:%M').time() if request.form.get('due_time') else None,
                priority=request.form.get('priority', 'orta'),
                category=request.form.get('category'),
                customer_id=int(request.form['customer_id']) if request.form.get('customer_id') else None,
                deal_id=int(request.form['deal_id']) if request.form.get('deal_id') else None,
                user_id=current_user.id
            )
            db.session.add(task)
            db.session.commit()
            flash('Görev eklendi!', 'success')
            return redirect(url_for('tasks'))
        # customers listesi kullanilmiyor - form merkezi musteri arama
        # bilesenini kullaniyor (customer-search.js), deals kucuk bir
        # <select> icin gerekli, o yuzden korundu.
        deals = Deal.query.order_by(Deal.title).all()
        return render_template('add_task.html', deals=deals)

    @app.route('/tasks/<int:id>/complete', methods=['POST'])
    @login_required
    def complete_task(id):
        task = Task.query.get_or_404(id)
        task.status = 'tamamlandi'
        task.completed_at = datetime.utcnow()
        db.session.commit()
        flash('Görev tamamlandı!', 'success')
        return redirect(url_for('tasks'))

    @app.route('/tasks/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_task(id):
        task = Task.query.get_or_404(id)
        db.session.delete(task)
        db.session.commit()
        flash('Görev silindi!', 'success')
        return redirect(url_for('tasks'))

    @app.route('/calendar')
    @login_required
    def calendar():
        year = int(request.args.get('year', datetime.now().year))
        month = int(request.args.get('month', datetime.now().month))
        first_day = date(year, month, 1)
        if month == 12:
            last_day = date(year + 1, 1, 1) - timedelta(days=1)
        else:
            last_day = date(year, month + 1, 1) - timedelta(days=1)
        
        tasks = Task.query.filter(Task.due_date.between(first_day, last_day)).all()
        deals_expiring = _apply_deal_visibility(
            Deal.query.filter(Deal.valid_until.between(first_day, last_day))
        ).all()
        
        cal_tasks = {}
        for t in tasks:
            day = t.due_date.day
            if day not in cal_tasks:
                cal_tasks[day] = []
            cal_tasks[day].append(t)
        
        cal_deals = {}
        for d in deals_expiring:
            day = d.valid_until.day
            if day not in cal_deals:
                cal_deals[day] = []
            cal_deals[day].append(d)
        
        return render_template('calendar.html', year=year, month=month, tasks=cal_tasks, deals=cal_deals, first_day=first_day, last_day=last_day, today=datetime.now().date())

    @app.route('/raporlar/irsaliye-fatura-farklari')
    @login_required
    def irsaliye_fatura_farklari_raporu():
        """Paket B - Is B2: SADECE OKUMA - bagli faturasi olan tum manuel
        irsaliyeler arasindan kalemleri UYUSMAYANLARI listeler. Duzeltme
        dugmesi YOK (otomatik duzeltme bilerek yapilmaz) - her satir ilgili
        irsaliyeye linklidir, duzeltme oradan (fark uyarisi kutusu) yapilir."""
        adaylar = ManualIrsaliye.query.filter(ManualIrsaliye.invoice_id.isnot(None)).options(
            joinedload(ManualIrsaliye.invoice), joinedload(ManualIrsaliye.customer)
        ).all()
        farkli_olanlar = [m for m in adaylar if _irsaliye_fatura_farkli_mi(m, m.invoice)]
        return render_template('irsaliye_fatura_farklari.html', farkli_olanlar=farkli_olanlar)

    @app.route('/reports')
    @login_required
    def reports():
        # Is 1: bu 4 sorgunun tamami eskiden gorunurluk kisitlamasi hic
        # uygulamiyordu - normal bir kullanici /reports'ta baskalarinin
        # tekliflerinden turetilen istatistikleri gorebiliyordu.
        stage_stats = _apply_deal_visibility(
            db.session.query(Deal.stage, db.func.count(Deal.id), db.func.sum(Deal.value))
        ).group_by(Deal.stage).all()
        recent_deals = _apply_deal_visibility(Deal.query).order_by(Deal.created_at.desc()).limit(5).all()
        top_customers = _apply_deal_visibility(
            db.session.query(Customer, db.func.count(Deal.id).label('deal_count'),
                              db.func.sum(Deal.value).label('total_value')).join(Deal)
        ).group_by(Customer).order_by(db.text('total_value DESC')).limit(5).all()

        production_stats = db.session.query(Production.status, db.func.count(Production.id)).group_by(Production.status).all()

        monthly_sales_rows2 = _apply_deal_visibility(
            db.session.query(
                db.func.to_char(Deal.created_at, 'YYYY-MM').label('month'),
                db.func.sum(Deal.value).label('total')
            ).filter(Deal.stage == 'kazanilan')
        ).group_by(db.func.to_char(Deal.created_at, 'YYYY-MM')).order_by(db.text('1 DESC')).limit(12).all()
        monthly_sales = [(r.month, r.total) for r in monthly_sales_rows2]
        return render_template('reports.html', stage_stats=stage_stats, recent_deals=recent_deals,
                             top_customers=top_customers, production_stats=production_stats, monthly_sales=monthly_sales)

    @app.route('/api/chart-data')
    @login_required
    def chart_data():
        stage_stats = _apply_deal_visibility(
            db.session.query(Deal.stage, db.func.count(Deal.id))
        ).group_by(Deal.stage).all()
        monthly_sales = _apply_deal_visibility(
            db.session.query(
                db.func.to_char(Deal.created_at, 'YYYY-MM').label('month'),
                db.func.sum(Deal.value).label('total')
            ).filter(Deal.stage == 'kazanilan')
        ).group_by(db.func.to_char(Deal.created_at, 'YYYY-MM')).order_by(db.text('1 DESC')).limit(6).all()
        
        return jsonify({
            'stages': [{'stage': s[0], 'count': s[1]} for s in stage_stats],
            'sales': [{'month': s[0], 'total': s[1] or 0} for s in monthly_sales]
        })

    @app.route('/commissions')
    @login_required
    def commissions():
        """Performans (2026-10-05 denetimi): joinedload olmadan 36 satirda
        sablondaki c.deal.customer erisimi (2 ayri lazy-load) 27 saniyeye
        mal oluyordu."""
        base_q = Commission.query.options(joinedload(Commission.deal).joinedload(Deal.customer))
        if current_user.is_admin:
            commissions = base_q.order_by(Commission.created_at.desc()).all()
        else:
            commissions = base_q.filter_by(user_id=current_user.id).order_by(Commission.created_at.desc()).all()
        
        total_pending = sum(c.amount for c in commissions if c.status == 'odenmedi')
        total_paid = sum(c.amount for c in commissions if c.status == 'odendi')
        
        user_stats = {}
        for c in commissions:
            uid = c.user_id
            if uid not in user_stats:
                user_stats[uid] = {'pending': 0, 'paid': 0, 'count': 0}
            user_stats[uid]['count'] += 1
            if c.status == 'odenmedi':
                user_stats[uid]['pending'] += c.amount
            else:
                user_stats[uid]['paid'] += c.amount
        
        return render_template('commissions.html', commissions=commissions, 
                             total_pending=total_pending, total_paid=total_paid, user_stats=user_stats)

    @app.route('/commissions/<int:id>/pay', methods=['POST'])
    @admin_required
    def pay_commission(id):
        # Bir satiscinin KENDI primini "odendi" isaretleyebilmesi (yalnizca
        # commission.user_id == current_user.id kontroluyle) is mantigi
        # acisindan yanlis olurdu - odeme durumu bir bordro/muhasebe
        # alanidir, sahibi tarafindan degistirilmemeli. Toplu odeme
        # (pay_all_commissions) zaten @admin_required, tutarlilik icin
        # tekil odeme de ayni korumaya alindi.
        commission = Commission.query.get_or_404(id)
        commission.status = 'odendi'
        commission.paid_at = datetime.utcnow()
        db.session.commit()
        flash(f'{commission.amount:,.2f} ₺ prim ödendi olarak işaretlendi.', 'success')
        return redirect(url_for('commissions'))

    @app.route('/commissions/pay-all', methods=['POST'])
    @admin_required
    def pay_all_commissions():
        Commission.query.filter_by(status='odenmedi').update({'status': 'odendi', 'paid_at': datetime.utcnow()})
        db.session.commit()
        flash('Tüm ödenmemiş primler ödendi olarak işaretlendi.', 'success')
        return redirect(url_for('commissions'))

    def _record_system_error(source, page, message, line=None, browser=None, user_id=None):
        """Hata yakalayici - AYNI hatayi (source+page+message+line'in
        md5'i) tekrar tekrar yeni satir olarak ACMAZ, mevcut satirin
        count'unu +1 artirip last_seen'i guncelleyip o satiri geri dondurur.
        Cozulmus (resolved=True) bir hata TEKRAR olursa, 'yeniden acilmis'
        sayilip resolved=False'a dondurulur - cozulmemis gibi gorunsun."""
        message = (message or '')[:2000]
        page = (page or '')[:300]
        key_src = f'{source}|{page}|{message}|{line}'
        dedup_key = hashlib.md5(key_src.encode('utf-8', errors='ignore')).hexdigest()
        existing = SystemError.query.filter_by(dedup_key=dedup_key).first()
        if existing:
            existing.count += 1
            existing.last_seen = datetime.utcnow()
            if existing.resolved:
                existing.resolved = False
                existing.resolved_at = None
                existing.resolved_by_user_id = None
            db.session.commit()
            return existing
        err = SystemError(
            dedup_key=dedup_key, source=source, page=page, message=message, line=line,
            browser=(browser or '')[:300] or None, user_id=user_id
        )
        db.session.add(err)
        db.session.commit()
        return err

    @app.route('/api/js-error', methods=['POST'])
    @csrf.exempt
    @limiter.limit('30 per minute')
    def report_js_error():
        """Tarayici-ici JS hatalarini (window.onerror/unhandledrejection,
        bkz. base.html) kaydeder. CSRF'ten MUAFTIR - bir hata tam da CSRF
        token'in bozuk/suresi dolmus oldugu bir durumda olusabilir, bu
        yuzden hata raporlamanin kendisi CSRF'e bagli OLMAMALI. Oturumsuz
        (login olmadan, orn. login sayfasindaki bir hata) da calisir."""
        data = request.get_json(silent=True) or {}
        try:
            user_id = current_user.id if current_user.is_authenticated else None
        except Exception:
            user_id = None
        _record_system_error(
            source='js', page=data.get('page'), message=data.get('message'),
            line=data.get('line'), browser=request.headers.get('User-Agent'), user_id=user_id
        )
        return '', 204

    @app.errorhandler(500)
    def handle_server_error(e):
        import traceback
        # 2026-12-23 (Paket 54): ONCE rollback. Hata bir veritabani hatasiysa
        # (orn. alan uzunlugu) oturum bozuk kaliyor, hata kaydi da patlayip
        # kullaniciya beyaz "Internal Server Error" sayfasi donuyordu ve hata
        # Sistem Hatalari'na hic dusmuyordu.
        hata_metni = traceback.format_exc()[-2000:]
        try:
            db.session.rollback()
        except Exception:
            pass
        try:
            user_id = current_user.id if current_user.is_authenticated else None
        except Exception:
            user_id = None
        try:
            _record_system_error(
                source='server', page=request.path, message=hata_metni,
                browser=request.headers.get('User-Agent'), user_id=user_id
            )
        except Exception:
            db.session.rollback()
        return render_template('500.html'), 500

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        """2026-12-23 (Paket 54): suresi dolmus / eksik form guvenlik anahtari.
        Eskiden beyaz ingilizce 'Bad Request' sayfasi cikiyordu, hicbir yere
        kaydedilmiyordu. Artik Turkce aciklama + 'Forma geri don' (geri donunce
        sayfadaki anahtar base.html'de tazelenir, Kaydet'e yeniden basmak yeter)
        ve Sistem Hatalari'na kayit (kaynak 'csrf')."""
        try:
            db.session.rollback()
            user_id = current_user.id if current_user.is_authenticated else None
            _record_system_error(
                source='csrf', page=request.path, message=f'Form güvenlik anahtarı: {e.description}',
                browser=request.headers.get('User-Agent'), user_id=user_id
            )
        except Exception:
            db.session.rollback()
        return render_template('csrf_hatasi.html'), 400

    def _sessiz_hata_kaydet():
        """2026-12-23 (Paket 54): try/except ile yakalanip kullaniciya 'bir hata
        olustu' denen hatalar da Sistem Hatalari'na dussun (eskiden iz kalmiyordu).
        Cagiran once db.session.rollback() yapmis olmali."""
        import traceback
        try:
            user_id = current_user.id if current_user.is_authenticated else None
            _record_system_error(
                source='server', page=request.path, message=traceback.format_exc()[-2000:],
                browser=request.headers.get('User-Agent'), user_id=user_id
            )
        except Exception:
            db.session.rollback()

    @app.route('/sistem-hatalari')
    @admin_required
    def sistem_hatalari():
        gosterilen = request.args.get('durum', 'acik')  # 'acik' / 'cozuldu' / 'tumu'
        q = SystemError.query
        if gosterilen == 'acik':
            q = q.filter_by(resolved=False)
        elif gosterilen == 'cozuldu':
            q = q.filter_by(resolved=True)
        errors = q.order_by(SystemError.last_seen.desc()).all()
        return render_template('sistem_hatalari.html', errors=errors, gosterilen=gosterilen)

    @app.route('/sistem-hatalari/<int:id>/cozuldu', methods=['POST'])
    @admin_required
    def sistem_hatasi_cozuldu(id):
        err = SystemError.query.get_or_404(id)
        err.resolved = True
        err.resolved_at = datetime.utcnow()
        err.resolved_by_user_id = current_user.id
        db.session.commit()
        flash('Hata çözüldü olarak işaretlendi.', 'success')
        return redirect(url_for('sistem_hatalari', durum=request.args.get('durum', 'acik')))

    @app.route('/settings')
    @admin_required
    def settings():
        db_size = db.session.execute(db.text("SELECT pg_database_size(current_database())")).scalar()

        customer_count = Customer.query.count()
        deal_count = Deal.query.count()
        places_config = places_search.get_config()
        company_settings = _get_company_settings()

        return render_template('settings.html', db_size=db_size, customer_count=customer_count,
                                deal_count=deal_count, places_config=places_config,
                                company_settings=company_settings)

    @app.route('/settings/places-toggle', methods=['POST'])
    @admin_required
    def toggle_places_search():
        config = places_search.get_config()
        config.enabled = not config.enabled
        db.session.commit()
        flash(f"Otomatik müşteri arama {'aktif' if config.enabled else 'pasif'} edildi.", 'success')
        return redirect(url_for('settings'))

    @app.route('/settings/pdf-doviz-karsiligi-toggle', methods=['POST'])
    @admin_required
    def toggle_pdf_doviz_karsiligi():
        """B5e: Teklif PDF'inde genel toplamin diger para birimlerindeki
        (bilgi amacli) karsiligini gosterme/gizleme anahtari."""
        company_settings = _get_company_settings()
        company_settings.pdf_doviz_karsiligi_goster = not company_settings.pdf_doviz_karsiligi_goster
        db.session.commit()
        flash(f"Teklif PDF'inde döviz karşılığı gösterimi {'aktif' if company_settings.pdf_doviz_karsiligi_goster else 'pasif'} edildi.", 'success')
        return redirect(url_for('settings'))

    @app.route('/settings/teklif-yardimci-toggle', methods=['POST'])
    @admin_required
    def toggle_teklif_yardimci():
        config = _get_teklif_yardimci_config()
        config.enabled = not config.enabled
        db.session.commit()
        flash(f"'Kese seç'/'Doypack seç' butonları {'aktif' if config.enabled else 'pasif'} edildi.", 'success')
        return redirect(url_for('settings_teklif_yardimci'))

    @app.route('/settings/teklif-yardimci')
    @admin_required
    def settings_teklif_yardimci():
        kese = KeseGramajKatalog.query.order_by(KeseGramajKatalog.sira.asc()).all()
        doypack = DoypackKatalog.query.order_by(DoypackKatalog.sira.asc()).all()
        baski = BaskiFiyatKatalog.query.order_by(BaskiFiyatKatalog.yuz.asc(), BaskiFiyatKatalog.renk_sayisi.asc()).all()
        config = _get_teklif_yardimci_config()
        return render_template('settings_teklif_yardimci.html', kese=kese, doypack=doypack, baski=baski, config=config)

    @app.route('/settings/teklif-yardimci/kese/<int:id>', methods=['POST'])
    @admin_required
    def update_kese_gramaj(id):
        k = KeseGramajKatalog.query.get_or_404(id)
        k.olcu_en = request.form.get('olcu_en', '').strip() or None
        k.olcu_korugu = request.form.get('olcu_korugu', '').strip() or None
        k.olcu_boy = request.form.get('olcu_boy', '').strip() or None
        for field in ['kraft_adet_kg_min', 'kraft_adet_kg_max', 'kuse_adet_kg_min', 'kuse_adet_kg_max']:
            raw = request.form.get(field, '').strip()
            setattr(k, field, float(raw) if raw else None)
        k.aktif = request.form.get('aktif') == 'on'
        db.session.commit()
        flash(f'{k.gramaj} gr güncellendi.', 'success')
        return redirect(url_for('settings_teklif_yardimci'))

    @app.route('/settings/teklif-yardimci/doypack/<int:id>', methods=['POST'])
    @admin_required
    def update_doypack_katalog(id):
        d = DoypackKatalog.query.get_or_404(id)
        d.fiyat = float(request.form.get('fiyat', 0) or 0)
        d.koli_adedi = int(request.form.get('koli_adedi')) if request.form.get('koli_adedi', '').strip() else None
        d.aktif = request.form.get('aktif') == 'on'
        db.session.commit()
        flash(f'Doypack {d.olcu_en}x{d.olcu_boy} güncellendi.', 'success')
        return redirect(url_for('settings_teklif_yardimci'))

    @app.route('/settings/teklif-yardimci/baski/<int:id>', methods=['POST'])
    @admin_required
    def update_baski_fiyat(id):
        b = BaskiFiyatKatalog.query.get_or_404(id)
        raw = request.form.get('fiyat', '').strip()
        b.fiyat = float(raw) if raw else None
        db.session.commit()
        flash('Baskı fiyatı güncellendi.', 'success')
        return redirect(url_for('settings_teklif_yardimci'))

    @app.route('/api/teklif-yardimci/baski-fiyat', methods=['POST'])
    @login_required
    def save_baski_fiyat():
        """B2: teklif ekranindaki Doypack panelinde kullanici katalogda
        olmayan (fiyati None olan) bir yuz+renk kombinasyonu icin elle
        fiyat girerse, bir sonraki teklifte hazir gelsin diye buraya
        upsert edilir. Sadece teklif olusturmayi/kaydetmeyi ETKILEMEZ -
        ayri, ikincil bir kayit."""
        data = request.get_json(silent=True) or {}
        yuz = data.get('yuz')
        renk_sayisi = data.get('renk_sayisi')
        fiyat = data.get('fiyat')
        if yuz not in ('tek', 'cift') or not isinstance(renk_sayisi, int) or fiyat is None:
            return jsonify({'error': 'Geçersiz veri.'}), 400
        row = BaskiFiyatKatalog.query.filter_by(yuz=yuz, renk_sayisi=renk_sayisi).first()
        if row:
            row.fiyat = float(fiyat)
        else:
            db.session.add(BaskiFiyatKatalog(yuz=yuz, renk_sayisi=renk_sayisi, fiyat=float(fiyat)))
        db.session.commit()
        return jsonify({'ok': True})

    @app.route('/settings/company', methods=['POST'])
    @admin_required
    def update_company_settings():
        company_settings = _get_company_settings()
        company_settings.company_name = request.form.get('company_name', '').strip() or 'Lema Ambalaj'
        company_settings.address = request.form.get('address', '').strip() or None
        company_settings.phone = request.form.get('phone', '').strip() or None
        company_settings.fax = request.form.get('fax', '').strip() or None
        company_settings.email = request.form.get('email', '').strip() or None
        company_settings.website = request.form.get('website', '').strip() or None
        company_settings.tax_office = request.form.get('tax_office', '').strip() or None
        company_settings.tax_id = request.form.get('tax_id', '').strip() or None
        teklif_pdf_tasarim = request.form.get('teklif_pdf_tasarim', 'yeni').strip()
        company_settings.teklif_pdf_tasarim = teklif_pdf_tasarim if teklif_pdf_tasarim == 'klasik' else None
        teklif_formu_gorunumu = request.form.get('teklif_formu_gorunumu', 'kart').strip()
        company_settings.teklif_formu_gorunumu = teklif_formu_gorunumu if teklif_formu_gorunumu == 'tablo' else None
        company_settings.teklif_sartlari = request.form.get('teklif_sartlari', '').strip() or None
        company_settings.banka_adi = request.form.get('banka_adi', '').strip() or None
        company_settings.iban = request.form.get('iban', '').strip() or None
        company_settings.iban_usd = request.form.get('iban_usd', '').strip() or None
        company_settings.iban_eur = request.form.get('iban_eur', '').strip() or None
        # 2026-12-12 (Paket 50): KDV %0 (ihracat disi) teklif PDF'inde yazan sahsi hesap
        company_settings.sahsi_banka_adi = request.form.get('sahsi_banka_adi', '').strip() or None
        company_settings.sahsi_iban = request.form.get('sahsi_iban', '').strip() or None
        company_settings.sahsi_alici = request.form.get('sahsi_alici', '').strip() or None
        if company_settings.sahsi_iban and not company_settings.sahsi_alici:
            flash('Şahsi hesap için alıcı adı girilmedi - teklif PDF\'inde alıcı satırı boş kalır.', 'warning')

        logo = request.files.get('logo')
        if logo and logo.filename:
            data = logo.read()
            if len(data) > 2 * 1024 * 1024:
                flash('Logo dosyası çok büyük (maks. 2 MB).', 'danger')
                return redirect(url_for('settings'))
            # Mimetype istemciden geldigi gibi (logo.mimetype) GUVENILMEDEN,
            # PIL'in dosya icerigine bakarak tespit ettigi gercek formattan
            # turetiliyor ve sadece image/jpeg + image/png'ye izin veriliyor -
            # aksi halde saklanip aynen geri servis edilen mimetype uzerinden
            # bir content-type confusion riski olustururdu.
            try:
                from PIL import Image as PILImage
                PILImage.open(BytesIO(data)).verify()
                detected_format = PILImage.open(BytesIO(data)).format
            except Exception:
                flash('Logo dosyası geçerli bir görsel değil.', 'danger')
                return redirect(url_for('settings'))
            mimetype = {'JPEG': 'image/jpeg', 'PNG': 'image/png'}.get(detected_format)
            if not mimetype:
                flash('Logo yalnızca JPEG veya PNG formatında olabilir.', 'danger')
                return redirect(url_for('settings'))
            company_settings.logo_data = data
            company_settings.logo_mimetype = mimetype

        db.session.commit()
        flash('Firma bilgileri güncellendi!', 'success')
        return redirect(url_for('settings'))

    @app.route('/settings/company-logo')
    @admin_required
    def company_logo():
        company_settings = _get_company_settings()
        if not company_settings.logo_data:
            return '', 404
        return send_file(BytesIO(company_settings.logo_data), mimetype=company_settings.logo_mimetype)

    @app.route('/users/<int:id>/commissions')
    @login_required
    def user_commissions(id):
        user = User.query.get_or_404(id)
        if not current_user.is_admin and current_user.id != id:
            flash('Bu sayfaya erişim yetkiniz yok.', 'danger')
            return redirect(url_for('commissions'))
        
        commissions = Commission.query.filter_by(user_id=id).order_by(Commission.created_at.desc()).all()
        total_pending = sum(c.amount for c in commissions if c.status == 'odenmedi')
        total_paid = sum(c.amount for c in commissions if c.status == 'odendi')
        
        return render_template('user_commissions.html', user=user, commissions=commissions,
                             total_pending=total_pending, total_paid=total_paid)

    # Fatura / İrsaliye Routes
    @app.route('/invoices')
    @login_required
    def invoices():
        search = request.args.get('search', '')
        type_filter = request.args.get('type', '')
        page = request.args.get('page', 1, type=int)
        query = Invoice.query
        if search:
            query = query.join(Customer).filter(db.or_(
                Customer.first_name.ilike(f'%{search}%'),
                Customer.last_name.ilike(f'%{search}%'),
                Customer.company_name.ilike(f'%{search}%')
            ))
        if type_filter:
            query = query.filter(Invoice.type == type_filter)
        # Performans: sablon her satirda inv.customer.display_name VE (fatura
        # tipi icin) inv.payment_status'u (self.payments okur) kullaniyor -
        # eager load olmadan bu, sayfa basina 2N ekstra round-trip'e mal
        # oluyordu (50 satirlik bir sayfada +~17 sorgu olculdu).
        query = query.options(joinedload(Invoice.customer), joinedload(Invoice.payments))
        pagination = query.order_by(Invoice.created_at.desc()).paginate(page=page, per_page=50, error_out=False)
        invoices = pagination.items
        return render_template('invoices.html', invoices=invoices, search=search, type_filter=type_filter, pagination=pagination)

    @app.route('/invoices/<int:id>')
    @login_required
    def invoice_detail(id):
        invoice = Invoice.query.get_or_404(id)
        owner_id = invoice.owner_id
        if owner_id is not None and not current_user.is_admin and owner_id != current_user.id:
            flash('Bu faturayı görüntüleme yetkiniz yok.', 'danger')
            return redirect(url_for('invoices'))

        # 2026-10-27: siparise bagli ama HICBIR faturaya baglanmamis odemeler -
        # 'Bu faturaya bagla' onerisi (tiklanmadan baglanmaz).
        siparis_odemeleri = Payment.query.filter(
            Payment.deal_id == invoice.deal_id, Payment.invoice_id.is_(None), Payment.status == 'odendi'
        ).order_by(Payment.payment_date).all() if (invoice.deal_id and invoice.type == 'fatura') else []

        bagli_irsaliye = ManualIrsaliye.query.filter_by(invoice_id=invoice.id).first()
        fark_var_mi = _irsaliye_fatura_farkli_mi(bagli_irsaliye, invoice) if bagli_irsaliye else False

        # Is 3: satir satir kumulatif kalan bakiye tablosu. Ayri bir hesaplama
        # kaynagi ACILMIYOR - dogrudan invoice.total (Cari Hesap Ozeti'nin de
        # kullandigi ayni Invoice.total) ve invoice.payments'daki (status=
        # 'odendi') gercek Payment kayitlari (paid_amount/remaining_amount
        # property'leriyle AYNI kaynak) uzerinden, sirayla kumulatif olarak
        # hesaplanir.
        ledger_rows = []
        if invoice.type == 'fatura':
            running_balance = invoice.total
            ledger_rows.append({
                'date': invoice.date,
                'description': 'Fatura tutarı',
                'badge': None,
                'amount': None,
                'balance': running_balance
            })
            odenen_payments = sorted(
                [p for p in invoice.payments if p.status == 'odendi'],
                key=lambda p: (p.payment_date or invoice.date, p.created_at)
            )
            for p in odenen_payments:
                running_balance -= p.amount
                badge = 'Ön Ödeme' if (p.notes and p.notes.strip().startswith('Ön Ödeme')) else 'Kısmi Ödeme'
                ledger_rows.append({
                    'date': p.payment_date,
                    'description': badge,
                    'badge': badge,
                    'amount': p.amount,
                    'balance': running_balance
                })

        # 2026-10-28 (Fatura detay sol taraf yeni duzen): kalem satirlari TR
        # bicimde + siparis kalemi bilgisi + ayni urunun iki satirda olmasi uyarisi.
        # Sadece gorunum; veri degismez.
        _sym = invoice.para_birimi_sembol or '₺'
        def _p2(v):
            v = float(v or 0)
            return ('-' if v < 0 else '') + f'{abs(v):,.2f}'.replace(',', '§').replace('.', ',').replace('§', '.') + ' ' + _sym

        def _p4(v):
            # 2026-12-24: birim fiyat 4 ondaliga kadar (4,1667 / 0,039) - eskiden _p2
            # ile 4,17 / 0,04 gorunuyordu (veritabaninda deger zaten tamdi).
            v = float(v or 0)
            s4 = f'{abs(v):,.4f}'
            tam, ond = s4.split('.')
            ond = ond.rstrip('0').ljust(2, '0')
            return ('-' if v < 0 else '') + tam.replace(',', '.') + ',' + ond + ' ' + _sym
        _dk = sorted(invoice.deal.items, key=lambda x: x.id) if invoice.deal else []
        _sira = {d.id: n for n, d in enumerate(_dk, 1)}
        _bagli_var = any(it.deal_item_id for it in invoice.items)
        try:
            from app.kalem_belge import kalem_belge_ozeti
            _oz = kalem_belge_ozeti(_dk) if (_dk and _bagli_var) else {}
        except Exception:
            _oz = {}
        kalem_satirlari = []
        for it in invoice.items:
            di = next((d for d in _dk if d.id == it.deal_item_id), None) if it.deal_item_id else None
            if di is not None:
                bilgi = (f"sipariş kalemi {_sira[di.id]} · faturalanan "
                         f"{_miktar_tr_basit((_oz.get(di.id) or {}).get('fatura', 0))} / {_miktar_tr_basit(di.quantity)} {di.unit}")
            elif _bagli_var:
                bilgi = 'ek kalem (siparişte yok)'
            else:
                bilgi = None
            kalem_satirlari.append({'aciklama': it.description, 'bilgi': bilgi,
                                    'miktar': f"{_miktar_tr_basit(it.quantity)} {it.unit or ''}".strip(),
                                    'fiyat': _p4(it.unit_price), 'tutar': _p2(it.total_price), 'deal_item_id': it.deal_item_id})
        _gruplar = {}
        for k in kalem_satirlari:
            _gruplar.setdefault(((k['aciklama'] or '').strip().casefold(), k['miktar']), []).append(k)
        kalem_tekrar = [g[0] for g in _gruplar.values() if len(g) > 1 and not (
            all(x['deal_item_id'] for x in g) and len({x['deal_item_id'] for x in g}) == len(g))]
        kalem_toplam = {'ara': _p2(invoice.subtotal), 'kdv': _p2(invoice.vat_amount), 'genel': _p2(invoice.total)}
        # 2026-10-31: fatura - gunluk uretim karsilastirmasi (siparise kesilen tum faturalar)
        uretim_karsilastirma = None
        if invoice.type == 'fatura' and invoice.deal is not None:
            try:
                from app.kalem_belge import fatura_uretim_karsilastirma
                uretim_karsilastirma = fatura_uretim_karsilastirma(invoice.deal)
            except Exception:
                uretim_karsilastirma = None
        return render_template('invoice_detail.html', invoice=invoice, ledger_rows=ledger_rows,
                                uretim_karsilastirma=uretim_karsilastirma, miktar_tr=_miktar_tr_basit,
                                bagli_irsaliye=bagli_irsaliye, fark_var_mi=fark_var_mi,
                                siparis_odemeleri=siparis_odemeleri,
                                kalem_satirlari=kalem_satirlari, kalem_tekrar=kalem_tekrar, kalem_toplam=kalem_toplam,
                                belge_no_mukerrer=_belge_no_mukerrerleri(invoice.bizimhesap_belge_no, haric_id=invoice.id)
                                if invoice.type == 'fatura' else [],
                                silme_engeli=_fatura_silme_engeli(invoice) if current_user.is_admin else None)

    def _is_emri_no(production):
        return f'IE-{production.id:05d}'

    def _fatura_uretim_uyarilari(deal):
        """2026-10-31: fatura ile gunluk uretim tutmayan kalemler icin uyari
        metinleri (en fazla 4). Sadece okur."""
        try:
            from app.kalem_belge import fatura_uretim_karsilastirma
            k = fatura_uretim_karsilastirma(deal)
        except Exception:
            return []
        out = []
        for s in k['satirlar']:
            b = s['birim'] or ''
            if s['durum'] in ('fazla', 'eksik'):
                out.append(f"{s['aciklama']}: faturada {_miktar_tr_basit(s['faturalanan'])} {b}, günlük üretimde "
                           f"{_miktar_tr_basit(s['uretim'])} {b} — {_miktar_tr_basit(abs(s['fark']))} {b} "
                           f"{'fazla' if s['durum'] == 'fazla' else 'eksik'} faturalandı. Kontrol edin.")
            elif s['durum'] == 'sipariste_yok':
                out.append(f"{s['aciklama']}: faturada {_miktar_tr_basit(s['faturalanan'])} {b} var ama siparişte bu kalem yok. Kontrol edin.")
        if len(out) > 4:
            out = out[:4] + [f'… ve {len(out) - 4} kalem daha (fatura detayındaki karşılaştırmaya bakın).']
        return out

    def _fatura_silme_engeli(invoice):
        """2026-10-27 (Fatura Sil): silinemiyorsa nedenini (str), silinebiliyorsa
        None doner. Odemesi bagli fatura SILINMEZ (gercek tahsilat korunur)."""
        if invoice.muhasebeye_gonderildi:
            return 'Muhasebeye gönderildi olarak işaretli — önce işareti kaldırın.'
        odemeler = Payment.query.filter_by(invoice_id=invoice.id).all()
        if odemeler:
            ozet = ', '.join(f"{p.payment_date.strftime('%d.%m.%Y') if p.payment_date else '-'} · {format_price_tr(p.amount)}"
                             + (f' · "{p.notes}"' if p.notes else '') for p in odemeler[:3])
            return (f'Bu faturaya bağlı {len(odemeler)} ödeme var ({ozet}). Önce ödemeyi Ödemeler sayfasından silin — '
                    'ödeme gerçekse fatura silinmemeli.')
        kapanis = HistoricalClosureLog.query.filter(
            HistoricalClosureLog.created_invoice_id == invoice.id, HistoricalClosureLog.reverted_at.is_(None)).first()
        if kapanis:
            return 'Bu fatura Geçmiş Kayıt Düzeltme ile oluşturuldu — oradan geri alın.'
        return None

    @app.route('/invoices/<int:id>/delete', methods=['POST'])
    @admin_required
    def delete_invoice(id):
        """2026-10-27 (Fatura Sil): mukerrer/yanlis faturayi KALICI siler.
        Sadece yonetici; odemesi bagliysa, muhasebeye gonderildiyse veya gecmis
        kayit kapanisiyla olustuysa SILINMEZ. Onay icin fatura numarasi
        yazilmalidir. Kalemler birlikte silinir; bagli manuel irsaliyenin
        SADECE fatura bagi kaldirilir (irsaliye silinmez). Cari bakiye ve
        siparis 'faturalanan' miktarlari canli hesaplandigi icin kendiliginden
        duser. Silinen faturanin ozeti uygulama loguna yazilir."""
        invoice = Invoice.query.get_or_404(id)
        no = invoice.display_no
        donus = url_for('invoice_detail', id=invoice.id)
        engel = _fatura_silme_engeli(invoice)
        if engel:
            flash(f'{no} silinemedi: {engel}', 'danger')
            return redirect(donus)
        if (request.form.get('onay_no') or '').strip().upper() != no.upper():
            flash(f'Onay için fatura numarasını ({no}) aynen yazmalısınız — silinmedi.', 'danger')
            return redirect(donus)
        deal_id, customer_id = invoice.deal_id, invoice.customer_id
        ozet = {'id': invoice.id, 'no': no, 'type': invoice.type, 'deal_id': deal_id, 'customer_id': customer_id,
                'tarih': str(invoice.date), 'total': invoice.total,
                'kalemler': [(it.description, it.quantity, it.unit, it.unit_price) for it in invoice.items],
                'silen': current_user.username}
        for irs in ManualIrsaliye.query.filter_by(invoice_id=invoice.id).all():
            irs.invoice_id = None
        for log in IrsaliyeDegisiklikLog.query.filter_by(invoice_id=invoice.id).all():
            log.invoice_id = None
        for r in PaymentReminder.query.filter(PaymentReminder.source_type == 'invoice', PaymentReminder.source_id == invoice.id,
                                              PaymentReminder.status.notin_(HATIRLATMA_KAPALI)).all():
            r.status = 'askida'
        db.session.delete(invoice)
        db.session.commit()
        app.logger.warning('FATURA SILINDI: %s', json.dumps(ozet, ensure_ascii=False, default=str))
        _sync_payment_reminders_for_today(customer_ids=[customer_id])
        flash(f'{no} kalıcı olarak silindi.', 'success')
        return redirect(url_for('deal_detail', id=deal_id) if deal_id else url_for('invoices'))

    @app.route('/invoices/<int:id>/odeme-bagla', methods=['POST'])
    @login_required
    def invoice_odeme_bagla(id):
        """2026-10-27: siparise bagli ama faturasiz bir odemeyi BU faturaya
        baglar (tutar/tarih/durum DEGISMEZ, sadece invoice_id dolar).
        Kullanici tiklayinca calisir."""
        invoice = Invoice.query.get_or_404(id)
        owner_id = invoice.owner_id
        if owner_id is not None and not current_user.is_admin and owner_id != current_user.id:
            flash('Bu faturada işlem yetkiniz yok.', 'danger')
            return redirect(url_for('invoices'))
        payment = Payment.query.get_or_404(request.form.get('payment_id', type=int))
        if not invoice.deal_id or payment.deal_id != invoice.deal_id or payment.invoice_id is not None:
            flash('Bu ödeme bu faturaya bağlanamaz (başka siparişe ya da faturaya bağlı).', 'warning')
            return redirect(url_for('invoice_detail', id=invoice.id))
        payment.invoice_id = invoice.id
        db.session.commit()
        _sync_payment_reminders_for_today(customer_ids=[invoice.customer_id])
        flash(f'{format_price_tr(payment.amount)} ödeme {invoice.display_no} faturasına bağlandı.', 'success')
        return redirect(url_for('invoice_detail', id=invoice.id))

    @app.route('/invoices/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_invoice(id):
        """Is 8 madde 2-3-4: faturanin kalemlerini sonradan degistirme.
        Musteri/teklif baglantisi degistirilemez - SADECE kalemler. Kaydedilince
        invoice.calculate_totals() ile toplam yeniden hesaplanir; Cari Hesap
        Ozeti/Musteri Detayi bakiyeleri zaten CANLI (Invoice.total'dan)
        hesaplandigi icin ayrica bir 'yeniden hesaplama' adimina gerek yok -
        bir sonraki goruntulemede otomatik guncel gorunur. 'Son duzenleyen'
        basit logu (updated_by_user_id/updated_at) burada yazilir."""
        invoice = Invoice.query.get_or_404(id)
        owner_id = invoice.owner_id
        if owner_id is not None and not current_user.is_admin and owner_id != current_user.id:
            flash('Bu faturayı düzenleme yetkiniz yok.', 'danger')
            return redirect(url_for('invoice_detail', id=id))
        if _invoice_locked(invoice):
            flash(f'🔒 {invoice.display_no} muhasebeye gönderildi, düzenleme kapalı. Önce işareti kaldırın.', 'danger')
            return redirect(url_for('invoice_detail', id=id))
        # Paket B - Is B2: bu faturaya bagli manuel irsaliye var mi (ters
        # bakis - ManualIrsaliye.invoice_id bu faturaya isaret ediyor mu)
        bagli_irsaliye = ManualIrsaliye.query.filter_by(invoice_id=invoice.id).first()

        if request.method == 'POST':
            if 'desc_0' not in request.form:
                flash('Fatura en az bir kalem içermelidir.', 'danger')
                return redirect(url_for('edit_invoice', id=id))
            # 2026-12-24: fatura tarihi + Bizim Hesap Belge No da duzenlenebilir
            # (alan formda yoksa eski deger aynen kalir).
            yeni_tarih, _tarih_hata = _fatura_tarihi_oku(request.form, invoice.date)
            if _tarih_hata:
                flash(_tarih_hata, 'danger')
                return redirect(url_for('edit_invoice', id=id))
            try:
                onceki_fat = _invoice_items_snapshot(invoice.items)
                # 2026-10-29: kalemin siparis kalemi bagi (deal_item_id) korunur -
                # eskiden duzenlenen faturanin kalem bagi kayboluyordu.
                gecerli_kalem_idleri = {di.id for di in invoice.deal.items} if invoice.deal else set()
                InvoiceItem.query.filter_by(invoice_id=invoice.id).delete()
                new_inv_items = []
                i = 0
                while f'desc_{i}' in request.form:
                    qty = float(request.form.get(f'qty_{i}', 0))
                    price = float(request.form.get(f'price_{i}', 0))
                    did = _int_or_none(request.form.get(f'deal_item_id_{i}'))
                    item = InvoiceItem(
                        invoice_id=invoice.id,
                        description=request.form[f'desc_{i}'],
                        quantity=qty,
                        unit=request.form.get(f'unit_{i}', 'adet'),
                        unit_price=price,
                        total_price=qty * price,
                        deal_item_id=did if did in gecerli_kalem_idleri else None
                    )
                    db.session.add(item)
                    new_inv_items.append(item)
                    i += 1
                db.session.flush()
                # 2026-10-29 HATA DUZELTMESI: toplu silme (query.delete) oturumdaki
                # invoice.items listesini guncellemiyordu - calculate_totals ESKI
                # kalemleri topluyordu, kalem silinse de toplam degismiyordu.
                db.session.expire(invoice, ['items'])
                invoice.vat_rate = _kdv_orani_oku(request.form, invoice.vat_rate)  # 2026-10-29: KDV duzeltme
                invoice.date = yeni_tarih
                if 'bizimhesap_belge_no' in request.form and invoice.type == 'fatura':
                    invoice.bizimhesap_belge_no = _belge_no_temizle(request.form.get('bizimhesap_belge_no'))
                invoice.calculate_totals()
                invoice.updated_by_user_id = current_user.id
                invoice.updated_at = datetime.utcnow()

                sync_requested = request.form.get('esitle_irsaliye') == 'on'
                synced = False
                if sync_requested and bagli_irsaliye:
                    onceki_irs = _irsaliye_items_snapshot(bagli_irsaliye.items)
                    ManualIrsaliyeItem.query.filter_by(manual_irsaliye_id=bagli_irsaliye.id).delete()
                    db.session.flush()
                    new_irs_items = []
                    for item in new_inv_items:
                        new_item = ManualIrsaliyeItem(
                            manual_irsaliye_id=bagli_irsaliye.id, description=item.description,
                            quantity=item.quantity, unit=item.unit, unit_price=item.unit_price
                        )
                        db.session.add(new_item)
                        new_irs_items.append(new_item)
                    bagli_irsaliye.vat_rate = invoice.vat_rate
                    db.session.flush()
                    _log_irsaliye_degisiklik(
                        bagli_irsaliye, invoice,
                        f'Fatura düzenlendi, bağlı irsaliye {bagli_irsaliye.display_no} eşitlendi.',
                        {'irsaliye': onceki_irs, 'fatura': onceki_fat},
                        {'irsaliye': _irsaliye_items_snapshot(new_irs_items), 'fatura': _invoice_items_snapshot(new_inv_items)},
                    )
                    synced = True
                elif bagli_irsaliye:
                    _log_irsaliye_degisiklik(
                        bagli_irsaliye, invoice, 'Bağlı fatura düzenlendi (irsaliye eşitlenmedi).',
                        {'fatura': onceki_fat}, {'fatura': _invoice_items_snapshot(new_inv_items)},
                    )
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Fatura düzenlenirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
                return redirect(url_for('edit_invoice', id=id))

            flash(f'{invoice.display_no} güncellendi!' + (' Bağlı irsaliye de eşitlendi.' if synced else ''), 'success')
            _belge_no_uyari_flash(invoice)
            return redirect(url_for('invoice_detail', id=id))

        return render_template('edit_invoice.html', invoice=invoice, bagli_irsaliye=bagli_irsaliye, fatura_bugun=_tr_bugun())

    @app.route('/invoices/<int:id>/muhasebeye-toggle', methods=['POST'])
    @login_required
    def toggle_invoice_muhasebe(id):
        """Paket B - Is B2: 'kesildi/muhasebeye gonderildi' kilidi - acarsa
        bagli irsaliye ve bu fatura duzenleme/esitleme kapanir."""
        invoice = Invoice.query.get_or_404(id)
        bagli_irsaliye = ManualIrsaliye.query.filter_by(invoice_id=invoice.id).first()
        yeni_durum = not invoice.muhasebeye_gonderildi
        invoice.muhasebeye_gonderildi = yeni_durum
        invoice.muhasebeye_gonderilme_tarihi = datetime.utcnow() if yeni_durum else None
        if bagli_irsaliye:
            aciklama = 'Muhasebeye gönderildi olarak işaretlendi (düzenleme kilitlendi).' if yeni_durum \
                else 'Muhasebeye gönderildi işareti kaldırıldı (düzenleme açıldı).'
            _log_irsaliye_degisiklik(bagli_irsaliye, invoice, aciklama, {}, {})
        db.session.commit()
        flash('Fatura muhasebeye gönderildi olarak işaretlendi.' if yeni_durum else 'İşaret kaldırıldı.', 'success')
        return redirect(url_for('invoice_detail', id=id))

    @app.route('/invoices/<int:id>/pdf')
    @login_required
    def invoice_pdf(id):
        invoice = Invoice.query.get_or_404(id)
        owner_id = invoice.owner_id
        if owner_id is not None and not current_user.is_admin and owner_id != current_user.id:
            flash('Bu faturayı indirme yetkiniz yok.', 'danger')
            return redirect(url_for('invoices'))
        pdf = generate_invoice_pdf(invoice)
        return send_file(pdf, as_attachment=True, download_name=f'{invoice.display_no}.pdf')

    @app.route('/deals/<int:id>/create-invoice', methods=['GET', 'POST'])
    @login_required
    def create_invoice_from_deal(id):
        deal = Deal.query.get_or_404(id)
        if not current_user.is_admin and deal.user_id != current_user.id:
            flash('Bu teklif için fatura oluşturma yetkiniz yok.', 'danger')
            return redirect(url_for('deals'))

        if request.method == 'POST':
            inv_type = request.form.get('type', 'fatura')
            fatura_tarihi, _tarih_hata = _fatura_tarihi_oku(request.form, _tr_bugun())  # 2026-12-24
            if _tarih_hata:
                flash(_tarih_hata, 'danger')
                return redirect(url_for('create_invoice_from_deal', id=id))
            _oo_isaretli, _oo_tutar = _on_odeme_tutar_oku(request.form)
            if _oo_isaretli and not _oo_tutar:
                flash('"Ön Ödeme Alındı" işaretli ama tutar girilmemiş ya da geçersiz — belge oluşturulmadı. Tutarı yazıp tekrar deneyin.', 'danger')
                return redirect(url_for('create_invoice_from_deal', id=id))

            # Is 3: eksik musteri bilgisi (firma unvani/vergi no) ayni formdan
            # tamamlanabiliyor - fatura olusturmadan once musteri kaydina yazilir.
            new_company_name = request.form.get('customer_company_name', '').strip()
            new_tax_id = request.form.get('customer_tax_id', '').strip()
            if new_company_name:
                deal.customer.company_name = new_company_name
            if new_tax_id:
                deal.customer.tax_id = new_tax_id

            # Cift-tiklama korumasi: ayni teklif+tur icin birkac saniye once
            # zaten bir Invoice olusmussa (gercek veride bu sekilde ayni
            # teklife 4 kez mukerrer fatura kesildigi tespit edildi) yeni
            # kayit acmak yerine mevcut olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = Invoice.query.filter(
                Invoice.deal_id == deal.id, Invoice.type == inv_type, Invoice.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash(f'{recent_duplicate.display_no} az önce zaten oluşturuldu.', 'info')
                return redirect(url_for('invoice_detail', id=recent_duplicate.id))

            try:
                invoice = Invoice(
                    invoice_no=_next_invoice_no(),
                    type=inv_type,
                    deal_id=deal.id,
                    customer_id=deal.customer_id,
                    user_id=current_user.id,
                    date=fatura_tarihi,
                    vat_rate=deal.vat_rate,
                    para_birimi=deal.para_birimi,  # B5b: tekliften gelen para birimi korunur
                    notes=request.form.get('notes', ''),
                    # 2026-12-24: muhasebe belge no sadece faturada (irsaliyede alan gizli)
                    bizimhesap_belge_no=_belge_no_temizle(request.form.get('bizimhesap_belge_no')) if inv_type == 'fatura' else None
                )
                db.session.add(invoice)
                db.session.flush()

                # Teklif kalemlerini kopyala, manuel girilen kg/adet ile güncelle.
                # 2026-10-27 (Veri akisi 2): secilmeyen teklif kalemi (formda
                # disabled -> hic gonderilmez) atlanir; kalem teklif kalemine
                # deal_item_id ile baglanir (kalan takibi). Arali numaralar desteklenir.
                gecerli_kalem_idleri = {di.id for di in deal.items}
                eklenen = 0
                for i in _form_satir_indeksleri(request.form):
                    qty = float(request.form.get(f'qty_{i}', 0) or 0)
                    price = float(request.form.get(f'price_{i}', 0) or 0)
                    did = _int_or_none(request.form.get(f'deal_item_id_{i}'))
                    item = InvoiceItem(
                        invoice_id=invoice.id,
                        description=request.form[f'desc_{i}'],
                        quantity=qty,
                        unit=request.form.get(f'unit_{i}', 'adet'),
                        unit_price=price,
                        total_price=qty * price,
                        deal_item_id=did if did in gecerli_kalem_idleri else None
                    )
                    db.session.add(item)
                    eklenen += 1
                if not eklenen:
                    raise ValueError('kalem secilmedi')

                db.session.flush()
                invoice.calculate_totals()

                # On odeme (avans) uzlastirmasi: bu teklife bagli, henuz hicbir
                # faturaya baglanmamis Payment kayitlari isaretlenmisse, yeni
                # faturaya baglanir (artik invoice.paid_amount'a dahil olurlar).
                unlinked_payments = Payment.query.filter_by(deal_id=deal.id, invoice_id=None).all()
                for payment in unlinked_payments:
                    if request.form.get(f'link_payment_{payment.id}'):
                        payment.invoice_id = invoice.id

                # Is 2: formda "On Odeme Alindi" isaretlenmisse ilk Payment
                # otomatik olusur.
                _create_prepayment_if_requested(invoice, request.form, current_user.id)

                # 2026-10-31: fatura kesilince is emri uretimden DUSER (veride
                # 'sevkiyat' = Gonderildi). Fatura/uretim cakismasi asagida uyarilir.
                kapanan_is_emri = None
                if inv_type == 'fatura' and deal.production is not None and deal.production.status in ('uretimde', 'hazir'):
                    deal.production.status = 'sevkiyat'
                    kapanan_is_emri = deal.production

                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Fatura/irsaliye oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('create_invoice_from_deal', id=id))

            flash(f'{invoice.display_no} - {inv_type} başarıyla oluşturuldu!', 'success')
            _belge_no_uyari_flash(invoice)
            if kapanan_is_emri is not None:
                flash(f'İş emri {_is_emri_no(kapanan_is_emri)} üretimden düştü (Gönderildi).', 'success')
            for m in _sevk_fatura_uyarilari(deal):
                # 2026-10-31: faturada 'fazla faturalama' artik asagidaki
                # fatura-uretim karsilastirmasiyla veriliyor (cift uyari olmasin)
                if inv_type == 'fatura' and 'fazla faturalama olabilir' in m:
                    continue
                flash('⚠ ' + m, 'warning')
            if inv_type == 'fatura':
                for m in _fatura_uretim_uyarilari(deal):
                    flash('⚠ ' + m, 'warning')
            return redirect(url_for('invoice_detail', id=invoice.id))

        unlinked_payments = Payment.query.filter_by(deal_id=deal.id, invoice_id=None).all()
        from app.kalem_belge import siparis_kalem_durumu
        try:
            kalem_durum = {k['id']: k for k in siparis_kalem_durumu(deal)}
        except Exception:
            kalem_durum = {}
        # 2026-10-27 (Tekrar Siparis): siparis tutari kadar zaten fatura
        # kesildiyse uyar (kalem kalem kismi faturada CIKMAZ).
        faturalanan = sum(inv.total or 0 for inv in deal.invoices if inv.type == 'fatura')
        zaten_faturali = {'toplam': faturalanan, 'belgeler': [inv.display_no for inv in deal.invoices if inv.type == 'fatura']} \
            if (deal.value and faturalanan >= deal.value - 0.01) else None
        return render_template('create_invoice_from_deal.html', deal=deal, unlinked_payments=unlinked_payments,
                               zaten_faturali=zaten_faturali,
                               today=datetime.now().date(), kalem_durum=kalem_durum, fatura_bugun=_tr_bugun(),
                               secili_kalem=request.args.get('kalem', type=int),
                               secili_tur=request.args.get('tur') if request.args.get('tur') in ('fatura', 'irsaliye') else None)

    @app.route('/invoices/add', methods=['GET', 'POST'])
    @login_required
    def add_invoice_standalone():
        """Is 2: hicbir teklif olmadan, bagimsiz bir Fatura (dahili takip
        kaydi) olusturur. create_invoice_from_deal ile ayni kalem/on odeme
        mantigini paylasir, tek fark musteri+kalemlerin serbestce (deal'den
        kopyalanmadan) girilmesi."""
        if request.method == 'POST':
            customer_id = request.form.get('customer_id')
            if not customer_id:
                flash('Lütfen bir müşteri seçin.', 'danger')
                return render_template('add_invoice.html', today=datetime.now().date(), fatura_bugun=_tr_bugun())
            _oo_isaretli, _oo_tutar = _on_odeme_tutar_oku(request.form)
            if _oo_isaretli and not _oo_tutar:
                flash('"Ön Ödeme Alındı" işaretli ama tutar girilmemiş ya da geçersiz — fatura oluşturulmadı. Tutarı yazıp tekrar deneyin.', 'danger')
                return render_template('add_invoice.html', today=datetime.now().date(), fatura_bugun=_tr_bugun())

            # 2026-12-24: fatura tarihi (bugun/gecmis), Bizim Hesap Belge No,
            # istege bagli Bagli Teklif - musteri kaydina yazmadan ONCE dogrulanir.
            fatura_tarihi, _tarih_hata = _fatura_tarihi_oku(request.form, _tr_bugun())
            if _tarih_hata:
                flash(_tarih_hata, 'danger')
                return redirect(url_for('add_invoice_standalone', customer_id=customer_id))
            bagli_deal = None
            _bagli_deal_id = _int_or_none(request.form.get('bagli_deal_id'))
            if _bagli_deal_id:
                bagli_deal = next((d for d in _faturasiz_kazanilan_teklifler(int(customer_id), current_user)
                                   if d.id == _bagli_deal_id), None)
                if bagli_deal is None:
                    flash('Seçilen teklif bu müşterinin faturası kesilmemiş kazanılan teklifi değil (ya da az önce faturalandı) '
                          '— fatura oluşturulmadı.', 'danger')
                    return redirect(url_for('add_invoice_standalone', customer_id=customer_id))

            new_company_name = request.form.get('customer_company_name', '').strip()
            new_tax_id = request.form.get('customer_tax_id', '').strip()
            customer = Customer.query.get_or_404(int(customer_id))
            if new_company_name:
                customer.company_name = new_company_name
            if new_tax_id:
                customer.tax_id = new_tax_id

            # Cift-tiklama korumasi: bkz. create_invoice_from_deal - ayni
            # mantik, burada deal_id olmadigi icin customer_id uzerinden.
            # (2026-12-24: teklife baglanan manuel faturada o teklif uzerinden.)
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = Invoice.query.filter(
                Invoice.customer_id == customer.id,
                (Invoice.deal_id == bagli_deal.id) if bagli_deal else Invoice.deal_id.is_(None),
                Invoice.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash(f'{recent_duplicate.display_no} az önce zaten oluşturuldu.', 'info')
                return redirect(url_for('invoice_detail', id=recent_duplicate.id))

            try:
                invoice = Invoice(
                    invoice_no=_next_invoice_no(),
                    type='fatura',
                    deal_id=bagli_deal.id if bagli_deal else None,
                    customer_id=customer.id,
                    user_id=current_user.id,
                    date=fatura_tarihi,
                    vat_rate=_kdv_orani_oku(request.form, 20.0),
                    notes=request.form.get('notes', ''),
                    bizimhesap_belge_no=_belge_no_temizle(request.form.get('bizimhesap_belge_no'))
                )
                db.session.add(invoice)
                db.session.flush()

                i = 0
                while f'desc_{i}' in request.form:
                    qty = float(request.form.get(f'qty_{i}', 0))
                    price = float(request.form.get(f'price_{i}', 0))
                    item = InvoiceItem(
                        invoice_id=invoice.id,
                        description=request.form[f'desc_{i}'],
                        quantity=qty,
                        unit=request.form.get(f'unit_{i}', 'adet'),
                        unit_price=price,
                        total_price=qty * price
                    )
                    db.session.add(item)
                    i += 1

                db.session.flush()
                invoice.calculate_totals()

                _create_prepayment_if_requested(invoice, request.form, current_user.id)

                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Fatura oluşturulurken bir hata oluştu, hiçbir değişiklik kaydedilmedi. Girdiğiniz bilgileri kontrol edip tekrar deneyin.', 'danger')
                return redirect(url_for('add_invoice_standalone'))

            flash(f'{invoice.display_no} başarıyla oluşturuldu!'
                  + (f' {bagli_deal.display_no} teklifine bağlandı — bu teklif artık Cari Hesap Özeti\'nde '
                     f'"Faturalanmamış Kazanılan"da sayılmaz, borç bu faturadan gelir.' if bagli_deal else ''), 'success')
            _belge_no_uyari_flash(invoice)
            return redirect(url_for('invoice_detail', id=invoice.id))

        # Is 4: Cari Hesap Ozeti'ndeki "Fatura Olustur" butonundan geldiyse
        # musteri onceden secili gelsin diye.
        prefill_customer = None
        prefill_customer_id = request.args.get('customer_id')
        if prefill_customer_id:
            prefill_customer = Customer.query.get(int(prefill_customer_id))
        return render_template('add_invoice.html', today=datetime.now().date(), prefill_customer=prefill_customer,
                               fatura_bugun=_tr_bugun())

    @app.route('/visits')
    @login_required
    def visits():
        visits = CustomerVisit.query.order_by(CustomerVisit.visit_date.desc()).all()
        return render_template('visits.html', visits=visits)

    @app.route('/visits/add', methods=['GET', 'POST'])
    @login_required
    def add_visit():
        if request.method == 'POST':
            customer_id = int(request.form['customer_id'])

            # Cift-tiklama korumasi: ayni musteri icin 30 saniye icinde
            # tekrar ziyaret eklemeye calisilirsa mevcut olana yonlendir.
            recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
            recent_duplicate = CustomerVisit.query.filter(
                CustomerVisit.customer_id == customer_id, CustomerVisit.created_at >= recent_cutoff
            ).first()
            if recent_duplicate:
                flash('Bu ziyaret az önce zaten kaydedildi.', 'info')
                return redirect(url_for('visits'))

            visit = CustomerVisit(
                customer_id=customer_id,
                user_id=current_user.id,
                visit_date=datetime.strptime(request.form['visit_date'], '%Y-%m-%d').date() if request.form.get('visit_date') else datetime.now().date(),
                notes=request.form.get('notes'),
                visit_type=request.form.get('visit_type', 'ziyaret')
            )
            db.session.add(visit)
            db.session.commit()
            flash('Ziyaret kaydedildi!', 'success')
            return redirect(url_for('visits'))
        
        # Telefon ile hızlı müşteri bulma
        phone = request.args.get('phone', '')
        customer = None
        if phone:
            customer = Customer.query.filter_by(phone=phone).first()
        
        # Not: customers listesi kullanilmiyor - form merkezi musteri arama
        # bilesenini kullaniyor (customer-search.js).
        return render_template('add_visit.html', phone=phone, customer=customer)
    
    @app.route('/api/customers/by-phone')
    @login_required
    def get_customer_by_phone():
        phone = request.args.get('phone', '')
        customer = Customer.query.filter_by(phone=phone).first()
        if customer:
            return jsonify({
                'id': customer.id,
                'name': customer.display_name,
                'phone': customer.phone or '',
                'email': customer.email or ''
            })
        return jsonify(None)

    @app.route('/customers/import/vcf', methods=['GET', 'POST'])
    @login_required
    def import_customers_vcf():
        if request.method == 'POST':
            if 'file' not in request.files:
                flash('Dosya seçilmedi.', 'danger')
                return redirect(url_for('customers'))
            file = request.files['file']
            if file.filename == '':
                flash('Dosya seçilmedi.', 'danger')
                return redirect(url_for('customers'))
            
            try:
                content = file.read().decode('utf-8', errors='ignore')
                lines = content.split('\n')
                
                added = 0
                skipped = 0
                errors = []
                
                count = 0
                current_customer = {}
                next_musteri_n = _musteri_no_max()

                for line in lines:
                    line = line.strip()
                    if line.startswith('BEGIN:VCARD'):
                        current_customer = {}
                    elif line.startswith('END:VCARD'):
                        if current_customer.get('name') or current_customer.get('phone'):
                            name_parts = current_customer.get('name', '').split()
                            first_name = name_parts[0] if name_parts else None
                            last_name = ' '.join(name_parts[1:]) if len(name_parts) > 1 else None

                            # Aynı isimde müşteri var mı kontrol et
                            existing = Customer.query.filter_by(first_name=first_name, last_name=last_name).first()
                            if existing:
                                skipped += 1
                                current_customer = {}
                                continue

                            next_musteri_n += 1
                            customer = Customer(
                                musteri_no=f'M-{next_musteri_n:04d}',
                                first_name=first_name,
                                last_name=last_name,
                                phone=current_customer.get('phone'),
                                email=current_customer.get('email'),
                                company_name=current_customer.get('org'),
                                owner_user_id=current_user.id
                            )
                            db.session.add(customer)
                            added += 1
                        current_customer = {}
                    elif line.startswith('FN:'):
                        current_customer['name'] = line[3:].strip()
                    elif line.startswith('N:'):
                        parts = line[2:].strip().split(';')
                        if len(parts) >= 2:
                            current_customer['last_name'] = parts[0].strip()
                            current_customer['first_name'] = parts[1].strip()
                    elif 'TEL' in line and ':' in line:
                        phone = line.split(':', 1)[1].strip()
                        if phone:
                            current_customer['phone'] = phone
                    elif 'EMAIL' in line and ':' in line:
                        email = line.split(':', 1)[1].strip()
                        if email:
                            current_customer['email'] = email
                    elif 'ORG' in line and ':' in line:
                        org = line.split(':', 1)[1].strip()
                        if org:
                            current_customer['org'] = org
                
                db.session.commit()
                msg = f'{added} kişi eklendi.'
                if skipped:
                    msg += f' {skipped} kişi (aynı isim) atlandı.'
                flash(msg, 'success' if added > 0 else 'info')
            except Exception as e:
                flash(f'VCF dosyası okuma hatası: {str(e)}', 'danger')
            
            return redirect(url_for('customers'))
        return render_template('import_vcf.html')

    # Günlük Rapor Routes
    @app.route('/daily-reports')
    @login_required
    def daily_reports():
        """2026-12-03 (Paket 48): Gunluk Rapor yeniden tasarlandi - bkz.
        _gunluk_rapor_yeni() / gunluk_rapor.html. Eski gorunum (her gun icin
        bir kart, daily_reports.html) SILINMEDI: ?gorunum=eski ile aynen
        acilir (Komuta Merkezi'ndeki ?gorunum=eski deseni)."""
        if request.args.get('gorunum') == 'eski':
            return _daily_reports_eski()
        return _gunluk_rapor_yeni()

    _TR_GUNLER = ['Pazartesi', 'Salı', 'Çarşamba', 'Perşembe', 'Cuma', 'Cumartesi', 'Pazar']
    GUNLUK_RAPOR_SAYFA_GUN = 14  # "Son günler" tablosunda sayfa basina gun

    def _gunluk_rapor_kisi():
        """2026-12-03 (Paket 48): Gunluk Rapor'da HERKES herkesin gorusmelerini
        gorur (Serkan'in karari - eskisi gibi). Varsayilan herkes (None);
        ?kisi=<id> ile tek kisi suzulur (filtre tum kullanicilarda)."""
        return request.args.get('kisi', type=int) or None

    def _gunluk_rapor_yeni():
        """2026-12-03 (Paket 48): tek gun secilir (?tarih=YYYY-MM-DD,
        varsayilan bugun) ve o gunun gorusmeleri ACIK listelenir (eskiden
        tum gunler alt alta kart + gorusmeler 'Detaylari goster' arkasinda).
        Altta raporu olan gunlerin kompakt ozeti (?sayfa=N, 14 gun).
        Sayilar mevcut TEK kaynaklardan - ikinci hesap yolu acilmaz:
        teklif = _apply_deal_visibility + Deal.deger_tl (Siparisler/Komuta
        Merkezi), tahsilat = SADECE status='odendi' (Komuta Merkezi
        bugun_tahsilat) + Payment.tutar_tl (cari). Eski sayfa iptal/bekleyen
        odemeleri de sayiyor, dovizli tutarlari TL gibi topluyordu.
        Sorgu sayisi gun sayisindan bagimsiz, SABIT 7 (Kisi listesi dahil) -
        Neon (Singapur) her sorguda ~0,2 sn RTT ekliyor."""
        today = date.today()
        try:
            gun = datetime.strptime(request.args.get('tarih', ''), '%Y-%m-%d').date()
        except ValueError:
            gun = today
        kisi_id = _gunluk_rapor_kisi()
        durum_kodlari = [d[0] for d in DailyReport.DURUMLAR]

        def kapsam(q):
            return q.filter(DailyReport.user_id == kisi_id) if kisi_id else q

        raporlar = kapsam(DailyReport.query.options(joinedload(DailyReport.user)).filter(
            DailyReport.report_date == gun)).order_by(DailyReport.created_at, DailyReport.id).all()
        durum_sayilari = dict.fromkeys(durum_kodlari, 0)
        for r in raporlar:
            durum_sayilari[r.durum_bilgisi[0]] += 1

        sayfa = max(request.args.get('sayfa', 1, type=int) or 1, 1)
        tum_gunler = [t for (t,) in kapsam(db.session.query(DailyReport.report_date)).distinct().order_by(
            DailyReport.report_date.desc()).all()]
        toplam_sayfa = max((len(tum_gunler) + GUNLUK_RAPOR_SAYFA_GUN - 1) // GUNLUK_RAPOR_SAYFA_GUN, 1)
        gunler = tum_gunler[(sayfa - 1) * GUNLUK_RAPOR_SAYFA_GUN:sayfa * GUNLUK_RAPOR_SAYFA_GUN]

        # Teklif / sevkiyat / tahsilat SAYILARI: secili gun + sayfadaki gunler icin TEK sorgu (UNION ALL)
        sayac_gunleri = sorted(set(gunler) | {gun})
        isler = {'teklif': {}, 'sevkiyat': {}, 'tahsilat': {}}
        teklif_q = _apply_deal_visibility(db.session.query(
            db.literal('teklif').label('tur'), Deal.deal_date.label('gun'), db.func.count(Deal.id).label('adet')
        ).filter(Deal.deal_date.in_(sayac_gunleri))).group_by(Deal.deal_date)
        sevkiyat_q = db.session.query(db.literal('sevkiyat'), Shipment.ship_date, db.func.count(Shipment.id)).filter(
            Shipment.ship_date.in_(sayac_gunleri)).group_by(Shipment.ship_date)
        tahsilat_q = db.session.query(db.literal('tahsilat'), Payment.payment_date, db.func.count(Payment.id)).filter(
            Payment.payment_date.in_(sayac_gunleri), Payment.status == 'odendi').group_by(Payment.payment_date)
        for tur, g, adet in teklif_q.union_all(sevkiyat_q, tahsilat_q).all():
            if isinstance(g, str):  # SQLite (yerel test) tarihi metin dondurebilir
                g = datetime.strptime(g[:10], '%Y-%m-%d').date()
            isler[tur][g] = adet

        # Secili gunun TL toplamlari - satir bazinda (deger_tl / tutar_tl property'leri)
        teklifler = _apply_deal_visibility(Deal.query.filter(Deal.deal_date == gun)).all()
        tahsilatlar = Payment.query.options(
            joinedload(Payment.deal), joinedload(Payment.invoice).joinedload(Invoice.deal)
        ).filter(Payment.payment_date == gun, Payment.status == 'odendi').all()
        gunun_isleri = {
            'teklif': len(teklifler), 'teklif_tl': sum(d.deger_tl or 0 for d in teklifler),
            'sevkiyat': isler['sevkiyat'].get(gun, 0),
            'tahsilat': len(tahsilatlar), 'tahsilat_tl': sum(p.tutar_tl for p in tahsilatlar),
        }

        gecmis = []
        if gunler:
            sayim = {}
            for g, st, n in kapsam(db.session.query(
                DailyReport.report_date, DailyReport.status, db.func.count(DailyReport.id)
            ).filter(DailyReport.report_date.in_(gunler))).group_by(DailyReport.report_date, DailyReport.status).all():
                kod = st if st in durum_kodlari else 'takip_edilecek'
                sayim.setdefault(g, dict.fromkeys(durum_kodlari, 0))[kod] += n
            for g in gunler:
                s = sayim.get(g, dict.fromkeys(durum_kodlari, 0))
                gecmis.append({'tarih': g, 'gun_adi': _TR_GUNLER[g.weekday()], 'toplam': sum(s.values()), 'durumlar': s,
                               'teklif': isler['teklif'].get(g, 0), 'sevkiyat': isler['sevkiyat'].get(g, 0),
                               'tahsilat': isler['tahsilat'].get(g, 0)})

        return render_template(
            'gunluk_rapor.html', gun=gun, today=today, raporlar=raporlar, durumlar=DailyReport.DURUMLAR,
            durum_sayilari=durum_sayilari, gunun_isleri=gunun_isleri, gecmis=gecmis, sayfa=sayfa,
            toplam_sayfa=toplam_sayfa, kisi_id=kisi_id, onceki_gun=gun - timedelta(days=1),
            sonraki_gun=gun + timedelta(days=1), dun=today - timedelta(days=1),
            gun_baslik=f'{gun.day} {TR_AYLAR[gun.month - 1]} {gun.year}, {_TR_GUNLER[gun.weekday()]}',
            kullanicilar=User.query.order_by(User.username).all(),
        )

    def _daily_reports_eski():
        """Performans (2026-10-05 denetimi): bu route oncesi HER GUN icin
        5 ayri sorgu (deal_count/avg_deal_value/shipment_count/payments_day/
        top_customer_row) calistiriyordu - D farkli gun x 5 sorgu + rapor
        basina report.user lazy-load (sablonda) = sayfa 44 saniyede
        aciliyordu (Neon RTT'siyle). Artik Deal/Shipment/Payment TOPLU
        (tumu icin TEK sorgu) cekilip Python'da gune gore gruplaniyor -
        gun sayisi ne olursa olsun sabit sayida sorgu."""
        reports = DailyReport.query.options(joinedload(DailyReport.user)).order_by(
            DailyReport.report_date.desc(), DailyReport.created_at.desc()
        ).all()

        dates = sorted({r.report_date for r in reports}, reverse=True)
        if not dates:
            return render_template('daily_reports.html', day_cards=[])
        min_date, max_date = min(dates), max(dates)

        deals_by_date = {}
        top_customer_counts = {}  # date -> {customer_display_name: count}
        for deal_date, value, cust_first, cust_last, cust_company in db.session.query(
            Deal.deal_date, Deal.value, Customer.first_name, Customer.last_name, Customer.company_name
        ).join(Customer, Deal.customer_id == Customer.id).filter(
            Deal.deal_date.between(min_date, max_date)
        ).all():
            bucket = deals_by_date.setdefault(deal_date, {'count': 0, 'total_value': 0.0})
            bucket['count'] += 1
            bucket['total_value'] += value or 0
            display = cust_company or f'{cust_first} {cust_last}'
            day_counts = top_customer_counts.setdefault(deal_date, {})
            day_counts[display] = day_counts.get(display, 0) + 1

        shipment_counts = dict(
            db.session.query(Shipment.ship_date, db.func.count(Shipment.id))
            .filter(Shipment.ship_date.between(min_date, max_date))
            .group_by(Shipment.ship_date).all()
        )

        payments_by_date = {}
        for pd, cnt, total in db.session.query(
            Payment.payment_date, db.func.count(Payment.id), db.func.sum(Payment.amount)
        ).filter(Payment.payment_date.between(min_date, max_date)).group_by(Payment.payment_date).all():
            payments_by_date[pd] = (cnt, total or 0)

        day_cards = []
        for d in dates:
            day_reports = [r for r in reports if r.report_date == d]
            deal_bucket = deals_by_date.get(d, {'count': 0, 'total_value': 0.0})
            deal_count = deal_bucket['count']
            avg_deal_value = (deal_bucket['total_value'] / deal_count) if deal_count else 0
            payment_count, payment_total = payments_by_date.get(d, (0, 0))

            pending_price_count = sum(1 for r in day_reports if r.status == 'fiyat_verilecek')

            day_counts = top_customer_counts.get(d, {})
            top_customer = max(day_counts, key=day_counts.get) if day_counts else None

            day_cards.append({
                'date': d,
                'reports': day_reports,
                'deal_count': deal_count,
                'avg_deal_value': avg_deal_value,
                'shipment_count': shipment_counts.get(d, 0),
                'payment_count': payment_count,
                'payment_total': payment_total,
                'pending_price_count': pending_price_count,
                'top_customer': top_customer,
            })

        return render_template('daily_reports.html', day_cards=day_cards)

    @app.route('/daily-reports/add', methods=['GET', 'POST'])
    @login_required
    def add_daily_report():
        today = datetime.now().date()
        # 2026-12-03 (Paket 48): Gunluk Rapor'da secili gunden gelindiyse
        # (?tarih=) form o gunle acilir - kagit formu ertesi gun girerken.
        try:
            varsayilan_tarih = datetime.strptime(request.args.get('tarih', ''), '%Y-%m-%d').date()
        except ValueError:
            varsayilan_tarih = today
        
        if request.method == 'POST':
            report_date_str = request.form.get('report_date', '')
            report_date = datetime.strptime(report_date_str, '%Y-%m-%d').date() if report_date_str else today
            
            customer_names = request.form.getlist('customer_name[]')
            phones = request.form.getlist('phone[]')
            notes_list = request.form.getlist('notes[]')

            if not customer_names or not any(customer_names):
                flash('En az bir müşteri adı gereklidir.', 'danger')
                return render_template('add_daily_report.html', today=report_date, durumlar=DailyReport.DURUMLAR)

            # Is 4: musteri secimi artik ZORUNLU - merkezi arama bileseninden
            # (allowQuickAdd ile) gelen gercek bir customer_id olmadan hicbir
            # DailyReport olusturulmuyor. Eskiden customer_id bos birakilip
            # sadece serbest metin isimle kayit girilebiliyordu; bu kayitlar
            # _last_contact_subquery()'nin customer_id filtresi yuzunden
            # 60 gunluk takip dongusunu hic sifirlamiyordu (musteriyle
            # gorusulmus olsa bile sistemde "gorusulmemis" gorunmeye devam
            # ediyordu). Telefonla otomatik esleme/yeni musteri olusturma da
            # kaldirildi - bu artik quick-add akisinin (/api/customers/
            # quick-add) sorumlulugu, iki ayri musteri-olusturma yolu olmasin.
            customer_ids = request.form.getlist('customer_id[]')
            missing_customer_rows = []
            for i, customer_name in enumerate(customer_names):
                customer_name = customer_name.strip()
                if not customer_name:
                    continue
                customer_id_raw = customer_ids[i].strip() if i < len(customer_ids) else ''
                if not customer_id_raw:
                    missing_customer_rows.append(customer_name)
            if missing_customer_rows:
                flash(
                    'Şu müşteriler için listeden seçim yapılmamış: ' + ', '.join(missing_customer_rows) +
                    '. Lütfen arama sonuçlarından bir müşteri seçin veya "Yeni müşteri olarak ekle" ile ekleyin.',
                    'danger'
                )
                # Paket 48: secilen tarih korunur (eskiden bugune donuyordu -
                # dunun formu girilirken fark edilmeden bugune kaydedilebiliyordu)
                return render_template('add_daily_report.html', today=report_date, durumlar=DailyReport.DURUMLAR)

            # 2026-12-03 (Paket 48): Ulasilamadi / Sonra Ara secenekleri ve
            # 'Tekrar ara' tarihi (gorusme formundaki UL/SA ve Tekrar ara
            # sutunu CRM'e girilebilsin). Tarih bos birakilirsa Takip
            # Modu'ndaki ile AYNI sure: Ulasilamadi 3 gun, Sonra Ara 30 gun.
            gecerli_durumlar = {d[0] for d in DailyReport.DURUMLAR}
            varsayilan_tekrar_gun = {'ulasilamadi': _TEKRAR_ARA_GUN['3gun'], 'sonra_ara': _TEKRAR_ARA_GUN['1ay']}
            tekrar_ara_listesi = request.form.getlist('tekrar_ara[]')

            try:
                reports_added = 0
                for i, customer_name in enumerate(customer_names):
                    customer_name = customer_name.strip()
                    if not customer_name:
                        continue

                    phone = phones[i].strip() if i < len(phones) else ''
                    notes = notes_list[i].strip() if i < len(notes_list) else ''
                    statuses = request.form.getlist('status[]')
                    status = statuses[i].strip() if i < len(statuses) and statuses[i] else 'takip_edilecek'
                    if status not in gecerli_durumlar:
                        status = 'takip_edilecek'
                    customer_id = int(customer_ids[i])
                    tekrar_metni = tekrar_ara_listesi[i].strip() if i < len(tekrar_ara_listesi) else ''
                    try:
                        tekrar_ara_tarihi = datetime.strptime(tekrar_metni, '%Y-%m-%d').date() if tekrar_metni else None
                    except ValueError:
                        tekrar_ara_tarihi = None
                    if tekrar_ara_tarihi is None and status in varsayilan_tekrar_gun:
                        tekrar_ara_tarihi = report_date + timedelta(days=varsayilan_tekrar_gun[status])

                    report = DailyReport(
                        report_date=report_date,
                        # 2026-12-23 (Paket 54): kolon sinirlari (ad 100, telefon 50) -
                        # uzun firma adinda kayit veritabani hatasiyla dusuyordu
                        customer_name=customer_name[:100],
                        phone=(phone or '')[:50] or None,
                        notes=notes,
                        status=status,
                        user_id=current_user.id,
                        customer_id=customer_id,
                        tekrar_ara_tarihi=tekrar_ara_tarihi
                    )
                    db.session.add(report)
                    reports_added += 1

                db.session.commit()
            except Exception:
                db.session.rollback()
                _sessiz_hata_kaydet()  # 2026-12-23 (Paket 54): artik iz birakir
                flash('Günlük rapor eklenirken bir hata oluştu, hiçbir değişiklik kaydedilmedi.', 'danger')
                return redirect(url_for('add_daily_report'))

            flash(f'{reports_added} adet günlük rapor eklendi!', 'success')
            return redirect(url_for('daily_reports', tarih=report_date.isoformat()))
        
        # 2026-12-13 (Paket 52): Tahsilat Listesi'ndeki 'Not' butonu - ?customer_id=
        # ile gelinirse ilk satirda musteri secili (ad + telefon) acilir.
        _on_id = request.args.get('customer_id', type=int)
        on_musteri = Customer.query.get(_on_id) if _on_id else None
        return render_template('add_daily_report.html', today=varsayilan_tarih, durumlar=DailyReport.DURUMLAR,
                               on_musteri=on_musteri)

    @app.route('/daily-reports/by-date/<date_str>')
    @login_required
    def daily_reports_by_date(date_str):
        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            target_date = datetime.now().date()
        return redirect(url_for('daily_reports', tarih=target_date.isoformat()))  # Paket 48: yeni gorunumde gun secimi

    @app.route('/daily-reports/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_daily_report(id):
        report = DailyReport.query.get_or_404(id)
        gun = report.report_date
        # 2026-12-03 (Paket 48): eskiden herkes herkesin kaydini silebiliyordu -
        # Serkan'in karari: SADECE yonetici siler (kaydi ekleyen de silemez)
        if not current_user.is_admin:
            flash('Görüşme kayıtlarını sadece yönetici silebilir.', 'danger')
            return redirect(url_for('daily_reports', tarih=gun.isoformat()))
        db.session.delete(report)
        db.session.commit()
        flash('Günlük rapor silindi!', 'success')
        if 'gorunum=eski' in (request.referrer or ''):  # eski gorunumden silindiyse oraya don
            return redirect(url_for('daily_reports', gorunum='eski'))
        return redirect(url_for('daily_reports', tarih=gun.isoformat()))

    # Ödeme Routes
    @app.route('/payments')
    @login_required
    def payments():
        customer_search = request.args.get('customer_search', '')
        status_filter = request.args.get('status', '')
        
        query = Payment.query
        
        if customer_search:
            query = query.join(Customer).filter(
                db.or_(
                    Customer.first_name.ilike(f'%{customer_search}%'),
                    Customer.last_name.ilike(f'%{customer_search}%'),
                    Customer.company_name.ilike(f'%{customer_search}%')
                )
            )
        
        if status_filter:
            query = query.filter(Payment.status == status_filter)
        
        # Performans: sablon her satirda payment.customer/.invoice/.deal
        # okuyor - eager load olmadan N+1'e mal oluyordu.
        query = query.options(joinedload(Payment.customer), joinedload(Payment.invoice), joinedload(Payment.deal))
        payments = query.order_by(Payment.payment_date.desc()).all()

        # Tahsilat ozeti - sadece 'fatura' tipi belgeler uzerinden (irsaliyenin
        # tahsilati olmaz). Invoice.paid_amount/remaining_amount Payment.status
        # == 'odendi' olan kayitlar uzerinden hesaplanir (bkz. models.py).
        # Performans: paid_amount self.payments okuyor - eager load olmadan
        # her fatura icin ayri bir SELECT (N+1) tetikliyordu.
        all_invoices = Invoice.query.filter_by(type='fatura').options(joinedload(Invoice.payments)).all()
        total_invoiced = sum(inv.total for inv in all_invoices)
        total_collected = sum(inv.paid_amount for inv in all_invoices)
        total_outstanding = total_invoiced - total_collected
        pending_invoices = sorted(
            (inv for inv in all_invoices if inv.remaining_amount > 0.01),
            key=lambda inv: inv.date
        )

        # Is C: mevcut odeme kayitlarindan bagimsiz, ileriye donuk bir
        # "beklenen toplam tahsilat" ozeti - acik/bekleyen tekliflerin
        # (henuz kazanilmamis, kaybedilmemis, revize edilmemis) toplam
        # degeri + faturalarin kalan bakiyesi.
        open_deals = Deal.query.filter(Deal.stage.notin_(['kazanilan', 'kaybedilen', 'revize'])).all()
        total_open_deals_value = sum(d.value for d in open_deals)
        expected_total_receivable = total_open_deals_value + total_outstanding

        return render_template('payments.html', payments=payments,
                             customer_search=customer_search, status_filter=status_filter,
                             total_invoiced=total_invoiced, total_collected=total_collected,
                             total_outstanding=total_outstanding, pending_invoices=pending_invoices,
                             total_open_deals_value=total_open_deals_value,
                             expected_total_receivable=expected_total_receivable)

    @app.route('/payments/add', methods=['GET', 'POST'])
    @login_required
    def add_payment():
        if request.method == 'POST':
            customer_id = int(request.form['customer_id'])
            amount = float(request.form['amount'])
            payment_date = datetime.strptime(request.form['payment_date'], '%Y-%m-%d').date() if request.form.get('payment_date') else datetime.now().date()

            # Is 3: mukerrer odeme koruma - ayni musteri+tutar+tarihte, son
            # birkac saniye icinde eklenmis bir odeme varsa (kullanicinin
            # yanlislikla iki kez "Kaydet"e basmasi gibi) direkt kaydetmek
            # yerine onay istenir. confirm_duplicate=1 geldiyse kullanici
            # zaten uyariyi gorup bilerek devam etmis demektir.
            # 2026-10-27 (Odeme paketi): hedef siparis - formda secilen
            # siparis, yoksa secilen faturanin siparisi, yoksa Takip Modu
            # hatirlatmasinin siparisi. Odeme bu siparise baglanir.
            form_deal_id = request.form.get('deal_id', type=int)
            form_invoice_id = request.form.get('invoice_id', type=int)
            reminder_id = request.form.get('payment_reminder_id', type=int)
            reminder = PaymentReminder.query.get(reminder_id) if reminder_id else None
            if reminder and reminder.customer_id != customer_id:
                reminder = None
            if not form_deal_id and not form_invoice_id and reminder and \
                    reminder.source_type in _DEAL_HATIRLATMA_KAYNAK and reminder.source_id:
                form_deal_id = reminder.source_id
            # 2026-12-17 (Paket 53): proforma hatirlatmasindan girilen odeme o siparise baglanir
            if not form_deal_id and not form_invoice_id and reminder and \
                    reminder.source_type == 'proforma' and reminder.source_id:
                _prf_sh = Shipment.query.get(reminder.source_id)
                if _prf_sh is not None and _prf_sh.production is not None:
                    form_deal_id = _prf_sh.production.deal_id
            hedef_deal = Deal.query.get(form_deal_id) if form_deal_id else None
            if hedef_deal and hedef_deal.customer_id != customer_id:
                hedef_deal, form_deal_id = None, None
            if not hedef_deal and form_invoice_id:
                _inv = Invoice.query.get(form_invoice_id)
                hedef_deal = _inv.deal if _inv and _inv.deal_id else None

            # 2026-10-27 (Odeme korumasi): musterinin odemesi bekleyen siparisi
            # varsa siparis (ya da bilincli "Siparise bagli degil") secilmeden
            # kaydedilmez - siparise baglanmayan odeme hatirlatmayi kapatmaz.
            if not form_deal_id and not form_invoice_id and not reminder and 'siparis_sec' not in request.form:
                _bekleyen = [d for d in Deal.query.filter_by(customer_id=customer_id, stage='kazanilan').all()
                             if d.outstanding_amount > 0.01]
                if _bekleyen:
                    flash('Bu müşterinin ödemesi bekleyen siparişi var: "Bu ödeme hangi siparişe?" kısmından siparişi '
                          'ya da "Siparişe bağlı değil"i seçin — ödeme kaydedilmedi.', 'danger')
                    return render_template('add_payment.html', today=datetime.now().date(),
                                            prefill_customer=Customer.query.get(customer_id), prefill_invoice=None,
                                            form_data=request.form)

            # Is 3 + 2026-10-27: mukerrer odeme koruma. Eskiden sadece son
            # 30 SANIYE bakiliyordu (Gur Kuruyemis'teki iki ayri 13.560 TL
            # gecti). Artik ayni musteri + ayni tutar, odeme tarihi +-7 gun
            # icinde iptal edilmemis bir odeme varsa ONAY istenir (engellemez).
            # Fazla odeme: siparisin kalanindan buyuk tutarda da onay istenir.
            uyari_mukerrer = None
            if not request.form.get('confirm_duplicate'):
                benzer = Payment.query.filter(
                    Payment.customer_id == customer_id,
                    Payment.amount.between(amount - 0.01, amount + 0.01),
                    Payment.status != 'iptal',
                    Payment.payment_date.between(payment_date - timedelta(days=7), payment_date + timedelta(days=7)),
                ).order_by(Payment.payment_date.desc()).first()
                if benzer:
                    uyari_mukerrer = (
                        f'Bu müşteriye {benzer.payment_date.strftime("%d.%m.%Y") if benzer.payment_date else "-"} tarihinde '
                        f'aynı tutarda ({format_price_tr(amount)}) bir ödeme zaten girilmiş'
                        + (f' — not: "{benzer.notes}"' if benzer.notes else '')
                        + (f' ({benzer.deal.display_no})' if benzer.deal else '')
                        + '. Aynı ödeme mi?')
            uyari_fazla = None
            if hedef_deal and request.form.get('status', 'odendi') == 'odendi' and not request.form.get('confirm_fazla'):
                kalan = hedef_deal.outstanding_amount
                if amount > kalan + 0.01:
                    uyari_fazla = (
                        f'{hedef_deal.display_no} siparişinin kalanı {format_price_tr(kalan)}, girilen {format_price_tr(amount)}. '
                        f'Fazlası {format_price_tr(amount - kalan)} — avans olarak cari hesapta görünecek.')
            if uyari_mukerrer or uyari_fazla:
                prefill_customer = Customer.query.get(customer_id)
                # 2026-12-24: secili fatura uyari sayfasinda da GORUNUR kalir. Eskiden
                # prefill_invoice=None verildigi icin kutu "Yok (Genel Odeme)" gosteriyordu
                # (gizli invoice_id korunup kayit faturaya bagli yapiliyordu ama kullanici
                # kutuyu yeniden secince bag ve tutar gercekten sifirlaniyordu).
                _secili_fatura = Invoice.query.get(form_invoice_id) if form_invoice_id else None
                if _secili_fatura is not None and _secili_fatura.customer_id != customer_id:
                    _secili_fatura = None
                return render_template('add_payment.html', today=datetime.now().date(),
                                        prefill_customer=prefill_customer, prefill_invoice=_secili_fatura,
                                        duplicate_warning=bool(uyari_mukerrer), uyari_mukerrer=uyari_mukerrer,
                                        uyari_fazla=uyari_fazla, form_data=request.form)

            kur_orani_raw = request.form.get('kur_orani', '').strip()
            payment = Payment(
                customer_id=customer_id,
                invoice_id=form_invoice_id,
                deal_id=form_deal_id,
                amount=amount,
                payment_date=payment_date,
                payment_method=request.form.get('payment_method'),
                reference_no=request.form.get('reference_no'),
                notes=request.form.get('notes'),
                status=request.form.get('status', 'odendi'),
                kur_orani=float(kur_orani_raw) if kur_orani_raw else None,
                user_id=current_user.id
            )
            db.session.add(payment)
            db.session.flush()

            # Odeme 'odendi' ise Cari Hesap Ekstresi'ne otomatik 'alacak' kaydi
            # dus - payment_id ile iliskili, odeme silinince bu da silinir.
            if payment.status == 'odendi':
                if payment.invoice_id:
                    ref = payment.invoice.display_no
                elif payment.deal_id:
                    ref = f'{payment.deal.display_no} (Ön Ödeme)'
                else:
                    ref = 'Genel'
                statement = CustomerStatement(
                    customer_id=payment.customer_id, payment_id=payment.id, type='alacak',
                    amount=payment.amount, description=f'Tahsilat: {ref}'
                )
                db.session.add(statement)

            # Is 1.6 (Takip Modu - Odeme Alindi): bu odeme belirli bir
            # PaymentReminder'i kapatmak icin girildiyse, AYNI odeme kaydi
            # (yukarida zaten olusturuldu) uzerinden hatirlatmayi da kapatir -
            # ayri bir odeme/bakiye hesaplama mantigi YOK, sadece durumu
            # 'odendi' yapar.
            # 2026-10-27: SIPARIS hatirlatmasi artik tutara bakilmadan
            # kapatilmaz - asagidaki senkron siparisin gercek odeme durumuna
            # gore kapatir (kismi odemede satir acik kalir, tutari azalir).
            # Elle ('manuel') hatirlatma eskisi gibi kapanir.
            # 2026-12-17 (Paket 53): proforma hatirlatmasi da siparis gibi senkronla kapanir/azalir.
            if reminder and reminder.source_type not in _DEAL_HATIRLATMA_KAYNAK + ('proforma',):
                reminder.status = 'odendi'
                reminder.resolved_at = datetime.utcnow()

            db.session.commit()

            # Odeme hangi yoldan girilirse girilsin (siparis/fatura/genel)
            # musterinin siparis hatirlatmalari yeniden hesaplanir.
            _sync_payment_reminders_for_today(customer_ids=[customer_id])

            if hedef_deal:
                db.session.refresh(hedef_deal)
                kalan = hedef_deal.outstanding_amount
                flash(f'Ödeme kaydedildi ({hedef_deal.display_no}). ' + (
                    'Siparişin ödemesi tamamlandı.' if kalan <= 0.01 else f'Siparişin kalanı: {format_price_tr(kalan)}.'), 'success')
            else:
                flash('Ödeme kaydedildi! (Siparişe bağlı değil - genel tahsilat)', 'success')
            if reminder_id:
                return redirect(url_for('takip_modu'))
            return redirect(url_for('payments'))

        prefill_invoice_id = request.args.get('invoice_id', type=int)
        prefill_invoice = Invoice.query.get(prefill_invoice_id) if prefill_invoice_id else None
        prefill_customer_id = request.args.get('customer_id', type=int) or (prefill_invoice.customer_id if prefill_invoice else None)
        prefill_customer = Customer.query.get(prefill_customer_id) if prefill_customer_id else None

        return render_template('add_payment.html', today=datetime.now().date(),
                             prefill_customer=prefill_customer, prefill_invoice=prefill_invoice)

    @app.route('/payments/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_payment(id):
        payment = Payment.query.get_or_404(id)
        if not current_user.is_admin and payment.user_id != current_user.id:
            flash('Bu ödeme kaydını silme yetkiniz yok.', 'danger')
            return redirect(url_for('payments'))
        CustomerStatement.query.filter_by(payment_id=payment.id).delete()
        silinen_musteri = payment.customer_id
        db.session.delete(payment)
        db.session.commit()
        # 2026-10-27: odeme silinince siparis satiri gerekirse geri acilir.
        _sync_payment_reminders_for_today(customer_ids=[silinen_musteri])
        flash('Ödeme kaydı silindi!', 'success')
        return redirect(url_for('payments'))

    @app.route('/api/customer-payments/<int:customer_id>')
    @login_required
    def get_customer_payments(customer_id):
        payments = Payment.query.filter_by(customer_id=customer_id).order_by(Payment.payment_date.desc()).all()
        result = []
        for p in payments:
            result.append({
                'id': p.id,
                'amount': p.amount,
                'date': p.payment_date.strftime('%d.%m.%Y'),
                'method': p.payment_method or '-',
                'status': p.status,
                'invoice_no': p.invoice.display_no if p.invoice else '-'
            })
        return jsonify(result)

    @app.route('/api/customers/<int:customer_id>/open-records')
    @login_required
    def customer_open_records(customer_id):
        """Odeme formunda musteri secilince, o musteriye baglanabilecek acik
        kayitlari doner: kalan bakiyesi olan faturalar ve henuz faturaya
        donusturulmemis kazanilan teklifler (on odeme/avans hedefi)."""
        invoices = Invoice.query.filter_by(customer_id=customer_id, type='fatura').all()
        open_invoices = [{
            'id': inv.id, 'display_no': inv.display_no,
            'total': inv.total, 'remaining': inv.remaining_amount,
            'para_birimi': inv.deal.para_birimi if inv.deal else 'TRY',
            'deal_id': inv.deal_id,
        } for inv in invoices if inv.remaining_amount > 0.01]

        invoiced_deal_ids = {inv.deal_id for inv in invoices}
        won_deals = Deal.query.filter_by(customer_id=customer_id, stage='kazanilan').all()
        open_deals = [{
            'id': d.id, 'display_no': d.display_no,
            'value': d.value, 'pesinat': d.pesinat or '', 'para_birimi': d.para_birimi
        } for d in won_deals if d.id not in invoiced_deal_ids]

        # 2026-10-27 (Odeme paketi): odemesi bekleyen siparisler (faturali
        # olanlar dahil) - formdaki 'Bu odeme hangi siparise?' paneli.
        bugun = date.today()
        bekleyen = []
        for d in sorted(won_deals, key=lambda x: (x.deal_date or date.min, x.id)):
            plan = d.odeme_plani(bugun)
            if plan['kalan'] > 0.01:
                bekleyen.append({
                    'id': d.id, 'display_no': d.display_no, 'toplam': plan['toplam'],
                    'odenen': plan['odenen'], 'kalan': plan['kalan'], 'vadesi_gelen': plan['vadesi_gelen'],
                    'para_birimi': d.para_birimi,
                })
        return jsonify({'invoices': open_invoices, 'deals': open_deals, 'bekleyen_siparisler': bekleyen})

    @app.route('/api/customers/<int:customer_id>/faturasiz-teklifler')
    @login_required
    def customer_faturasiz_teklifler(customer_id):
        """2026-12-24: Manuel Fatura 'Bagli Teklif' secenekleri - musterinin
        faturasi kesilmemis kazanilan teklifleri. 'cari_borc' = bu teklifin
        BUGUN Cari Hesap Ozeti 'Faturalanmamis Kazanilan'da sayilan tutari
        (app.proforma.siparis_borc_tl - ayni kural; Hazir/Sevkiyat degilse 0)."""
        from app.proforma import deal_proformalari, siparis_borc_tl
        teklifler = _faturasiz_kazanilan_teklifler(customer_id, current_user)
        prf = deal_proformalari([d.id for d in teklifler]) if teklifler else {}
        sonuc = []
        for d in teklifler:
            try:
                borc = siparis_borc_tl(d, prf.get(d.id))
            except Exception:
                borc = 0.0
            sonuc.append({'id': d.id, 'display_no': d.display_no, 'title': d.title or '',
                          'deger_tl': round(float(d.deger_tl or 0), 2), 'cari_borc': round(float(borc or 0), 2),
                          'uretim': (d.production.status if d.production is not None else None)})
        return jsonify({'teklifler': sonuc})

    @app.route('/api/invoices/belge-no-kontrol')
    @login_required
    def invoice_belge_no_kontrol():
        """2026-12-24: Bizim Hesap Belge No mukerrer kontrolu (UYARI icin -
        engellemez). Bos numara -> mukerrer yok. ?haric=<fatura id> (duzenleme)."""
        digerleri = _belge_no_mukerrerleri(request.args.get('no'), haric_id=request.args.get('haric', type=int))
        return jsonify({'mukerrer': [{'id': f.id, 'display_no': f.display_no,
                                      'musteri': f.customer.display_name if (current_user.is_admin or f.owner_id in (None, current_user.id)) and f.customer else None,
                                      'tarih': f.date.strftime('%d.%m.%Y') if f.date else None} for f in digerleri[:10]]})

    @app.route('/payments/<int:id>/siparise-bagla', methods=['POST'])
    @login_required
    def payment_siparise_bagla(id):
        """2026-10-27 (Odeme paketi): Takip Modu'ndaki 'bu siparise bagla' -
        siparise ve siparisli faturaya bagli OLMAYAN genel bir odemenin
        deal_id'sini doldurur (tutar/tarih/durum DEGISMEZ). Kullanici
        tiklayinca calisir; otomatik eslestirme YOK."""
        payment = Payment.query.get_or_404(id)
        deal = Deal.query.get_or_404(request.form.get('deal_id', type=int))
        donus = request.form.get('next') or url_for('takip_modu')
        if not donus.startswith('/'):
            donus = url_for('takip_modu')
        if not current_user.is_admin and payment.user_id != current_user.id and deal.user_id != current_user.id:
            flash('Bu ödemeyi bağlama yetkiniz yok.', 'danger')
            return redirect(donus)
        if payment.customer_id != deal.customer_id or deal.stage != 'kazanilan':
            flash('Ödeme yalnızca aynı müşterinin siparişine bağlanabilir.', 'danger')
            return redirect(donus)
        if payment.deal_id or (payment.invoice and payment.invoice.deal_id):
            flash('Bu ödeme zaten bir siparişe bağlı.', 'warning')
            return redirect(donus)
        payment.deal_id = deal.id
        db.session.commit()
        _sync_payment_reminders_for_today(customer_ids=[deal.customer_id])
        db.session.refresh(deal)
        flash(f'{format_price_tr(payment.amount)} ödeme {deal.display_no} siparişine bağlandı. '
              f'Kalan: {format_price_tr(deal.outstanding_amount)}.', 'success')
        return redirect(donus)

    @app.route('/potential-customers')
    @login_required
    def potential_customers():
        search = request.args.get('search', '')
        status_filter = request.args.get('status', '')
        city_filter = request.args.get('city', '')
        sector_filter = request.args.get('sector', '')
        product_filter = request.args.get('product', '')
        page = request.args.get('page', 1, type=int)

        query = PotentialCustomer.query
        if search:
            query = query.filter(db.or_(
                PotentialCustomer.company_name.ilike(f'%{search}%'),
                PotentialCustomer.phone.ilike(f'%{search}%')
            ))
        if status_filter:
            query = query.filter(PotentialCustomer.status == status_filter)
        if city_filter:
            query = query.filter(PotentialCustomer.city == city_filter)
        if sector_filter:
            query = query.filter(PotentialCustomer.sector == sector_filter)
        if product_filter:
            query = query.filter(PotentialCustomer.interested_products.ilike(f'%{product_filter}%'))

        pagination = query.order_by(PotentialCustomer.created_at.desc()).paginate(page=page, per_page=50, error_out=False)
        potentials = pagination.items

        cities = [c[0] for c in db.session.query(PotentialCustomer.city).filter(
            PotentialCustomer.city.isnot(None), PotentialCustomer.city != ''
        ).distinct().order_by(PotentialCustomer.city).all()]

        # Performans: eskiden 4 ayri SUM sorgusuyla hesaplanan today_used/
        # today_new/month/last_90_days artik combined_usage_stats() ile TEK
        # round-trip'te geliyor (bkz. denetim, /potential-customers 10->7 sorgu).
        places_config = places_search.get_config()
        usage = places_search.combined_usage_stats()
        month_remaining, day_remaining = places_search.quota_remaining()
        places_stats = {
            'status': places_search.get_status(places_config),
            'today_used': usage['today_used'],
            'today_limit': places_search.GUNLUK_SINIR,
            'today_new': usage['today_new'],
            'month': usage['month'],
            'last_90_days': usage['last_90_days'],
            'recent_logs': PlacesSearchLog.query.order_by(PlacesSearchLog.run_at.desc()).limit(5).all(),
            # 2026-10-08 (maliyet kilidi): ucretsiz kota gostergeleri +
            # formdaki on-kontrol icin.
            'aylik_sinir': places_search.AYLIK_UCRETSIZ_SINIR,
            'month_remaining': month_remaining,
            'day_remaining': day_remaining,
        }

        return render_template('potential_customers.html', potentials=potentials, pagination=pagination,
                                search=search, status_filter=status_filter, city_filter=city_filter,
                                sector_filter=sector_filter, product_filter=product_filter, cities=cities,
                                sectors=PotentialCustomer.SECTORS, products=PotentialCustomer.PRODUCTS,
                                statuses=PotentialCustomer.STATUSES, places_stats=places_stats,
                                all_cities=places_search.ALL_CITIES, search_sectors=places_search.SEARCH_SECTORS,
                                unlu_mamul_button_group=places_search.UNLU_MAMUL_BUTTON_GROUP)

    @app.route('/potential-customers/export/excel')
    @login_required
    def potential_customers_export_excel():
        from openpyxl.styles import Font, PatternFill, Alignment

        search = request.args.get('search', '')
        status_filter = request.args.get('status', '')
        city_filter = request.args.get('city', '')
        sector_filter = request.args.get('sector', '')
        product_filter = request.args.get('product', '')

        query = PotentialCustomer.query
        if search:
            query = query.filter(db.or_(
                PotentialCustomer.company_name.ilike(f'%{search}%'),
                PotentialCustomer.phone.ilike(f'%{search}%')
            ))
        if status_filter:
            query = query.filter(PotentialCustomer.status == status_filter)
        if city_filter:
            query = query.filter(PotentialCustomer.city == city_filter)
        if sector_filter:
            query = query.filter(PotentialCustomer.sector == sector_filter)
        if product_filter:
            query = query.filter(PotentialCustomer.interested_products.ilike(f'%{product_filter}%'))
        items = query.order_by(PotentialCustomer.created_at.desc()).all()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Potansiyel Müşteriler'
        headers = ['Firma Adı', 'Telefon', 'Adres', 'Şehir', 'Sektör', 'İlgilenilen Ürünler',
                   'Durum', 'Web Sitesi', 'Kaynak', 'Eklenme Tarihi']
        ws.append(headers)
        header_fill = PatternFill(start_color='1a252f', end_color='1a252f', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')

        for pc in items:
            website = ''
            if pc.notes and 'Website:' in pc.notes:
                website = pc.notes.split('Website:', 1)[1].strip()
                if website == '-':
                    website = ''
            ws.append([
                pc.company_name, pc.phone or '', pc.address or '', pc.city or '', pc.sector or '',
                ', '.join(pc.product_list), pc.status or '', website, pc.source or '',
                pc.created_at.strftime('%d.%m.%Y') if pc.created_at else ''
            ])

        for col_cells in ws.columns:
            length = max(len(str(c.value)) if c.value else 0 for c in col_cells)
            ws.column_dimensions[col_cells[0].column_letter].width = min(max(length + 2, 12), 50)

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True,
                          download_name=f'potansiyel_musteriler_{datetime.now().strftime("%Y%m%d")}.xlsx')

    @app.route('/potential-customers/search-now', methods=['POST'])
    @login_required
    def search_places_now():
        selected_cities = request.form.getlist('cities')
        selected_sectors = request.form.getlist('sectors')
        result = places_search.run_batch_search(selected_cities, selected_sectors, triggered_by='manuel')

        if result.get('skipped'):
            flash(result.get('reason', 'Arama yapılamadı.'), 'warning')
        else:
            msg = (f"Arama tamamlandı: {result['combos_run']} kombinasyon tarandı, "
                   f"{result['total_results']} sonuç bulundu, {result['total_new']} yeni firma eklendi "
                   f"({result['total_requests']} istek kullanıldı).")
            if result['combos_skipped']:
                msg += f" {result['combos_skipped']} kombinasyon günlük kota nedeniyle atlandı."
            if result['errors']:
                msg += f" {len(result['errors'])} kombinasyonda hata oluştu."
            flash(msg, 'warning' if result['errors'] or result['combos_skipped'] else 'success')
        return redirect(url_for('potential_customers'))

    @app.route('/potential-customers/add', methods=['GET', 'POST'])
    @login_required
    def add_potential_customer():
        if request.method == 'POST':
            pc = PotentialCustomer(
                company_name=request.form.get('company_name', '').strip(),
                phone=request.form.get('phone'),
                address=request.form.get('address'),
                city=request.form.get('city'),
                sector=request.form.get('sector'),
                interested_products=','.join(request.form.getlist('products')),
                source=request.form.get('source', 'Elle'),
                status=request.form.get('status', 'Aranacak'),
                notes=request.form.get('notes'),
            )
            db.session.add(pc)
            db.session.commit()
            flash('Potansiyel müşteri eklendi!', 'success')
            return redirect(url_for('potential_customers'))
        return render_template('add_potential_customer.html', potential=None,
                                sectors=PotentialCustomer.SECTORS, products=PotentialCustomer.PRODUCTS,
                                sources=PotentialCustomer.SOURCES, statuses=PotentialCustomer.STATUSES)

    @app.route('/potential-customers/<int:id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_potential_customer(id):
        pc = PotentialCustomer.query.get_or_404(id)
        if request.method == 'POST':
            pc.company_name = request.form.get('company_name', '').strip()
            pc.phone = request.form.get('phone')
            pc.address = request.form.get('address')
            pc.city = request.form.get('city')
            pc.sector = request.form.get('sector')
            pc.interested_products = ','.join(request.form.getlist('products'))
            pc.source = request.form.get('source', 'Elle')
            pc.status = request.form.get('status', 'Aranacak')
            pc.notes = request.form.get('notes')
            db.session.commit()
            flash('Potansiyel müşteri güncellendi!', 'success')
            return redirect(url_for('potential_customers'))
        return render_template('add_potential_customer.html', potential=pc,
                                sectors=PotentialCustomer.SECTORS, products=PotentialCustomer.PRODUCTS,
                                sources=PotentialCustomer.SOURCES, statuses=PotentialCustomer.STATUSES)

    @app.route('/potential-customers/<int:id>/delete', methods=['POST'])
    @login_required
    def delete_potential_customer(id):
        pc = PotentialCustomer.query.get_or_404(id)
        db.session.delete(pc)
        db.session.commit()
        flash('Potansiyel müşteri silindi!', 'success')
        return redirect(url_for('potential_customers'))

    @app.route('/potential-customers/<int:id>/convert', methods=['POST'])
    @login_required
    def convert_potential_customer(id):
        pc = PotentialCustomer.query.get_or_404(id)
        if pc.converted_customer_id:
            flash('Bu potansiyel müşteri zaten dönüştürülmüş.', 'warning')
            return redirect(url_for('potential_customers'))

        # Customer modelinde sehir/sektor/ilgilenilen urun/kaynak icin ayri
        # alan yok - onceden bu bilgiler donusturme sirasinda sessizce
        # kayboluyordu. Customer.notes'a ekleniyor, boylece en azindan
        # okunabilir sekilde korunuyorlar.
        extra_bits = []
        if pc.city:
            extra_bits.append(f'Şehir: {pc.city}')
        if pc.sector:
            extra_bits.append(f'Sektör: {pc.sector}')
        if pc.interested_products:
            extra_bits.append(f'İlgilendiği Ürünler: {pc.interested_products}')
        if pc.source:
            extra_bits.append(f'Kaynak: {pc.source}')
        extra_info = (' | '.join(extra_bits) + '\n') if extra_bits else ''
        customer = Customer(
            musteri_no=_next_musteri_no(),
            company_name=pc.company_name,
            phone=pc.phone,
            address=pc.address,
            notes=f'Potansiyel müşteriden dönüştürüldü. {extra_info}{pc.notes or ""}'.strip(),
            status='aktif',
            owner_user_id=current_user.id,
        )
        db.session.add(customer)
        db.session.flush()

        pc.converted_customer_id = customer.id
        pc.status = 'Müşteriye Dönüştürüldü'
        db.session.commit()
        flash(f'"{pc.company_name}" müşteriye dönüştürüldü!', 'success')
        return redirect(url_for('potential_customers'))
