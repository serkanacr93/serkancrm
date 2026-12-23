"""Paket 55 (2026-12-23): telefonda SİPARİŞLER yan sekmesi kartlarin sag kenarini ortuyordu.

VERITABANINA DOKUNMAZ - sadece style.css icerigini kontrol eder. Gorsel olcum (390 px'te
sekme 49 -> 33 px, kart sag kenari ile sekme arasinda 9 px bosluk; 1440 px'te 51 -> 36 px,
10 px bosluk) sohbetteki Claude tarafindan Playwright ile yapildi.
Calistirma: pytest tests/test_paket55.py
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = open(os.path.join(ROOT, 'app', 'static', 'css', 'style.css'), encoding='utf-8').read()


def test_rozet_dikey_yaziya_gore_dar():
    kurallar = re.findall(r'\.crm-side-panel-badge\s*\{([^}]*)\}', CSS)
    assert kurallar[-1].replace(' ', '') == 'padding:6px1px;margin-left:0;margin-top:4px;'


def test_telefonda_yan_sekme_boslugu_42px_ve_en_sonda():
    i_eski = CSS.index('.container-fluid.crm-yan-sekmeli { padding-right: 38px; }')
    i_yeni = CSS.index('.container-fluid.crm-yan-sekmeli { padding-right: 42px; }')
    assert i_yeni > i_eski  # sonra gelen kural gecerli
