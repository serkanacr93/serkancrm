"""Paket 47 (2026-12-01): uretim tarafinda eski 'None' artiklari, teklif PDF'inde imza
blogunun son sayfada tek basina kalmamasi, TCMB kur onbellegi.

VERITABANINA DOKUNMAZ: modeller bellekte kurulur, TCMB istegi taklit edilir.
Calistirma: pytest tests/test_paket47.py
"""
import io
import os
import sys
from datetime import date

import pdfplumber
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from app import pdf_utils, tcmb  # noqa: E402
from app.models import uretim_metni_temiz, Production, ProductionItem  # noqa: E402
import test_pdf_teklif_gorsel as G  # noqa: E402
import test_pdf_is_emri as IE  # noqa: E402


@pytest.fixture(autouse=True)
def _sahte_firma(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', G._firma)


# ------------------------------------------------------------------ 'None' artiklari

def test_uretim_metni_temiz():
    assert uretim_metni_temiz('None') is None and uretim_metni_temiz(' none ') is None
    assert uretim_metni_temiz('NonexNone', olcu=True) is None
    assert uretim_metni_temiz('30xNone', olcu=True) == '30'
    assert uretim_metni_temiz('Nonex40', olcu=True) == '40'
    assert uretim_metni_temiz('30 x None', olcu=True) == '30'
    assert uretim_metni_temiz('2 renk None') == '2 renk'
    # 'None' gecmeyen metin aynen doner
    assert uretim_metni_temiz('12,5x29x7', olcu=True) == '12,5x29x7'
    assert uretim_metni_temiz('Esmer Kraft') == 'Esmer Kraft'
    assert uretim_metni_temiz('Nonesuch') == 'Nonesuch'
    assert uretim_metni_temiz('') is None and uretim_metni_temiz(None, olcu=True) is None


def _uretim(**alanlar):
    p = Production()
    p.items = [ProductionItem(description='500 gr kese', planned_quantity=800, urun_tipi='uretim', **alanlar)]
    return p


def test_eksik_bilgi_none_metnini_eksik_sayar():
    # eskiden 'None' metni dolu sayiliyor, uretim listesinde 'Tam' gorunuyordu
    assert _uretim(kagit_tipi='None', olcu='NonexNone').specs_missing
    assert _uretim(kagit_tipi='Esmer Kraft', olcu='NonexNone').specs_missing
    assert not _uretim(kagit_tipi='Esmer Kraft', olcu='32x20').specs_missing


def test_klasik_is_emri_none_basmaz():
    d = IE._di(1, description='500 gr kese', kagit_cinsi='None', renk='None', quantity=800)
    pi = IE._pi(1, d, kagit_tipi='None', baski_bilgisi='None', olcu='NonexNone', kac_kg=None,
                taban_olcusu=None, urun_tipi='uretim')
    p = IE._uretim([d], [pi])
    p.items = [pi]
    pdf = pdf_utils.generate_is_emri_pdf(p)
    pdf = pdf.getvalue() if hasattr(pdf, 'getvalue') else pdf
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        metin = ' '.join(s.extract_text() or '' for s in belge.pages)
    assert 'None' not in metin and '500 gr kese' in metin


# ------------------------------------------------------------------ imza blogu

def _kalemler(n, fiyat=2.35, qty=1000):
    return [G._kalem(f'{i}. kraft kese', qty=qty, fiyat=fiyat + i / 1000) for i in range(1, n + 1)]


def _dovizli(n):
    t = G._teklif(_kalemler(n, fiyat=0.039, qty=10000))
    t.para_birimi, t.para_birimi_sembol, t.kullanilan_kur = 'EUR', '€', 55.6058
    t.pdf_kur_usd, t.pdf_kur_eur, t.pdf_kur_gbp, t.pdf_kur_tarihi = 50.6955, None, 66.6556, date(2026, 11, 28)
    t.ihracat, t.vat_rate, t.vat_amount, t.value = True, 0, 0, t.subtotal
    return t


def _sayfa_metinleri(pdf):
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        return [s.extract_text() or '' for s in belge.pages]


def test_imza_son_sayfada_tek_basina_kalmaz():
    # Paket 47 oncesi: 5-8 kalemli TL teklifte ve 6/12 kalemli dovizli teklifte son
    # sayfada SADECE imza kaliyordu. Artik imza, sartlar (+ toplam) kutusuyla birlikte.
    for teklif in [G._teklif(_kalemler(n)) for n in range(1, 13)] + [_dovizli(n) for n in (1, 6, 12)]:
        sayfalar = _sayfa_metinleri(G.pdf_uret(teklif))
        son = sayfalar[-1]
        assert 'Teklifi veren' in son and 'TEKLİF ŞARTLARI' in son, (len(teklif.items), son[:120])
        assert sum(s.count('Teklifi veren') for s in sayfalar) == 1


def test_bes_kalemli_tl_teklif_tek_sayfa():
    # eskiden 2 sayfaydi (2. sayfada sadece imza); imza blogu ~1 cm kisaldi
    sayfalar = _sayfa_metinleri(G.pdf_uret(G._teklif(_kalemler(5))))
    assert len(sayfalar) == 1


def test_imza_blogu_cakismasiz():
    for teklif in (G._teklif(_kalemler(6)), _dovizli(6)):
        assert G._cakismalar(G.pdf_uret(teklif)) == []


# ------------------------------------------------------------------ TCMB onbellegi

_XML = b"""<?xml version="1.0" encoding="UTF-8"?><Tarih_Date>
<Currency CurrencyCode="USD"><ForexSelling>50.6955</ForexSelling></Currency>
<Currency CurrencyCode="EUR"><ForexSelling>55.6058</ForexSelling></Currency>
<Currency CurrencyCode="GBP"><ForexSelling>66.6556</ForexSelling></Currency>
</Tarih_Date>"""


class _Yanit:
    content = _XML

    def raise_for_status(self):
        pass


@pytest.fixture
def tcmb_sahte(monkeypatch):
    tcmb._onbellegi_temizle()
    durum = {'cagri': 0, 'hata': False, 'saat': 1000.0, 'timeout': None}

    def get(url, timeout):
        durum['cagri'] += 1
        durum['timeout'] = timeout
        if durum['hata']:
            raise TimeoutError('TCMB yanit vermedi')
        return _Yanit()

    monkeypatch.setattr(tcmb.requests, 'get', get)
    monkeypatch.setattr(tcmb.time, 'monotonic', lambda: durum['saat'])
    yield durum
    tcmb._onbellegi_temizle()


def test_tcmb_uc_kur_tek_indirme(tcmb_sahte):
    assert tcmb.fetch_tcmb_rate('USD') == 50.6955
    assert tcmb.fetch_tcmb_rate('eur') == 55.6058
    assert tcmb.fetch_tcmb_rate('GBP') == 66.6556
    assert tcmb.fetch_tcmb_rate('TRY') == 1.0
    assert tcmb.fetch_tcmb_rate('CHF') is None
    assert tcmb_sahte['cagri'] == 1 and tcmb_sahte['timeout'] == 12
    # 10 dakika dolunca yeniden indirir
    tcmb_sahte['saat'] += tcmb.ONBELLEK_SN + 1
    assert tcmb.fetch_tcmb_rate('USD') == 50.6955 and tcmb_sahte['cagri'] == 2


def test_tcmb_hata_hemen_tekrarlanmaz(tcmb_sahte):
    tcmb_sahte['hata'] = True
    assert tcmb.fetch_tcmb_rate('USD') is None
    assert tcmb.fetch_tcmb_rate('EUR') is None and tcmb_sahte['cagri'] == 1  # 60 sn beklemede
    tcmb_sahte['hata'] = False
    tcmb_sahte['saat'] += tcmb.HATA_BEKLEME_SN + 1
    assert tcmb.fetch_tcmb_rate('EUR') == 55.6058 and tcmb_sahte['cagri'] == 2


# ------------------------------------------------------------------ gunluk gorusme formu

def test_gorusme_formu_tek_sayfa_ilk_20_satir():
    satirlar = [{'firma': f'TEST Firma {i} Kuruyemiş Gıda Ambalaj Sanayi ve Ticaret Ltd. Şti.', 'yetkili': 'Ahmet Yılmaz',
                 'telefon': '0532 000 00 00', 'neden': f'{60 + i} gün sessiz · son sipariş 18.09.2026'} for i in range(25)]
    pdf = pdf_utils.generate_gorusme_formu_pdf(satirlar, date(2026, 12, 1), 'Serkan Acar').getvalue()
    sayfalar = _sayfa_metinleri(pdf)
    assert len(sayfalar) == 1
    m = sayfalar[0]
    assert 'Tarih: 01.12.2026' in m and 'Hazırlayan: Serkan Acar' in m
    assert 'TEST Firma 19' in m and 'TEST Firma 20' not in m  # sadece ilk 20 musteri
    assert '79 gün sessiz' in m and 'None' not in m
    assert G._cakismalar(pdf) == []  # uzun adlar tek satira sigdirildi


def test_gorusme_formu_bos():
    pdf = pdf_utils.generate_gorusme_formu_pdf([], date(2026, 12, 1), 'Serkan Acar').getvalue()
    sayfalar = _sayfa_metinleri(pdf)
    assert len(sayfalar) == 1
    assert 'GÜNLÜK GÖRÜŞME TAKİP FORMU' in sayfalar[0] and 'TEST' not in sayfalar[0]
    assert 'UL = Ulaşılamadı' in sayfalar[0]
