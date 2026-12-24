"""Paket 57 (2026-12-24): teklif PDF'inde boşluksuz düzen.
(1) üstteki 4pt sarı + 0.8pt antrasit çizgi arasında boş şerit yok;
(2) peşinat / bakiye planı ÖDEME ŞEKLİ kutusunun üstünde (GENEL TOPLAM altında tekrar yok);
    plan varken vade 'Peşin' ise 'Vade: Peşin' satırı yok; vade girildiyse satır kalır;
(3) MÜŞTERİYE AİT BİLGİLER ve ÖDEME ŞEKLİ kutuları aynı boyda;
(4) kalemde kağıt cinsi / baskı / ölçü tek satırda, ' · ' ile;
(5) tek sayfaya sığdırma: içerik bir sayfayı en fazla ~%15 aşıyorsa tek sayfaya orantılı
    küçültülür ve ortalanır; daha uzun teklif normal çok sayfalı akar; üç dövizli teklif dışarıda;
(6) teklif formlarında peşinat seçilip bakiye zamanı seçilmezse uyarı (kaydı engellemez).

VERİTABANINA DOKUNMAZ: teklifler bellekte SimpleNamespace ile kurulur (test_paket50 /
test_pdf_teklif_gorsel yardımcıları); tutarlar Deal.yeni_pesinat_tutari / yeni_bakiye_tutari
property'lerinin kendisiyle hesaplanır. Çalıştırma: pytest tests/test_paket57.py
"""
import io
import os
import re
import sys

import pdfplumber
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from app import pdf_utils  # noqa: E402
from app.models import Deal  # noqa: E402
import test_pdf_teklif_gorsel as G  # noqa: E402
import test_paket50 as P  # noqa: E402

CM = 28.3465


@pytest.fixture(autouse=True)
def _sahte_firma(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', P._firma)


@pytest.fixture
def olcek_kaydi(monkeypatch):
    """_tek_sayfaya_sigdir'in döndürdüğü ölçeği yakalar (None = dokunulmadı)."""
    kayit = []
    orj = pdf_utils._tek_sayfaya_sigdir

    def casus(elements, doc, **kw):
        sonuc = orj(elements, doc, **kw)
        kayit.append(sonuc[1])
        return sonuc
    monkeypatch.setattr(pdf_utils, '_tek_sayfaya_sigdir', casus)
    return kayit


def _pdf(d, lang='tr'):
    return pdf_utils._generate_deal_pdf_yeni(d, lang=lang).getvalue()


def _sayfalar(pdf):
    return G._metin(pdf)  # boşluklar (bölünmez dahil) tek boşluğa indirilmiş sayfa metinleri


def _vade(d, gun):
    d.odeme_vade_gun = gun
    d.vade_gun_metni = 'Peşin' if gun == 0 else f'{gun} gün'
    return d


def _plan_yeniden(d):
    d.yeni_pesinat_tutari = Deal.yeni_pesinat_tutari.fget(d)
    d.yeni_bakiye_tutari = Deal.yeni_bakiye_tutari.fget(d)
    return d


# ---------- (1) üst çizgi ----------

def test_ust_cizgiler_arasinda_bosluk_yok():
    with pdfplumber.open(io.BytesIO(_pdf(P._teklif()))) as belge:
        sayfa = belge.pages[0]
        genis = sorted((r for r in sayfa.rects if r['width'] > 14 * CM and r['top'] < 8 * CM), key=lambda r: r['top'])
        sari = [r for r in genis if abs(r['height'] - 4) < 0.3][0]
        antrasit = [r for r in genis if abs(r['height'] - 0.8) < 0.3][0]
        assert 0 <= antrasit['top'] - sari['bottom'] < 1.0, (sari['bottom'], antrasit['top'])


# ---------- (2) ödeme planı üst kutuda ----------

def test_plan_ust_kutuda_ve_tek_sefer():
    metin = _sayfalar(_pdf(_vade(P._teklif(deger=50, zaman='teslimde', tarihli=False), 0)))[0]
    assert 'Peşinat %50 · Sipariş onayında' in metin and 'Bakiye %50 · Teslimde' in metin
    assert metin.count('41.520,00 TL') == 2          # peşinat + bakiye, toplamın altında tekrar yok
    assert metin.index('Bakiye %50') < metin.index('ÜRÜN VE FİYAT') < metin.index('GENEL TOPLAM')
    assert 'Vade: Peşin' not in metin                 # %50 peşinatla çelişen satır yok


def test_vade_girildiyse_vade_satiri_kalir():
    d = _plan_yeniden(_vade(P._teklif(deger=30, zaman='vade_sonunda', tarihli=False), 30))
    metin = _sayfalar(_pdf(d))[0]
    assert 'Vade: 30 gün' in metin
    assert 'Peşinat %30 · Sipariş onayında' in metin and 'Bakiye %70 · Vade sonunda' in metin


def test_plan_yoksa_kutu_eskisi_gibi():
    for d in (P._teklif(tipi=None, deger=None, zaman=None), P._teklif(tipi='yok', deger=None, zaman=None)):
        metin = _sayfalar(_pdf(d))[0]
        assert 'Vade: Peşin' in metin
        assert 'Peşinat' not in metin and 'Bakiye' not in metin


def test_pesinatsiz_tamami_teslimde():
    metin = _sayfalar(_pdf(P._teklif(tipi='yok', deger=None, zaman='teslimde', tarihli=False)))[0]
    assert 'Tamamı · Teslimde 83.040,00 TL' in metin
    assert 'Vade: Peşin' not in metin


def test_ingilizce_plan_ust_kutuda():
    metin = _sayfalar(_pdf(P._teklif(), lang='en'))[0]
    assert 'Advance 30%' in metin and 'With order · 15.12.2026' in metin
    assert metin.index('Balance 70%') < metin.index('PRODUCT AND PRICE DETAILS') < metin.index('GRAND TOTAL')
    assert 'Payment due: Immediate' not in metin


def test_uc_dovizli_teklif_degismedi():
    sayfalar = _sayfalar(_pdf(P._uc_dovizli()))
    tum = ' '.join(sayfalar)
    assert 'ÖDEME PLANI' in sayfalar[-1]
    assert tum.count('Peşinat %30') == 1          # sadece imzaların üstündeki tabloda
    assert 'Vade: Peşin' in sayfalar[0]


# ---------- (3) kutular aynı boyda ----------

@pytest.mark.parametrize('d', [P._teklif(), P._teklif(tipi=None, deger=None, zaman=None)],
                         ids=['planli', 'plansiz'])
def test_ust_kutular_ayni_boyda(d):
    with pdfplumber.open(io.BytesIO(_pdf(d))) as belge:
        sayfa = belge.pages[0]
        y_urun = [w for w in sayfa.extract_words() if w['text'] == 'ÜRÜN'][0]['top']
        dikey = [ln for ln in sayfa.lines if abs(ln['x0'] - ln['x1']) < 0.2 and ln['top'] < y_urun]
        altlar = [ln['bottom'] for ln in dikey]
        assert len(dikey) >= 4                      # iki kutunun sol + sağ kenarları
        assert max(altlar) - min(altlar) < 0.6, sorted(set(round(a, 1) for a in altlar))


# ---------- (4) kalem detayı tek satırda ----------

def test_kalem_detayi_tek_satirda():
    k = G._kalem('Kare dipli kese 1000 gr', en='20', boy='30', korugu='10', termin=15)
    k.kagit_cinsi, k.renk = 'Kuşe', '1 RENK'
    metin = _sayfalar(_pdf(G._teklif([k])))[0]
    assert 'Kağıt cinsi: Kuşe · Baskı: 1 RENK · Ölçü: 20 × 30 × 10 cm' in metin


def test_kalem_detayi_sigmazsa_ayracta_kirilir():
    """Uzun detay ' · ' ayracında alt satıra geçer; 'Ölçü: 20 × | 30 cm' gibi ortadan bölünmez."""
    k = G._kalem('Kare dipli kese 1000 gr', en='20', boy='30', korugu='10', termin=15)
    k.kagit_cinsi, k.renk = 'Esmer Kraft', '2 renk baskı'
    metin = _sayfalar(_pdf(G._teklif([k])))[0]
    assert 'Kağıt cinsi: Esmer Kraft · Baskı: 2 renk baskı ·' in metin
    assert 'Ölçü: 20 × 30 × 10 cm' in metin


def test_kalem_detayi_baskisiz_koli_ve_bos_alanlar():
    k = G._kalem('Kare dipli kese 250 gr', en='12', boy=None)
    k.kagit_cinsi, k.renk, k.koli_tipi = None, None, 'baskisiz'
    metin = _sayfalar(_pdf(G._teklif([k])))[0]
    assert re.search(r'Ölçü: 12 cm · \S', metin), metin
    assert 'None' not in metin and 'Baskı:' not in metin


# ---------- (5) tek sayfaya sığdırma ----------

def test_kisa_teklif_kucultulmez(olcek_kaydi):
    sayfalar = _sayfalar(_pdf(P._teklif(n=4)))
    assert len(sayfalar) == 1 and olcek_kaydi[-1] is None


def test_biraz_tasan_teklif_tek_sayfaya_sigar_ve_ortalanir(olcek_kaydi):
    pdf = _pdf(P._teklif(n=7))
    sayfalar = _sayfalar(pdf)
    assert len(sayfalar) == 1
    assert pdf_utils._TEK_SAYFA_MIN_OLCEK <= olcek_kaydi[-1] < 1
    assert 'Sayfa 1/1' in sayfalar[0] and 'Müşteri onayı' in sayfalar[0] and 'GENEL TOPLAM' in sayfalar[0]
    assert G._cakismalar(pdf) == []
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        sayfa = belge.pages[0]
        icerik = [r for r in sayfa.rects + sayfa.lines if r['bottom'] < sayfa.height - 2.0 * CM]
        sol = min(r['x0'] for r in icerik)
        sag = sayfa.width - max(r['x1'] for r in icerik)
        assert abs(sol - sag) < 1.5, (sol, sag)      # küçültülen sayfa ortada
        assert sol >= 1.4 * CM - 0.6


def test_uzun_teklif_normal_cok_sayfa(olcek_kaydi):
    pdf = _pdf(P._teklif(n=16))
    sayfalar = _sayfalar(pdf)
    assert len(sayfalar) > 1 and olcek_kaydi[-1] is None
    assert 'Peşinat %30' in sayfalar[0] and 'Müşteri onayı' in sayfalar[-1]
    assert G._cakismalar(pdf) == []


def test_gorselli_teklif_de_tek_sayfa(olcek_kaydi):
    """test_pdf_teklif_gorsel S2 (3 kalem, 2'si görselli) eskiden 2 sayfaydı: alt blok 2. sayfaya
    atlıyor, 1. sayfanın altı boş kalıyordu."""
    pdf = _pdf(G.senaryolar()['S2'])
    assert len(_sayfalar(pdf)) == 1 and olcek_kaydi[-1] is not None
    assert G._cakismalar(pdf) == []


def test_sigdirma_esik_ve_hata_guvenligi():
    doc = pdf_utils.SimpleDocTemplate(io.BytesIO(), pagesize=pdf_utils.A4, topMargin=1.6 * CM, bottomMargin=2.0 * CM)
    kisa = [pdf_utils.Spacer(1, 100)]
    assert pdf_utils._tek_sayfaya_sigdir(kisa, doc) == (kisa, None)
    uzun = [pdf_utils.Spacer(1, doc.height * 1.5)]                   # %33 küçültme gerekirdi: dokunma
    assert pdf_utils._tek_sayfaya_sigdir(uzun, doc) == (uzun, None)
    biraz = [pdf_utils.Spacer(1, doc.height * 1.05)]
    yeni, olcek = pdf_utils._tek_sayfaya_sigdir(biraz, doc)
    assert len(yeni) == 1 and 0.85 <= olcek < 1

    class Bozuk(pdf_utils.Flowable):
        def wrap(self, *a):
            raise RuntimeError('ölçülemedi')
    bozuk = [Bozuk()]
    assert pdf_utils._tek_sayfaya_sigdir(bozuk, doc) == (bozuk, None)   # hata -> eski akış


# ---------- (6) formda bakiye zamanı uyarısı ----------

@pytest.mark.parametrize('sablon', ['add_deal.html', 'edit_deal.html'])
def test_formda_bakiye_zamani_uyarisi(sablon):
    with open(os.path.join(ROOT, 'app', 'templates', sablon), encoding='utf-8') as f:
        html = f.read()
    assert 'id="bakiye_zamani_uyari"' in html
    scripts = html[html.index('{% block scripts %}'):]
    assert 'window.bakiyeZamaniUyari = function' in scripts         # yeni JS {% block scripts %} içinde
    fonk = scripts[scripts.index('window.bakiyeZamaniUyari = function'):]
    fonk = fonk[:fonk.index('};')]
    assert 'disabled' not in fonk                                      # kaydı engellemez
    guncelle = html[html.index('function updateOdemeSekli'):]
    assert 'window.bakiyeZamaniUyari()' in guncelle[:guncelle.index('\n}\n')]
