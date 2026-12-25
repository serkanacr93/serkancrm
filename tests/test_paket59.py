"""Paket 59 (2026-12-25): bos gunluk gorusme notlari kagidi (A4 dikey, 8 bolme).

- Yeni adres /bos-not-kagidi: bos PDF (varsayilan 8 bolme; ?bolme=6 / 10 da acilir,
  baska deger 8'e duser). Veritabanina hicbir sey yazmaz.
- Takip Modu'nda 'Gorusme Formu (A4)' hep dolu basiyordu: yanina 'Bos form' (20 satirli
  bos takip formu) ve 'Bos not kagidi' dugmeleri. Gunluk Rapor'da (yeni ve eski gorunum)
  'Bos form'un yanina 'Bos not kagidi'.

GERCEK VERITABANINA DOKUNMAZ: create_app() / DATABASE_URL KULLANILMAZ - her test
kendi BELLEK ICI SQLite uygulamasini kurar (SQLALCHEMY_DATABASE_URI='sqlite://').
Calistirma: pytest tests/test_paket59.py
"""
import io
import os
import sys

import pdfplumber
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app import models as M  # noqa: E402
from app import pdf_utils  # noqa: E402

SABLONLAR = os.path.join(ROOT, 'app', 'templates')


def _uygulama():
    """Bellek ici SQLite + register_routes (create_app'in DB/zamanlayici yan etkileri YOK)."""
    from flask import Flask
    from app import login_manager, csrf, limiter
    from app.routes import register_routes
    app = Flask('app', root_path=os.path.join(ROOT, 'app'))
    app.config.update(SECRET_KEY='test-paket59', SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, WTF_CSRF_ENABLED=False,
                      RATELIMIT_ENABLED=False)
    assert app.config['SQLALCHEMY_DATABASE_URI'] == 'sqlite://'
    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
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


@pytest.fixture()
def app():
    a = _uygulama()
    with a.app_context():
        assert db.engine.url.drivername == 'sqlite' and db.engine.url.database in (None, '')  # bellek ici
        db.create_all()
        u = M.User(username='TEST_yonetici', email='test@example.com', full_name='TEST Yönetici', role='admin')
        u.set_password('test-sifre')
        db.session.add(u)
        db.session.commit()
        yield a
        db.session.remove()
        db.drop_all()


def _giris(app):
    cl = app.test_client()
    r = cl.post('/login', data={'username': 'TEST_yonetici', 'password': 'test-sifre'})
    assert r.status_code == 302
    return cl


def _pdf_bilgi(veri):
    with pdfplumber.open(io.BytesIO(veri)) as belge:
        sayfalar = belge.pages
        metin = ' '.join(s.extract_text() or '' for s in sayfalar)
        return len(sayfalar), (round(sayfalar[0].width), round(sayfalar[0].height)), metin


def _satir_sayilari(app):
    return {t.name: db.session.execute(db.select(db.func.count()).select_from(t)).scalar()
            for t in db.metadata.sorted_tables}


def test_varsayilan_8_bolme_bos_a4(app):
    cl = _giris(app)
    once = _satir_sayilari(app)
    r = cl.get('/bos-not-kagidi')
    assert r.status_code == 200 and r.mimetype == 'application/pdf'
    sayfa, boyut, metin = _pdf_bilgi(r.data)
    assert sayfa == 1 and boyut == (595, 842)                 # A4 dikey, tek sayfa
    assert 'Günlük Görüşme Notları' in metin and 'Tarih:' in metin and 'Sayfa:' in metin
    assert metin.count('Firma / İsim:') == 8 and metin.count('Tel:') == 8
    assert _satir_sayilari(app) == once                       # veritabanina yazmaz


@pytest.mark.parametrize('param, beklenen', [('6', 6), ('8', 8), ('10', 10), ('7', 8), ('abc', 8), ('0', 8), ('', 8)])
def test_bolme_parametresi(app, param, beklenen):
    cl = _giris(app)
    r = cl.get('/bos-not-kagidi', query_string={'bolme': param})
    assert r.status_code == 200
    _, _, metin = _pdf_bilgi(r.data)
    assert metin.count('Firma / İsim:') == beklenen


def test_fonksiyon_dogrudan_ve_bilinmeyen_deger():
    for bolme, beklenen in ((8, 8), (6, 6), (10, 10), (99, 8), (None, 8)):
        _, _, metin = _pdf_bilgi(pdf_utils.generate_bos_not_kagidi_pdf(bolme).getvalue())
        assert metin.count('Firma / İsim:') == beklenen


def test_giris_gerekli(app):
    r = app.test_client().get('/bos-not-kagidi')
    # canlida /login'e yonlenir (302); bu test uygulamasinda login_view yok -> 401. Ikisinde de PDF yok.
    assert r.status_code in (302, 401) and r.mimetype != 'application/pdf'


def test_sayfalarda_dugmeler(app):
    cl = _giris(app)
    takip = cl.get('/takip-modu').get_data(as_text=True)
    assert 'href="/bos-not-kagidi"' in takip and 'Boş not kağıdı' in takip
    assert 'href="/gunluk-gorusme-formu?bos=1"' in takip       # Takip Modu'nda artik bos form da var
    assert 'href="/gunluk-gorusme-formu"' in takip               # dolu form dugmesi yerinde
    rapor = cl.get('/daily-reports').get_data(as_text=True)
    assert 'href="/bos-not-kagidi"' in rapor and 'href="/gunluk-gorusme-formu?bos=1"' in rapor


def test_sablon_metinleri():
    for ad in ('takip_modu.html', 'gunluk_rapor.html', 'daily_reports.html'):
        s = open(os.path.join(SABLONLAR, ad), encoding='utf-8').read()
        assert "url_for('bos_not_kagidi')" in s and 'Boş not kağıdı' in s, ad
    takip = open(os.path.join(SABLONLAR, 'takip_modu.html'), encoding='utf-8').read()
    assert "url_for('gunluk_gorusme_formu', bos=1)" in takip
