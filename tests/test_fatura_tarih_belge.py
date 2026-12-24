"""2026-12-24: Fatura Tarihi + Bizim Hesap Belge No + Bagli Teklif + 4 ondalik
birim fiyat / KDV %0 + odeme "Yine de Ekle"de fatura baglantisi.

GERCEK VERITABANINA DOKUNMAZ: create_app() / DATABASE_URL KULLANILMAZ - her test
kendi BELLEK ICI SQLite uygulamasini kurar (SQLALCHEMY_DATABASE_URI='sqlite://').
Calistirma: pytest tests/test_fatura_tarih_belge.py
"""
import os
import re
import sys
from datetime import date, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app import models as M  # noqa: E402


def _uygulama():
    from flask import Flask
    from app import login_manager, csrf as csrf_ext, limiter
    from app.routes import register_routes
    app = Flask('app', root_path=os.path.join(ROOT, 'app'))
    app.config.update(SECRET_KEY='test-fatura-tarih', SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, WTF_CSRF_ENABLED=False,
                      RATELIMIT_ENABLED=False)
    db.init_app(app)
    login_manager.init_app(app)
    csrf_ext.init_app(app)
    limiter.init_app(app)
    register_routes(app)
    app.add_template_filter(lambda v, c='TRY': M.format_price_tr(v, c), 'para_goster')
    app.add_template_filter(M.format_price_precise, 'price_precise')
    app.add_template_filter(lambda v: M.metin_temiz(v) or '', 'temiz')
    app.add_template_filter(lambda v: M.uretim_metni_temiz(v) or '', 'uretim_temiz')
    app.add_template_filter(lambda v: M.uretim_metni_temiz(v, olcu=True) or '', 'olcu_temiz')
    app.add_template_filter(lambda dt, fmt='%d.%m %H:%M': dt.strftime(fmt) if dt else '', 'tr_saat')
    app.add_template_global(lambda filename: '/static/' + filename, 'asset_url')
    return app


def _deal(c, u, no, deger, uretim='hazir'):
    d = M.Deal(deal_no=no, title=f'TEST teklif {no}', subtotal=deger / 1.2, vat_rate=20, vat_amount=deger - deger / 1.2,
               value=deger, stage='kazanilan', customer_id=c.id, user_id=u.id, deal_date=date.today() - timedelta(days=10))
    db.session.add(d)
    db.session.flush()
    db.session.add(M.DealItem(description='TEST kalem', quantity=100, unit='adet', unit_price=deger / 120,
                              total_price=deger / 1.2, deal_id=d.id))
    if uretim:
        db.session.add(M.Production(deal_id=d.id, status=uretim, start_date=date.today() - timedelta(days=5)))
    db.session.flush()
    return d


@pytest.fixture()
def app():
    a = _uygulama()
    with a.app_context():
        assert db.engine.url.drivername == 'sqlite' and db.engine.url.database in (None, '')  # bellek ici
        db.create_all()
        u = M.User(username='TEST_yonetici', email='test@example.com', full_name='TEST Yönetici', role='admin')
        u.set_password('test-sifre')
        db.session.add(u)
        db.session.flush()
        c = M.Customer(company_name='TEST FATURA MÜŞTERİ', phone='05320000000', owner_user_id=u.id)
        c2 = M.Customer(company_name='TEST BAŞKA MÜŞTERİ', phone='05320000001', owner_user_id=u.id)
        db.session.add_all([c, c2])
        db.session.flush()
        d1 = _deal(c, u, 901, 12000.0)              # Hazir -> Faturalanmamis Kazanilan'da sayilir
        d2 = _deal(c2, u, 902, 3000.0)              # baska musterinin teklifi
        db.session.commit()
        a.ids = {'u': u.id, 'c': c.id, 'c2': c2.id, 'd1': d1.id, 'd2': d2.id}
        yield a
        db.session.remove()
        db.drop_all()


def _giris(app):
    cl = app.test_client()
    r = cl.post('/login', data={'username': 'TEST_yonetici', 'password': 'test-sifre'})
    assert r.status_code == 302
    return cl


def _manuel(cl, app, **ek):
    data = {'customer_id': str(app.ids['c']), 'vat_rate': '20', 'notes': '',
            'desc_0': 'TEST ürün', 'qty_0': '12', 'unit_0': 'adet', 'price_0': '100'}
    data.update({k: str(v) for k, v in ek.items()})
    return cl.post('/invoices/add', data=data, follow_redirects=True)


def _eskit():
    """30 sn cift-tiklama korumasina takilmamak icin mevcut faturalari 1 dk geriye al."""
    for f in M.Invoice.query.all():
        f.created_at = datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()


def _tr_bugun():
    return (datetime.utcnow() + timedelta(hours=3)).date()


# ---------------- 1) Fatura Tarihi ----------------

def test_manuel_fatura_gecmis_tarih_kaydedilir_ve_ekstre_kullanir(app):
    cl = _giris(app)
    gecmis = _tr_bugun() - timedelta(days=40)
    r = _manuel(cl, app, fatura_tarihi=gecmis.isoformat())
    assert r.status_code == 200
    inv = M.Invoice.query.one()
    assert inv.date == gecmis
    assert gecmis.strftime('%d.%m.%Y') in r.get_data(as_text=True)
    # cari ekstre ve acik kalem (vade / borc yasi) faturanin tarihini kullanir
    from app.cari_ekstre import sistem_hareketleri
    from app.acik_kalem import musteri_acik_kalemleri
    c = M.Customer.query.get(app.ids['c'])
    assert [x['tarih'] for x in sistem_hareketleri(c) if x['belge'] == inv.display_no] == [gecmis]
    k = [x for x in musteri_acik_kalemleri(c, bugun=_tr_bugun())['kalemler'] if x.get('tur') == 'fatura' and x.get('belge_id') == inv.id]
    assert len(k) == 1 and k[0]['tarih'] == gecmis
    assert k[0]['gecikme'] == 40   # borc yasi fatura tarihinden (pesin vade)


def test_manuel_fatura_ileri_tarih_reddedilir(app):
    cl = _giris(app)
    r = _manuel(cl, app, fatura_tarihi=(_tr_bugun() + timedelta(days=1)).isoformat())
    assert 'bugünden ileri olamaz' in r.get_data(as_text=True)
    assert M.Invoice.query.count() == 0


def test_manuel_fatura_tarih_bos_ise_bugun(app):
    cl = _giris(app)
    _manuel(cl, app)
    assert M.Invoice.query.one().date == _tr_bugun()


def test_form_tarih_alani_varsayilan_bugun_ve_max_bugun(app):
    cl = _giris(app)
    h = cl.get('/invoices/add').get_data(as_text=True)
    b = _tr_bugun().isoformat()
    assert re.search(r'id="fatura_tarihi" name="fatura_tarihi" value="%s" max="%s"' % (b, b), h)
    assert 'id="bizimhesap_belge_no"' in h


def test_duzenlemede_tarih_ve_belge_no_degisir_ileri_tarih_reddedilir(app):
    cl = _giris(app)
    _manuel(cl, app)
    inv = M.Invoice.query.one()
    h = cl.get(f'/invoices/{inv.id}/edit').get_data(as_text=True)
    assert 'id="fatura_tarihi"' in h and 'id="bizimhesap_belge_no"' in h
    yeni = _tr_bugun() - timedelta(days=7)
    data = {'desc_0': 'TEST ürün', 'qty_0': '12', 'unit_0': 'adet', 'price_0': '100', 'vat_rate': '20',
            'fatura_tarihi': yeni.isoformat(), 'bizimhesap_belge_no': '  GIB2026 000123 '}
    cl.post(f'/invoices/{inv.id}/edit', data=data, follow_redirects=True)
    db.session.expire_all()
    inv = M.Invoice.query.get(inv.id)
    assert inv.date == yeni and inv.bizimhesap_belge_no == 'GIB2026 000123'
    data['fatura_tarihi'] = (_tr_bugun() + timedelta(days=3)).isoformat()
    r = cl.post(f'/invoices/{inv.id}/edit', data=data, follow_redirects=True)
    assert 'bugünden ileri olamaz' in r.get_data(as_text=True)
    db.session.expire_all()
    assert M.Invoice.query.get(inv.id).date == yeni


def test_tekliften_faturada_tarih_ve_belge_no_irsaliyede_belge_no_yok(app):
    cl = _giris(app)
    d1 = M.Deal.query.get(app.ids['d1'])
    di = d1.items[0]
    gecmis = _tr_bugun() - timedelta(days=3)
    base = {'desc_0': di.description, 'qty_0': '10', 'unit_0': 'adet', 'price_0': str(di.unit_price),
            'deal_item_id_0': str(di.id), 'notes': '', 'fatura_tarihi': gecmis.isoformat(), 'bizimhesap_belge_no': 'BH-77'}
    h = cl.get(f'/deals/{d1.id}/create-invoice').get_data(as_text=True)
    assert 'id="fatura_tarihi"' in h and 'id="bizimhesap_belge_no"' in h
    cl.post(f'/deals/{d1.id}/create-invoice', data=dict(base, type='irsaliye'), follow_redirects=True)
    irs = M.Invoice.query.filter_by(type='irsaliye').one()
    assert irs.date == gecmis and irs.bizimhesap_belge_no is None
    cl.post(f'/deals/{d1.id}/create-invoice', data=dict(base, type='fatura'), follow_redirects=True)
    fat = M.Invoice.query.filter_by(type='fatura').one()
    assert fat.date == gecmis and fat.bizimhesap_belge_no == 'BH-77'
    r = cl.post(f'/deals/{d1.id}/create-invoice',
                data=dict(base, type='fatura', fatura_tarihi=(_tr_bugun() + timedelta(days=1)).isoformat()),
                follow_redirects=True)
    assert 'bugünden ileri olamaz' in r.get_data(as_text=True)
    assert M.Invoice.query.filter_by(type='fatura').count() == 1


# ---------------- 2) Bizim Hesap Belge No ----------------

def test_belge_no_mukerrer_uyarir_ama_engellemez_bos_sayilmaz(app):
    cl = _giris(app)
    r1 = _manuel(cl, app, bizimhesap_belge_no='ABC2026000000123')
    assert 'başka faturada da kayıtlı' not in r1.get_data(as_text=True)
    _eskit()
    r2 = _manuel(cl, app, bizimhesap_belge_no='  abc2026000000123 ', desc_0='TEST ikinci')
    h2 = r2.get_data(as_text=True)
    assert M.Invoice.query.count() == 2                      # engellenmedi
    assert 'başka faturada da kayıtlı' in h2                  # uyari (flash + detay)
    ilk = M.Invoice.query.order_by(M.Invoice.id).first()
    assert ilk.display_no in h2
    # bos birakilanlar mukerrer sayilmaz
    _eskit()
    r3 = _manuel(cl, app, bizimhesap_belge_no='', desc_0='TEST ucuncu')
    _eskit()
    r4 = _manuel(cl, app, bizimhesap_belge_no='   ', desc_0='TEST dorduncu')
    assert 'başka faturada da kayıtlı' not in r3.get_data(as_text=True)
    assert 'başka faturada da kayıtlı' not in r4.get_data(as_text=True)
    bos = M.Invoice.query.filter(M.Invoice.bizimhesap_belge_no.is_(None)).count()
    assert bos == 2
    j = cl.get('/api/invoices/belge-no-kontrol?no=').get_json()
    assert j['mukerrer'] == []


def test_belge_no_kontrol_api_irsaliye_haric_ve_haric_id(app):
    cl = _giris(app)
    _manuel(cl, app, bizimhesap_belge_no='X-1')
    inv = M.Invoice.query.one()
    db.session.add(M.Invoice(invoice_no=99, type='irsaliye', customer_id=app.ids['c'], user_id=app.ids['u'],
                             date=date.today(), bizimhesap_belge_no='X-2'))
    db.session.commit()
    assert [m['id'] for m in cl.get('/api/invoices/belge-no-kontrol?no=x-1').get_json()['mukerrer']] == [inv.id]
    assert cl.get(f'/api/invoices/belge-no-kontrol?no=X-1&haric={inv.id}').get_json()['mukerrer'] == []
    assert cl.get('/api/invoices/belge-no-kontrol?no=X-2').get_json()['mukerrer'] == []   # irsaliye sayilmaz


# ---------------- 4) Bagli Teklif ----------------

def test_bagli_teklif_faturalanmamis_kazanilani_dusurur_cift_borc_yok(app):
    from app.routes import calculate_customer_balance
    cl = _giris(app)
    c = M.Customer.query.get(app.ids['c'])
    assert c.total_uninvoiced_won == pytest.approx(12000.0)
    j = cl.get(f"/api/customers/{app.ids['c']}/faturasiz-teklifler").get_json()
    assert [t['id'] for t in j['teklifler']] == [app.ids['d1']] and j['teklifler'][0]['cari_borc'] == pytest.approx(12000.0)

    # BAGLAMADAN manuel fatura: bugunku davranis - ayni is iki kez borc (12.000 + 12.000)
    _manuel(cl, app, desc_0='TEST bağsız', qty_0='1', price_0='10000')
    db.session.expire_all()
    b = calculate_customer_balance(M.Customer.query.get(app.ids['c']))
    assert b['invoiced'] == pytest.approx(12000.0) and b['uninvoiced_won'] == pytest.approx(12000.0)
    assert b['balance'] == pytest.approx(24000.0)
    M.InvoiceItem.query.delete()
    M.Invoice.query.delete()
    db.session.commit()

    # BAGLAYARAK: Faturalanmamis Kazanilan duser, borc tek kez
    r = _manuel(cl, app, desc_0='TEST bağlı', qty_0='1', price_0='10000', bagli_deal_id=app.ids['d1'])
    assert 'Faturalanmamış Kazanılan' in r.get_data(as_text=True)
    inv = M.Invoice.query.one()
    assert inv.deal_id == app.ids['d1']
    db.session.expire_all()
    b = calculate_customer_balance(M.Customer.query.get(app.ids['c']))
    assert b['uninvoiced_won'] == pytest.approx(0.0)
    assert b['balance'] == pytest.approx(12000.0)
    # artik secenek listesinde yok
    assert cl.get(f"/api/customers/{app.ids['c']}/faturasiz-teklifler").get_json()['teklifler'] == []


def test_bagli_teklif_baska_musterinin_teklifi_reddedilir(app):
    cl = _giris(app)
    r = _manuel(cl, app, bagli_deal_id=app.ids['d2'])
    assert 'fatura oluşturulmadı' in r.get_data(as_text=True)
    assert M.Invoice.query.count() == 0


def test_cari_hesap_ozeti_toplu_hesap_da_duser(app):
    """Cari Hesap Ozeti'nin toplu (GROUP BY) yolu da ayni Invoice.deal_id kuralina bakar."""
    cl = _giris(app)
    _manuel(cl, app, desc_0='TEST bağlı', qty_0='1', price_0='10000', bagli_deal_id=app.ids['d1'])
    h = cl.get('/cari-hesap-ozeti').get_data(as_text=True)
    satir = h[h.find('TEST FATURA MÜŞTERİ'):][:3000]
    assert '24.000' not in satir and '24000' not in satir


# ---------------- 5) 4 ondalik birim fiyat + KDV %0 ----------------

def test_dort_ondalik_birim_fiyat_ve_kdv_sifir(app):
    cl = _giris(app)
    r = _manuel(cl, app, vat_rate='0', desc_0='TEST poşet', qty_0='1200', price_0='4.1667',
                desc_1='TEST etiket', qty_1='1000', unit_1='adet', price_1='0.039')
    h = r.get_data(as_text=True)
    inv = M.Invoice.query.one()
    fiyatlar = sorted(it.unit_price for it in inv.items)
    assert fiyatlar == [0.039, 4.1667]
    assert inv.vat_rate == 0 and inv.vat_amount == 0
    assert inv.subtotal == pytest.approx(1200 * 4.1667 + 1000 * 0.039)
    assert inv.total == pytest.approx(inv.subtotal)
    assert '4,1667 ₺' in h and '0,039 ₺' in h           # eskiden 4,17 / 0,04 gorunuyordu
    assert 'KDV %0' in h
    from app.pdf_utils import generate_invoice_pdf, _birim_fiyat_tr
    assert _birim_fiyat_tr(4.1667) == '4,1667' and _birim_fiyat_tr(0.039) == '0,039' and _birim_fiyat_tr(5) == '5,00'
    pdf = generate_invoice_pdf(inv)
    assert pdf.getvalue()[:4] == b'%PDF'


def test_duzenlemede_kdv_sifir_ve_dort_ondalik(app):
    cl = _giris(app)
    _manuel(cl, app)
    inv = M.Invoice.query.one()
    cl.post(f'/invoices/{inv.id}/edit', data={'desc_0': 'TEST', 'qty_0': '3', 'unit_0': 'kg', 'price_0': '4.1667',
                                              'vat_rate': '0'}, follow_redirects=True)
    db.session.expire_all()
    inv = M.Invoice.query.get(inv.id)
    assert inv.vat_rate == 0 and inv.items[0].unit_price == 4.1667
    assert inv.total == pytest.approx(12.5001)
    h = cl.get(f'/invoices/{inv.id}/edit').get_data(as_text=True)
    assert re.search(r'<option value="0" selected>%0</option>', h)


# ---------------- 3) Odeme "Yine de Ekle" fatura baglantisi ----------------

def _gizli(h, ad):
    m = re.search(r'name="%s" value="([^"]*)"' % ad, h)
    return m.group(1) if m else None


@pytest.mark.parametrize('kaynak', ['secim', 'faturadan'])
def test_odeme_fazla_uyarisinda_fatura_baglantisi_korunur(app, kaynak):
    cl = _giris(app)
    d1 = M.Deal.query.get(app.ids['d1'])
    di = d1.items[0]
    cl.post(f'/deals/{d1.id}/create-invoice', data={'type': 'fatura', 'desc_0': di.description, 'qty_0': '100',
                                                   'unit_0': 'adet', 'price_0': str(di.unit_price),
                                                   'deal_item_id_0': str(di.id), 'notes': ''}, follow_redirects=True)
    inv = M.Invoice.query.filter_by(type='fatura').one()
    ilk = {'customer_id': str(app.ids['c']), 'invoice_id': str(inv.id), 'amount': '15000',
           'payment_date': date.today().isoformat(), 'status': 'odendi', 'payment_method': 'havale', 'notes': 'TEST'}
    ilk['deal_id'] = str(d1.id) if kaynak == 'secim' else ''
    r = cl.post('/payments/add', data=ilk)
    h = r.get_data(as_text=True)
    assert 'siparişinin kalanı' in h and 'Yine de Ekle' in h
    assert M.Payment.query.count() == 0
    # uyari sayfasi: gizli alan + GORUNUR salt-okunur fatura kutusu
    assert _gizli(h, 'invoice_id') == str(inv.id)
    assert f'value="Fatura: {inv.display_no}' in h
    assert 'id="linked_record"' not in h          # "Yok (Genel Odeme)" kutusu yok
    # "Yine de Ekle": sayfadaki gizli alanlarla gonder
    ikinci = dict(ilk, confirm_duplicate='1', confirm_fazla='1', invoice_id=_gizli(h, 'invoice_id'),
                  deal_id=_gizli(h, 'deal_id') or '')
    cl.post('/payments/add', data=ikinci, follow_redirects=True)
    p = M.Payment.query.one()
    assert p.invoice_id == inv.id and p.amount == 15000
