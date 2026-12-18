# BeeGuard

BeeGuard, arı kovanlarına yaklaşan hayvanları kamera ve YOLO ile algılayan, pan-tilt platformuyla hedefe yönelen ve projektör/siren ile **zarar vermeden** caydıran Raspberry Pi 4 tabanlı bir prototiptir. Proje kuralları ve donanım referansı için [CLAUDE.md](CLAUDE.md) dosyasına bakın.

> **Durum: Aşama 3 tamamlandı (kamera/video kaynakları, kalite kapısı, YOLO11n yaban hayatı modeli, COCO insan güvenlik dedektörü, ölçüm araçları).**
>
> - Yazılım yalnızca Windows üzerinde mock backend'ler, simülasyon ve gerçek model çıkarımıyla test edildi.
> - Raspberry Pi üzerinde henüz çalıştırılmadı; Picamera2 entegrasyonu yalnızca sahte kütüphaneyle test edildi.
> - Hiçbir fiziksel güvenlik parametresi ve hiçbir algılama başarısı saha koşullarında doğrulanmış değildir.
> - Hedefe yönelme (Aşama 4) henüz yok.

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
  runtime.py            Config → donanım + vision + kayıt + controller
vision/
  types.py              Detection, Frame, DetectorOutput, VisionResult
  camera.py             FrameSource: Mock, VideoFile, ImageFolder, Picamera2 (IMX219 NoIR)
  quality.py            Kalite kapısı: geçersiz/bayat/karanlık/parlak/düz/bulanık
  detector.py           YOLO yaban hayatı + COCO insan dedektörü, SafetyDetector
  worker.py             Arka plan yakalama/kalite/çıkarım thread'i (controller'ı bloklamaz)
tools/
  benchmark.py          Performans ölçümü (Pi 4 için): gecikme, FPS, CPU, RAM, sıcaklık
  evaluate.py           YOLO formatlı klasörde çevrimdışı algılama kontrolü
  sysmon.py             Sistem kaynak örnekleyici
configs/wildlife.toml   Model, sınıf eşleme ve tür politikaları overlay'i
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
4. Karede insan (`human_min_confidence` eşiğinden itibaren), bilinmeyen sınıf veya korunan tür (`allowed = false`) olmamalı.
5. `deterrence.enabled = true` olmalı ve saatlik aktivasyon sınırına ulaşılmamış olmalı.
6. Gerçek çıkışlarda ek olarak:
   - bütün donanım ve politika parametreleri doğrulanmış olmalı,
   - insan algılaması doğrulanmış olmalı (`human_detection_validated`),
   - hedefe yönelme kalibre edilmiş olmalı (Aşama 4).

   Bu koşullar sağlanmadıkça gerçek donanımda caydırma reddedilir.

Caydırma sırasında insan, bilinmeyen sınıf veya korunan tür görülürse, hedef kaybolursa, kamera güvenilmez hâle gelirse ya da süre dolarsa çıkışlar hemen kapanır ve sistem COOLDOWN durumuna geçer. COOLDOWN süresince gelen PIR olayları yok sayılır ve sayıları kaydedilir.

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

## Güvenlik mekanizmaları (yazılım)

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

- **Watchdog yazılımsaldır.** Çekirdek veya işletim sistemi kilitlenmesine, sürecin `kill -9` ile öldürülmesine ve güç kaybına karşı koruma sağlamaz.
- **Boot sırasındaki pin durumu.** Pi açılırken GPIO17/22 varsayılan olarak giriş ve pull-down durumundadır. Boot güvenliği (`gpio=17,22=op,dh`) kabul edildi, ama henüz uygulanmadı.
- **Süreç kapandığında pin durumu.** Süreç sonlandığında pinler serbest kalır ve çekirdek bunları giriş moduna döndürebilir.
- **Sigorta ve kontaklar.** Uygun sigorta ve röle kontak kapasitesi fiziksel olarak doğrulanmalıdır.

## Fiziksel testler (opt-in)

```bash
python -m pytest tests/physical --run-physical -s
```

Gerçek model testleri (`-m model`) model dosyaları ve Ultralytics kuruluysa otomatik olarak çalışır, yoksa atlanır. Yalnızca model gerektirmeyen testleri çalıştırmak için: `python -m pytest -m "not model"`.

Şu anda yalnızca **salt okunur** bir PIR testi var (GPIO27 okunur, hiçbir çıkış sürülmez). Fiziksel testleri yalnızca Pi üzerinde ve kullanıcı gözetiminde çalıştırın.

## Fiziksel olarak doğrulanması gerekenler

- Süreç başlarken ve çıkarken (`pinctrl get 17,22`) rölelerin OFF kaldığı.
- Pi boot sırasında rölelerin istemeden çekmediği.
- Yüklü (kamera, projektör ve siren platformu) servo açı sınırları, hızları ve eksen yönleri.
- `hold`/`release` kapanış davranışı.
- Servoların güç verildiği andaki ilk sıçraması.
- `max_on_s` ve `min_off_s` değerleri, siren akımı, projektör kalkış akımı, sigorta değeri ve röle kontak kapasitesi.
- HC-SR505'in warm-up süresi ve tutma süresi.
