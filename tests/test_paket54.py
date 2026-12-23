"""Paket 54 (2026-12-23): teklif / gunluk rapor kaydinda beyaz hata sayfasi.

Canlidaki iki neden yerelde yeniden uretildi:
1) Form 1 saatten uzun acik kalinca guvenlik anahtari (CSRF) doluyor ->
   beyaz ingilizce "Bad Request - The CSRF token has expired" sayfasi, kayit yok.
2) Kayit oncesi veritabani hatasi (orn. 30 karakterden uzun Vergi No) -> 500
   yakalayici once rollback yapmadigi icin kendisi de patliyor -> beyaz
   "Internal Server Error", Sistem Hatalari'na hic dusmuyor.

GERCEK VERITABANINA DOKUNMAZ: create_app() / DATABASE_URL KULLANILMAZ - her test
kendi BELLEK ICI SQLite uygulamasini kurar (SQLALCHEMY_DATABASE_URI='sqlite://').
Calistirma: pytest tests/test_paket54.py
"""
import os
import re
import sys
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app import models as M  # noqa: E402


def _uygulama(csrf=False):
    """Bellek ici SQLite + register_routes (create_app'in DB/zamanlayici yan etkileri YOK)."""
    from flask import Flask
    from app import login_manager, csrf as csrf_ext, limiter
    from app.routes import register_routes
    app = Flask('app', root_path=os.path.join(ROOT, 'app'))
    app.config.update(SECRET_KEY='test-paket54', SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, WTF_CSRF_ENABLED=csrf,
                      WTF_CSRF_TIME_LIMIT=None, RATELIMIT_ENABLED=False)
    db.init_app(app)
    login_manager.init_app(app)
    csrf_ext.init_app(app)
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


def _kur(app):
    with app.app_context():
        assert db.engine.url.drivername == 'sqlite' and db.engine.url.database in (None, '')  # bellek ici
        db.create_all()
        u = M.User(username='TEST_yonetici', email='test@example.com', full_name='TEST Yönetici', role='admin')
        u.set_password('test-sifre')
        db.session.add(u)
        db.session.flush()
        c = M.Customer(company_name='TEST MOSTAR KÖFTE', phone='05320000000', owner_user_id=u.id)
        db.session.add(c)
        db.session.commit()
        return u.id, c.id


@pytest.fixture()
def app():
    a = _uygulama()
    ids = _kur(a)
    a.test_ids = ids
    with a.app_context():
        yield a
        db.session.remove()
        db.drop_all()


def _giris(app, csrf=False):
    cl = app.test_client()
    data = {'username': 'TEST_yonetici', 'password': 'test-sifre'}
    if csrf:
        h = cl.get('/login').get_data(as_text=True)
        data['csrf_token'] = re.search(r'name="csrf_token" value="([^"]+)"', h).group(1)
    r = cl.post('/login', data=data)
    assert r.status_code == 302
    return cl


def test_csrf_suresi_oturum_boyunca_ayarli():
    kaynak = open(os.path.join(ROOT, 'app', '__init__.py'), encoding='utf-8').read()
    assert "app.config['WTF_CSRF_TIME_LIMIT'] = None" in kaynak


def test_csrf_hatasi_turkce_sayfa_ve_sistem_hatasi_kaydi():
    app = _uygulama(csrf=True)
    _kur(app)
    with app.app_context():
        try:
            cl = _giris(app, csrf=True)
            r = cl.post('/daily-reports/add', data={'customer_name[]': ['TEST'], 'customer_id[]': ['1'],
                                                    'csrf_token': 'suresi-dolmus-ya-da-bozuk'})
            html = r.get_data(as_text=True)
            assert r.status_code == 400
            assert 'Kayıt yapılamadı' in html and 'Forma geri dön' in html and 'Bad Request' not in html
            kayit = M.SystemError.query.one()
            assert kayit.source == 'csrf' and kayit.page == '/daily-reports/add'
            assert M.DailyReport.query.count() == 0
            assert 'Form süresi' in cl.get('/sistem-hatalari').get_data(as_text=True)
        finally:
            db.session.remove()
            db.drop_all()


def test_500_veritabani_hatasi_artik_beyaz_sayfa_degil_ve_kaydediliyor(app):
    app.config['PROPAGATE_EXCEPTIONS'] = False

    @app.route('/_test_veritabani_hatasi')
    def _test_veritabani_hatasi():
        db.session.add(M.DailyReport(report_date=date.today(), customer_name=None, user_id=app.test_ids[0]))
        db.session.flush()  # NOT NULL ihlali -> oturum bozulur (canlidaki uzun Vergi No gibi)
        return 'olmamali'

    cl = _giris(app)
    r = cl.get('/_test_veritabani_hatasi')
    assert r.status_code == 500 and 'Bir Hata Oluştu' in r.get_data(as_text=True)
    kayit = M.SystemError.query.one()
    assert kayit.source == 'server' and 'IntegrityError' in kayit.message


def test_uzun_vergi_no_musteriye_yazilmaz_uyari_verir(app):
    from flask import get_flashed_messages
    from app.routes import _apply_customer_updates_from_form
    c = db.session.get(M.Customer, app.test_ids[1])
    with app.test_request_context('/deals/add', method='POST'):
        atlanan = _apply_customer_updates_from_form(c, {
            'customer_tax_id': 'Selçuklu Vergi Dairesi 1234567890', 'customer_phone': '0332 000 00 00',
            'customer_address': 'Karatay / Konya'})
        assert atlanan == ['Vergi No (30 karakterden uzun)']
        assert c.tax_id is None and c.phone == '0332 000 00 00' and c.address == 'Karatay / Konya'
        assert 'Vergi No' in get_flashed_messages()[0]
        assert _apply_customer_updates_from_form(c, {'customer_tax_id': '1234567890'}) == []
        assert c.tax_id == '1234567890'


def _teklif_formu(cid, **ek):
    data = {'customer_id': str(cid), 'para_birimi': 'TRY', 'vat_rate': '20', 'stage': 'teklif',
            'desc_0': 'TEST kese kağıdı', 'qty_0': '1000', 'price_0': '1.5', 'unit_0': 'adet'}
    data.update(ek)
    return data


def test_teklif_uzun_vergi_no_ile_de_kaydedilir(app):
    cl = _giris(app)
    r = cl.post('/deals/add', data=_teklif_formu(app.test_ids[1], customer_tax_id='X' * 40))
    assert r.status_code == 302
    deal = M.Deal.query.one()
    assert deal.customer_id == app.test_ids[1] and deal.customer.tax_id is None


def test_teklif_basligi_100_karakteri_gecmez(app):
    c = db.session.get(M.Customer, app.test_ids[1])
    c.company_name = 'TEST ' + 'UZUN FİRMA ADI GIDA SANAYİ VE TİCARET LİMİTED ŞİRKETİ ' * 3
    c.first_name, c.last_name = 'Mehmet Ali', 'Yılmaz'
    db.session.commit()
    cl = _giris(app)
    assert cl.post('/deals/add', data=_teklif_formu(c.id)).status_code == 302
    deal = M.Deal.query.one()
    assert len(deal.title) == 100 and deal.title.startswith('TEST UZUN FİRMA')


def test_gunluk_rapor_uzun_firma_adi_kaydedilir(app):
    cl = _giris(app)
    uzun = 'TEST ' + 'ÇOK UZUN FİRMA ADI SANAYİ VE TİCARET A.Ş. ' * 4
    r = cl.post('/daily-reports/add', data={'customer_name[]': [uzun], 'customer_id[]': [str(app.test_ids[1])],
                                            'phone[]': ['0532 000 00 00 / 0533 000 00 00 / 0534 000 00 00'],
                                            'notes[]': ['TEST görüşme'], 'status[]': ['takip_edilecek']})
    assert r.status_code == 302
    rapor = M.DailyReport.query.one()
    assert len(rapor.customer_name) == 100 and len(rapor.phone) <= 50 and rapor.customer_id == app.test_ids[1]


def test_gunluk_rapor_yakalanan_hata_artik_sistem_hatalarina_duser(app, monkeypatch):
    import app.routes as routes_modulu

    class _Bozuk:
        DURUMLAR = M.DailyReport.DURUMLAR

        def __init__(self, **kw):
            raise RuntimeError('TEST zorla hata')

    cl = _giris(app)
    monkeypatch.setattr(routes_modulu, 'DailyReport', _Bozuk)
    r = cl.post('/daily-reports/add', data={'customer_name[]': ['TEST'], 'customer_id[]': [str(app.test_ids[1])]})
    monkeypatch.undo()
    assert r.status_code == 302
    with cl.session_transaction() as oturum:
        assert any('Günlük rapor eklenirken bir hata oluştu' in m for _, m in oturum.get('_flashes', []))
    kayit = M.SystemError.query.one()
    assert kayit.page == '/daily-reports/add' and 'TEST zorla hata' in kayit.message


def test_sayfalarda_anahtar_tazeleme_betigi_var(app):
    cl = _giris(app)
    html = cl.get('/daily-reports/add').get_data(as_text=True)
    assert "fetch('/api/csrf-token'" in html and 'pageshow' in html and 'visibilitychange' in html
    html = cl.get('/deals/add').get_data(as_text=True)
    assert 'name="customer_tax_id" maxlength="30"' in html
