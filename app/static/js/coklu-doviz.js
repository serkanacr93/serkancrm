/* 2026-11-27 (Paket 45) - Dovizli teklifte (USD/EUR/GBP) PDF'te fiyatlar
 * $ / € / £ olarak basilir. Bu dosya formdaki "PDF'te diger para birimleri"
 * kutusunu yonetir: teklifin kendi para birimi disindaki iki kuru gosterir,
 * zorunlu yapar ve TCMB'den doldurur. AYRI dosya - mevcut kur/toplam
 * kodlarina DOKUNMAZ; sadece #para_birimi degisimini ve #tcmb_fetch_btn
 * tiklamasini dinler (o dugmenin kendi isi - teklif kuru - aynen calisir). */
(function () {
    var pb = document.getElementById('para_birimi');
    var kutu = document.getElementById('coklu_doviz_box');
    if (!pb || !kutu) return;
    var bilgi = document.getElementById('coklu_doviz_info');
    var btn = document.getElementById('tcmb_fetch_btn');
    var anaKur = document.getElementById('kullanilan_kur');

    function alanlar() { return Array.prototype.slice.call(kutu.querySelectorAll('.cd-kur')); }
    function gorunenler() {
        return alanlar().filter(function (el) { return pb.value !== 'TRY' && el.dataset.kod !== pb.value; });
    }

    function guncelle() {
        var doviz = pb.value !== 'TRY';
        kutu.style.display = doviz ? '' : 'none';
        // TL karsiligi PDF'te her satirda yazsin diye dovizli teklifte teklif kuru da zorunlu
        if (anaKur) anaKur.required = doviz;
        alanlar().forEach(function (el) {
            var goster = doviz && el.dataset.kod !== pb.value;
            el.style.display = goster ? '' : 'none';
            el.querySelector('input').required = goster;
        });
    }

    function yaz(sinif, metin) {
        if (!bilgi) return;
        bilgi.className = 'small mt-1 ' + sinif;
        bilgi.textContent = metin;
    }

    function doldur() {
        var hedef = gorunenler();
        if (!hedef.length) return;
        yaz('text-muted', 'TCMB kurları alınıyor...');
        Promise.all(hedef.map(function (el) {
            var input = el.querySelector('input');
            return fetch('/api/tcmb-rate?currency=' + encodeURIComponent(el.dataset.kod), { credentials: 'same-origin' })
                .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
                .then(function (b) { input.value = b.rate; return true; })
                .catch(function () { return false; });
        })).then(function (sonuc) {
            if (sonuc.every(Boolean)) yaz('text-success', 'TCMB güncel kurları alındı (gerekirse elle değiştirebilirsiniz).');
            else yaz('text-danger', 'Bazı kurlar TCMB\'den alınamadı, elle girin.');
        });
    }

    pb.addEventListener('change', function () { guncelle(); doldur(); });
    if (btn) btn.addEventListener('click', doldur);
    guncelle();
    // Eski dovizli teklif (diger kurlar bos) duzenlenirken: uc kur birden bugunun
    // TCMB kuruyla doldurulur (teklif kuru dahil - PDF'teki kur tarihi tutarli olsun).
    if (gorunenler().some(function (el) { return !el.querySelector('input').value; })) {
        if (btn) btn.click(); else doldur();
    }
})();
