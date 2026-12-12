"""Paket 48 (2026-12-03): Gunluk Rapor durum etiketleri tek listeden.

VERITABANINA DOKUNMAZ: modeller bellekte kurulur.
Calistirma: pytest tests/test_paket48.py
(Sayfa/route kontrolleri gecici SQLite'ta: p48_kontrol.py)
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.models import DailyReport  # noqa: E402


def test_bes_durum_dogru_etiketle():
    # eskiden sablon sadece tamamlandi / fiyat_verilecek'i taniyordu;
    # ulasilamadi ve sonra_ara "Takip Edilecek" gorunuyordu
    assert [d[1] for d in DailyReport.DURUMLAR] == ['Tamamlandı', 'Fiyat Verilecek', 'Takip Edilecek', 'Ulaşılamadı', 'Sonra Ara']
    assert [d[2] for d in DailyReport.DURUMLAR] == ['TM', 'FV', 'TE', 'UL', 'SA']  # gorusme formundaki kisa kodlar
    for durum in DailyReport.DURUMLAR:
        assert DailyReport(status=durum[0]).durum_bilgisi == durum


def test_bilinmeyen_durum_eskisi_gibi_takip_edilecek():
    assert DailyReport(status=None).durum_bilgisi[1] == 'Takip Edilecek'
    assert DailyReport(status='eski_bir_deger').durum_bilgisi[1] == 'Takip Edilecek'
