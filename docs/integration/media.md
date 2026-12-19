# Fotoğraf ve video entegrasyonu (Aşama 5E)

Durum: Windows'ta sentetik karelerle, gerçek ffmpeg kodlamasıyla ve yerel Docker backend'iyle uçtan uca test edildi. **Raspberry Pi'de, fiziksel kamerada ve fiziksel telefonda denenmedi.** Bütün sayısal değerler başlangıç değerleridir; Aşama 6'da ölçülecektir.

## 1. Mimari ve veri akışı

```
Kamera (tek sahip: VisionWorker) ── kare + algılamalar ──► MediaRecorder.offer()   (bloklamaz, sınırlı kuyruk)
                                                             │ medya thread'i
Controller ── trigger / extend / end (bloklamaz) ──────────►  ├─ halka tampon (JPEG, kare + bayt sınırı)
  (yalnızca doğrulanmış hayvan bölümü veya insan olayı)       ├─ fotoğraf: pencere içindeki en net uygun kare
                                                             └─ video: ffmpeg alt süreci (MJPEG → H.264/MP4)
                                                                   │ .part → doğrulama → atomik ad değişikliği
                                                                   ▼
                                    state/media/m-<id>.jpg|mp4 + m-<id>.json  ──►  olay: media_saved
                                                                                       │ (olay kaydı)
Bulut köprüsü (ayrı süreç) ── medya hattı (ayrı thread, ayrı bağlantı) ◄──────────────┘
   olay hattı önce; üst olay backend'de yoksa bekler
   SHA-256 kontrolü → POST /device-api/media (pending) → POST .../{olay}/media (dosya)
   başarı → yerel dosya silinir                    ──►  backend: media_items + MediaStorage
                                                          sahibi → kısa ömürlü erişim adresi → mobil galeri
```

- **Kamera ikinci kez açılmaz.** Medya kareleri kamerayı açan tek bileşen olan vision worker'dan alır.
- **Controller beklemez.** Controller yalnızca bloklamayan sinyaller gönderir. Medya hataları loglanır ama controller'a hiçbir zaman hata olarak yansımaz; medya sağlığı yalnızca bilgi amaçlıdır ve FAULT'a yol açmaz.
- **PIR tek başına medya üretmez.**

## 2. Fotoğraf

- **Seçim:** Tetiklemeden sonraki `photo_window_s` (2 sn) içinde, önceki 1 saniyenin kareleri de dahil olmak üzere en net uygun kare seçilir. Hayvan fotoğrafında karede bölümün türü bulunmalı, insan fotoğrafında insan bulunmalıdır.
- **Netlik:** Laplacian varyansı `photo_min_sharpness` değerinin altındaysa fotoğraf kaydedilmez ve `media_skipped` olayı kaydedilir.
- **Kodlama:** En fazla `photo_max_width` genişlikte, `photo_jpeg_quality` kalitesiyle kodlanır. Dosya `photo_max_kb`'ı aşarsa kalite adım adım düşürülür.
- **Kimlik ve zaman:** Her medyanın rastgele bir kimliği vardır (`m-<32 hex>`). Medya, ilgili bölümün `episode_id` veya `human_episode_id` değerine bağlanır ve karenin yakalandığı monotonic zamanı taşır; köprü bunu zaman kurallarıyla UTC'ye çevirir.

## 3. Video

| Ayar | Başlangıç değeri |
|---|---|
| `pre_s` / `post_s` / `max_s` | 5 / 15 / 30 sn |
| Çözünürlük ve kare hızı | 640×480, 10 FPS |
| Biçim | MP4/H.264, `yuv420p`, `+faststart` (telefonlar oynatmaya hemen başlar) |

- **Akış:** Olay öncesi tampon ve canlı kareler sabit FPS'e yeniden örneklenir ve ffmpeg'e MJPEG akışı olarak verilir; Python tarafında görüntü çözme yapılmaz.
- **Bitiş:** Kayıt, son etkinlikten `post_s` sonra biter. Etkinlik sayılanlar: hedef görüldü, caydırma, insan hâlâ görünüyor. Kayıt hiçbir zaman `max_s` süresini aşmaz.
- **Olay sonrası kare:** Bu uyanıklıkta medya olayı varsa kamera COOLDOWN'da `post_s` boyunca açık kalır. COOLDOWN algılama sonuçlarını kullanmadığı için güvenlik davranışı değişmez.
- **Olay öncesi kayıt sınırı:** Kamera yalnızca PIR uyandırdıktan sonra çalıştığı için olay öncesi kayıt PIR anından itibaren başlar.
- **Kare hızı sınırı:** Karelerin hızı çıkarım hızıyla sınırlıdır. Pi'de çıkarım 10 FPS'ten yavaşsa kareler tekrarlanır; gerçek kare sayısı metadata'da `source_frames` olarak tutulur.
- **Kodlayıcı:**
  - `video_codec = "libx264"` yazılım kodlayıcısıdır (Windows simülasyonu).
  - Pi 4'te donanım kodlayıcısı `h264_v4l2m2m` önerilir; doğrulanmadı.
  - ffmpeg alt süreci düşük öncelikle (Linux'ta `nice 10`, Windows'ta BELOW_NORMAL) ve `video_threads = 1` ile çalışır.
- **Aşama 6 alternatifi (uygulanmadı):** Picamera2'nin `H264Encoder` ve `CircularOutput` bileşenleri ikinci bir düşük çözünürlüklü akıştan tam hızda, donanım tamponlu kayıt yapabilir. Bunun için gerçek kamera gerekiyor.
- **Bozuk veya yarım dosya:** Dosya MP4 yapısı (`ftyp`, `moov`/`mvhd`, `mdat`), süre ve boyut açısından doğrulanmadan kabul edilmez. Çökme sonrası kalan `.part` dosyaları açılışta silinir. Diske yazılmış ama olay kaydına geçmemiş medya yeniden duyurulur.

## 4. Halka tampon ve bellek

- **Sınırlar:** Kareler video boyutunda ve JPEG (`buffer_jpeg_quality = 80`) olarak tutulur. Tampon `pre_s × fps + 1 sn` kare ve `buffer_max_mb` (16 MB) bayt ile sınırlıdır; doluysa en eski kare atılır. Ayrıca fotoğraf için en fazla 3 orijinal kare tutulur.
- **Ölçüm** (Windows, `tools/media_benchmark.py`, 1280×960 kaynak, kasıtlı olarak yüksek dokulu sentetik kare):

  | Değer | Sonuç |
  |---|---|
  | 640×480 kare başına JPEG süresi | ortalama 1,34 ms, p95 1,75 ms |
  | Kare boyutu | ortalama ~105 kB |
  | 5 sn tampon | 5,1 MB (sıkıştırılmamış BGR hâli 43,9 MB olurdu) |
  | 20 sn klip kodlama | 0,35 sn (gerçek zamanın ~56 katı) |

  Pi değerleri Aşama 6'da ölçülecek.
- **Kuyruk:** Worker → medya kuyruğu `frame_queue = 8` karelik ve bloklamaz. Doluysa kare atılır ve sayılır (`frames_dropped`).

## 5. Medya kuyruğu (köprü)

- **Kuyruk kaydı:** SQLite kuyruğunda yalnızca dosya referansı ve metadata saklanır; dosya içeriği BLOB olarak tutulmaz. Dosya yolu sadece `safe_media_path` ile ve medya dizininin içinde çözülür.
- **Öncelik:** Ayrı hat ve ayrı thread kullanılır. Olay hattında bekleyen iş varsa ya da üst olayın kaydı backend'e henüz ulaşmadıysa medya bekler. Üst olay düşürülmüşse medya da düşürülür.
- **Hata davranışı:**
  - SHA-256 veya boyut uyuşmuyorsa ya da dosya kayıpsa medya düşürülür ve backend'e `failed` olarak bildirilir.
  - Ağ hatası, 5xx, 429 veya 401 durumunda üstel geri çekilmeyle yeniden denenir.
  - Üst olay bulunamazsa en fazla `media_retry_limit` kez denenir.
  - İçerik reddedilirse medya düşürülür ve `failed` olarak bildirilir.
- **Yinelenen yükleme:** `mediaId` ile idempotenttir; çökme sonrası yeniden yükleme çift kayıt oluşturmaz.
- **Yerel dosya:** Başarılı yüklemeden sonra silinir (`media.keep_uploaded = false`).

## 6. Backend API

| Uç nokta | Açıklama |
|---|---|
| `POST /device-api/media` | Duyuru: `{mediaId, eventKind, eventRef, kind, contentType, sizeBytes, sha256, capturedAt?, durationS?, width?, height?}` → durum `pending`. |
| `PATCH /device-api/media/{mediaId}` | `{status: "failed", reason}` |
| `POST /device-api/threats/{ref}/media` | Multipart; `file` ve form alanları `mediaId`, `sha256`, `capturedAt`, `width`, `height`. |
| `POST /device-api/human-detections/{ref}/media` | Aynı biçim. Yalnızca cihazın **kendi** olayları için kabul edilir. |
| `GET /threats/{id}/media-items` | Yalnızca sahibi; komşu kullanıcıya `404`. |
| `GET /human-detections/{id}` ve `/{id}/media` | Yalnızca sahibi. |
| `POST /media/{id}/access` | `{url, expiresAt, contentType}`: 5 dakikalık, tek medyaya bağlı, tahmin edilemez erişim adresi. |
| `GET /media/content/{token}` | Dosyayı sunar; HTTP Range (206) destekler; `Cache-Control: private, no-store` ve `nosniff`. |

- **Doğrulama:**
  - JPEG tam olmalıdır (SOI ve EOI işaretçileri), PNG imzası doğru olmalıdır, MP4 tam olmalı ve süresi okunabilmelidir.
  - Boyut sınırları: fotoğraf 5 MB, video 25 MB. Video süresi en fazla 35 sn.
  - SHA-256 sunucuda yeniden hesaplanır.
  - Cihaz başına yükleme sınırı dakikada 20.
- **Depolama:** `MediaStorage` arayüzü ve `LocalMediaStorage` (mevcut `media` volume'u) kullanılır; yazma atomiktir ve yol aşımı engellenir. Üretimde başka bir depolama aynı arayüzle eklenebilir.
- **Migration:** `0005_event_media` (`media_items`, `notifications.human_detection_id`). Mevcut veriye dokunmaz.

## 7. Mobil ekranlar

- **Tehdit detayı** (yalnızca doğrudan tehdit): "Olay medyası" galerisi.
  - Fotoğrafa dokununca tam ekran açılır; video `expo-video` ile oynatılır.
  - Durumlar: yükleniyor, medya yok, cihazdan aktarılıyor, aktarım başarısız, saklama süresi doldu.
  - Simülasyon medyasında SİMÜLASYON rozeti gösterilir.
  - Komşu (kolektif) uyarılarında medya istenmez.
- **İnsan algılamaları:** Profil → "İnsan algılamaları" listesi ve detay ekranı (zaman, son görülme, arılık, cihaz, güven skoru, galeri, gizlilik notları). İnsan bildirimi doğrudan bu detay ekranını açar. İnsan hiçbir zaman hayvan tehdidi olarak gösterilmez.
- **Canlı kamera:** Canlı yayın ekranı ve HLS altyapısı değişmedi; olay videosu ayrı bir oynatıcı kullanır.

## 8. Güvenlik ve gizlilik

- **Yetkilendirme:** Kimlik doğrulama ve nesne düzeyinde yetkilendirme uygulanır. Başka kullanıcının medyası `404` döner, yani "yok" ile "sizin değil" ayırt edilemez. Cihaz yalnızca kendi olayına ve kendi medya kimlikleriyle yükleme yapabilir.
- **İnsan görüntüleri** üç ayrı ayarla yönetilir ve hepsi varsayılan olarak kapalıdır:
  - Toplama: `media.capture_human = false`.
  - Aktarım: `human_safety.share_images = false`.
  - Hayvan medyası aktarımı ayrıca `bridge.upload_media = false` ile kapalıdır.

  Yalnızca `configs/sim_bridge.toml` (simülasyon) bunları açıkça etkinleştirir.
- **İnsan içeren hayvan medyası:** İnsan toplama kapalıyken içinde insan görünen hayvan videosu **saklanmaz** (`media_withheld`) ve hayvan fotoğrafı insan içermeyen bir kareden seçilir.
- **Kapsam dışı:** Yüz tanıma, biyometrik veri veya kimlik belirleme yoktur.
- **KVKK:** Gerçek saha kullanımından önce KVKK (6698 sayılı Kanun) ve ilgili yükümlülükler ayrıca değerlendirilmelidir. Değerlendirilecek konular: aydınlatma metni, açık rıza veya hukuki dayanak, saklama süreleri, kamera uyarı levhası, yurtdışı aktarım. Bu değerlendirme yapılmadı.
- **Diğer:** Üretimde HTTPS zorunluluğu korunur. Cihaz anahtarı dosya adlarında, loglarda ve hata mesajlarında yer almaz (testle doğrulanır).

## 9. Saklama politikası

Değerler başlangıç değerleridir ve yapılandırılabilir; kesin saha politikası değildir.

| Yer | Hayvan | İnsan | Diğer |
|---|---|---|---|
| Backend (`MEDIA_RETENTION_*_DAYS`) | 30 gün | 7 gün | Süresi dolan dosya silinir; kayıt `expired` olarak kalır, olay geçmişi silinmez. |
| Cihaz (`media.retention_*_days`) | 30 gün | 7 gün | Yüklenmemiş dosyalar için. Toplam en fazla 500 MB (`max_storage_mb`). Ayrıca `min_free_disk_mb` kadar boş alan aranır; sınırda yeni medya **reddedilir**, eski kanıtın üzerine yazılmaz. |

## 10. Yapılandırma

- **`[media]`:** `enabled`, `directory`, `capture_animal`, `capture_human`, `photo_*`, `video_*`, `pre_s`, `post_s`, `max_s`, `ffmpeg_path`, `buffer_*`, `frame_queue`, `min_interval_s`, `max_events_per_hour`, `max_storage_mb`, `min_free_disk_mb`, `retention_*`, `keep_uploaded`.
- **`[bridge]`:** `upload_media`, `media_retry_limit`.
- **`[human_safety]`:** `share_images`.
- **Backend:** `MEDIA_MAX_UPLOAD_BYTES`, `MEDIA_MAX_VIDEO_BYTES`, `MEDIA_MAX_VIDEO_SECONDS`, `MEDIA_RETENTION_ANIMAL_DAYS`, `MEDIA_RETENTION_HUMAN_DAYS`, `MEDIA_ACCESS_TTL_SECONDS`, `DEVICE_MEDIA_RATE_LIMIT_PER_MINUTE`.

## 11. Windows simülasyonu

```bash
cd /e/beeguard_donanim_yazilimi
python -m pip install -r requirements-dev.txt      # imageio-ffmpeg: Windows için ffmpeg ikili dosyası
python bridge_main.py --config configs/sim_bridge.toml            # 1. terminal
python tools/simulate.py --config configs/sim_bridge.toml --scenario bear   # 2. terminal
python tools/media_benchmark.py --seconds 20                      # maliyet ölçümü
python -m pytest tests/e2e --run-backend                          # uçtan uca testler (Docker backend gerekir)
```

- Diğer senaryolar: `boar`, `human`, `human_and_boar`, `human_during_deterrence`, `invalid_frames`, `camera_stall`.
- Simülasyon medyası `state/sim/media` klasörüne yazılır; bu klasör git'e girmez.

## 12. Raspberry Pi'de sonra yapılacaklar (Aşama 6)

1. `sudo apt install ffmpeg`, ardından `ffmpeg -encoders | grep v4l2m2m` ile donanım kodlayıcısının varlığını kontrol etmek.
2. `tools/media_benchmark.py` aracını Pi'de çalıştırmak ve kodlama hızını, CPU ve bellek kullanımını ölçmek.
3. Kontrol döngüsü zamanlamasını medya açık ve kapalıyken ölçmek (`max_loop_gap_s`, `loop_stall`); YOLO ve ffmpeg birlikte çalışırken.
4. Picamera2'nin `CircularOutput` yolunu değerlendirmek.
5. NoIR görüntülerinde netlik eşiğini ve JPEG kalitesini ayarlamak.
6. Depolama ve SD kart aşınmasını değerlendirmek (500 MB sınır, yazma sıklığı).
7. KVKK değerlendirmesi tamamlanmadan `capture_human` ayarını sahada açmamak.

## 13. Aşama 6'da doğrulanacak konular

- **Performans:** Pi 4'te `libx264` ve `h264_v4l2m2m` kodlama hızı, CPU ve sıcaklık.
- **Kare hızı:** Çıkarım hızı nedeniyle gerçekte elde edilen FPS.
- **Gecikme:** Fotoğraf seçiminin gecikmesi.
- **Görüntü kalitesi:** NoIR renk sapmasının fotoğraf kalitesine etkisi.
- **Güvenlik etkisi:** Medya açıkken heartbeat ve watchdog güvenliği (döngü aralığı).
- **Disk:** Disk dolduğunda gerçek cihazdaki davranış.
- **Mobil:** Fiziksel telefonda video oynatma (iOS AVPlayer ve Android ExoPlayer, Range istekleri) ve push bildirimine dokunarak insan olayı ekranının açılması.
