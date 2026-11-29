"""Paket 45 (2026-11-27): dovizli teklif PDF'inde 'ÜRÜN VE FİYAT BİLGİLERİ' bolumu her
para birimi icin AYRI (Dolar, Euro, Sterlin - hep bu sirayla); fiyat ve tutarin altinda
TL karsiligi; her bolumun kendi toplami; "Kur bilgisi" satiri (tarih + yazi); 'İhracat'
kutucugu (KDV muaf); eski kayitlardaki 'None' metninin basilmamasi.

Paket 46 (2026-11-29): bolumler sayfaya akar (buyuk bosluk yok, toplam son kalemden ve
baslik ilk kalemden ayrilmaz); toplam tek satir; cevrilen bolumde miktar × birim fiyat = tutar.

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
    # cevrilen fiyat: 1'in altinda 4, 10'un altinda 3, ustunde 2 hane (girilenden az degil)
    assert pdf_utils._cevrim_hane(0.31, 0.3567) == 4 and pdf_utils._cevrim_hane(2.35, 2.7038) == 3
    assert pdf_utils._cevrim_hane(12.5, 14.38) == 2 and pdf_utils._cevrim_hane(2.3456, 2.7) == 4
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
    # her bolumde birim fiyat ve tutar o para biriminde, altinda TL; cevrilen bolumde
    # tutar = miktar × gosterilen birim fiyat (1.000 kg × 2,704 $ = 2.704,00 $)
    assert _sira(m, '2,704 $/kg', '2,35 €/kg', '2,057 £/kg'), m
    assert _sira(m, '2.704,00 $', '2.350,00 €', '2.057,00 £'), m
    assert m.count('≈ 135,95 TL') == 3 and m.count('≈ 135.947,50 TL') == 3, m
    # her bolumun kendi toplami (KDV %20) ve Yalniz satiri
    assert _sira(m, 'GENEL TOPLAM 3.244,80 $', 'GENEL TOPLAM 2.820,00 €', 'GENEL TOPLAM 2.468,40 £'), m
    assert 'Yalnız: Üç bin iki yüz kırk dört ABD Doları seksen Sent' in m
    assert 'Yalnız: İki bin sekiz yüz yirmi Euro' in m
    assert 'Yalnız: İki bin dört yüz altmış sekiz İngiliz Sterlini kırk Peni' in m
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
    assert _sira(m, '2.704 $/kg', '2.35 €/kg', '2.057 £/kg'), m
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
    assert _sira(m, 'GENEL TOPLAM 2.704,00 $', 'GENEL TOPLAM 2.350,00 €', 'GENEL TOPLAM 2.057,00 £'), m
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


# ---------------------------------------------------------------- Paket 46 (2026-11-29)

def _toplamlari_yenile(t):
    t.subtotal = sum(k.total_price for k in t.items)
    t.vat_amount, t.value = t.subtotal * 0.2, t.subtotal * 1.2  # G._teklif ile ayni


def _gorselli(n, fiyat=0.31):
    t = _dovizli()
    t.items = [G._kalem(f'{i}. kraft doypack', gorsel=(G.JPG if i % 2 else G.PNG), en='12,5', boy='29',
                        korugu='7', qty=1000, fiyat=fiyat) for i in range(1, n + 1)]
    _toplamlari_yenile(t)
    return t


def _icerik_alt_cm(pdf):
    """Her sayfada altbilgi haric en alttaki yazinin konumu (cm, sayfanin ustunden)."""
    import io
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        sonuc = []
        for p in belge.pages:
            ws = [w for w in p.extract_words() if w['top'] < 27.5 * G.CM]
            sonuc.append(max(w['bottom'] for w in ws) / G.CM if ws else 0)
        return sonuc


def test_bolumler_sayfaya_akar_buyuk_bosluk_yok():
    # Paket 45'te bolum tek parcaydi: 3 gorselli kalemde 1. sayfanin ucte ikisi bos kaliyor,
    # PDF 5 sayfa tutuyordu (Serkan, 28.11: "yukari kisminda cok buyuk bosluk var").
    for n, en_cok in ((1, 2), (2, 3), (3, 3), (4, 4), (6, 5)):
        pdf = G.pdf_uret(_gorselli(n))
        altlar = _icerik_alt_cm(pdf)
        assert len(altlar) <= en_cok, (n, len(altlar))
        # son sayfa haric her sayfa en az 20 cm'ye kadar dolu (en fazla ~1 gorselli satir bosluk)
        assert all(a >= 20 for a in altlar[:-1]), (n, [round(a, 1) for a in altlar])
        assert 'DOLAR ($)' in G._metin(pdf)[0]
        assert G._cakismalar(pdf) == []


def test_toplam_son_kalemden_baslik_ilk_kalemden_ayrilmaz():
    for n in (1, 2, 3, 4, 6):
        for sayfa in G._metin(G.pdf_uret(_gorselli(n))):
            # sayfadaki ilk toplam satirindan once ayni sayfada en az bir kalem (birim fiyat) var
            i = sayfa.find('Toplam (KDV hariç)')
            if i >= 0:
                assert '/adet' in sayfa[:i], (n, sayfa[:200])
            # sayfadaki son bolum basligindan sonra ayni sayfada en az bir kalem var
            j = max(sayfa.rfind(b) for b in ('— DOLAR ($)', '— EURO (€)', '— STERLİN (£)'))
            if j >= 0:
                assert '/adet' in sayfa[j:], (n, sayfa[j:200])


def test_cevrilen_bolumde_miktar_carpi_fiyat_tutar():
    # 0,31 €/adet × 1.000: eskiden '0,36 $/adet' ve '356,67 $' (tutmuyordu)
    m = ' '.join(G._metin(G.pdf_uret(_gorselli(1))))
    assert '0,3567 $/adet' in m and '356,70 $' in m, m
    assert '0,2713 £/adet' in m and '271,30 £' in m, m
    assert '0,31 €/adet' in m and '310,00 €' in m
    assert '0,36 $/adet' not in m and '356,67 $' not in m
    # toplam tek satir: Toplam | KDV | GENEL TOPLAM (bolum toplami = satirlar toplami)
    assert 'Toplam (KDV hariç) 356,70 $ KDV (%20) 71,34 $ GENEL TOPLAM 428,04 $' in m, m
    assert 'Toplam (KDV hariç) 310,00 € KDV (%20) 62,00 € GENEL TOPLAM 372,00 €' in m, m
    # iki kalem: bolum toplami satir tutarlarinin toplami
    t = _gorselli(2)
    t.items[1].quantity, t.items[1].unit_price, t.items[1].total_price = 1250.5, 2.35, 1250.5 * 2.35
    _toplamlari_yenile(t)
    m2 = ' '.join(G._metin(G.pdf_uret(t)))
    # 1.250,5 kg × 2,704 $ = 3.381,35 $; 356,70 + 3.381,35 = 3.738,05 $
    assert '3.381,35 $' in m2 and 'Toplam (KDV hariç) 3.738,05 $' in m2, m2


def test_elle_degismis_tutar_eskisi_gibi_cevrilir():
    # kayittaki tutar miktar × fiyat degilse (eski/elle duzeltilmis kayit) tutar dogrudan cevrilir
    t = _gorselli(1)
    t.items[0].total_price = 300.0  # 1.000 × 0,31 = 310 olmaliydi
    t.subtotal, t.vat_amount, t.value = 300.0, 60.0, 360.0
    m = ' '.join(G._metin(G.pdf_uret(t)))
    assert '345,17 $' in m, m  # 300 × 57,85 / 50,28
