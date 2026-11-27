"""Paket 44 (2026-11-27): dovizli teklif "Yalnız:" satiri - GBP ve Turkce
buyuk İ. DB/app baglamina ihtiyac yok: pytest tests/test_doviz_yaziyla.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.pdf_utils import tutar_yaziyla, tutar_yaziyla_doviz, _kur_adi_yeni


def test_iki_turkce_buyuk_i():
    # eskiden 'Iki bin Türk Lirası' (noktasiz I) yaziyordu
    assert tutar_yaziyla(2000) == 'İki bin Türk Lirası'
    assert tutar_yaziyla(2.5) == 'İki Türk Lirası elli Kuruş'


def test_gbp_tam():
    # eskiden '... Türk Lirası' yaziyordu (GBP tanimli degildi)
    assert tutar_yaziyla_doviz(2928, 'GBP') == 'İki bin dokuz yüz yirmi sekiz İngiliz Sterlini'


def test_gbp_peni():
    assert tutar_yaziyla_doviz(12.5, 'GBP') == 'On iki İngiliz Sterlini elli Peni'


def test_usd_eur_degismedi():
    assert tutar_yaziyla_doviz(6528, 'USD') == 'Altı bin beş yüz yirmi sekiz ABD Doları'
    assert tutar_yaziyla_doviz(1.25, 'EUR') == 'Bir Euro yirmi beş Sent'


def test_try_ve_bilinmeyen_tl_yazar():
    assert tutar_yaziyla_doviz(58200, 'TRY') == tutar_yaziyla(58200) == 'Elli sekiz bin iki yüz Türk Lirası'
    assert tutar_yaziyla_doviz(10, 'CHF') == 'On Türk Lirası'


def test_kur_adi_dil():
    assert _kur_adi_yeni() == 'döviz satış'
    assert _kur_adi_yeni('en') == 'forex selling'
