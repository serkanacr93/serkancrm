"""
T.C. Merkez Bankasi gunluk doviz kurlari - Coklu Para Birimi (EUR/USD)
tekliflerinde gosterge kur olarak kullanilir.

TCMB'nin gunluk kur XML servisi kimlik dogrulama gerektirmez, gunde bir kez
(is gunlerinde ~15:30'da) guncellenir. Hafta sonu/resmi tatil gunlerinde bir
onceki is gununun kurunu dondurmeye devam eder - ayrica bir tarih kontrolu
gerekmez.
"""
import threading
import time

import requests
from xml.etree import ElementTree

TCMB_URL = 'https://www.tcmb.gov.tr/kurlar/today.xml'
# 2026-12-01 (Paket 47): 5 sn yetmiyordu - TCMB 28.11'de 9,5 sn'de yanit verdi, uc kur
# birden alinamadi. Basarili yanit ONBELLEK_SN boyunca saklanir (TCMB gunde bir kez,
# ~15:30'da gunceller): teklif formundaki uc kur (USD/EUR/GBP) TEK indirmeyle gelir.
# Basarisiz deneme HATA_BEKLEME_SN boyunca tekrarlanmaz - TCMB cevap vermezken her
# istek 12 sn beklemesin.
REQUEST_TIMEOUT = 12
ONBELLEK_SN = 600
HATA_BEKLEME_SN = 60

_kilit = threading.Lock()
_onbellek = {'kurlar': None, 'zaman': None, 'hata_zaman': None}


def _onbellegi_temizle():
    """Testler icin: saklanan kurlari ve son hata zamanini siler."""
    with _kilit:
        _onbellek.update(kurlar=None, zaman=None, hata_zaman=None)


def _tcmb_kurlari():
    """today.xml'deki tum kurlar: {'USD': 50.69, 'EUR': ..., ...} (ForexSelling).
    Ayni anda gelen istekler kilitte bekler, indirmeyi biri yapar, digerleri
    saklanan sonucu kullanir. Hata olursa None (hata firlatmaz)."""
    with _kilit:
        simdi = time.monotonic()
        if _onbellek['kurlar'] is not None and simdi - _onbellek['zaman'] < ONBELLEK_SN:
            return _onbellek['kurlar']
        if _onbellek['hata_zaman'] is not None and simdi - _onbellek['hata_zaman'] < HATA_BEKLEME_SN:
            return None
        try:
            resp = requests.get(TCMB_URL, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            root = ElementTree.fromstring(resp.content)
            kurlar = {}
            for currency in root.findall('Currency'):
                kod = (currency.get('CurrencyCode') or '').upper()
                selling = currency.findtext('ForexSelling')
                if kod and selling:
                    try:
                        kurlar[kod] = float(selling.replace(',', '.'))
                    except ValueError:
                        pass
            if not kurlar:
                raise ValueError('TCMB yanitinda kur yok')
            _onbellek.update(kurlar=kurlar, zaman=time.monotonic(), hata_zaman=None)
            return kurlar
        except Exception:
            _onbellek['hata_zaman'] = time.monotonic()
            return None


def fetch_tcmb_rate(currency_code):
    """Verilen doviz kodu (EUR/USD/GBP) icin TCMB doviz satis kurunu (1 birim
    dovizin kac TL ettigini) doner. TRY icin her zaman 1.0. Ag hatasi, XML
    ayristirma hatasi veya kod bulunamazsa None doner - cagiran taraf bunu
    'kur otomatik alinamadi, elle girin' olarak ele almali, hicbir zaman
    hata firlatmaz (form akisini kesmemesi icin)."""
    currency_code = (currency_code or '').upper()
    if currency_code == 'TRY':
        return 1.0
    kurlar = _tcmb_kurlari()
    return kurlar.get(currency_code) if kurlar else None
