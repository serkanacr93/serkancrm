"""Paket 53 (2026-12-17): teslim proformasi (PROFORMA FATURA).

- Teslim edilen kalemler sayilan adet x teklif fiyatiyla proformaya yazilir,
  uretimden KALEM KALEM duser ('kalani sonra gonderilecek' isaretli kalem acik kalir).
- Borc kurali (Serkan'in karari "Borc proforma tutari olsun"): faturasiz sipariste
  proforma varsa borc = proformalar; Customer.balance, Cari Hesap Ozeti duzeltmesi,
  cari ekstre ve Tahsilat Listesi (acik_kalem) AYNI sonucu verir. Proforma yoksa
  hesap birebir eskisi gibidir.
- PDF: on odeme / KALAN ODEME / son odeme tarihi + gecmis borc / toplam borc kutusu.
- Hatirlatma: kalan icin 'proforma' satiri; siparisin 'deal_odeme' satiri birlesir.

GERCEK VERITABANINA DOKUNMAZ: create_app() / DATABASE_URL KULLANILMAZ - her test
kendi BELLEK ICI SQLite uygulamasini kurar (SQLALCHEMY_DATABASE_URI='sqlite://').
Calistirma: pytest tests/test_paket53.py
"""
import io
import os
import sys
from datetime import date, timedelta

import pdfplumber
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app import models as M  # noqa: E402

BUGUN = date.today()


def _uygulama():
    """Bellek ici SQLite + register_routes (create_app'in DB/zamanlayici yan etkileri YOK)."""
    from flask import Flask
    from app import login_manager, csrf, limiter
    from app.routes import register_routes
    app = Flask('app', root_path=os.path.join(ROOT, 'app'))
    app.config.update(SECRET_KEY='test-paket53', SQLALCHEMY_DATABASE_URI='sqlite://',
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


def _veri(kdv=20, pb='TRY', kur=None, uretim_durum='uretimde', uretilen=(38500, 0)):
    """TEST musterisi + 2 kalemli siparis: 40.000 x 1,73 + 10.000 x 2,50 (TL)."""
    u = M.User(username='TEST_yonetici', email='test@example.com', full_name='TEST Yönetici', role='admin')
    u.set_password('test-sifre')
    db.session.add(u)
    db.session.flush()
    c = M.Customer(company_name='TEST Ambalaj Ltd', first_name='Test', last_name='Kişi', phone='05550000000',
                   owner_user_id=u.id)
    db.session.add(c)
    db.session.flush()
    d = M.Deal(title='TEST sipariş', customer_id=c.id, user_id=u.id, stage='kazanilan', vat_rate=kdv,
               para_birimi=pb, kullanilan_kur=kur, deal_date=BUGUN - timedelta(days=20))
    db.session.add(d)
    db.session.flush()
    fiyat1, fiyat2 = (1.73, 2.5) if pb == 'TRY' else (0.04, 0.05)
    di1 = M.DealItem(deal_id=d.id, description='TEST Kare dipli kese 20x30', quantity=40000, unit='adet',
                     unit_price=fiyat1, total_price=40000 * fiyat1)
    di2 = M.DealItem(deal_id=d.id, description='TEST Dipsiz kese 12x20', quantity=10000, unit='adet',
                     unit_price=fiyat2, total_price=10000 * fiyat2)
    db.session.add_all([di1, di2])
    db.session.flush()
    d.calculate_totals([di1, di2])
    p = M.Production(deal_id=d.id, status=uretim_durum, start_date=BUGUN - timedelta(days=15))
    db.session.add(p)
    db.session.flush()
    pi1 = M.ProductionItem(production_id=p.id, deal_item_id=di1.id, description=di1.description,
                           planned_quantity=40000, produced_quantity=uretilen[0], unit='adet')
    pi2 = M.ProductionItem(production_id=p.id, deal_item_id=di2.id, description=di2.description,
                           planned_quantity=10000, produced_quantity=uretilen[1], unit='adet')
    db.session.add_all([pi1, pi2])
    db.session.commit()
    return u, c, d, p, pi1, pi2


def _proforma(p, d, kalemler, tarih=None, kapat=True):
    """Route'un yaptigini dogrudan yapar (mantik testleri icin)."""
    from app.proforma import birim_fiyat_siparis_pb, deal_pb
    tarih = tarih or BUGUN
    s = M.Shipment(production_id=p.id, ship_date=tarih, actual_delivery_date=tarih, status='teslim_edildi',
                   faturasiz_cikis=True, proforma_tarihi=tarih, proforma_kdv_orani=float(d.vat_rate),
                   proforma_kur=d.kullanilan_kur if deal_pb(d) != 'TRY' else None)
    db.session.add(s)
    db.session.flush()
    for pi, miktar in kalemler:
        di = db.session.get(M.DealItem, pi.deal_item_id)
        f = birim_fiyat_siparis_pb(d, di)
        db.session.add(M.ShipmentItem(shipment_id=s.id, production_item_id=pi.id, description=pi.description,
                                      quantity=miktar, unit=pi.unit, unit_price=f, total_price=round(miktar * f, 2)))
        if kapat:
            pi.status = 'teslim_edildi'
    db.session.commit()
    return s


def _odeme(c, u, tutar, gun, deal=None):
    p = M.Payment(customer_id=c.id, user_id=u.id, amount=tutar, status='odendi', payment_date=gun,
                  deal_id=deal.id if deal is not None else None)
    db.session.add(p)
    db.session.commit()
    return p


def _pdf_metni(buf):
    with pdfplumber.open(io.BytesIO(buf.getvalue())) as pdf:
        return '\n'.join(page.extract_text() or '' for page in pdf.pages)


# ---------------------------------------------------------------- borc kurali

def test_proforma_yokken_eski_kural_aynen(app):
    from app.acik_kalem import hesapla
    from app.proforma import faturasiz_siparis_duzeltmesi
    u, c, d, p, pi1, pi2 = _veri(uretim_durum='uretimde')
    assert c.total_uninvoiced_won == 0  # uretimde siparis borc sayilmaz (eski kural)
    p.status = 'hazir'
    db.session.commit()
    assert c.total_uninvoiced_won == pytest.approx(d.deger_tl)  # 40000*1.73+10000*2.5 = 94.200 + KDV
    s = hesapla([c.id])[c.id]
    assert [k['tur'] for k in s['kalemler']] == ['siparis']
    assert s['toplam_borc'] == pytest.approx(c.balance)
    assert faturasiz_siparis_duzeltmesi() == ({}, {})


def test_proforma_borcu_her_yerde_ayni(app):
    from app.acik_kalem import hesapla
    from app.cari_ekstre import sistem_hareketleri
    from app.proforma import faturasiz_siparis_duzeltmesi, proforma_tutarlari
    u, c, d, p, pi1, pi2 = _veri()
    s = _proforma(p, d, [(pi1, 38000)])
    t = proforma_tutarlari(s, d)
    assert (t['ara'], t['kdv'], t['genel']) == (65740.0, 13148.0, 78888.0)
    # uretim hala 'uretimde' ama teslim edilen kadar borc var
    assert c.total_uninvoiced_won == pytest.approx(78888.0)
    assert c.balance == pytest.approx(78888.0)
    h = hesapla([c.id])[c.id]
    assert [(k['tur'], k['belge'], k['tutar']) for k in h['kalemler']] == [('proforma', f'PRF-{s.id:05d}', 78888.0)]
    assert h['toplam_borc'] == pytest.approx(c.balance)
    rows = [r for r in sistem_hareketleri(c) if r['borc']]
    assert [(r['belge'], r['borc']) for r in rows] == [(f'PRF-{s.id:05d}', 78888.0)]
    fark, en_eski = faturasiz_siparis_duzeltmesi()
    assert fark == {c.id: 78888.0} and en_eski == {c.id: BUGUN}


def test_fatura_kesilince_proforma_devreden_cikar(app):
    from app.acik_kalem import hesapla
    from app.proforma import proforma_verisi, teslim_engeli
    u, c, d, p, pi1, pi2 = _veri()
    s = _proforma(p, d, [(pi1, 38000)])
    inv = M.Invoice(customer_id=c.id, deal_id=d.id, type='fatura', vat_rate=20, date=BUGUN)
    db.session.add(inv)
    db.session.flush()
    db.session.add(M.InvoiceItem(invoice_id=inv.id, description='x', quantity=1, unit='adet', unit_price=1000,
                                 total_price=1000))
    db.session.flush()
    inv.calculate_totals()
    db.session.commit()
    assert c.total_uninvoiced_won == 0
    h = hesapla([c.id])[c.id]
    assert [k['tur'] for k in h['kalemler']] == ['fatura']
    v = proforma_verisi(s)
    assert v['faturali'] is True and v['kalan'] is None
    assert 'faturası kesilmiş' in teslim_engeli(p)


# ---------------------------------------------------------------- on odeme / kalan

def test_on_odeme_kalan_gecmis_ve_toplam(app):
    from app.proforma import proforma_verisi
    u, c, d, p, pi1, pi2 = _veri()
    eski = M.Invoice(customer_id=c.id, type='fatura', vat_rate=0, date=BUGUN - timedelta(days=60))
    db.session.add(eski)
    db.session.flush()
    db.session.add(M.InvoiceItem(invoice_id=eski.id, description='eski', quantity=1, unit='adet', unit_price=5000,
                                 total_price=5000))
    db.session.flush()
    eski.calculate_totals()
    db.session.commit()
    _odeme(c, u, 30000, BUGUN - timedelta(days=5), deal=d)  # pesinat (siparise bagli)
    s = _proforma(p, d, [(pi1, 38000)])
    v = proforma_verisi(s)
    assert (v['on_odeme'], v['sonradan_odenen'], v['kalan']) == (30000.0, 0.0, 48888.0)
    assert (v['gecmis_borc_tl'], v['toplam_borc_tl']) == (5000.0, 53888.0)
    assert v['toplam_borc_tl'] == pytest.approx(c.balance)
    # proformadan sonra siparise bagli odeme -> 'sonradan odenen'
    _odeme(c, u, 10000, BUGUN + timedelta(days=3), deal=d)
    v = proforma_verisi(s)
    assert (v['on_odeme'], v['sonradan_odenen'], v['kalan']) == (30000.0, 10000.0, 38888.0)
    assert v['toplam_borc_tl'] == pytest.approx(c.balance) == pytest.approx(43888.0)


def test_iki_proforma_siparis_odemesi_sirayla(app):
    from app.proforma import proforma_verisi, onizleme_on_odeme
    u, c, d, p, pi1, pi2 = _veri(uretilen=(40000, 10000))
    _odeme(c, u, 90000, BUGUN - timedelta(days=5), deal=d)
    s1 = _proforma(p, d, [(pi1, 40000)], tarih=BUGUN - timedelta(days=2))  # 69.200 + KDV = 83.040
    assert onizleme_on_odeme(d) == pytest.approx(90000 - 83040)
    s2 = _proforma(p, d, [(pi2, 10000)])  # 25.000 + KDV = 30.000
    v1, v2 = proforma_verisi(s1), proforma_verisi(s2)
    assert (v1['on_odeme'], v1['kalan']) == (83040.0, 0.0)
    assert (v2['on_odeme'], v2['kalan']) == (6960.0, 23040.0)
    assert v2['gecmis_borc_tl'] == 0.0 and v2['toplam_borc_tl'] == pytest.approx(c.balance)


def test_dovizli_proforma(app):
    from app.acik_kalem import hesapla
    from app.proforma import proforma_tutarlari, proforma_verisi
    u, c, d, p, pi1, pi2 = _veri(pb='EUR', kur=50.0)
    s = _proforma(p, d, [(pi1, 40000)])  # 1.600 EUR + KDV = 1.920 EUR
    t = proforma_tutarlari(s, d)
    assert (t['genel'], t['genel_tl'], t['pb']) == (1920.0, 96000.0, 'EUR')
    h = hesapla([c.id])[c.id]
    assert h['kalemler'][0]['tutar'] == 96000.0 and h['doviz_acik'] == {'EUR': 1920.0}
    _odeme(c, u, 500, BUGUN - timedelta(days=1), deal=d)  # 500 EUR (siparis kuruyla 25.000 TL)
    v = proforma_verisi(s)
    assert (v['on_odeme'], v['kalan'], v['kalan_tl']) == (500.0, 1420.0, 71000.0)


# ---------------------------------------------------------------- kalem kalem

def test_teslim_satirlari_ve_kalem_kalem_dusme(app):
    from app.proforma import teslim_satirlari, teslim_engeli
    u, c, d, p, pi1, pi2 = _veri()
    sat = {r['item'].id: r for r in teslim_satirlari(p)}
    assert (sat[pi1.id]['varsayilan'], sat[pi1.id]['secili']) == (38500.0, True)
    assert (sat[pi2.id]['varsayilan'], sat[pi2.id]['secili']) == (0.0, False)
    _proforma(p, d, [(pi1, 30000)], kapat=False)  # kalani sonra gonderilecek
    sat = {r['item'].id: r for r in teslim_satirlari(p)}
    assert (sat[pi1.id]['onceden'], sat[pi1.id]['varsayilan'], sat[pi1.id]['secilebilir']) == (30000.0, 8500.0, True)
    _proforma(p, d, [(pi1, 8500)])  # kalem kapandi
    sat = {r['item'].id: r for r in teslim_satirlari(p)}
    assert sat[pi1.id]['kapali'] and not sat[pi1.id]['secilebilir']
    assert pi1.is_produced  # kapanan kalem 'hazir' sayilir
    assert teslim_engeli(p) is None  # 2. kalem hala acik


def test_is_emri_kalem_durumu_sevk_edildi(app):
    from app.pdf_utils import is_emri_kalem_bilgisi, is_emri_kalemleri
    u, c, d, p, pi1, pi2 = _veri()
    _proforma(p, d, [(pi1, 38000)])
    kalemler = is_emri_kalemleri(p)
    b1 = is_emri_kalem_bilgisi(p, pi1, 1, len(kalemler))
    b2 = is_emri_kalem_bilgisi(p, pi2, 2, len(kalemler))
    assert (b1['durum'], b1['kalan']) == ('Sevk edildi', 0)
    assert b2['durum'] != 'Sevk edildi'


# ---------------------------------------------------------------- PDF

def _firma(sahsi=True):
    f = M.CompanySettings(id=1, company_name='TEST Lema Ambalaj', iban='TR990001000000000000000001',
                          banka_adi='TEST Bankası')
    if sahsi:
        f.sahsi_banka_adi, f.sahsi_iban, f.sahsi_alici = 'TEST ŞAHSİ BANKA', 'TR120006400000112345678901', 'TEST SAHIBI'
    db.session.add(f)
    db.session.commit()
    return f


def test_proforma_pdf_icerik(app):
    from app.pdf_utils import generate_proforma_pdf
    _firma()
    u, c, d, p, pi1, pi2 = _veri()
    _odeme(c, u, 30000, BUGUN - timedelta(days=5), deal=d)
    s = _proforma(p, d, [(pi1, 38000)])
    metin = _pdf_metni(generate_proforma_pdf(s))
    for parca in ['PROFORMA FATURA', f'PRF-{s.id:05d}', 'Sipariş: 40.000 adet', '38.000', '1,73 TL',
                  '65.740,00 TL', 'KDV %20', '78.888,00 TL', 'Ön ödeme', '-30.000,00 TL', 'KALAN ÖDEME',
                  '48.888,00 TL', 'Son ödeme tarihi', 'Geçmişten kalan borcunuz', 'Toplam borcunuz',
                  'fatura yerine geçmez', 'TR99 0001 0000 0000 0000 0000 01', 'Teslim Alan']:
        assert parca in metin, parca
    assert 'TR12 0006' not in metin  # KDV %20 -> sirket hesabi


def test_proforma_pdf_kdv_sifir_sahsi_hesap(app):
    from app.pdf_utils import generate_proforma_pdf
    _firma()
    u, c, d, p, pi1, pi2 = _veri(kdv=0)
    s = _proforma(p, d, [(pi1, 38000)])
    metin = _pdf_metni(generate_proforma_pdf(s))
    assert 'TR12 0006 4000 0011 2345 6789 01' in metin and 'TEST SAHIBI' in metin
    assert 'TR99 0001' not in metin


def test_kurumsal_belge_eski_cagri_degismedi(app):
    from app.pdf_utils import _kurumsal_belge_pdf
    _firma()
    u, c, d, p, pi1, pi2 = _veri()
    buf = _kurumsal_belge_pdf('FATURA / TAHSİLAT\nTAKİP BELGESİ', 'FTR-00001', BUGUN, '10:00', c, d,
                              [('KALEM', '1', False)], [{'aciklama': 'Kalem', 'miktar': 2, 'birim': 'adet',
                                                         'fiyat': 0.041, 'tutar': 0.08}], True,
                              toplamlar=(0.08, 20, 0.02, 0.1), imza=None)
    metin = _pdf_metni(buf)
    assert '0,04 TL' in metin and 'GENEL TOPLAM' in metin
    assert 'KALAN' not in metin and 'CARİ DURUMUNUZ' not in metin


# ---------------------------------------------------------------- ekran + hatirlatma (route)

def _giris(app):
    cl = app.test_client()
    r = cl.post('/login', data={'username': 'TEST_yonetici', 'password': 'test-sifre'})
    assert r.status_code == 302
    return cl


def test_teslim_formu_ve_kaydet_route(app):
    _firma()
    u, c, d, p, pi1, pi2 = _veri()
    rem = M.PaymentReminder(customer_id=c.id, source_type='deal_odeme', source_id=d.id, amount=1000, due_date=BUGUN)
    db.session.add(rem)
    db.session.commit()
    cl = _giris(app)
    r = cl.get(f'/production/{p.id}/teslim-proforma')
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and 'Teslim et ve proforma kes' in html and 'name="miktar_%d"' % pi1.id in html
    r = cl.post(f'/production/{p.id}/teslim-proforma', data={
        f'teslim_{pi1.id}': 'on', f'miktar_{pi1.id}': '38000', 'teslim_tarihi': BUGUN.strftime('%Y-%m-%d'),
        'notlar': 'TEST teslim', 'hatirlatma': 'on'})
    assert r.status_code == 302 and 'prf=' in r.headers['Location']
    s = M.Shipment.query.filter(M.Shipment.proforma_tarihi.isnot(None)).one()
    assert [(i.quantity, i.total_price) for i in s.items] == [(38000.0, 65740.0)]
    db.session.refresh(pi1)
    db.session.refresh(p)
    assert pi1.status == 'teslim_edildi' and p.status == 'uretimde'
    hat = M.PaymentReminder.query.filter_by(source_type='proforma', source_id=s.id).one()
    assert (hat.amount, hat.status) == (78888.0, 'bekliyor')
    db.session.refresh(rem)
    assert rem.status == 'birlesti'  # siparisin eski satiri proforma takibine birlesti
    # ayni form 30 sn icinde ikinci kez -> yeni proforma YOK
    cl.post(f'/production/{p.id}/teslim-proforma', data={f'teslim_{pi2.id}': 'on', f'miktar_{pi2.id}': '1'})
    assert M.Shipment.query.filter(M.Shipment.proforma_tarihi.isnot(None)).count() == 1
    # uretim detayi karti + PDF
    html = cl.get(f'/production/{p.id}?prf={s.id}').get_data(as_text=True)
    assert 'Teslim ve Proforma' in html and f'PRF-{s.id:05d}' in html
    r = cl.get(f'/proforma/{s.id}/pdf')
    assert r.status_code == 200 and r.mimetype == 'application/pdf'
    # siparise bagli odeme girilince senkron satiri azaltir, bitince kapatir
    _odeme(c, u, 70000, BUGUN, deal=d)
    app.odeme_senkron(customer_ids=[c.id])
    db.session.refresh(hat)
    assert (hat.amount, hat.status) == (8888.0, 'bekliyor')
    _odeme(c, u, 8888, BUGUN, deal=d)
    app.odeme_senkron(customer_ids=[c.id])
    db.session.refresh(hat)
    assert hat.status == 'odendi'


def test_son_kalem_teslimi_uretimi_kapatir_ve_secimsiz_kayit_yok(app):
    u, c, d, p, pi1, pi2 = _veri(uretilen=(40000, 10000))
    cl = _giris(app)
    r = cl.post(f'/production/{p.id}/teslim-proforma', data={f'miktar_{pi1.id}': '40000'})  # secim yok
    assert r.status_code == 200 and M.Shipment.query.count() == 0
    r = cl.post(f'/production/{p.id}/teslim-proforma', data={
        f'teslim_{pi1.id}': 'on', f'miktar_{pi1.id}': '40000', f'teslim_{pi2.id}': 'on', f'miktar_{pi2.id}': '9800'})
    assert r.status_code == 302
    db.session.refresh(p)
    assert p.status == 'sevkiyat' and all(i.status == 'teslim_edildi' for i in p.items)
    assert M.PaymentReminder.query.filter_by(source_type='proforma').count() == 0  # hatirlatma secilmedi


def test_tahsilat_listesi_ve_musteri_ekstre_proforma_satiri(app):
    # Not: /takip-modu SQLite'ta acilamiyor (mevcut _last_contact_subquery CAST(.. AS DATE)
    # PostgreSQL'e ozgu) - o ekran yerel PostgreSQL kontrolunde dogrulandi.
    u, c, d, p, pi1, pi2 = _veri()
    s = _proforma(p, d, [(pi1, 38000)], tarih=BUGUN - timedelta(days=10))
    cl = _giris(app)
    html = cl.get('/tahsilat-listesi').get_data(as_text=True)
    assert f'PRF-{s.id:05d}' in html and 'teslim proforması' in html
    for yol in ('/tahsilat-listesi/export/excel', '/tahsilat-listesi/export/pdf'):
        assert cl.get(yol).status_code == 200, yol


def test_hatirlatma_senkronu_fatura_ve_odeme_silinmesi(app):
    u, c, d, p, pi1, pi2 = _veri()
    s = _proforma(p, d, [(pi1, 38000)])
    r = M.PaymentReminder(customer_id=c.id, source_type='proforma', source_id=s.id, amount=78888.0, due_date=BUGUN)
    db.session.add(r)
    db.session.commit()
    odeme = _odeme(c, u, 78888.0, BUGUN, deal=d)
    app.odeme_senkron(customer_ids=[c.id])
    db.session.refresh(r)
    assert r.status == 'odendi'
    db.session.delete(odeme)  # odeme silindi -> borc geri geldi -> satir yeniden acilir
    db.session.commit()
    app.odeme_senkron()
    acik = M.PaymentReminder.query.filter_by(source_type='proforma', source_id=s.id, status='bekliyor').one()
    assert acik.amount == 78888.0
    inv = M.Invoice(customer_id=c.id, deal_id=d.id, type='fatura', vat_rate=20, date=BUGUN)  # fatura kesildi
    db.session.add(inv)
    db.session.commit()
    app.odeme_senkron(deal_ids=[d.id])
    db.session.refresh(acik)
    assert acik.status == 'birlesti'  # takip artik faturadan
