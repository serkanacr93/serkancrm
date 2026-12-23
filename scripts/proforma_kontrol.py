"""Teslim proformasi (2026-12-17, Paket 53) - yayin oncesi/sonrasi kontrol.

SADECE OKUR: veritabani baglantisi READ ONLY islemle acilir, hicbir kayit yazilmaz.

  python scripts/proforma_kontrol.py --sayim   -> gercek kayit sayilari (migration oncesi/sonrasi
                                                  karsilastirmak icin; yeni kolonlar gerekmez)
  python scripts/proforma_kontrol.py           -> migration sonrasi: shipment.proforma_* kolonlari,
                                                  proforma sayisi, borc kurali duzeltmesi (proforma
                                                  yokken BOS olmali), Tahsilat Listesi toplami ve
                                                  musteri bakiyeleriyle tutarlilik
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from app import create_app, db  # noqa: E402

TABLOLAR = ['customer', 'deal', 'invoice', 'payment', 'production', 'production_item', 'shipment',
            'shipment_item', 'payment_reminder', 'company_settings']


def _salt_okuma():
    if db.engine.url.get_backend_name() == 'postgresql':
        db.session.execute(text('SET TRANSACTION READ ONLY'))


def sayim():
    _salt_okuma()
    for t in TABLOLAR:
        print(f'{t}: {db.session.execute(text(f"SELECT count(*) FROM {t}")).scalar()}')
    for durum, adet in db.session.execute(text(
            'SELECT coalesce(status, \'(bos)\'), count(*) FROM production_item GROUP BY 1 ORDER BY 1')).all():
        print(f'production_item.status {durum}: {adet}')
    for kaynak, adet in db.session.execute(text(
            'SELECT source_type, count(*) FROM payment_reminder GROUP BY 1 ORDER BY 1')).all():
        print(f'payment_reminder.source_type {kaynak}: {adet}')


def kontrol():
    from app import acik_kalem
    from app.models import Customer
    from app.proforma import faturasiz_siparis_duzeltmesi
    _salt_okuma()
    kolonlar = [r[0] for r in db.session.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'shipment' "
        "AND column_name LIKE 'proforma%' ORDER BY 1")).all()]
    print(f'shipment proforma kolonlari: {kolonlar}')
    dolu = db.session.execute(text('SELECT count(*) FROM shipment WHERE proforma_tarihi IS NOT NULL')).scalar()
    print(f'proforma (proforma_tarihi dolu sevkiyat): {dolu}')
    print(f'borc kurali duzeltmesi (proforma yokken bos olmali): {faturasiz_siparis_duzeltmesi()}')
    satirlar, ozet = acik_kalem.tahsilat_listesi()
    gorunen = [s for s in satirlar if s['customer'].status != 'musteri_degil']
    toplam = round(sum(s['toplam_borc'] for s in gorunen), 2)
    print(f'Tahsilat Listesi: {len(gorunen)} musteri, toplam alacak {toplam:,.2f} TL, '
          f'vadesi gecen {round(sum(s["vadesi_gecen"] for s in gorunen), 2):,.2f} TL')
    fark = []
    for s in gorunen:
        c = Customer.query.get(s['customer'].id)
        if abs(c.balance - (s['toplam_borc'] - s['fazla_odeme'])) > 0.01:
            fark.append((c.id, c.display_name, c.balance, s['toplam_borc']))
    print(f'musteri bakiyesi ile tahsilat hesabi farkli olan musteri: {len(fark)} {fark[:5]}')


if __name__ == '__main__':
    app = create_app()
    with app.app_context():
        try:
            sayim() if '--sayim' in sys.argv else kontrol()
        finally:
            db.session.rollback()
