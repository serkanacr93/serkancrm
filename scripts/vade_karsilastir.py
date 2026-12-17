"""Tahsilat Listesi vade kurali - eski / yeni karsilastirma (2026-12-13, Paket 52).

SADECE OKUR: veritabani baglantisi READ ONLY islemle acilir, hicbir kayit yazilmaz.

  python scripts/vade_karsilastir.py           -> vadesi gecen toplami ESKI kural (belge + 30 gun,
                                                  musteri vadesi yok) ve YENI kural (teklif > musteri
                                                  vade_gun > belge gunu) ile; musteri sayilari
  python scripts/vade_karsilastir.py --sayim   -> gercek kayit sayilari (migration oncesi/sonrasi
                                                  karsilastirmak icin; Customer.vade_gun gerekmez)

Kapsam: Tahsilat Listesi'nin admin gorunumu ('musteri_degil' haric tum musteriler).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from app import create_app, db  # noqa: E402

TABLOLAR = ['customer', 'deal', 'invoice', 'payment', 'daily_report', 'payment_reminder', 'company_settings']


def _salt_okuma():
    if db.engine.url.get_backend_name() == 'postgresql':
        db.session.execute(text('SET TRANSACTION READ ONLY'))


def sayim():
    _salt_okuma()
    for t in TABLOLAR:
        print(f'{t}: {db.session.execute(text(f"SELECT count(*) FROM {t}")).scalar()}')
    bozuk = db.session.execute(text(
        "SELECT count(*) FROM customer WHERE lower(first_name) = 'none' OR lower(last_name) = 'none'")).scalar()
    print(f"adi/soyadi 'None' metni olan musteri: {bozuk}")


def _ozet(satirlar):
    gorunen = [s for s in satirlar if s['customer'].status != 'musteri_degil']
    return {
        'musteri': len(gorunen),
        'toplam': round(sum(s['toplam_borc'] for s in gorunen), 2),
        'vadesi_gecen': round(sum(s['vadesi_gecen'] for s in gorunen), 2),
        'vadesi_gecen_musteri': sum(1 for s in gorunen if s['vadesi_gecen'] > 0.01),
        'vade_girilmemis_musteri': sum(1 for s in gorunen if s.get('vade_girilmemis')),
    }


def karsilastir():
    from app import acik_kalem
    _salt_okuma()
    yeni = _ozet(acik_kalem.tahsilat_listesi()[0])
    db.session.rollback()
    _salt_okuma()
    asil_varsayilan, asil_fonk = acik_kalem.VARSAYILAN_VADE_GUN, acik_kalem._vade_ve_kaynak
    try:
        acik_kalem.VARSAYILAN_VADE_GUN = 30  # eski kural: belge + 30 gun, musteri vadesi yoktu
        acik_kalem._vade_ve_kaynak = lambda deal, baz, customer=None: asil_fonk(deal, baz, None)
        eski = _ozet(acik_kalem.tahsilat_listesi()[0])
    finally:
        acik_kalem.VARSAYILAN_VADE_GUN, acik_kalem._vade_ve_kaynak = asil_varsayilan, asil_fonk
    print(f"{'':26}{'ESKI (belge+30 gun)':>22}{'YENI':>16}{'FARK':>16}")
    for anahtar, ad in [('musteri', 'Acik borclu musteri'), ('toplam', 'Toplam alacak (TL)'),
                        ('vadesi_gecen', 'Vadesi gecen (TL)'), ('vadesi_gecen_musteri', 'Vadesi gecen musteri'),
                        ('vade_girilmemis_musteri', 'Vade girilmemis musteri')]:
        bicim = ',.2f' if anahtar in ('toplam', 'vadesi_gecen') else 'd'
        print(f'{ad:26}{eski[anahtar]:>22{bicim}}{yeni[anahtar]:>16{bicim}}{yeni[anahtar] - eski[anahtar]:>+16{bicim}}')


if __name__ == '__main__':
    app = create_app()
    with app.app_context():
        try:
            sayim() if '--sayim' in sys.argv else karsilastir()
        finally:
            db.session.rollback()
