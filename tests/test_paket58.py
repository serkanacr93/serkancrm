"""Paket 58 (2026-12-25): Gunluk Uretim duzeni.

- Yeni kayit formunda siparis kalemleri TABLO halinde (siparis / uretilen / kalan);
  kalem secilince kagit cinsi siparisten dolar (Serkan'in karari: 'Esmer Kraft' ->
  Esmer Recycle, virjinse elle secilir; eslesmeyen bos kalir), koli basi varsayilan 15.
- Toplam Kg: koli alanlari her degistiginde yeniden hesaplanir (elle dokununca
  kilitlenip kalmasi duzeltildi).
- Kayit listesi ay ay (varsayilan bu ay, ?ay=YYYY-MM) + musteri aramasi (tum aylar,
  Turkce harf / buyuk-kucuk farki yok): uretim tarihi, ebat, kagit, siparis, sevk tarihi.
- Gun tablosunda yeni 'Urun / Siparis' sutunu.
- Aylik ozette 'Siparis bazinda' tablo + 'Ebata gore' dokum (uretilen /is-emirleri ile
  AYNI kural: is_emri_kalem_bilgisi).

GERCEK VERITABANINA DOKUNMAZ: create_app() / DATABASE_URL KULLANILMAZ - her test
kendi BELLEK ICI SQLite uygulamasini kurar (SQLALCHEMY_DATABASE_URI='sqlite://').
Calistirma: pytest tests/test_paket58.py
"""
import os
import sys
from contextlib import contextmanager
from datetime import date, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app import models as M  # noqa: E402

BUGUN = date.today()
AY_BASI = BUGUN.replace(day=1)
GECEN_AY = (AY_BASI - timedelta(days=1)).replace(day=1)
SABLON = os.path.join(ROOT, 'app', 'templates', 'gunluk_uretim.html')


def _uygulama():
    """Bellek ici SQLite + register_routes (create_app'in DB/zamanlayici yan etkileri YOK)."""
    from flask import Flask
    from app import login_manager, csrf, limiter
    from app.routes import register_routes
    app = Flask('app', root_path=os.path.join(ROOT, 'app'))
    app.config.update(SECRET_KEY='test-paket58', SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, WTF_CSRF_ENABLED=False,
                      RATELIMIT_ENABLED=False)
    assert app.config['SQLALCHEMY_DATABASE_URI'] == 'sqlite://'
    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    register_routes(app)
    # create_app'teki gorunum filtreleri (ayni fonksiyonlar)
    app.add_template_filter(lambda v, c='TRY': M.format_price_tr(v, c), 'para_goster')
    app.add_template_filter(M.format_price_precise, 'price_precise')
    app.add_template_filter(lambda v: M.metin_temiz(v) or '', 'temiz')
    app.add_template_filter(lambda v: M.uretim_metni_temiz(v) or '', 'uretim_temiz')
    app.add_template_filter(lambda v: M.uretim_metni_temiz(v, olcu=True) or '', 'olcu_temiz')
    app.add_template_filter(lambda dt, fmt='%d.%m %H:%M': dt.strftime(fmt) if dt else '', 'tr_saat')
    app.add_template_global(lambda filename: '/static/' + filename, 'asset_url')
    return app


@pytest.fixture()
def app():
    a = _uygulama()
    with a.app_context():
        assert db.engine.url.drivername == 'sqlite' and db.engine.url.database in (None, '')  # bellek ici
        db.create_all()
        yield a
        db.session.remove()
        db.drop_all()


@contextmanager
def _sablon_yakala(app):
    """Sayfanin sablona verdigi degerleri yakalar (flask template_rendered sinyali)."""
    from flask import template_rendered
    kayitlar = []

    def kaydet(sender, template, context, **extra):
        kayitlar.append((template.name, context))

    template_rendered.connect(kaydet, app)
    try:
        yield kayitlar
    finally:
        template_rendered.disconnect(kaydet, app)


def _kullanici():
    u = M.User(username='TEST_yonetici', email='test@example.com', full_name='TEST Yönetici', role='admin')
    u.set_password('test-sifre')
    db.session.add(u)
    db.session.commit()
    return u


def _veri():
    """TEST musterisi + siparis: 500 gr kese (Esmer Kraft, 1000 kg), 16x27 beyaz yagli
    kese (400 kg) ve bir ticaret kalemi (formda gosterilmez)."""
    u = _kullanici()
    c = M.Customer(company_name='TEST DOĞAN Kuruyemiş', first_name='Test', last_name='Kişi',
                   phone='05550000000', owner_user_id=u.id)
    db.session.add(c)
    db.session.flush()
    d = M.Deal(title='TEST sipariş', customer_id=c.id, user_id=u.id, stage='kazanilan', vat_rate=20,
               para_birimi='TRY', deal_date=BUGUN - timedelta(days=20))
    db.session.add(d)
    db.session.flush()
    di1 = M.DealItem(deal_id=d.id, description='TEST 500 gr kare dipli kese', quantity=1000, unit='kg',
                     unit_price=50, total_price=50000, kagit_cinsi='Esmer Kraft', kese_gramaj=500)
    di2 = M.DealItem(deal_id=d.id, description='TEST Beyaz yağlı kese', quantity=400, unit='kg',
                     unit_price=60, total_price=24000, kagit_cinsi='Beyaz Yağlı', en='16', boy='27')
    di3 = M.DealItem(deal_id=d.id, description='TEST Koli bandı', quantity=10, unit='adet',
                     unit_price=5, total_price=50, urun_tipi='ticaret')
    db.session.add_all([di1, di2, di3])
    db.session.flush()
    p = M.Production(deal_id=d.id, status='uretimde', start_date=BUGUN - timedelta(days=15))
    db.session.add(p)
    db.session.flush()
    pi1 = M.ProductionItem(production_id=p.id, deal_item_id=di1.id, description=di1.description,
                           planned_quantity=1000, produced_quantity=0, unit='kg')
    pi2 = M.ProductionItem(production_id=p.id, deal_item_id=di2.id, description=di2.description,
                           planned_quantity=400, produced_quantity=0, unit='kg')
    pi3 = M.ProductionItem(production_id=p.id, deal_item_id=di3.id, description=di3.description,
                           planned_quantity=10, produced_quantity=0, unit='adet', urun_tipi='ticaret')
    db.session.add_all([pi1, pi2, pi3])
    db.session.commit()
    return u, c, d, p, pi1, pi2


def _cikti(tarih, musteri, kg, p=None, pi=None, c=None, kagit=None):
    o = M.DailyProductionOutput(tarih=tarih, musteri_adi=musteri, customer_id=c.id if c else None,
                                production_id=p.id if p else None, production_item_id=pi.id if pi else None,
                                koli_basi_kg=15, koli_adedi=kg / 15, toplam_kg=kg, kagit_cinsi=kagit)
    db.session.add(o)
    db.session.commit()
    return o


def _giris(app):
    cl = app.test_client()
    r = cl.post('/login', data={'username': 'TEST_yonetici', 'password': 'test-sifre'})
    assert r.status_code == 302
    return cl


# ---------------------------------------------------------------- kagit onerisi

def test_kagit_tahmin_serkanin_karari():
    K = M.DailyProductionOutput.kagit_tahmin
    assert K('Esmer Kraft') == 'Esmer Recycle'          # karar: esmer kraft -> recycle
    assert K('ESMER KRAFT 90 gr') == 'Esmer Recycle'
    assert K('Esmer Recycle') == 'Esmer Recycle'
    assert K('Esmer Virjin') == 'Esmer Virjin'
    assert K('esmer virgin kraft') == 'Esmer Virjin'
    assert K('BEYAZ VİRJİN') == 'Beyaz Virjin'
    assert K('Beyaz Kraft') == 'Beyaz Kraft'
    assert K('KUŞE') == 'Kuşe'
    assert K('BEYAZ YAĞLI') is None                      # eslesmeyen -> bos, elle secilir
    assert K('', None) is None
    assert K(None, 'TEST esmer kese 500 gr') == 'Esmer Recycle'   # kagit yoksa urun adi
    assert all(K(x) in M.DailyProductionOutput.KAGIT_CINSLERI
               for x in ('Esmer Kraft', 'Esmer Virjin', 'Beyaz Kraft', 'Beyaz Virjin', 'Kuşe'))


# ---------------------------------------------------------------- form API

def test_api_kalem_satirlari_siparis_uretilen_kalan(app):
    u, c, d, p, pi1, pi2 = _veri()
    _cikti(AY_BASI, c.company_name, 300, p=p, pi=pi1, c=c)
    cl = _giris(app)
    data = cl.get(f'/api/customers/{c.id}/active-productions').get_json()
    assert len(data) == 1 and data[0]['id'] == p.id
    items = data[0]['items']
    assert [it['id'] for it in items] == [pi1.id, pi2.id]          # ticaret kalemi yok
    k1, k2 = items
    assert k1['label'] == f'IE-{p.id:05d}-1 · {pi1.description}'   # eski etiket aynen
    assert k1['ebat'] == '500 gr' and k1['kagit_secim'] == 'Esmer Recycle' and k1['birim'] == 'kg'
    assert (k1['planlanan'], k1['uretilen'], k1['kalan']) == (1000, 300, 700)
    assert k2['kagit_secim'] == '' and '16' in k2['ebat'] and '27' in k2['ebat']
    assert (k2['planlanan'], k2['uretilen'], k2['kalan']) == (400, 0, 400)


def test_ekle_yaniti_kalem_ve_siparis(app):
    u, c, d, p, pi1, pi2 = _veri()
    cl = _giris(app)
    r = cl.post('/gunluk-uretim/add', data={
        'tarih': AY_BASI.isoformat(), 'production_id': str(p.id), 'production_item_id': str(pi1.id),
        'customer_id': str(c.id), 'musteri_adi': c.company_name, 'koli_basi_kg': '15', 'koli_adedi': '10',
        'toplam_kg': '150', 'kagit_cinsi': 'Esmer Recycle', 'aciklama': ''})
    assert r.status_code == 201
    j = r.get_json()
    assert j['kalem'] == pi1.description and j['siparis'] == d.display_no and j['toplam_kg'] == 150
    r = cl.post('/gunluk-uretim/add', data={
        'tarih': AY_BASI.isoformat(), 'production_id': '', 'production_item_id': '', 'customer_id': '',
        'musteri_adi': 'TEST Stok', 'koli_basi_kg': '15', 'koli_adedi': '2', 'toplam_kg': '', 'kagit_cinsi': ''})
    assert r.status_code == 201
    j = r.get_json()
    assert j['kalem'] == '' and j['siparis'] == '' and j['toplam_kg'] == 30


# ---------------------------------------------------------------- liste: ay ay + arama

def test_liste_sadece_secili_ay(app):
    _kullanici()
    _cikti(AY_BASI, 'TEST Bu Ay Firma', 150)
    _cikti(GECEN_AY, 'TEST Geçen Ay Firma', 90)
    cl = _giris(app)
    with _sablon_yakala(app) as k:
        r = cl.get('/gunluk-uretim')
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    ctx = k[-1][1]
    assert [g['tarih'] for g in ctx['day_groups']] == [AY_BASI]
    assert ctx['arama_satirlari'] is None and ctx['ay'] == AY_BASI.strftime('%Y-%m')
    assert f'data-tarih="{AY_BASI.isoformat()}"' in html and f'data-tarih="{GECEN_AY.isoformat()}"' not in html
    assert f'data-ay="{AY_BASI.strftime("%Y-%m")}"' in html
    with _sablon_yakala(app) as k:
        r = cl.get('/gunluk-uretim?ay=' + GECEN_AY.strftime('%Y-%m'))
    ctx = k[-1][1]
    assert r.status_code == 200 and [g['tarih'] for g in ctx['day_groups']] == [GECEN_AY]
    assert ctx['monthly']['ay_toplam'] == 90
    # anlamsiz ay degeri sayfayi dusurmez
    for kotu in ('abc', '5-1', '2026-13', '0-1'):
        assert cl.get('/gunluk-uretim?ay=' + kotu).status_code == 200, kotu


def test_musteri_aramasi_tum_aylar_turkce_harf(app):
    u, c, d, p, pi1, pi2 = _veri()
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 300, p=p, pi=pi1, c=c, kagit='Esmer Recycle')
    _cikti(GECEN_AY, 'doğan kuruyemiş (eski kayıt)', 45)
    _cikti(GECEN_AY + timedelta(days=1), 'TEST DOĞAN Kuruyemiş', 30, p=p, c=c)   # siparise bagli, kalem secilmemis
    _cikti(AY_BASI, 'TEST Başka Firma', 60)
    db.session.add(M.Shipment(production_id=p.id, ship_date=AY_BASI, status='sevk_edildi'))
    db.session.commit()
    cl = _giris(app)
    for q in ('dogan', 'DOĞAN', 'Doğan'):
        with _sablon_yakala(app) as k:
            r = cl.get('/gunluk-uretim', query_string={'musteri': q})
        assert r.status_code == 200
        ctx = k[-1][1]
        s = ctx['arama_satirlari']
        assert [x['musteri'] for x in s] == ['TEST DOĞAN Kuruyemiş', 'TEST DOĞAN Kuruyemiş',
                                             'doğan kuruyemiş (eski kayıt)'], q
        assert ctx['day_groups'] == []
    ilk, kalemsiz, eski = s
    assert kalemsiz['urun'] == 'Kalem seçilmemiş' and kalemsiz['siparis'] == d.display_no and kalemsiz['ebat'] == ''
    assert ilk['tarih'] == AY_BASI and ilk['ebat'] == '500 gr' and ilk['kagit'] == 'Esmer Recycle'
    assert ilk['siparis'] == d.display_no and ilk['sevk_tarihi'] == AY_BASI and ilk['toplam_kg'] == 300
    assert eski['tarih'] == GECEN_AY and eski['siparis'] == '' and eski['ebat'] == '' and eski['sevk_tarihi'] is None
    html = r.get_data(as_text=True)
    assert 'id="aramaSonuc"' in html and 'data-arama="1"' in html
    assert f'data-tarih="{AY_BASI.isoformat()}"' not in html             # arama acikken gun gruplari basilmaz
    assert 'Başka Firma' not in html.split('id="aramaSonuc"')[1].split('id="dayGroupsContainer"')[0]
    # tek harf: arama yapilmaz, normal ay listesi
    with _sablon_yakala(app) as k:
        cl.get('/gunluk-uretim?musteri=d')
    assert k[-1][1]['arama_satirlari'] is None


# ---------------------------------------------------------------- aylik ozet

def test_aylik_ozet_siparis_bazinda_ve_ebat(app):
    u, c, d, p, pi1, pi2 = _veri()
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 300, p=p, pi=pi1, c=c)
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 100, p=p, pi=pi2, c=c)
    _cikti(GECEN_AY, 'TEST DOĞAN Kuruyemiş', 200, p=p, pi=pi1, c=c)    # gecen ay: uretilene sayilir, ay dokumune degil
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 30, p=p, c=c)              # kalem secilmemis (2 uretim kalemi var)
    _cikti(AY_BASI, 'TEST Stok', 50)                                    # siparise bagli degil
    cl = _giris(app)
    with _sablon_yakala(app) as k:
        r = cl.get('/gunluk-uretim')
    assert r.status_code == 200
    m = k[-1][1]['monthly']
    oz = {(x['siparis_no'], x['urun']): x for x in m['siparis_ozet']}
    s1 = oz[(d.display_no, pi1.description)]
    assert s1['ebat'] == '500 gr' and s1['kagit'] and s1['birim'] == 'kg'
    assert (s1['siparis'], s1['uretilen'], s1['kalan']) == (1000, 500, 500)     # 300 + 200 (tum zamanlar)
    assert s1['siparis_tarihi'] == BUGUN - timedelta(days=15) and s1['musteri'].startswith('TEST DOĞAN')
    s2 = oz[(d.display_no, pi2.description)]
    assert (s2['siparis'], s2['uretilen'], s2['kalan']) == (400, 100, 300) and '16' in s2['ebat']
    s3 = oz[(d.display_no, 'Kalem seçilmemiş')]
    assert s3['siparis'] is None and s3['uretilen'] == 30 and s3['kalan'] is None
    s4 = oz[('', '')]
    assert s4['musteri'] == 'TEST Stok' and s4['uretilen'] == 50 and s4['bagli'] is False
    assert m['siparis_ozet'] == [s1, s2, s3, s4]          # kalem sirasi, 'Kalem secilmemis' siparisin altinda, bagsiz en sonda
    ebat = {e['ebat']: e['kg'] for e in m['ebat_dokum']}
    assert ebat['500 gr'] == 300 and ebat['Belirtilmemiş'] == 80        # 30 kalemsiz + 50 bagsiz
    assert [e['ebat'] for e in m['ebat_dokum']][-1] == 'Belirtilmemiş'
    assert sum(ebat.values()) == pytest.approx(m['ay_toplam']) == 480
    html = r.get_data(as_text=True)
    assert 'id="siparisOzetTablo"' in html and 'Ebata göre üretim (kg)' in html
    assert 'Kalem seçilmemiş' in html and 'Siparişe bağlı değil' in html
    # eski ozet degerleri bozulmadi
    assert m['ay_toplam'] == 480 and m['kayit_sayisi'] == 4


def test_gun_tablosu_urun_siparis_sutunu(app):
    u, c, d, p, pi1, pi2 = _veri()
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 300, p=p, pi=pi1, c=c)
    _cikti(AY_BASI, 'TEST DOĞAN Kuruyemiş', 30, p=p, c=c)
    cl = _giris(app)
    html = cl.get('/gunluk-uretim').get_data(as_text=True)
    gun = html.split('id="dayGroupsContainer"')[1]
    assert '<th>Ürün / Sipariş</th>' in gun and pi1.description in gun and d.display_no in gun
    assert 'Kalem seçilmemiş' in gun
    assert 'colspan="4" class="text-end"><strong>GÜNÜN TOPLAM KİLOSU:' in gun


# ---------------------------------------------------------------- sablon (JS) parcalari

def test_sablon_form_parcalari():
    html = open(SABLON, encoding='utf-8').read()
    for parca in (
        'id="kalemTablo"', 'function kalemTabloCiz', 'function kalemSec', "it.kagit_secim || ''",
        'Kalem ayrımı yok (genel)', "if (!koliBasi.value) koliBasi.value = 15;",
        'id="entry_koli_basi_kg" value="15"', "getElementById('entry_koli_basi_kg').value = '15';",
        'function koliDegisti', "addEventListener('input', koliDegisti)",
        'Hangi ürün üretildi? Kalem tablosundan seçin',
        'function urunSiparisHucre', "<th>Ürün / Sipariş</th><th>Koli Başı Kg</th>",
        '<td colspan="4" class="text-end"><strong>GÜNÜN TOPLAM KİLOSU:</strong></td>',
        'kayitAy !== gosterilenAy', 'id="entryOkBox"', 'name="musteri"', 'id="siparisOzetTablo"',
    ):
        assert parca in html, parca
    assert 'colspan="3" class="text-end"' not in html            # eski sutun sayisi kalmadi
    # koli alanlari degisince manuel bayragi sifirlanir, sonra hesaplanir
    koli = html.split('function koliDegisti')[1].split('}')[0]
    assert 'toplamManuelDegistirildi = false' in koli and 'otomatikToplamHesapla()' in koli
    # sayfa JS'i scripts blogunda
    assert html.index('{% block scripts %}') < html.index('function kalemSec')
    # sira: form -> Kayitlar -> Aylik ozet (onaylanan taslak)
    assert html.index('Yeni Kayıt Ekle') < html.index('<strong>Kayıtlar</strong>') < html.index('<strong>Aylık özet</strong>')
    assert html.index('<strong>Sipariş bazında</strong>') < html.index('Ebata göre üretim (kg)') \
        < html.index('Kağıt cinsine göre üretim (kg)')
