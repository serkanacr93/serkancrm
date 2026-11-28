"""Paket 45 (2026-11-27): dovizli teklif PDF'inde 'ÜRÜN VE FİYAT BİLGİLERİ' bolumu her
para birimi icin AYRI (Dolar, Euro, Sterlin - hep bu sirayla); fiyat ve tutarin altinda
TL karsiligi; her bolumun kendi toplami; "Kur bilgisi" satiri (tarih + yazi); 'İhracat'
kutucugu (KDV muaf); eski kayitlardaki 'None' metninin basilmamasi.

VERITABANINA HIC DOKUNMAZ: teklif/kalem/firma bellekte SimpleNamespace ile
kurulur (test_pdf_teklif_gorsel.py'deki yardimcilar). Calistirma:
pytest tests/test_coklu_doviz.py
"""
import os
import sys
from datetime import date
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import test_pdf_teklif_gorsel as G  # noqa: E402
from app import pdf_utils  # noqa: E402
from app.models import metin_temiz  # noqa: E402


@pytest.fixture(autouse=True)
def _sahte_firma(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', G._firma)


def _dovizli(pb='EUR', sym='€', kur=57.85, usd=50.28, eur=None, gbp=66.10, tarih=date(2026, 11, 27)):
    kalem = G._kalem('500 gr Kare Dipli Kese', qty=1000, fiyat=2.35)
    kalem.unit = 'kg'
    teklif = G._teklif([kalem])
    teklif.para_birimi, teklif.para_birimi_sembol, teklif.kullanilan_kur = pb, sym, kur
    teklif.pdf_kur_usd, teklif.pdf_kur_eur, teklif.pdf_kur_gbp, teklif.pdf_kur_tarihi = usd, eur, gbp, tarih
    return teklif


def _sira(metin, *parcalar):
    yerler = [metin.find(p) for p in parcalar]
    assert all(y >= 0 for y in yerler), [p for p, y in zip(parcalar, yerler) if y < 0]
    return yerler == sorted(yerler)


def test_metin_temiz():
    assert metin_temiz(None) is None
    assert metin_temiz('None') is None and metin_temiz(' none ') is None and metin_temiz('NULL') is None
    assert metin_temiz('') is None and metin_temiz('  ') is None and metin_temiz('-') is None
    assert metin_temiz(' Esmer Kraft ') == 'Esmer Kraft'


def test_ondalik_hane_ve_cevirme():
    assert pdf_utils._ondalik_hane(2.35) == 2 and pdf_utils._ondalik_hane(0.045) == 3
    assert pdf_utils._ondalik_hane(45) == 2 and pdf_utils._ondalik_hane(0.1234) == 4
    d = SimpleNamespace(para_birimi='EUR', kullanilan_kur=57.85)
    assert pdf_utils._doviz_tutar(100, d, 'EUR', 57.85) == 100
    assert abs(pdf_utils._doviz_tutar(100, d, 'USD', 50.28) - 115.0557) < 0.001


def test_liste_hep_usd_eur_gbp_sirasi():
    for pb in ('USD', 'EUR', 'GBP'):
        d = SimpleNamespace(para_birimi=pb, kullanilan_kur=10, pdf_kur_usd=1, pdf_kur_eur=2, pdf_kur_gbp=3)
        assert [k for k, _s, _k in pdf_utils._coklu_doviz_listesi(d)] == ['USD', 'EUR', 'GBP']
    # teklifin kendi kuru her zaman kullanilan_kur
    d = SimpleNamespace(para_birimi='EUR', kullanilan_kur=57.85, pdf_kur_usd=50.28, pdf_kur_eur=99, pdf_kur_gbp=None)
    assert pdf_utils._coklu_doviz_listesi(d) == [('USD', '$', 50.28), ('EUR', '€', 57.85)]
    # TL teklif, kursuz ya da diger kuru olmayan (eski) teklif -> bos
    assert pdf_utils._coklu_doviz_listesi(SimpleNamespace(para_birimi='TRY', kullanilan_kur=None)) == []
    assert pdf_utils._coklu_doviz_listesi(SimpleNamespace(para_birimi='USD', kullanilan_kur=None, pdf_kur_eur=5)) == []
    assert pdf_utils._coklu_doviz_listesi(SimpleNamespace(para_birimi='USD', kullanilan_kur=50)) == []


def test_eur_teklif_uc_ayri_bolum():
    pdf = G.pdf_uret(_dovizli())
    m = ' '.join(G._metin(pdf))
    # uc ayri bolum, hep Dolar / Euro / Sterlin sirasiyla
    assert _sira(m, 'ÜRÜN VE FİYAT BİLGİLERİ — DOLAR ($)', 'ÜRÜN VE FİYAT BİLGİLERİ — EURO (€)',
                 'ÜRÜN VE FİYAT BİLGİLERİ — STERLİN (£)'), m
    # her bolumde birim fiyat ve tutar o para biriminde (girilen hassasiyette), altinda TL
    assert _sira(m, '2,70 $/kg', '2,35 €/kg', '2,06 £/kg'), m
    assert _sira(m, '2.703,81 $', '2.350,00 €', '2.056,69 £'), m
    assert m.count('≈ 135,95 TL') == 3 and m.count('≈ 135.947,50 TL') == 3, m
    # her bolumun kendi toplami (KDV %20) ve Yalniz satiri
    assert _sira(m, 'GENEL TOPLAM 3.244,57 $', 'GENEL TOPLAM 2.820,00 €', 'GENEL TOPLAM 2.468,03 £'), m
    assert 'Yalnız: Üç bin iki yüz kırk dört ABD Doları elli yedi Sent' in m
    assert 'Yalnız: İki bin sekiz yüz yirmi Euro' in m
    assert 'Yalnız: İki bin dört yüz altmış sekiz İngiliz Sterlini üç Peni' in m
    # kur bilgisi satiri: tarih + yazi + uc kur; odeme kutusunda ayrica tekrar edilmez
    assert ('Kur bilgisi: Fiyatlar 27.11.2026 tarihli TCMB kurlarıyla hesaplanmıştır: '
            '1 USD = 50,28 TL · 1 EUR = 57,85 TL · 1 GBP = 66,10 TL.') in m
    assert 'Döviz kuru:' not in m
    assert 'Fiyatlar USD, EUR ve GBP olarak verilmiştir' in m
    assert G._cakismalar(pdf) == []


def test_ingilizce_uc_ayri_bolum():
    pdf = G.pdf_uret(_dovizli(), lang='en')
    m = ' '.join(G._metin(pdf))
    assert _sira(m, 'PRODUCT AND PRICE DETAILS — US DOLLAR ($)', 'PRODUCT AND PRICE DETAILS — EURO (€)',
                 'PRODUCT AND PRICE DETAILS — POUND STERLING (£)'), m
    assert _sira(m, '2.70 $/kg', '2.35 €/kg', '2.06 £/kg'), m
    assert '≈ 135.95 TRY' in m and '≈ 135,947.50 TRY' in m
    assert 'Exchange rates: Prices were calculated at the TCMB rates of 27.11.2026: 1 USD = 50.28 TRY' in m
    assert 'döviz' not in m and 'Yalnız' not in m
    assert G._cakismalar(pdf) == []


def test_ihracat_kdv_muaf():
    t = _dovizli()
    t.ihracat, t.vat_rate, t.vat_amount, t.value = True, 0, 0, t.subtotal
    m = ' '.join(G._metin(G.pdf_uret(t)))
    assert m.count('KDV muaf (ihracat)') == 3 and m.count('KDV Muaf (ihracat)') == 3, m
    assert 'İhracat teslimi olduğundan KDV uygulanmaz (KDV Kanunu md. 11/1-a).' in m
    assert _sira(m, 'GENEL TOPLAM 2.703,81 $', 'GENEL TOPLAM 2.350,00 €', 'GENEL TOPLAM 2.056,69 £'), m
    assert 'KDV (%' not in m
    e = ' '.join(G._metin(G.pdf_uret(t, lang='en')))
    assert 'VAT exempt (export)' in e and 'Export delivery: VAT is not applied' in e


def test_ihracat_tl_teklif_ve_isaretsiz():
    t = G.senaryolar()['S1']
    t.ihracat, t.vat_rate, t.vat_amount, t.value = True, 0, 0, t.subtotal
    m = ' '.join(G._metin(G.pdf_uret(t)))
    assert 'KDV muaf (ihracat)' in m and 'İhracat teslimi' in m
    m2 = ' '.join(G._metin(G.pdf_uret(G.senaryolar()['S1'])))  # kutucuk yok -> eskisi gibi
    assert 'muaf' not in m2 and 'İhracat' not in m2


def test_gorsel_uc_bolumde_de():
    kalem = G._kalem('500 gr Kare Dipli Kese', gorsel=G.JPG, en='12,5', boy='29', qty=1000, fiyat=2.35)
    t = _dovizli()
    t.items = [kalem]
    pdf = G.pdf_uret(t)
    m = ' '.join(G._metin(pdf))
    assert m.count('G1') == 3, m.count('G1')
    assert G._cakismalar(pdf) == []


def test_imza_blogu_bolunmez():
    for n in (1, 2, 3, 4):
        kalemler = [G._kalem(f'Ürün {i} kese', qty=1000, fiyat=2.35) for i in range(n)]
        t = _dovizli()
        t.items = kalemler
        sayfalar = G._metin(G.pdf_uret(t))
        imzali = [i for i, sy in enumerate(sayfalar) if 'Teklifi veren' in sy]
        assert len(imzali) == 1 and 'Tarih:' in sayfalar[imzali[0]], (n, len(sayfalar))


def test_eski_dovizli_teklif_tek_para_birimi_ve_tl():
    # Paket 45 oncesi teklif: diger kurlar yok -> sadece $ + altinda TL, kur satiri teklif tarihiyle
    t = _dovizli(pb='USD', sym='$', kur=50.28, usd=None, eur=None, gbp=None, tarih=None)
    m = ' '.join(G._metin(G.pdf_uret(t)))
    assert '2,35 $/kg' in m and '€' not in m and '£' not in m
    assert '≈ 118,16 TL' in m and '≈ 118.158,00 TL' in m
    assert 'Kur bilgisi: TL karşılıkları 22.10.2026 tarihli TCMB kuruyla hesaplanmıştır: 1 USD = 50,28 TL.' in m


def test_tl_teklif_degismedi():
    m = ' '.join(G._metin(G.pdf_uret(G.senaryolar()['S1'])))
    assert 'Kur bilgisi' not in m and '≈' not in m


def test_none_metni_basilmaz():
    kalem = G._kalem('Kese kağıdı')
    kalem.kagit_cinsi, kalem.renk, kalem.en, kalem.boy, kalem.korugu = 'None', 'None', 'None', 'None', 'None'
    m = ' '.join(G._metin(G.pdf_uret(G._teklif([kalem]))))
    assert 'None' not in m, m
