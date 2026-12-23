"""Teslim proformasi (2026-12-17, Paket 53 - Serkan onayladi).

Siparisin teslim edilen kalemleri icin 'PROFORMA FATURA'. Kayit olarak mevcut
Shipment (sevkiyat) kullanilir: proforma_tarihi DOLU olan sevkiyat bir teslim
proformasidir; kalemleri ShipmentItem (sayilan adet x teklifteki birim fiyat).
Irsaliye ARANMAZ (Serkan'in karari). Teslim edilen kalem uretimden duser
(ProductionItem.status = 'teslim_edildi'); 'kalani sonra gonderilecek'
isaretlenen kalem acik kalir. Tum kalemler kapaninca uretim 'sevkiyat' olur.

BORC KURALI (Serkan'in acik karari: "Borc proforma tutari olsun"):
  faturasi ('fatura') kesilmemis kazanilan sipariste EN AZ BIR proforma varsa
  siparisin cari borcu proformalarin KDV dahil toplamidir (teslim edilmeyen
  kalem borc sayilmaz); proforma yoksa eski kural AYNEN (uretim Hazir/Sevkiyat
  ise teklifin tamami). Fatura kesilince proformalar devreden cikar.
  Kural TEK yerde: siparis_borc_tl(). Customer.total_uninvoiced_won, Cari Hesap
  Ozeti (faturasiz_siparis_duzeltmesi), cari ekstre ve tahsilat listesi
  (acik_kalem) hepsi buradan okur - ikinci bir hesap yolu yok. Hic proforma
  kesilmemisse sistem birebir eskisi gibi calisir.

Proforma belgesindeki on odeme / KALAN ODEME / gecmis borc / toplam borc
rakamlari acik_kalem.hesapla() (Tahsilat Listesi'nin kendi hesabi) ile ayni
kaynaktan gelir: siparise bagli odemeler o siparisin proformalarina tarih
sirasiyla duser; 'On odeme' = proforma tarihine kadar (dahil) alinan kisim,
sonra alinan kisim 'Sonradan odenen' satirinda gorunur.
"""
from datetime import date

from app import db
from app.models import Deal, Invoice, Payment, Production, Shipment

KALEM_KAPALI = 'teslim_edildi'  # ProductionItem.status - kalem teslim edildi, uretimden dustu


def proforma_no(shipment):
    return f'PRF-{shipment.id:05d}'


def deal_pb(deal):
    pb = getattr(deal, 'para_birimi', None)
    return pb if pb and pb != 'TRY' else 'TRY'


def birim_fiyat_siparis_pb(deal, deal_item):
    """Kalemin birim fiyati SIPARISIN para biriminde - Deal.calculate_totals ile
    ayni kural: TL teklifte kalem bazli dovizli fiyat (PAKET B4) teklifin
    kur_usd / kur_eur'su ile TL'ye cevrilir."""
    fiyat = float(deal_item.unit_price or 0)
    if deal_pb(deal) == 'TRY':
        ipb = getattr(deal_item, 'para_birimi', None)
        if ipb == 'USD' and getattr(deal, 'kur_usd', None):
            return fiyat * deal.kur_usd
        if ipb == 'EUR' and getattr(deal, 'kur_eur', None):
            return fiyat * deal.kur_eur
    return fiyat


def proforma_tutarlari(shipment, deal=None):
    """{'ara','kdv_orani','kdv','genel','pb','kur','genel_tl'} - kalemlerin
    (sayilan adet x birim fiyat) toplami + proformanin KDV orani. genel_tl:
    dovizli sipariste proforma kuruyla TL (kur yoksa Deal.deger_tl gibi aynen)."""
    deal = deal if deal is not None else shipment.production.deal
    ara = round(sum(float(i.total_price or 0) for i in shipment.items), 2)
    oran = shipment.proforma_kdv_orani
    if oran is None:
        oran = deal.vat_rate or 0
    oran = float(oran)
    kdv = round(ara * oran / 100, 2)
    genel = round(ara + kdv, 2)
    pb = deal_pb(deal)
    kur = shipment.proforma_kur if pb != 'TRY' else None
    genel_tl = round(genel * kur, 2) if (pb != 'TRY' and kur) else genel
    return {'ara': ara, 'kdv_orani': oran, 'kdv': kdv, 'genel': genel, 'pb': pb, 'kur': kur, 'genel_tl': genel_tl}


def deal_proformalari(deal_ids):
    """{deal_id: [Shipment, ...]} proforma tarihi sirali - sabit sorgu sayisi
    (proforma yoksa tek sorgu)."""
    from sqlalchemy.orm import contains_eager, selectinload
    ids = [d for d in set(deal_ids or []) if d]
    if not ids:
        return {}
    satirlar = (Shipment.query.join(Production, Shipment.production_id == Production.id)
                .options(contains_eager(Shipment.production), selectinload(Shipment.items))
                .filter(Production.deal_id.in_(ids), Shipment.proforma_tarihi.isnot(None)).all())
    sonuc = {}
    for s in sorted(satirlar, key=lambda x: (x.proforma_tarihi, x.id)):
        sonuc.setdefault(s.production.deal_id, []).append(s)
    return sonuc


def siparis_borc_tl(deal, proformalar):
    """Faturasi kesilmemis KAZANILAN siparisin cari borcu (TL). Cagiran,
    faturali ve kazanilan disi siparisleri zaten disarida birakir."""
    if proformalar:
        return round(sum(proforma_tutarlari(s, deal)['genel_tl'] for s in proformalar), 2)
    prod = getattr(deal, 'production', None)
    if prod is not None and prod.status in ('hazir', 'sevkiyat'):
        return float(deal.deger_tl or 0)
    return 0.0


def faturali_deal_subq():
    return db.session.query(Invoice.deal_id).filter(Invoice.type == 'fatura', Invoice.deal_id.isnot(None))


def proformali_deal_subq():
    return db.session.query(Production.deal_id).join(
        Shipment, Shipment.production_id == Production.id).filter(Shipment.proforma_tarihi.isnot(None))


def faturasiz_siparis_duzeltmesi():
    """Cari Hesap Ozeti'nin toplu (GROUP BY) hesabi icin: proformasi olan
    faturasiz kazanilan siparislerde ({customer_id: proforma borcu - eski kuralin
    saydigi}, {customer_id: en eski proforma tarihi}). Proforma yoksa iki bos
    sozluk (eski hesap AYNEN)."""
    prf_deal_ids = {d for (d,) in proformali_deal_subq().distinct().all()}
    if not prf_deal_ids:
        return {}, {}
    from sqlalchemy.orm import joinedload
    deals = (Deal.query.options(joinedload(Deal.production))
             .filter(Deal.id.in_(prf_deal_ids), Deal.stage == 'kazanilan', ~Deal.id.in_(faturali_deal_subq())).all())
    prf = deal_proformalari([d.id for d in deals])
    fark, en_eski = {}, {}
    for d in deals:
        eski = float(d.deger_tl or 0) if (d.production and d.production.status in ('hazir', 'sevkiyat')) else 0.0
        fark[d.customer_id] = round(fark.get(d.customer_id, 0.0) + siparis_borc_tl(d, prf.get(d.id)) - eski, 2)
        if prf.get(d.id):
            t = prf[d.id][0].proforma_tarihi
            if d.customer_id not in en_eski or t < en_eski[d.customer_id]:
                en_eski[d.customer_id] = t
    return fark, en_eski


def teslim_engeli(production):
    """Proforma kesilemiyorsa nedeni (metin), kesilebiliyorsa None."""
    deal = production.deal
    if deal is None:
        return 'Bu iş emri bir siparişe bağlı değil.'
    if production.status == 'iptal':
        return 'İptal edilmiş iş emrine proforma kesilmez.'
    if deal.stage != 'kazanilan':
        return 'Sipariş onaylı (kazanılan) değil.'
    if Invoice.query.filter_by(deal_id=deal.id, type='fatura').first() is not None:
        return 'Bu siparişin faturası kesilmiş — borç faturadan izleniyor, proforma gerekmez.'
    if production.status == 'sevkiyat':
        return 'Bu iş emri tamamen gönderilmiş (Sevkiyat) — açık kalem yok.'
    if not any(it.status != KALEM_KAPALI for it in production.items):
        return 'Tüm kalemler zaten teslim edildi.'
    return None


def onceden_teslim(production):
    """{production_item_id: daha once musteriye giden miktar} - _sevk_kalan_miktar
    ile ayni kural (manuel irsaliye + sevkiyat/proforma kalemleri)."""
    from app.kalem_belge import gonderilen_ozeti
    oz = gonderilen_ozeti([it.deal_item_id for it in production.items if it.deal_item_id])
    sonuc = {}
    for it in production.items:
        o = oz.get(it.deal_item_id) if it.deal_item_id else None
        sonuc[it.id] = float((o['manuel'] + o['sevkiyat']) if o else 0.0)
    return sonuc


def teslim_satirlari(production, onceden=None):
    """'Teslim et ve proforma kes' ekraninin satirlari (kalem kalem). Varsayilan
    sayilan adet = uretilen - daha once teslim (sayip duzeltirsiniz). Fiyati
    bulunamayan (teklif kalemi silinmis) kalem secilemez."""
    deal = production.deal
    if onceden is None:
        onceden = onceden_teslim(production)
    satirlar = []
    for it in sorted(production.items, key=lambda x: x.id or 0):
        di = next((x for x in deal.items if x.id == it.deal_item_id), None) if it.deal_item_id else None
        if di is None:
            # teklif onaydan sonra duzenlendiyse kalem yeniden olusmus olabilir (is_emri_kalem_bilgisi ile ayni)
            di = next((x for x in deal.items if x.description == it.description), None)
        if it.urun_tipi == 'ticaret':
            uretilen = float(it.planned_quantity or 0) if it.ticaret_durumu == 'teslime_hazir' else 0.0
        else:
            uretilen = float(it.produced_quantity or 0)
        once = float(onceden.get(it.id, 0.0))
        kalan = max(uretilen - once, 0.0)
        siparis = float(di.quantity) if (di is not None and di.quantity is not None) else float(it.planned_quantity or 0)
        kapali = (it.status == KALEM_KAPALI)
        secilebilir = di is not None and not kapali
        satirlar.append({
            'item': it, 'deal_item': di, 'siparis': siparis, 'uretilen': uretilen, 'onceden': once,
            'siparis_kalan': max(siparis - once, 0.0), 'varsayilan': kalan if secilebilir else 0.0,
            'fiyat': birim_fiyat_siparis_pb(deal, di) if di is not None else 0.0,
            'kapali': kapali, 'secilebilir': secilebilir, 'secili': secilebilir and kalan > 0.0005,
        })
    return satirlar


def siparis_odemeleri_tl(deal):
    """Siparise bagli 'odendi' odemelerin TL toplami (acik_kalem'deki bagli
    odeme kurali: Payment.deal_id ya da odemenin faturasinin siparisi)."""
    rows = (Payment.query.outerjoin(Invoice, Payment.invoice_id == Invoice.id)
            .filter(Payment.status == 'odendi', db.or_(Payment.deal_id == deal.id,
                                                        db.and_(Payment.deal_id.is_(None), Invoice.deal_id == deal.id))).all())
    return round(sum(float(p.tutar_tl or 0) for p in rows), 2)


def onizleme_on_odeme(deal):
    """Formdaki TAHMINI on odeme (siparisin para biriminde): siparise bagli
    odemeler - bu siparisin onceki proformalari (en az 0). Kesin rakam proforma
    belgesinde acik_kalem'den gelir."""
    onceki = deal_proformalari([deal.id]).get(deal.id, [])
    kalan_tl = max(siparis_odemeleri_tl(deal) - sum(proforma_tutarlari(s, deal)['genel_tl'] for s in onceki), 0.0)
    if deal_pb(deal) != 'TRY':
        kur = getattr(deal, 'kullanilan_kur', None)
        return round(kalan_tl / kur, 2) if kur else 0.0
    return round(kalan_tl, 2)


def _musteri_hesabi(customer_id, bugun=None):
    from app.acik_kalem import hesapla
    return hesapla([customer_id], bugun=bugun).get(customer_id)


def proforma_verisi(shipment, bugun=None, hesap=None):
    """PDF ve hatirlatma icin tek kaynak. Tutarlar siparisin para biriminde,
    cari kutusu TL. 'faturali': siparise sonradan fatura kesildiyse True (borc
    artik faturadan izlenir, proforma bilgi amacli)."""
    from app.acik_kalem import _vade_ve_kaynak
    deal = shipment.production.deal
    bugun = bugun or date.today()
    tut = proforma_tutarlari(shipment, deal)
    s = hesap if hesap is not None else _musteri_hesabi(deal.customer_id, bugun)
    tum = (s or {}).get('tum_kalemler', [])
    k = next((x for x in tum if x.get('tur') == 'proforma' and x.get('belge_id') == shipment.id), None)
    oran = (tut['genel'] / tut['genel_tl']) if tut['genel_tl'] else 1.0  # TL -> siparis para birimi
    if k is not None:
        on_tl = sum(t for (tarih, t) in k.get('izler', []) if tarih is None or tarih <= shipment.proforma_tarihi)
        odenen_tl = float(k['odenen'])
        on_tl = min(on_tl, odenen_tl)
        sonra_tl = max(odenen_tl - on_tl, 0.0)
        kalan_tl = max(float(k['kalan']), 0.0)
        vade, kaynak = k['vade'], k['vade_kaynak']
    else:
        on_tl = sonra_tl = 0.0
        kalan_tl = None
        vade, kaynak = _vade_ve_kaynak(deal, shipment.proforma_tarihi, deal.customer)
    acik = (s or {}).get('kalemler', [])
    gecmis_tl = round(sum(x['kalan'] for x in acik if x is not k), 2)
    return {
        'deal': deal, 'customer': deal.customer, 'tutar': tut, 'faturali': k is None,
        'on_odeme': round(on_tl * oran, 2), 'sonradan_odenen': round(sonra_tl * oran, 2),
        'kalan': round(kalan_tl * oran, 2) if kalan_tl is not None else None, 'kalan_tl': kalan_tl,
        'vade': vade, 'vade_kaynak': kaynak,
        'gecmis_borc_tl': gecmis_tl, 'toplam_borc_tl': round(float((s or {}).get('toplam_borc', 0.0)), 2),
        'fazla_odeme_tl': round(float((s or {}).get('fazla_odeme', 0.0)), 2), 'bugun': bugun,
    }


def proforma_ozetleri(production):
    """Uretim detayindaki 'Teslim ve Proforma' karti: en yeni ustte."""
    deal = production.deal
    liste = [s for s in production.shipments if s.proforma_tarihi]
    if not liste or deal is None:
        return []
    s = _musteri_hesabi(deal.customer_id)
    kmap = {k['belge_id']: k for k in (s or {}).get('tum_kalemler', []) if k.get('tur') == 'proforma'}
    bugun = date.today()
    out = []
    for sh in sorted(liste, key=lambda x: (x.proforma_tarihi, x.id), reverse=True):
        t = proforma_tutarlari(sh, deal)
        k = kmap.get(sh.id)
        oran = (t['genel'] / t['genel_tl']) if t['genel_tl'] else 1.0
        kalan = round(float(k['kalan']) * oran, 2) if k is not None else None
        out.append({'s': sh, 'no': proforma_no(sh), 'tutar': t, 'kalem_sayisi': len(sh.items),
                    'kalan': kalan, 'vade': k['vade'] if k is not None else None,
                    'gecikti': bool(k is not None and kalan and kalan > 0.01 and k['vade'] and k['vade'] < bugun)})
    return out
