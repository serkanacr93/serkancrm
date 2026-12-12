"""Paket 49 (2026-12-03): Gunluk Gorusme Takip Formu yeniden tasarimi -
yazicida net cikan koyu cizgiler, isaret kutulari, hedef daireleri, gun sonu ozeti.

VERITABANINA DOKUNMAZ: firma ayarlari taklit edilir.
Calistirma: pytest tests/test_paket49.py
(Bildirim / prim sayisi kontrolleri gecici SQLite'ta: p49_kontrol.py)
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
import test_pdf_teklif_gorsel as G  # noqa: E402


@pytest.fixture(autouse=True)
def _sahte_firma(monkeypatch):
    monkeypatch.setattr(pdf_utils, '_get_company_settings_for_pdf', G._firma)


def _form(satirlar):
    pdf = pdf_utils.generate_gorusme_formu_pdf(satirlar, date(2026, 12, 4), 'Serkan Acar').getvalue()
    with pdfplumber.open(io.BytesIO(pdf)) as belge:
        sayfa = belge.pages[0]
        return pdf, len(belge.pages), sayfa.extract_text() or '', list(sayfa.lines)


def _satirlar(n=20):
    return [{'firma': f'TEST Firma {i} Kuruyemiş Gıda Ambalaj Sanayi ve Ticaret Ltd. Şti.', 'yetkili': 'Ahmet Yılmaz',
             'telefon': '0532 000 00 00', 'neden': f'{60 + i} gün sessiz · son sipariş 18.09.2026'} for i in range(n)]


def test_cizgiler_koyu_ve_yeterince_kalin():
    # eskiden tablo cizgileri 0,4 pt acik gri (#9E9E9E) idi - cikti da soluk gorunuyordu
    _, _, _, cizgiler = _form(_satirlar())
    tablo_cizgileri = [c for c in cizgiler if not (c.get('stroking_color') and len(c['stroking_color']) == 3
                                                  and c['stroking_color'][0] > 0.9 and c['stroking_color'][2] < 0.3)]  # sari vurgu haric
    assert len(tablo_cizgileri) > 50  # ReportLab izgarayi uzun parcalar halinde cizer
    for c in tablo_cizgileri:
        renk = c.get('stroking_color') or (0,)
        assert max(renk) <= 0.36, renk          # #5C5C5C'den acik cizgi yok
        assert c['linewidth'] >= 0.55, c['linewidth']


def test_isaret_kutulari_hedef_ve_ozet():
    pdf, sayfa_sayisi, metin, _ = _form(_satirlar())
    assert sayfa_sayisi == 1
    for parca in ('ŞEKİL', 'KONU', 'SONUÇ', 'HEDEF: 20', 'GÜN SONU', 'Görüşme notu / sonraki adım',
                  'Yarın ilk aranacaklar', 'Kontrol / imza', 'Tarih: 04.12.2026', 'Hazırlayan: Serkan Acar'):
        assert parca in metin, parca
    # Sonuc kodlari CRM'deki Gunluk Rapor durumlariyla ayni ve satir sonunda bolunmuyor
    for cift in ('TM = Tamamlandı', 'FV = Fiyat verilecek', 'TE = Takip edilecek', 'UL = Ulaşılamadı', 'SA = Sonra ara'):
        assert cift in metin, cift
    assert 'TEST Firma 19' in metin and 'TEST Firma 20' not in metin  # sadece ilk 20 musteri
    assert G._cakismalar(pdf) == []  # yazilar ust uste binmiyor


def test_bos_form_tek_sayfa():
    _, sayfa_sayisi, metin, _ = _form([])
    assert sayfa_sayisi == 1 and 'TEST' not in metin and 'GÜNLÜK GÖRÜŞME TAKİP FORMU' in metin
