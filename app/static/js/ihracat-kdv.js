/* 2026-11-27 (Paket 45) - "İhracat (yurt dışı satış) – KDV muaf" kutucugu: isaretlenince KDV
 * Orani %0 olur (onceki oran hatirlanir, kutucuk kaldirilinca geri gelir). Kutucuk isaretliyken
 * KDV elle %0'dan farkli secilirse kutucuk kendiliginden kalkar. Sunucu da kutucuk isaretliyse
 * KDV'yi %0 kaydeder. AYRI dosya - toplam hesaplamasi KDV select'inin 'change' olayini zaten dinliyor. */
(function () {
    var kutu = document.getElementById('ihracat');
    var kdv = document.getElementById('vat_rate');
    if (!kutu || !kdv) return;
    var onceki = kdv.value !== '0' ? kdv.value : '20';

    function kdvYap(deger) {
        if (kdv.value === deger) return;
        kdv.value = deger;
        kdv.dispatchEvent(new Event('change', { bubbles: true }));
    }

    kutu.addEventListener('change', function () {
        if (kutu.checked) {
            if (kdv.value !== '0') onceki = kdv.value;
            kdvYap('0');
        } else {
            kdvYap(onceki || '20');
        }
    });
    kdv.addEventListener('change', function () {
        if (kutu.checked && kdv.value !== '0') kutu.checked = false;
    });
})();
