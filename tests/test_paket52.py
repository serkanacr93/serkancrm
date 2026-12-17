"""Paket 52 (2026-12-13): Tahsilat Listesi eksikleri.

(1) Vade sırası: teklifte bakiye_tarihi > teklifte odeme_vade_gun > müşterinin vade_gun'u >
    belge günü. Sabit 30 gün varsayılanı kalktı (Serkan'ın kararı); VARSAYILAN_VADE_GUN = 30
    yapılınca eski davranış döner. Vadesi ne teklifte ne müşteride olan kalem "vade girilmemiş".
(3)(4) Son arama notu özeti, ödeme sözü / tekrar ara -> "Bugün aranacak".
(5) Döviz kırılımı, (6) Ara (tel:) linki, (7) Excel sütunları, müşteri vade günü formu.

VERİTABANINA DOKUNMAZ: kayıtlar bellekte SimpleNamespace ile kurulur, sorgu yapan iki
fonksiyon (son_aramalar / acik_sozler) testte sahte sözlükle değiştirilir. Sayfa, sorgu
sayısı ve tıklama kontrolleri geçici SQLite'ta yapıldı (p52_olcum.py / p52_ekran.py).
Çalıştırma: pytest tests/test_paket52.py
"""
import os
import re
import sys
from datetime import date, timedelta
from types import SimpleNamespace as NS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import acik_kalem, tahsilat_ek  # noqa: E402
from app.routes import _parse_vade_gun  # noqa: E402

BAZ = date(2026, 11, 1)


def _deal(bakiye_tarihi=None, odeme_vade_gun=None):
    return NS(bakiye_tarihi=bakiye_tarihi, odeme_vade_gun=odeme_vade_gun)


def _oku(*yol):
    with open(os.path.join(ROOT, *yol), encoding='utf-8') as f:
        return f.read()


# ---------- (1) vade sırası ----------

def test_vade_sirasi_teklif_musteri_belge():
    musteri = NS(vade_gun=45)
    # teklifte bakiye tarihi her şeyin önünde
    assert acik_kalem._vade_ve_kaynak(_deal(date(2026, 12, 20), 60), BAZ, musteri) == (date(2026, 12, 20), 'teklif')
    # teklifte vade günü müşterinin önünde
    assert acik_kalem._vade_ve_kaynak(_deal(odeme_vade_gun=60), BAZ, musteri) == (BAZ + timedelta(days=60), 'teklif')
    # teklifte vade yok -> müşterinin vade günü
    assert acik_kalem._vade_ve_kaynak(_deal(), BAZ, musteri) == (BAZ + timedelta(days=45), 'musteri')
    assert acik_kalem._vade_ve_kaynak(None, BAZ, musteri) == (BAZ + timedelta(days=45), 'musteri')
    # hiçbiri yok -> vade = belge günü (30 gün varsayılanı YOK)
    assert acik_kalem.VARSAYILAN_VADE_GUN is None
    assert acik_kalem._vade_ve_kaynak(None, BAZ, NS(vade_gun=None)) == (BAZ, 'belge')
    assert acik_kalem._vade_ve_kaynak(_deal(), BAZ, None) == (BAZ, 'belge')


def test_pesin_sifir_gun_girilmis_sayilir():
    # 0 = peşin: "girilmemiş" DEĞİL, vade belge günü ama kaynağı müşteri / teklif
    assert acik_kalem._vade_ve_kaynak(None, BAZ, NS(vade_gun=0)) == (BAZ, 'musteri')
    assert acik_kalem._vade_ve_kaynak(_deal(odeme_vade_gun=0), BAZ, NS(vade_gun=30)) == (BAZ, 'teklif')


def test_eski_davranisa_donus_tek_satir(monkeypatch):
    monkeypatch.setattr(acik_kalem, 'VARSAYILAN_VADE_GUN', 30)
    assert acik_kalem._vade_ve_kaynak(None, BAZ, NS(vade_gun=None)) == (BAZ + timedelta(days=30), 'varsayilan')
    # eski _vade() imzası da aynı sonucu verir
    assert acik_kalem._vade(None, BAZ) == BAZ + timedelta(days=30)


def test_bos_sonucta_yeni_alanlar_var():
    s = acik_kalem._bos_sonuc(None)
    assert s['vade_girilmemis'] is False and s['doviz_acik'] == {}


def test_doviz_kalemi_para_birimi():
    assert acik_kalem._doviz('EUR', None) == 'EUR'
    assert acik_kalem._doviz('TRY', None) is None
    assert acik_kalem._doviz(None, NS(para_birimi='USD')) == 'USD'
    assert acik_kalem._doviz(None, NS(para_birimi='TRY')) is None


def test_musteri_vade_gunu_form_dogrulama():
    assert _parse_vade_gun('') == (None, True)
    assert _parse_vade_gun('0') == (0, True)
    assert _parse_vade_gun(' 45 ') == (45, True)
    assert _parse_vade_gun('999') == (999, True)
    for kotu in ('-1', '1000', 'otuz', '4.5'):
        assert _parse_vade_gun(kotu) == (None, False)


# ---------- (3)(4) son arama, söz, bugün aranacak ----------

def test_not_ozeti_60_karakter():
    assert tahsilat_ek.not_ozeti(None) == ''
    assert tahsilat_ek.not_ozeti('  Kısa\n not  ') == 'Kısa not'
    uzun = 'Ödeme için hafta sonunu bekliyor, perşembe tekrar aranacak; çek de verebilirmiş'
    ozet = tahsilat_ek.not_ozeti(uzun)
    assert ozet.endswith('…') and len(ozet) <= 61 and uzun.startswith(ozet[:-1])


def test_bugun_aranacak_soz_ve_tekrar_ara(monkeypatch):
    bugun = date(2026, 12, 13)
    dun, yarin = bugun - timedelta(days=1), bugun + timedelta(days=1)
    satirlar = [{'customer': NS(id=i)} for i in range(1, 7)]
    monkeypatch.setattr(tahsilat_ek, 'son_aramalar', lambda ids: {
        1: (dun, 'Perşembe ara', 'takip_edilecek', bugun),       # tekrar ara bugün
        2: (dun, '', 'ulasilamadi', yarin),                       # tekrar ara yarın -> değil
        3: (dun, 'not', 'tamamlandi', None),
        5: (bugun - timedelta(days=5), 'x', 'sonra_ara', dun),    # tekrar ara geçmiş
    })
    monkeypatch.setattr(tahsilat_ek, 'acik_sozler', lambda ids: {3: dun, 4: yarin, 5: bugun})
    sayi, soz, tekrar = tahsilat_ek.ek_bilgileri_ekle(satirlar, bugun)
    durum = {s['customer'].id: s['bugun_aranacak'] for s in satirlar}
    assert durum == {1: True, 2: False, 3: True, 4: False, 5: True, 6: False}
    assert (sayi, soz, tekrar) == (3, 2, 2)  # 5 numara hem söz hem tekrar ara - müşteri tekil sayılır
    s2 = satirlar[1]
    assert s2['son_arama']['not'] == '' and s2['son_arama']['durum'] == 'Ulaşılamadı'
    assert satirlar[5]['son_arama'] is None and satirlar[5]['soz_tarihi'] is None


# ---------- (5) döviz, (6) Ara linki ----------

def test_doviz_toplami():
    satirlar = [{'doviz_acik': {'EUR': 3200.0}}, {'doviz_acik': {}}, {'doviz_acik': {'EUR': 800.5, 'USD': 1000.0}}, {}]
    assert tahsilat_ek.doviz_toplami(satirlar) == {'EUR': 4000.5, 'USD': 1000.0}


def test_ara_linki():
    assert tahsilat_ek.tel_linki('0532 111 22 01') == 'tel:05321112201'
    assert tahsilat_ek.tel_linki('+49 151 2222 0104') == 'tel:+4915122220104'
    assert tahsilat_ek.tel_linki('0532 111 22 01 / 0533 222 33 44') == 'tel:05321112201'
    assert tahsilat_ek.tel_linki('', None, '0332 342 00 00') == 'tel:03323420000'
    assert tahsilat_ek.tel_linki('', '12') is None


# ---------- şablon / route / migration ----------

def test_sayfa_satir_butonlari_ve_bes_kutu():
    html = _oku('app', 'templates', 'tahsilat_listesi.html')
    for parca in ("filtre=('tumu' if filtre == 'bugun' else 'bugun')", 'value="bugun"', 'name="temsilci"',
                  "url_for('add_daily_report', customer_id=c.id)", "url_for('add_payment', customer_id=c.id)",
                  "url_for('customer_statement_pdf', id=c.id)", 's.tel_link', 'whatsapp-btn', 'vade girilmemiş',
                  'Arama kaydı yok', 'Söz: ', '{% block scripts %}', 'colspan="7"'):
        assert parca in html, parca
    # satır artık data-bs-toggle ile açılmıyor (butonlara basınca satır açılıyor, WhatsApp çalışmıyordu)
    satir = re.search(r'<tr class="th-satir"[^>]*>', html).group(0)
    assert 'data-bs-toggle' not in satir and 'data-hedef' in satir
    assert 'event.stopPropagation()' not in html
    assert html.count('class="col-6 col-lg"') == 4 and 'Bugün aranacak' in html


def test_excel_yeni_sutunlar_ve_route():
    kod = _oku('app', 'routes.py')
    assert "'Temsilci', 'Vade Günü', 'Son Arama Tarihi', 'Söz Tarihi'" in kod
    assert "elif filtre == 'bugun':" in kod
    assert "on_musteri=on_musteri" in kod


def test_musteri_formlari_vade_alani():
    for ad in ('add_customer.html', 'edit_customer.html'):
        assert 'name="vade_gun"' in _oku('app', 'templates', ad), ad
    assert "customer.vade_gun is not none" in _oku('app', 'templates', 'customer_detail.html')
    duzenle = _oku('app', 'templates', 'edit_customer.html')
    assert 'customer.first_name|temiz' in duzenle and 'customer.last_name|temiz' in duzenle


def test_migration_zinciri():
    kod = _oku('migrations', 'versions', 'e3b7c5a9d1f4_musteri_vade_gun.py')
    assert "revision = 'e3b7c5a9d1f4'" in kod and "down_revision = 'd5e8a1c3f7b2'" in kod
    assert "sa.Column('vade_gun', sa.Integer(), nullable=True)" in kod
