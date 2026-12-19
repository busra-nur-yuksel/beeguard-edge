# Algılama yapılacaklar listesi (model yeniden eğitilmeden)

Kullanıcı kararı (19 Aralık 2026): YOLO modeli **yeniden eğitilmeyecek**. Algılamayla ilgili açık konular burada takip edilir. Hiçbir madde doğrulanmış kabul edilmez.

## Ölçümler (Aşama 3 bulguları)

| # | Konu | Durum | Not |
|---|---|---|---|
| A1 | Porsuk (badger) algılaması | **Ölçülemedi** | Elimizdeki test görüntüleri termal kameradan; NoIR kamerayla karşılaştırılamaz. |
| A2 | Yaban domuzu ve sansar | Yalnızca eğitim görüntülerinde denendi | Recall 0.875 ve 0.84; iyimser sonuç. Ayrılmış bir test seti yok. |
| A3 | Kirpi (hedgehog-2) | Recall 0.60 (9 görüntü) | Örneklem çok küçük. |
| A4 | Uzaktaki insanlar | **Kaçırılıyor** | Bear test setinde, görüntü alanının %0.7–2.7'sini kaplayan 19 insan kutusunun hiçbiri eşleşmedi. |
| A5 | Hayvanın "person" sanılması | 30 domuz görüntüsünde 20 yanlış tespit | Güvenli yönde bir hata (caydırma engellenir), ama kullanılabilirliği düşürür. |

## Yapılacaklar

1. **Saha görüntüsü toplamak.** Kurulum yerinde, NoIR kamerayla, gündüz, alacakaranlık ve (IR aydınlatıcı gelince) gece; mesafe ve açı çeşitliliği olacak şekilde. Ham görüntüler depoya eklenmez.
2. **İnsan algılama doğrulama protokolü.** `human_detection_validated` için şunları içermeli:
   - mesafeler (5 / 10 / 20 / 30 m),
   - duruşlar (ayakta, çömelmiş, kısmen kapalı),
   - giysiler ve ışık koşulları,
   - görüş alanı kenarları.

   Ölçüt önerisi: hedef mesafelerde kaçırma oranı ≈ 0.
3. **İnsan dedektörünün çözünürlüğü.** Pi üzerinde `vision.human_model.imgsz` = 640 / 960 / 1280 için doğruluk ve süre ölçülecek (`tools/benchmark.py`, `tools/evaluate.py`). Kullanıcı kararı gereği ölçüm Pi'de yapılacak.
4. **NoIR alan farkı.** Gündüz pembe/mor renk sapmasının tespitlere etkisi ölçülecek. `imx219_noir.json` tuning dosyasıyla ve dosyasız karşılaştırılacak.
5. **Eşikler.** Türlerin `min_confidence`, `human_min_confidence` ve `unknown_block_confidence` değerleri saha görüntüleriyle ayarlanacak.
6. **Kalite kapısı eşikleri.** Karanlık, aşırı parlak ve bulanık eşikleri, projektör açıkken çekilen görüntülerle (parlama, otomatik pozlama) ayarlanacak (denetim O6).
7. **Etiket titremesi istatistiği.** Saha videolarında sansar ↔ porsuk geçiş sıklığı ölçülecek (`tracking.cross_label` bu durumu tolere ediyor).
8. **Performans.** NCNN veya ONNX dışa aktarımı Pi'de ölçülecek. Ayrıca `inference_threads = 3` ile kontrol döngüsü zamanlaması ölçülecek. Windows'ta görülen 0.42 sn'lik aralığın nedenleri (tam GC duraklaması ve testlerden kalan thread'ler) giderildi; Pi'de `max_loop_gap_s` ve `loop_stall` alanlarıyla `gc_freeze` açık ve kapalı ölçülecek.
9. **İleride (yeniden eğitim kararı verilirse).** İnsan sınıfı eklenmiş 6 sınıflı tek model (ikinci model maliyetini kaldırır) ve NoIR ile gece görüntüleri.
