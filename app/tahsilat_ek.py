"""Tahsilat Listesi ek bilgileri (2026-12-13, Paket 52).

SADECE OKUR. Listedeki musteriler icin temsilci, son arama notu, odeme sozu
ve "bugun aranacak" bilgisini SABIT sayida sorguyla toplar (musteri basina
sorgu YOK). Borc / vade hesabi app/acik_kalem.py'de kalir - burada hesap
yapilmaz, sadece gosterim bilgisi eklenir.

- Son arama: musteriye bagli (customer_id) en son DailyReport (tarih, sonra
  id). Tek sorgu (pencere fonksiyonu).
- Tekrar ara: o SON kaydin tekrar_ara_tarihi. Musteri sonradan tekrar
  arandiysa (yeni kayit tekrar ara tarihi tasimiyorsa) eski tarih sayilmaz.
- Soz: PaymentReminder status='soz_verildi' olan acik sozlerin EN ERKEN
  promised_date'i. Yeni alan acilmadi.
- Bugun aranacak: soz tarihi bugun/gecmis YA DA tekrar ara tarihi
  bugun/gecmis (musteri tekil).
"""
import re

from app import db
from app.models import DailyReport, Payment, PaymentReminder, Customer

NOT_UZUNLUK = 60


def not_ozeti(metin, uzunluk=NOT_UZUNLUK):
    """Notun ilk ~60 karakteri: satir sonlari / fazla bosluk teke iner,
    uzunsa kelime sinirinda kesilip '…' eklenir."""
    metin = re.sub(r'\s+', ' ', metin or '').strip()
    if len(metin) <= uzunluk:
        return metin
    kesik = metin[:uzunluk]
    bosluk = kesik.rfind(' ')
    if bosluk >= uzunluk * 2 // 3:
        kesik = kesik[:bosluk]
    return kesik.rstrip(' ,.;:-–') + '…'


def tel_linki(*telefonlar):
    """Ilk dolu telefondan tel: linki. Alana birden fazla numara yazilmissa
    (/ , ; ile) ilki alinir; rakam ve basta + disindaki karakterler atilir.
    7 haneden kisa ya da bos ise None."""
    for tel in telefonlar:
        ilk = re.split(r'[/,;|]', tel or '')[0].strip()
        temiz = ('+' if ilk.startswith('+') else '') + re.sub(r'\D', '', ilk)
        if len(temiz.lstrip('+')) >= 7:
            return 'tel:' + temiz
    return None


def doviz_toplami(satirlar):
    """{'EUR': 3200.0, ...} - satirlarin dovizli acik kalemlerinin orijinal
    tutarlari toplami (TL hesabi degismez, sadece kirilim)."""
    toplam = {}
    for s in satirlar:
        for pb, tutar in (s.get('doviz_acik') or {}).items():
            toplam[pb] = round(toplam.get(pb, 0.0) + tutar, 2)
    return toplam


def son_aramalar(customer_ids):
    """{customer_id: (tarih, notlar, status, tekrar_ara_tarihi)} - TEK sorgu."""
    if not customer_ids:
        return {}
    sira = db.func.row_number().over(
        partition_by=DailyReport.customer_id,
        order_by=(DailyReport.report_date.desc(), DailyReport.id.desc()),
    ).label('sira')
    alt = (db.session.query(DailyReport.customer_id.label('cid'), DailyReport.report_date.label('tarih'),
                            DailyReport.notes.label('notlar'), DailyReport.status.label('durum'),
                            DailyReport.tekrar_ara_tarihi.label('tekrar'), sira)
           .filter(DailyReport.customer_id.in_(list(customer_ids)))
           .subquery())
    satirlar = db.session.query(alt.c.cid, alt.c.tarih, alt.c.notlar, alt.c.durum, alt.c.tekrar).filter(alt.c.sira == 1).all()
    return {r.cid: (r.tarih, r.notlar, r.durum, r.tekrar) for r in satirlar}


def acik_sozler(customer_ids):
    """{customer_id: en erken promised_date} - acik (status='soz_verildi') sozler, TEK sorgu."""
    if not customer_ids:
        return {}
    satirlar = (db.session.query(PaymentReminder.customer_id, db.func.min(PaymentReminder.promised_date))
                .filter(PaymentReminder.customer_id.in_(list(customer_ids)),
                        PaymentReminder.status == 'soz_verildi',
                        PaymentReminder.promised_date.isnot(None))
                .group_by(PaymentReminder.customer_id).all())
    return dict(satirlar)


def ek_bilgileri_ekle(satirlar, bugun):
    """Satirlara son_arama / soz_tarihi / tekrar_ara / bugun_aranacak ekler.
    Sabit 2 sorgu. Donus: (bugun aranacak musteri sayisi, soz sayisi, tekrar ara sayisi)."""
    ids = [s['customer'].id for s in satirlar]
    aramalar = son_aramalar(ids)
    sozler = acik_sozler(ids)
    etiketler = {d[0]: d[1] for d in DailyReport.DURUMLAR}
    soz_sayi = tekrar_sayi = bugun_sayi = 0
    for s in satirlar:
        cid = s['customer'].id
        arama = aramalar.get(cid)
        if arama:
            tarih, notlar, durum, tekrar = arama
            s['son_arama'] = {'tarih': tarih, 'not': not_ozeti(notlar),
                              'durum': etiketler.get(durum, etiketler['takip_edilecek'])}
        else:
            s['son_arama'] = None
            tekrar = None
        s['soz_tarihi'] = sozler.get(cid)
        s['tekrar_ara'] = tekrar
        soz_gelmis = s['soz_tarihi'] is not None and s['soz_tarihi'] <= bugun
        tekrar_gelmis = tekrar is not None and tekrar <= bugun
        s['bugun_aranacak'] = soz_gelmis or tekrar_gelmis
        soz_sayi += soz_gelmis
        tekrar_sayi += tekrar_gelmis
        bugun_sayi += s['bugun_aranacak']
    return bugun_sayi, soz_sayi, tekrar_sayi


def bu_ay_tahsilat_temsilci(temsilci_id, bugun):
    """Admin temsilci filtresi secince 'Bu ay tahsil edilen' kutusu: o
    temsilcinin (owner_user_id; 'yok' = temsilcisiz) musterilerinden bu ay
    gelen odemeler. TEK sorgu. Donus: (toplam_tl, odeme_sayisi)."""
    q = (Payment.query.join(Customer, Customer.id == Payment.customer_id)
         .filter(Payment.status == 'odendi', Payment.payment_date >= bugun.replace(day=1),
                 Payment.payment_date <= bugun))
    q = q.filter(Customer.owner_user_id.is_(None)) if temsilci_id is None else q.filter(Customer.owner_user_id == temsilci_id)
    odemeler = q.all()
    return round(sum(float(p.tutar_tl or 0) for p in odemeler), 2), len(odemeler)
