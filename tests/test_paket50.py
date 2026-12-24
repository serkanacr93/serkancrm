"""Paket 50 (2026-12-12): teklif PDF'inde
(1) ödeme planı: teklif formunda seçilen peşinat (Yok / % / TL) + bakiye zamanı + doluysa
    tarihler GENEL TOPLAM'ın altında satır olarak yazar (üç dövizli teklifte imzaların üstünde
    tablo, sadece oranlar);
(2) şahsi hesap: KDV %0 + ihracat DEĞİL tekliflerde IBAN kutusunda şirket hesabı yerine
    Ayarlar'daki şahsi hesap (banka, IBAN, alıcı adı) yazar; ihracatta şirket döviz hesapları kalır.

VERİTABANINA DOKUNMAZ: teklif bellekte SimpleNamespace ile kurulur (bkz.
test_pdf_teklif_gorsel); peşinat/bakiye tutarı modeldeki Deal.yeni_pesinat_tutari /
yeni_bakiye_tutari property'lerinin KENDİSİYLE hesaplanır (ikinci hesap yok).
Çalıştırma: pytest tests/test_paket50.py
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

from app import pdf_utils  # noqa: E402
from app.models import Deal  # noqa: E402
import test_pdf_teklif_gorsel as G  # noqa: E402

SAHSI_IBAN = 'TR120006400000112345678901'
SIRKET_IBAN = 'TR630006200077000006286284'  # G._firma()


def _firma(sahsi=True):
    f = G._firma()
    f.iban_usd = 'TR330006100519786457841326'
    f.sahsi_banka_adi = 'TEST BANKASI' if sahsi else None
    f.sahsi_iban = SAHSI_IBAN if sahsi else None
    f.sahsi_alici = 'TEST FIRMA SAHIBI' if sahsi else None
    return f


@pytest.fixture(autouse=True)
def _sahte_firma(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', _firma)


def _teklif(tipi='yuzde', deger=30, zaman='yukleme_oncesi', tarihli=True, n=1, gorselli=False, kdv=20,
            ihracat=False, pb='TRY'):
    fiyat = 1.73 if pb == 'TRY' else 0.041
    kalemler = [G._kalem(f'Kare dipli kese {i + 1}', gorsel=G.JPG if gorselli else None, en='20', boy='30',
                         korugu='10', termin=15, qty=40000, fiyat=fiyat) for i in range(n)]
    d = G._teklif(kalemler)  # 1 kalem TL: 69.200 + KDV %20 = 83.040,00 TL
    d.customer.tax_office, d.customer.tax_id = 'Selçuklu V.D.', '1234567890'
    d.customer.company_address = 'Büyükkayacık OSB Mah. 12. Cad. No:5 Selçuklu/Konya'
    if pb != 'TRY':
        d.para_birimi, d.para_birimi_sembol, d.kullanilan_kur = pb, '$', 42.35
    d.vat_rate, d.ihracat = kdv, ihracat
    d.vat_amount = d.subtotal * kdv / 100
    d.value = d.subtotal + d.vat_amount
    d.pesinat_tipi, d.pesinat_deger, d.bakiye_zamani = tipi, deger, zaman
    d.pesinat_tarihi = date(2026, 12, 15) if tarihli else None
    d.bakiye_tarihi = date(2027, 1, 8) if tarihli else None
    d.yeni_pesinat_tutari = Deal.yeni_pesinat_tutari.fget(d)
    d.yeni_bakiye_tutari = Deal.yeni_bakiye_tutari.fget(d)
    return d


def _uc_dovizli(**kw):
    d = _teklif(pb='USD', **kw)
    d.pdf_kur_usd, d.pdf_kur_eur, d.pdf_kur_gbp = 42.35, 49.20, 56.10
    d.pdf_kur_tarihi = date(2026, 12, 10)
    return d


def _veri(d, lang='tr', coklu=None):
    t = pdf_utils._YENI_PDF_LABELS[lang]
    money = pdf_utils._money_en if lang == 'en' else pdf_utils._money_tr
    qty = pdf_utils._miktar_en if lang == 'en' else pdf_utils._miktar_tr
    return [(r['ad'], r['oran'], r['tutar'], r['zaman'], r['tarih'])
            for r in pdf_utils._odeme_plani_verisi(d, t, lang, money, qty, coklu)]


def _pdf(d, lang='tr'):
    pdf = pdf_utils._generate_deal_pdf_yeni(d, lang=lang).getvalue()
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        sayfalar = [s.extract_text() or '' for s in belge.pages]
    return pdf, sayfalar


# ---------- (1) ödeme planı ----------

def test_plan_satirlari_yuzde_ve_tarih():
    assert _veri(_teklif()) == [
        ('Peşinat', '%30', '24.912,00 TL', 'Sipariş onayında', '15.12.2026'),
        ('Bakiye', '%70', '58.128,00 TL', 'Yükleme öncesi', '08.01.2027'),
    ]
    assert _veri(_teklif(deger=50, zaman='teslimde', tarihli=False)) == [
        ('Peşinat', '%50', '41.520,00 TL', 'Sipariş onayında', None),
        ('Bakiye', '%50', '41.520,00 TL', 'Teslimde', None),
    ]


def test_plan_satirlari_kenar_durumlar():
    assert _veri(_teklif(tipi=None, deger=None, zaman=None)) == []          # eski teklif
    assert _veri(_teklif(tipi='yok', deger=None, zaman=None)) == []         # hiç seçim yok
    assert _veri(_teklif(tipi='yok', deger=None, zaman='vade_sonunda')) == [
        ('Tamamı', None, '83.040,00 TL', 'Vade sonunda', '08.01.2027')]
    assert _veri(_teklif(deger=100, zaman=None)) == [
        ('Peşinat', '%100', '83.040,00 TL', 'Sipariş onayında', '15.12.2026')]   # bakiye satırı yok
    assert _veri(_teklif(tipi='tutar', deger=20000)) == [
        ('Peşinat', None, '20.000,00 TL', 'Sipariş onayında', '15.12.2026'),
        ('Bakiye', None, '63.040,00 TL', 'Yükleme öncesi', '08.01.2027')]
    assert _veri(_teklif(), coklu=[('USD', '$', 42.0), ('EUR', '€', 49.0)]) == [
        ('Peşinat', '%30', None, 'Sipariş onayında', '15.12.2026'),
        ('Bakiye', '%70', None, 'Yükleme öncesi', '08.01.2027')]
    assert _veri(_teklif(), lang='en') == [
        ('Advance', '30%', '24,912.00 TRY', 'With order', '15.12.2026'),
        ('Balance', '70%', '58,128.00 TRY', 'Before loading', '08.01.2027')]


def test_pdf_plan_odeme_sekli_kutusunda():
    """2026-12-24 (Paket 57): plan GENEL TOPLAM'ın altından ÖDEME ŞEKLİ kutusunun üstüne taşındı
    (eski adı test_pdf_plan_genel_toplamin_altinda). Aynı bilgi bir kez yazılır; plan varken vade
    0 ('Peşin') ise 'Vade: Peşin' satırı basılmaz (%30 peşinat planıyla çelişiyordu)."""
    pdf, sayfalar = _pdf(_teklif())
    metin = sayfalar[0]
    assert len(sayfalar) == 1
    assert G._cakismalar(pdf) == []
    for parca in ('Peşinat %30', '24.912,00 TL', 'Sipariş onayında · 15.12.2026',
                  'Bakiye %70', '58.128,00 TL', 'Yükleme öncesi · 08.01.2027'):
        assert parca in metin, parca
    # sıra: Peşinat -> Bakiye (üstteki kutu) -> ürün tablosu -> GENEL TOPLAM
    assert metin.index('Peşinat %30') < metin.index('Bakiye %70') < metin.index('ÜRÜN VE FİYAT') < metin.index('GENEL TOPLAM')
    assert metin.count('Peşinat %30') == 1 and metin.count('Bakiye %70') == 1   # toplamın altında tekrar YOK
    assert 'Vade: Peşin' not in metin
    assert 'ÖDEME PLANI' not in metin   # tek dövizli teklifte ayrı tablo YOK


def test_plan_yoksa_pdf_eskisi_gibi():
    for d in (_teklif(tipi=None, deger=None, zaman=None), _teklif(tipi='yok', deger=None, zaman=None)):
        pdf, sayfalar = _pdf(d)
        metin = ''.join(sayfalar)
        assert 'Peşinat' not in metin and 'ÖDEME PLANI' not in metin
        assert G._cakismalar(pdf) == []


def test_uc_dovizli_teklifte_plan_tablosu_sadece_oran():
    pdf, sayfalar = _pdf(_uc_dovizli())
    metin = sayfalar[-1]
    assert 'ÖDEME PLANI' in metin
    assert 'Peşinat %30 Sipariş onayında 15.12.2026' in metin
    assert 'Bakiye %70 Yükleme öncesi 08.01.2027' in metin
    assert metin.index('ÖDEME PLANI') < metin.index('Müşteri onayı')
    assert G._cakismalar(pdf) == []


def test_ingilizce_pdf():
    pdf, sayfalar = _pdf(_teklif(), lang='en')
    metin = sayfalar[-1]
    for parca in ('Advance 30%', '24,912.00 TRY', 'With order · 15.12.2026',
                  'Balance 70%', '58,128.00 TRY', 'Before loading · 08.01.2027'):
        assert parca in metin, parca
    assert G._cakismalar(pdf) == []


def test_sayfa_sayisi_ve_imza_ile_birlikte():
    assert len(_pdf(_teklif(n=2))[1]) == 1                 # 2 kalem görselsiz: tek sayfa
    assert len(_pdf(_teklif(n=1, gorselli=True))[1]) == 1  # 1 kalem görselli: tek sayfa
    pdf, sayfalar = _pdf(_teklif(n=9))                      # çok sayfalı
    assert len(sayfalar) > 1
    # 2026-12-24 (Paket 57): plan 1. sayfada (ÖDEME ŞEKLİ kutusu), imza son sayfada
    assert 'Peşinat %30' in sayfalar[0] and 'Müşteri onayı' in sayfalar[-1]
    assert G._cakismalar(pdf) == []


# ---------- (2) şahsi hesap ----------

def test_kdv_sifir_teklifte_sahsi_hesap():
    pdf, sayfalar = _pdf(_teklif(kdv=0))
    metin = sayfalar[0]
    assert pdf_utils._iban_grupla(SAHSI_IBAN) in metin
    assert 'Banka: TEST BANKASI' in metin and 'Alıcı: TEST FIRMA SAHIBI' in metin
    assert pdf_utils._iban_grupla(SIRKET_IBAN) not in metin
    assert 'Alıcı: EXPERTMAK' not in metin   # şirket adı alıcı olarak yazmaz
    assert G._cakismalar(pdf) == []


def test_sirket_hesabi_kalan_durumlar():
    # KDV %20: şirket hesabı (eskisi gibi)
    metin = _pdf(_teklif(kdv=20))[1][0]
    assert pdf_utils._iban_grupla(SIRKET_IBAN) in metin and pdf_utils._iban_grupla(SAHSI_IBAN) not in metin
    # İhracat (KDV muaf) dolar teklif: şirketin TL + USD hesabı, şahsi YOK
    metin = _pdf(_teklif(kdv=0, ihracat=True, pb='USD'))[1][0]
    assert 'IBAN (USD)' in metin and pdf_utils._iban_grupla(SAHSI_IBAN) not in metin
    assert 'TEST FIRMA SAHIBI' not in metin


def test_kdv_sifir_ama_sahsi_hesap_girilmemis(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', lambda: _firma(sahsi=False))
    metin = _pdf(_teklif(kdv=0))[1][0]
    assert pdf_utils._iban_grupla(SIRKET_IBAN) in metin and 'Alıcı: EXPERTMAK' in metin
    assert pdf_utils._iban_grupla(SAHSI_IBAN) not in metin
