# BeeGuard

BeeGuard, arı kovanlarına yaklaşan hayvanları kamera ve YOLO ile algılayan, pan-tilt platformuyla hedefe yönelen ve projektör/siren ile **zarar vermeden** caydıran Raspberry Pi 4 tabanlı bir prototiptir. Donanım bağlantıları ve güvenlik kararları bu README'de ve `docs/` altındadır.

> **İlgili depo:** mobil uygulama ve backend (Expo, FastAPI, PostgreSQL/PostGIS):
> [busra-nur-yuksel/beeguard-mobile](https://github.com/busra-nur-yuksel/beeguard-mobile)

> **Durum (20 Aralık 2026): Yazılım geliştirme aşaması (Aşama 1–5E) tamamlandı.** Raspberry Pi, fiziksel kamera, röle, servo ve fiziksel telefon testleri **yapılmadı**; bunlar Aşama 6 ve 7'de, kullanıcı gözetiminde yapılacak. Hiçbir fiziksel güvenlik parametresi doğrulanmış değildir.
>
> **Geliştirme planı:**
>
> - Aşama 5A: veri sözleşmesi (tamamlandı).
> - Aşama 5B: bulut köprüsü (tamamlandı).
> - Aşama 5C: backend ve mobil entegrasyon (tamamlandı).
> - Aşama 5D: gelişmiş cihaz izleme (tamamlandı).
> - Aşama 5E: fotoğraf ve video entegrasyonu (tamamlandı, simülasyonda). Ayrıntı: [docs/integration/media.md](docs/integration/media.md).
>
> Mevcut mobil platform ([beeguard-mobile](https://github.com/busra-nur-yuksel/beeguard-mobile)) korundu, sıfırdan yazılmadı. Entegrasyon yalnızca mock donanım, sentetik kareler ve yerel Docker backend'iyle test edildi. Fiziksel telefonda (push, QR, video oynatma), fiziksel kamerada ve Pi'de test yapılmadı.
> - Aşama 6: fiziksel testler ve kalibrasyon.
> - Aşama 7: uçtan uca sistem testleri.
>
>
> - Yazılım yalnızca Windows üzerinde mock backend'ler, kapalı çevrim simülasyonu ve gerçek model çıkarımıyla test edildi.
> - Raspberry Pi üzerinde henüz çalıştırılmadı.
> - Kalibrasyon değerleri (FOV, eksen yönleri, kazançlar, boresight) **ölçülmemiş yer tutuculardır**; `aiming.calibrated = false`.
> - Hiçbir fiziksel güvenlik parametresi ve algılama başarısı saha koşullarında doğrulanmış değildir.

## Klasör yapısı

```text
main.py                 Controller'ı çalıştırır; --check ile Aşama 1 donanım öz-denetimi
config.py               Tipli, doğrulanan TOML yapılandırması
configs/default.toml    Varsayılan yapılandırma (mock + dry-run)
hardware/
  interfaces.py         Sözleşmeler: DigitalInput/Output, ServoDriver, MotionSource, PositionAxis
  mock.py               Bellek içi backend'ler (her işletim sisteminde güvenli)
  real.py               gpiozero/lgpio ve PCA9685 (ServoKit) backend'leri; lazy import
  factory.py            Backend seçimi, güvenli açılış/kapanış sırası
  pir.py                HC-SR505: debounce, tekrar tetik birleştirme, warm-up, takılı çıkış tespiti
  relay.py              İki kanallı röle: tek sahip, active-low, zaman aşımı, watchdog, anti-strobe, fault
  light.py, siren.py    Projektör ve siren için ince sarmalayıcılar
  servo.py              Pan-tilt: açı sınırlama, hız sınırı, deadband, kalibrasyon, kapanış davranışı
core/
  controller.py         Durum makinesi; güvenlik politikasının tek karar noktası
  policy.py             Kare değerlendirme, çok kareli hedef doğrulama, caydırma izni
  deterrence.py         Süreyle sınırlı caydırma oturumu (projektör/siren)
  faults.py             Geçici hata sayacı (pencere aşılırsa FAULT)
  events.py             JSON Lines olay kaydı (bloklamayan yazıcı thread'i)
  aiming.py             Kamera geometrisi, gecikme telafisi, kapalı çevrimli yönelme, yeniden arama
  telemetry.py          Durum mesajı (şema beeguard.status/3) ve sınırlı outbox
  status_file.py        Köprü için periyodik durum dosyası (bloklamayan yazıcı thread'i)
  persist.py            Kalıcı durum dosyası (aktivasyon geçmişi, cooldown)
  sdnotify.py           systemd READY/WATCHDOG/STOPPING bildirimi (bağımlılıksız)
  runtime.py            Config → donanım + vision + kayıt + controller
vision/
  types.py              Detection, Frame, DetectorOutput, VisionResult
  camera.py             FrameSource: Mock, VideoFile, ImageFolder, Picamera2 (IMX219 NoIR)
  quality.py            Kalite kapısı: geçersiz/bayat/karanlık/parlak/düz/bulanık
  detector.py           YOLO yaban hayatı + COCO insan dedektörü, SafetyDetector
  tracking.py           Çok hedefli iz takibi, histerezisli kararlı hedef seçimi
  worker.py             Arka plan yakalama/kalite/çıkarım thread'i (controller'ı bloklamaz)
bridge/                 Bulut köprüsü (AYRI SÜREÇ, Aşama 5): olay kaydı + durum dosyası → backend cihaz API'si
  mapping.py            Olay → API eşlemesi (saf)
  timebase.py           Monotonic/NTP zaman kuralları (Pi'de RTC yok)
  queue.py              Kalıcı ve sınırlı SQLite kuyruğu, backoff, birleştirme
  source.py             JSONL okuyucu (döndürme, saklama, yarım satır) ve durum dosyası tazeliği
  heartbeat.py          Heartbeat ve genişletilmiş cihaz durumu (5D)
  client.py, runner.py  httpx istemcisi ve köprü döngüsü
  media_uploader.py     Medya hattı: olaydan sonra, ayrı thread, SHA-256 kontrolü, yükleme sonrası temizlik (5E)
bridge_main.py          Köprü giriş noktası
media/                  Olay fotoğrafı ve videosu (5E): halka tampon, medya thread'i, ffmpeg kodlayıcı, yerel depolama, MP4 kontrolü
tools/media_benchmark.py  Medya maliyeti ölçümü (Pi'de Aşama 6'da tekrar)
tools/
  benchmark.py          Performans ölçümü (Pi 4 için): gecikme, FPS, CPU, RAM, sıcaklık
  evaluate.py           YOLO formatlı klasörde çevrimdışı algılama kontrolü
  sysmon.py             Sistem kaynak örnekleyici
configs/wildlife.toml   Model, sınıf eşleme ve tür politikaları overlay'i
deploy/                 systemd servisi, watchdog, röle-kapat betiği, boot ayarı (HAZIRLANDI, UYGULANMADI)
docs/telemetry/         status.schema.json (beeguard.status/3, JSON Schema)
docs/integration/       Backend veri sözleşmesi ve mobil entegrasyon dokümanları (Aşama 5)
docs/detection_todo.md  Algılama yapılacaklar listesi (yeniden eğitim yok)
tests/                  Donanımsız unit, controller ve gerçek zamanlı entegrasyon testleri
tests/physical/         Opt-in fiziksel testler (--run-physical)
models/, logs/          Depoya eklenmez (.gitignore)
```

## Kurulum

**Windows (geliştirme):** Python 3.11 veya üstü gerekir.

```bash
pip install -r requirements-dev.txt
python -m pytest
python main.py --duration 10   # controller'ı 10 sn çalıştır (mock + dry-run)
python main.py --check         # yalnızca donanım öz-denetimi

# Gerçek modellerle (models/ içinde ağırlıklar gerekli, Git'te yoktur):
python main.py --config configs/wildlife.toml --source video --video klip.mp4
python main.py --config configs/wildlife.toml --source images --images klasor/
```

Her `--config` dosyası `configs/default.toml` üzerine sırayla uygulanan bir overlay'dir. Bu yüzden yerel bir dosyaya yalnızca değiştirilmesi gereken değerleri yazmak yeterlidir.

**Model dosyaları** (`models/`, Git'e eklenmez):

| Dosya | Kaynak | SHA-256 |
|---|---|---|
| `beeguard_yolo11n_wildlife_best.pt` | `E:\bear_project1\` dizinindeki dosyanın kopyası | `b59c9646…dcdeff58a` |
| `yolo11n.pt` | Ultralytics resmi COCO ağırlıkları (v8.4.0) | `0ebbc80d…e6417644ee1` |

Ctrl+C veya SIGTERM yalnızca bir durdurma bayrağı kurar. Döngü biter ve sistem güvenli şekilde kapanır: önce röleler kapanır, sonra servolar, PIR ve vision durdurulur.

`requirements.txt` dosyasındaki donanım kütüphaneleri `sys_platform == "linux"` işaretiyle sınırlandırıldığı için Windows'a kurulmaz. Mock testleri bu kütüphanelere ihtiyaç duymaz.

**Raspberry Pi 4 (hedef):**

```bash
source ~/beeguard-env/bin/activate   # --system-site-packages ile oluşturulmuş venv
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest                     # yine yalnızca mock testleri
```

Sistem Python'una `pip` ile zorla kurulum yapmayın. Raspberry Pi OS üzerinde `gpiozero` ve `lgpio` genellikle apt paketi olarak gelir.

## Çalışma modları

| `system.mode` | `system.dry_run` | PIR | Röleler / servolar |
|---|---|---|---|
| `mock` (varsayılan) | herhangi | mock | mock |
| `real` | `true` (varsayılan) | gerçek GPIO (yalnızca okuma) | mock, **asla sürülmez** |
| `real` | `false` | gerçek GPIO | **gerçek** GPIO17/22 ve PCA9685 |

- `system.profile = "field"`: doğrulanmamış (`validated = false`) herhangi bir röle veya servo parametresi varsa program **başlamaz**.
- `prototype` profilinde gerçek çıkışlarla çalışılırsa uyarı loglanır. Bu mod yalnızca kullanıcı gözetimindeki testler içindir.
- Kendi ayarlarınız için `configs/local.toml` oluşturup `python main.py --config configs/local.toml` ile çalıştırın. Bu dosya git'e eklenmez.

## Durum makinesi (Aşama 2)

```text
IDLE ──PIR olayı──> DETECTING ──hedef doğrulandı──> TRACKING ──izin──> DETERRENCE
  ^                    │ zaman aşımı / kamera          │ kayıp / engel        │ bitti / kayıp /
  │                    v                               v → DETECTING         │ engel / hata
  └────────────── (IDLE) <────── COOLDOWN <────────────┴─ azami takip ───────┘
FAULT ──manuel reset──> IDLE        (her durumdan FAULT ve SHUTDOWN'a geçilebilir)
```

İzin verilen geçişler `core/controller.py` içindeki `TRANSITIONS` tablosunda açıkça tanımlıdır ve testlerle doğrulanır. Örneğin IDLE'dan DETERRENCE'a doğrudan geçiş mümkün değildir: PIR olayı tek başına caydırma başlatamaz.

**Caydırma için gerekenlerin hepsi** (`core/policy.py`):

1. PIR olayı (yalnızca kamerayı uyandırır).
2. Kamera güvenilir olmalı: `result_stale_s` süresinden eski olmayan, başarılı bir sonuç gerekir.
3. Hedef tür `min_confidence` eşiğini geçmeli ve en az `confirm_frames` (≥ 2) kare boyunca doğrulanmalı.
4. Karede bilinmeyen sınıf veya korunan tür (`allowed = false`) olmamalı. İnsan varsa (`human_min_confidence` eşiğinden itibaren) yalnızca insan güvenliği doğrulanmış çıkışlar kullanılabilir (aşağıda **İnsan güvenliği**).
5. `deterrence.enabled = true` olmalı ve saatlik aktivasyon sınırına ulaşılmamış olmalı.
6. Gerçek çıkışlarda ek olarak:
   - bütün donanım ve politika parametreleri doğrulanmış olmalı,
   - insan algılaması doğrulanmış olmalı (`human_detection_validated`),
   - hedefe yönelme kalibre edilmiş olmalı (Aşama 4).

   Bu koşullar sağlanmadıkça gerçek donanımda caydırma reddedilir.

Caydırma sırasında bilinmeyen sınıf veya korunan tür görülürse, hedef kaybolursa, kamera güvenilmez hâle gelirse ya da süre dolarsa çıkışlar hemen kapanır ve sistem COOLDOWN durumuna geçer. COOLDOWN süresince gelen PIR olayları yok sayılır ve sayıları kaydedilir.

**İnsan güvenliği (nihai karar, 19 Aralık 2026)**

| Durum | Davranış |
|---|---|
| Yalnızca insan | Siren ve projektör hiçbir zaman çalışmaz. `human_detected` olayı kaydedilir (bildirim; konum, görüntü ve sayı yok). İzin varsa kamera insanı takip eder. |
| İnsan ve hayvan birlikte | Hayvan takibi öncelikli. Caydırma yalnızca insan varken güvenliği doğrulanmış çıkışlarla başlar. |
| Caydırma sürerken insan | Doğrulanmamış çıkış hemen kapanır (`deterrence_output_stopped`) ve o oturumda yeniden açılmaz. Doğrulanmış çıkış devam eder. Hiç çıkış kalmazsa sistem COOLDOWN'a geçer. |
| İnsan kontrolünden geçmemiş kare | Güvenlik doğrulanamaz; caydırma başlamaz veya kapanır. |

- **Ayarlar (`[human_safety]`):**
  - `notify`: insan bildirimi (eşik `notify_min_confidence`).
  - `track`: insan takibi; gerçek donanımda ayrıca `permissions.human_tracking` ve `permissions.servo_motion` gerekir.
  - `share_images`: görüntü aktarımı, varsayılan kapalı.
  - `siren_with_human_validated`: güvenli ses şiddeti ve maruz kalma mesafesi, Aşama 6'da doğrulanacak.
  - `light_with_human_validated` ve `light_beam_clearance`: projektörün insan üzerindeki etkisi, Aşama 6'da doğrulanacak.
- Doğrulama bayrakları varsayılan olarak `false`. Bu yüzden şu an insan görüldüğünde iki çıkış da kapanır.
- İnsan güvenlik modu, son insan görülmesinden `aiming.human_hold_s` sonra ve `human_clear_frames` temiz kareden sonra biter. Bu süre boyunca yeniden arama ve merkeze dönüş yapılmaz.

**Hata yönetimi**

- **Geçici hatalar** (PIR okuma hatası, kamera kesintisi, reddedilen röle isteği):
  - çıkışlar kapanır ve sistem güvenli bir duruma döner,
  - otomatik toparlanma denenir,
  - `transient_window_s` içinde `max_transient_errors` sınırı aşılırsa FAULT'a geçilir.
- **Kritik hatalar** (röle veya servo donanım hatası, vision thread'inin ölmesi, beklenmeyen istisna):
  - sistem FAULT'a geçer ve röle fault'u kilitlenir,
  - yalnızca `Controller.request_reset()` ile manuel olarak çıkılabilir,
  - servo hatası için yeniden başlatma gerekir.

**Bloklamama**

- Kamera ve dedektör `VisionWorker` thread'inde çalışır. Controller yalnızca `latest()` ile en son sonucu okur.
- YOLO takılırsa sonuçlar bayatlar. Bu durumda caydırma kapanır, ama kontrol döngüsü çalışmaya devam eder.
- Olay kaydı da bloklamaz: kuyruk dolarsa olaylar düşürülür ve düşürülen olaylar sayılır.

**Olay kaydı:** `logs/events-YYYYMMDD.jsonl` dosyasına yazılır. Kaydedilen olay türleri: `startup`, `state`, `motion`, `target_confirmed`, `deterrence_blocked`, `deterrence_denied`, `deterrence_started`, `deterrence_stopped`, `target_lost`, `vision_error`, `transient_error`, `critical_fault`, `fault_reset`, `shutdown`. Görüntü kaydedilmez; insan görüntülerinin kaydı varsayılan olarak kapalıdır ve henüz uygulanmamıştır.

## Görüntü işleme (Aşama 3)

**Kaynaklar:** `mock`, `video`, `images` ve `camera` (Picamera2). Kamera kaynağı yalnızca `system.mode = "real"` iken seçilebilir.

- Kamera IMX219'un tam görüş alanlı 1640×1232 sensör modunu kullanır; ISP görüntüyü 820×616'ya ölçekler, varsayılan 10 FPS.
- Her yakalama bir zaman aşımıyla yapılır. "frame start timeout" gibi bir sorun worker'ı kilitlemez, hata sonucuna dönüşür.
- Bütün kaynaklar BGR uint8 kare üretir.

**Kalite kapısı** (`[vision.quality]`, eşikler yer tutucudur):

- Reddedilen durumlar: geçersiz kare, bayat kare (`max_frame_age_s`), karanlık, aşırı parlak, düz (örneğin kapalı lens) ve bulanık (Laplacian varyansı).
- Reddedilen karede dedektör hiç çalışmaz.
- Controller bu durumu kamera arızasından ayırır:
  - **UNUSABLE** (kamera çalışıyor, görüntü kullanılamıyor): caydırma yapılmaz ve hata sayılmaz. Örneğin geceleri karanlık kareler sistemi FAULT'a düşürmez.
  - **UNRELIABLE** (hiç taze kare yok): geçici hata sayılır.
- Tazelik çıkarımın bittiği ana göre değil, **görüntünün yakalandığı ana göre** ölçülür. Yavaş bir çıkarım eski bir görüntüyü taze gösteremez.

**Modeller** (`configs/wildlife.toml`):

- **Yaban hayatı modeli (YOLO11n, 5 sınıf).** Metadata'dan doğrulanan sınıflar:

  | ID | Modeldeki isim | BeeGuard etiketi |
  |---|---|---|
  | 0 | `Badger` | `badger` |
  | 1 | `Bear` | `bear` |
  | 2 | `Boar` | `wild_boar` |
  | 3 | `Hedgehog` | `hedgehog` |
  | 4 | `Marten` | `marten` |

  Model dosyası bu tabloyla birebir eşleşmezse dedektör başlamaz.
- **İnsan güvenlik dedektörü (COCO YOLO11n, yalnızca `person`).** Yaban hayatı modelinde insan sınıfı olmadığı için gerekli.
  - `mode = "always"`: her karede çalışır.
  - `mode = "gated"`: yalnızca yaban hayatı modeli bir şey gördüğünde ve sonrasındaki `gate_hold_s` süresince çalışır. Mantığı şu: hayvan yoksa caydırılacak bir şey de yoktur.
  - Her sonuç `human_checked` bilgisini taşır. İnsan modeli yapılandırılmışsa veya gerçek çıkışlar kullanılıyorsa, kontrol edilmemiş karede caydırma yapılmaz. Caydırma sırasında kontrol edilmemiş bir kare gelirse caydırma durdurulur.
- **Sınırlar ve ısınma.** Bir türün `min_confidence` eşiği, modelin ön filtre eşiği `conf` değerinden düşük olamaz. Modeller başlangıçta, controller çalışmaya başlamadan önce bir kez ısıtılır (`vision.warmup`), çünkü ilk çıkarım çok yavaştır. `vision.inference_threads` ile torch thread sayısı sınırlanabilir; Pi 4 için 3 thread önerilir, böylece kontrol döngüsüne bir çekirdek kalır.

**Ölçüm araçları** (`tools/`, GPIO'ya dokunmaz):

```bash
python -m tools.benchmark --config configs/wildlife.toml --images DIR --frames 50 --threads 3
python -m tools.benchmark --config configs/wildlife.toml --video klip.mp4 --imgsz 320
python -m tools.evaluate  --config configs/wildlife.toml --dataset DIR/test --class-map 0=bear,1=person
```

- `benchmark` şunları ölçer: kare çözme, kalite kapısı, yaban hayatı modeli, insan modeli ve ikisinin birlikte gecikmesi (p50/p95/max), FPS, süreç ve sistem CPU kullanımı, RSS bellek, SoC sıcaklığı ve `vcgencmd get_throttled` bayrakları. Rapor `logs/benchmarks/` altına JSON olarak yazılır.
- `evaluate` bir saha doğrulaması **değildir**: kullanılan görüntüler eğitim verisiyle örtüşüyor olabilir.

## Hedef takibi ve yönelme (Aşama 4)

Kamera, projektör ve siren aynı hareketli platformda. Hedef, görüntüde boresight noktasına (`aiming.aim_x`, `aim_y`) getirildiğinde üçü birden hedefe yönelmiş olur.

**Takip** (`vision/tracking.py`, `[tracking]`):

- Hedef türlerin tespitleri kareler arasında etiket ve merkez mesafesine göre ilişkilendirilir (`assoc_max_dist`).
- Her iz için bir skor hesaplanır:

  ```text
  skor = 10·öncelik + güven + 0.5·alan − 0.5·nişan noktasına uzaklık
  ```

  Ağırlıklar yapılandırılabilir.
- Seçili hedef, başka bir hedef skorunu `switch_margin` (%25) kadar aşsa bile hemen değişmez. Bunun için o hedefin `switch_hold_frames` (3) kare art arda daha iyi olması ve yeterince görülmüş olması gerekir. Bu, benzer hayvanlar arasında gidip gelmeyi önler.
- **Caydırma sırasında hedef kilitlenir**, hedef değişimi olmaz.

**Yönelme** (`core/aiming.py`, `[aiming]`):

1. **Piksel → açı:** pinhole modeliyle (`hfov_deg`, `vfov_deg`, `pan_sign`, `tilt_sign`).
2. **Gecikme telafisi:** hata, karenin **yakalandığı andaki** platform pozisyonuna göre hesaplanır (pozisyon geçmişi). Çıkarım sürerken platformun yaptığı hareket hedefi kaçırtmaz.
3. **Oransal düzeltme:** kazanç ≤ 1 olduğu için tasarım gereği aşma (overshoot) yoktur. Kare başına en fazla `max_step_deg` kadar düzeltilir.
4. **Titreşim önleme:** deadband (1°), devam histerezisi (2°) ve iz merkezinde EMA yumuşatma birlikte kullanılır. Ardından servo katmanının kendi hız sınırı, deadband'i ve mekanik sınırlara kırpması devreye girer.
5. **"Nişanlı" sayılma:** hata `on_target_frames` (3) kare art arda `on_target_deg` (3°) altında kalmalıdır.

Mekanik sınırlar korunur: servolar 360° dönemez ve mevcut sınır ±15°'dir. Ulaşılamayacak bir hedef için `target_out_of_reach` olayı yazılır ve caydırma yapılmaz.

**Caydırmaya ek koşullar:**

- Hedefe nişan alınmış olmalı ve hedef ulaşılabilir olmalı.
- Caydırma sırasında takip devam eder. `max_off_target_s` (1 sn) boyunca nişan kaybedilirse çıkışlar kapanır.
- **İnsan güvenlik modu** (19 Aralık 2026'da "insan kilidi"nin yerine geldi): Hayvan takibi insan varken de sürer. İnsan, izinle ve yalnızca onaylı hayvan hedefi yokken takip edilir. Yeniden arama ve merkeze dönüş, mod bitene kadar yapılmaz. Mod ancak iki koşul birlikte sağlandığında biter: `human_hold_s` süresi geçmiş olmalı ve art arda `human_clear_frames` kadar insansız ve insan kontrolünden geçmiş kare görülmüş olmalı.

**Hedef kaybı:**

- **TRACKING sırasında** kaybolursa sınırlı yeniden arama yapılır (`[search]`): önce `hold_s` süresince bekler, sonra hedefin son tahmini hareket yönünde en fazla `speed_dps` hızla ve son konumdan en fazla `max_offset_deg` uzağa kadar arar; `timeout_s` sonunda durur. Arama sırasında çıkışlar her zaman kapalıdır.
- **Caydırma sırasında** kaybolursa çıkışlar kapanır ve sistem COOLDOWN'a geçer. Hayvan kovalanmaz.
- IDLE ve COOLDOWN durumlarında platform hız sınırlı olarak merkeze döner (`home_on_idle`), ama yalnızca hareket izni varsa ve insan güvenlik modu yoksa.
- **"Nişan alındı" sayılması için** gereken kareler, platform dururken çekilmiş olmalıdır. Bu kontrol, karenin yakalandığı andaki pozisyonu `aiming.servo_lag_s` kadar geriden okur. Böylece gecikmeli servo hâlâ dönerken çekilmiş bir kare nişanı kanıtlamış sayılmaz (denetim Y3).

**Kalibrasyon (Aşama 6'da, gözetim altında yapılacak):**

1. Servo eksen yönleri: `servo.*.inverted`.
2. Görüntü → eksen işaretleri: `aiming.pan_sign`, `aiming.tilt_sign`.
3. Kameranın gerçek görüş açısı: `hfov_deg`, `vfov_deg`.
4. Projektör ışınının görüntüdeki yeri (boresight): `aim_x`, `aim_y`.
5. Yüklü platformla güvenli hız ve kazanç değerleri.

Bunlar ölçülüp `aiming.calibrated = true` yapılmadan gerçek donanımda caydırma reddedilir.

Kalibrasyon hataları test edildi:
- Yanlış eksen işaretinde sistem asla nişan alamaz, dolayısıyla caydırma da olmaz.
- FOV değeri %20 yanlış olsa bile sistem yine yakınsar, yalnızca daha yavaş.

**Yapılandırılmış olaylar (mobil uygulama entegrasyonu Aşama 5'te):**

Takip sırasında saniyede bir (`events.telemetry_interval_s`) bir `status` olayı yazılır. Aynı bilgi `target_confirmed`, `deterrence_started` ve `target_lost` olaylarında da yer alır.

Şema `beeguard.status/2`; tam tanımı JSON Schema olarak `docs/telemetry/status.schema.json` dosyasında:

```json
{"schema": "beeguard.status/2", "seq": 42, "device_id": "beeguard-prototype", "boot_id": "…",
 "mono": 1234.5, "wall": "2026-12-19T09:00:00.000+00:00", "clock_synced": true,
 "state": "DETERRENCE", "live_actuators": false,
 "target": {"track_id": 3, "label": "wild_boar", "confidence": 0.91,
            "center": [0.51, 0.49], "bbox": [...], "visible": true},
 "tracks": 1,
 "aim": {"error_deg": [0.4, -0.2], "aimed": true, "moving": false, "out_of_reach": false},
 "servo": {"pan_deg": 8.2, "tilt_deg": -3.1, "pan_target_deg": 8.2, "tilt_target_deg": -3.1,
           "motion_permitted": true, "human_lock": false, "fault": null},
 "deterrence": {"light": true, "siren": true, "light_remaining_s": 3.2, "siren_remaining_s": 1.2,
                "light_permitted": true, "siren_permitted": true, "relay_fault": null},
 "health": {"relays": {"ok": true, "summary": "ok"}, "pir": {...}, "pan_tilt": {...}, "vision": {...}},
 "fault": null}
```

- **Outbox:** Mesajlar ayrıca sınırlı bir `TelemetryOutbox`'a yazılır. Kuyruk doluysa en eski mesaj düşürülür ve her mesaj artan bir `seq` alır. İleride ağ köprüsü yalnızca bu kuyruğu boşaltacak.
- **Zaman damgaları:** `wall` yalnızca `clock_synced` true iken güvenilirdir, çünkü Pi'de RTC yok. Sıralama için `seq`, `mono` ve `boot_id` kullanılmalıdır.
- **Gizlilik:** Mesajlarda görüntü ve insan konumu yer almaz.

Olay türleri: `status`, `target_aimed`, `target_out_of_reach`, `target_switched`, `search_started`, `search_finished`, `human_lock_engaged`, `human_lock_released`, `health_alert`, `health_recovered`, `pir_recheck`, `servo_motion_not_permitted`. Ağ entegrasyonu (MQTT, LoRaWAN, uygulama) henüz yok.

## Güvenlik mekanizmaları (yazılım)

- **Gerçek donanım izinleri (`[permissions]`):** Mock ve dry-run'da her şey simüle edildiği için bu izinler yalnızca gerçek donanımda geçerlidir. Her biri ayrıdır ve varsayılan olarak kapalıdır.
  - `servo_motion`: otonom servo hareketi. İzin yoksa servolara hiç komut gitmez; açılıştaki merkezleme de dahil. `python main.py --check` gerçek donanımda servoları yalnızca `--home` ile merkezler.
  - `light`: otomatik projektör.
  - `siren`: otomatik siren. Ayrıca `vision.human_detection_validated` ve `permissions.siren_environment_validated` gerekir, çünkü siren her yöne ses yayar ama kamera yalnızca kendi görüş açısını görür.
- **Periyodik sağlık kontrolü (`controller.health_check_s`):** röle watchdog thread'i, servo, PIR ve vision.
  - Vision kontrolü takılmayı da tespit eder. Kamera ayrıca boştayken periyodik olarak yoklanır (`vision.idle_probe_s`).
  - Röle, servo veya vision arızası FAULT'a geçirir. Takılı kalmış bir PIR yalnızca `health_alert` olayı üretir.
- **Kalıcı sınırlar:** Saatlik aktivasyon sınırı ve cooldown `state/beeguard_state.json` dosyasında saklanır; programı yeniden başlatmak bu sınırları atlatmaz. Durum dosyası bozuksa sistem ihtiyatlı davranır ve cooldown uygular.
- **PIR:**
  - Tekrarlanan PIR olayları uyanık kalma süresini en fazla `controller.max_detecting_s`'e kadar uzatabilir.
  - Cooldown bittiğinde PIR hâlâ HIGH ise sistem bir kez daha bakar (`recheck_after_cooldown`).
- **Kontrol döngüsü zamanlaması:** Röle heartbeat'i her tick'te gönderilir, bu yüzden döngü durmamalıdır.
  - Tam (2. kuşak) çöp toplama bütün canlı nesneleri tarar ve bu sırada bütün thread'leri durdurur. İki YOLO modeli yüklüyken süreçte yaklaşık 390 bin nesne var; tam tarama Windows masaüstünde yaklaşık 0.1 sn sürdü, daha büyük bir heap ile döngü aralığı 0.48 sn'ye çıktı.
  - Bu nedenle `Controller.run` başlangıçtan sonra (modeller yüklenip ısındıktan sonra) `gc.collect()` ve `gc.freeze()` çağırır (`controller.gc_freeze = true`). Başlangıç nesneleri bu sayede taramaya girmez; sonradan oluşan çöp normal biçimde toplanır.
  - `controller.loop_stall_warn_s` değerini aşan tick aralıkları `loop_stall` olayı olarak kaydedilir (en fazla dakikada bir). `shutdown` olayı `max_loop_gap_s` ve `loop_stalls` değerlerini içerir. Pi'deki gerçek değerler bu alanlarla ölçülecek.
- **Log sınırları:** Log dosyası `events.max_file_mb` boyutunu aşınca döndürülür. Toplam boyut `max_total_mb`, saklama süresi `retention_days` ile sınırlıdır.
- **systemd ve donanım watchdog'u:** `deploy/README.md` dosyasına bakın (hazırlandı, uygulanmadı).
- **Röle (tek sahip: `RelayBoard`)**
  - Active-low dönüşümü tek bir yerde yapılır.
  - Pin, ilk sahiplenildiği anda HIGH (OFF) seviyesine çekilir.
  - Açılışta, kapanışta, hata ve zaman aşımında tüm kanallar OFF olur.
- **Süresiz aktivasyon yok**
  - Her ON komutunun bir bitiş zamanı vardır ve bu süre `max_on_s` ile sınırlıdır.
  - Tekrarlanan ON komutu süreyi uzatmaz.
- **Bağımsız watchdog thread'i**
  - Süresi dolan kanalları kapatır.
  - Sahip süreç heartbeat göndermeyi bırakırsa (`heartbeat_timeout_s`) bütün kanalları kapatır.
- **Anti-strobe:** `min_off_s` dolmadan bir kanal yeniden açılamaz. Röle üzerinden PWM veya strobe yapılmaz.
- **Katmanlı zaman aşımı**
  - Controller her çıkışı kendi planlanan süresinde kapatır; tüm oturum `max_session_s` ile sınırlıdır.
  - Röle kartı her aktivasyonu `max_on_s` ile sınırlar.
  - Kontrol döngüsü her tick'te heartbeat gönderir. Döngü takılırsa röle watchdog'u bütün çıkışları kapatır.
- **Fault latch**
  - Bir yazma hatası durumunda bütün kanallar kapatılır ve ON istekleri reddedilir.
  - Fault yalnızca açık bir `reset_fault()` çağrısıyla temizlenir.
- **Servo**
  - Komutlar mekanik sınırlara kırpılır; sınır dışı açı sürücüye hiç gönderilmez.
  - Hız sınırı uygulanır ve geç gelen bir `update()` çağrısı büyük bir sıçramaya dönüşmez.
  - Bir eksendeki hata iki ekseni de durdurur.
  - Kapanış davranışı (`hold`/`release`) yapılandırılabilir.
- **İzolasyon**
  - Modüllerin import edilmesi GPIO veya I2C'ye dokunmaz.
  - Mock modu donanım kütüphanelerini hiç yüklemez (bu, bir testle doğrulanıyor).
- **Sinyaller:** SIGINT/SIGTERM ve istisnalarda `finally` bloğunda güvenli kapanış yapılır.

### Yazılımın garanti **edemediği** durumlar

- **Süreç içindeki watchdog yazılımsaldır.** systemd watchdog'u ve `ExecStopPost` ile çalışan `relays-off.sh` betiği, ayrıca donanım watchdog'u için dosyalar hazırlandı ama **uygulanmadı ve doğrulanmadı** (`deploy/README.md`). Güç kaybına ve reset sonrası GPIO durumuna karşı koruma fiziksel doğrulama gerektiriyor (K2).
- **Boot sırasındaki pin durumu.** Pi açılırken GPIO17/22 varsayılan olarak giriş ve pull-down durumundadır. Boot güvenliği (`gpio=17,22=op,dh`) kabul edildi, ama henüz uygulanmadı.
- **Süreç kapandığında pin durumu.** Süreç sonlandığında pinler serbest kalır ve çekirdek bunları giriş moduna döndürebilir.
- **Sigorta ve kontaklar.** Uygun sigorta ve röle kontak kapasitesi fiziksel olarak doğrulanmalıdır.

## Bulut köprüsü ve mobil uygulama (Aşama 5)

- **Ayrı süreç.** Güvenlik süreci (`main.py`) ağ kodu içermez; bunu bir test doğrular. Köprü (`bridge_main.py`) controller'ın yazdığı olay kaydını (`logs/events-*.jsonl`) ve durum dosyasını (`state/status.json`) okur ve backend'in cihaz API'sine HTTPS ile gönderir (`E:\beeguard` platformu).
- **Uzaktan komut yok.** Köprü cihaza komut iletmez. Hazırlanan systemd servisinde `gpio` grubu yoktur ve `PrivateDevices=yes` ayarlıdır; bu yüzden köprü röle veya servo süremez.
- **Bağlantı kopması.** Yerel koruma etkilenmez. Olaylar kalıcı ve boyutu sınırlı SQLite kuyruğunda bekler, üstel geri çekilmeyle yeniden denenir ve orijinal zamanlarıyla gönderilir. Backend `externalEventId` (bölüm kimliği) ile idempotent olduğundan tekrar gönderim çift kayıt üretmez.
- **Sağlık bildirimi.** Durum dosyası yoksa, bayatsa veya başka bir boot'tan kalmışsa köprü heartbeat'te hiçbir zaman "sağlıklı" bildirmez (`detectionStatus = "error"`).
- **Zaman.** Pi'de RTC yok. NTP senkronu olmadan aynı boot'taki olaylar bekletilir; başka bir boot'tan gelen senkronsuz olaylar gönderilmez ve sayılır. Ayrıntı: [docs/integration/contract.md](docs/integration/contract.md).
- **Gönderilmeyenler.** PIR hareketi tek başına tehdit olarak gönderilmez. İnsan için yalnızca sahibine bildirim gider; konum ve sayı gönderilmez. Görüntü aktarımı ayrı izinlere bağlıdır ve varsayılan olarak kapalıdır (aşağıda Aşama 5E).
- **Gizli bilgi.** Cihaz anahtarı `state/bridge_credentials.json` dosyasında (`chmod 600`) tutulur. Bu dosya git'e, loglara ve telemetriye girmez; bunu da bir test doğrular.
- **İnsan bildirimi.** İnsan algılandığında yalnızca cihaz sahibine bildirim gider (`POST /device-api/human-detections`). Kolektif uyarı yoktur; insan hiçbir zaman tehdit olarak kaydedilmez.
- **Gelişmiş cihaz izleme (5D).** Heartbeat, `systemStatus` (`beeguard.device-status/1`) alanını taşır. Backend yalnızca beyaz listedeki alanları saklar; mobil cihaz detay ekranında "Sistem izleme" kartı olarak görünür. Servo açıları komut değeridir, ölçülmüş konum değildir.
- **Çalıştırma (simülasyon):** [docs/integration/simulation.md](docs/integration/simulation.md).

## Fotoğraf ve video (Aşama 5E)

- **Tetikleme.** Doğrulanmış hayvan bölümü veya insan olayı başına bir fotoğraf ve kısa bir video üretilir; PIR tek başına medya üretmez. Fotoğraf, pencere içindeki en net uygun karedir. Video olay öncesi 5 sn, son etkinlikten sonra 15 sn ve en fazla 30 sn sürer (640×480, 10 FPS, MP4/H.264). Bu değerler başlangıç değerleridir; Aşama 6'da ölçülecek.
- **Kamera.** Kamerayı yalnızca vision worker açar. Medya kareleri ondan bloklamadan alır; kodlama ayrı bir thread'de ve düşük öncelikli bir ffmpeg sürecinde yapılır. Medya hatası güvenlik mantığını hiçbir zaman etkilemez.
- **Aktarım.** Köprünün ayrı medya hattı, olay backend'e ulaştıktan sonra dosyayı SHA-256 kontrolüyle yükler ve yerel kopyayı siler. Bağlantı yokken dosyalar yerelde, en fazla 500 MB olacak şekilde bekler.
- **Gizlilik.** İnsan görüntüsü toplama (`media.capture_human`) ve aktarma (`human_safety.share_images`) ayrı ayarlardır ve ikisi de varsayılan olarak kapalıdır. Toplama kapalıyken içinde insan görünen hayvan videosu saklanmaz. Medya yalnızca arılık sahibine, kısa ömürlü bir adresle gösterilir. Saha kullanımından önce KVKK değerlendirmesi gerekir.
- **Ayrıntılar:** [docs/integration/media.md](docs/integration/media.md).

## Fiziksel testler (opt-in)

```bash
python -m pytest tests/physical --run-physical -s
```

Gerçek model testleri (`-m model`) model dosyaları ve Ultralytics kuruluysa otomatik olarak çalışır, yoksa atlanır. Yalnızca model gerektirmeyen testleri çalıştırmak için: `python -m pytest -m "not model"`.

**Test kapsamı:**

```bash
python -m coverage run --branch --source=config,main,hardware,core,vision,tools -m pytest -q
python -m coverage report
```

- **Zaman eşikleri:** Yavaş veya yüklü makinelerde, örneğin Pi'de, gerçek zamanlı test eşikleri `BEEGUARD_TEST_TIME_SCALE=3` ortam değişkeniyle ölçeklenebilir.
- **Python 3.11 doğrulaması:** Testler Windows'ta Python 3.11 (numpy 1.26 ve 2.x) ve 3.14 ile çalıştırıldı.

Şu anda yalnızca **salt okunur** bir PIR testi var (GPIO27 okunur, hiçbir çıkış sürülmez). Fiziksel testleri yalnızca Pi üzerinde ve kullanıcı gözetiminde çalıştırın.

## Fiziksel olarak doğrulanması gerekenler

- Süreç başlarken ve çıkarken (`pinctrl get 17,22`) rölelerin OFF kaldığı.
- Pi boot sırasında rölelerin istemeden çekmediği.
- Yüklü (kamera, projektör ve siren platformu) servo açı sınırları, hızları ve eksen yönleri.
- `hold`/`release` kapanış davranışı.
- Servoların güç verildiği andaki ilk sıçraması.
- `max_on_s` ve `min_off_s` değerleri, siren akımı, projektör kalkış akımı, sigorta değeri ve röle kontak kapasitesi.
- HC-SR505'in warm-up süresi ve tutma süresi.
- Pi 4'te gerçek modellerle döngü aralığı (`max_loop_gap_s`, `loop_stall`). Ölçüm `gc_freeze` açık ve kapalı yapılacak, `vision.inference_threads = 3` ile.
