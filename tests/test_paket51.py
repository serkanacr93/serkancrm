"""Paket 51 (2026-12-13): telefonda sayfanin yana tasmasi (Teklifler basligi, sayfa
numaralari), sagdaki yan sekmelerin (ÖZET PANEL / SİPARİŞLER) icerigin sag kenarini
ortmesi ve smoke testin canli veriye yazmamasi.

VERITABANINA DOKUNMAZ - dosya iceriklerini ve smoke_test modulunu kontrol eder.
Gorsel olcum (390 px'te sayfa genisligi = ekran genisligi; 1440 px'te tablonun sag
kenari yan sekmenin solunda) sohbetteki Claude tarafindan Playwright ile yapildi.
Calistirma: pytest tests/test_paket51.py
"""
import importlib.util
import os
import re
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _oku(yol):
    return open(os.path.join(ROOT, yol), encoding='utf-8').read()


def _smoke_modulu():
    try:
        import playwright.sync_api  # noqa: F401  (PC'de kurulu)
    except ImportError:  # kurulu degilse sadece import icin bos taklit
        sahte = types.ModuleType('playwright.sync_api')
        sahte.sync_playwright = None
        sys.modules.setdefault('playwright', types.ModuleType('playwright'))
        sys.modules['playwright.sync_api'] = sahte
    spec = importlib.util.spec_from_file_location('smoke_test_p51', os.path.join(ROOT, 'tests', 'smoke_test.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_teklifler_basligi_telefonda_alt_satira_gecer():
    s = _oku('app/templates/deals.html')
    baslik = s[s.index('{% block content %}'):s.index('<ul class="nav nav-tabs')]
    assert '<div class="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-4">' in baslik
    assert '<div class="d-flex flex-wrap align-items-center gap-2">' in baslik


def test_sayfa_numaralari_alt_satira_gecer():
    css = _oku('app/static/css/style.css')
    assert re.search(r"\.pagination\s*\{[^}]*flex-wrap:\s*wrap", css)


def test_yan_sekme_varsa_icerige_sag_bosluk():
    css = _oku('app/static/css/style.css')
    base = _oku('app/templates/base.html')
    assert re.search(r"\.container-fluid\.crm-yan-sekmeli\s*\{\s*padding-right:\s*46px", css)
    assert re.search(r"@media \(max-width: 767\.98px\)\s*\{\s*\.container-fluid\.crm-yan-sekmeli\s*\{\s*padding-right:\s*38px", css)
    satir = [l for l in base.splitlines() if 'container-fluid py-4' in l]
    assert len(satir) == 1 and 'crm-yan-sekmeli' in satir[0] and 'siparisler_sidebar' in satir[0]


def test_smoke_test_varsayilan_olarak_yazan_sayfalari_acmaz():
    m = _smoke_modulu()
    assert m.YAZAN_SAYFALAR == ['/takip-modu', '/uretim-plani']
    assert not set(m.YAZAN_SAYFALAR) & set(m.STATIC_PAGES)
    for sayfa in ('/', '/daily-reports', '/deals', '/customers', '/settings', '/reminders'):
        assert sayfa in m.STATIC_PAGES
    assert len(m.STATIC_PAGES) == 41
    kaynak = _oku('tests/smoke_test.py')
    assert '"--yazan-sayfalar"' in kaynak and 'if args.yazan_sayfalar:' in kaynak
