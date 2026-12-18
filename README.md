# BeeGuard

BeeGuard, arı kovanlarına yaklaşan hayvanları kamera ve YOLO ile algılayan, pan-tilt platformuyla hedefe yönelen ve projektör/siren ile **zarar vermeden** caydıran Raspberry Pi 4 tabanlı bir prototiptir. Proje kuralları ve donanım referansı için [CLAUDE.md](CLAUDE.md) dosyasına bakın.

> **Durum: Aşama 2 tamamlandı (merkezi controller, durum makinesi, güvenlik politikası).** Yazılım yalnızca Windows üzerinde mock backend'ler ve simülasyonla test edildi. Raspberry Pi üzerinde henüz çalıştırılmadı. Hiçbir fiziksel güvenlik parametresi doğrulanmış değildir. Kamera, YOLO ve hedefe yönelme (Aşama 3–4) henüz yok.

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
  types.py              Detection, Frame, VisionResult
  camera.py             FrameSource sözleşmesi, MockFrameSource
  detector.py           Detector sözleşmesi, NullDetector, ScriptedDetector
  worker.py             Arka plan yakalama/çıkarım thread'i (controller'ı bloklamaz)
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
```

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

Şu anda yalnızca **salt okunur** bir PIR testi var (GPIO27 okunur, hiçbir çıkış sürülmez). Fiziksel testleri yalnızca Pi üzerinde ve kullanıcı gözetiminde çalıştırın.

## Fiziksel olarak doğrulanması gerekenler

- Süreç başlarken ve çıkarken (`pinctrl get 17,22`) rölelerin OFF kaldığı.
- Pi boot sırasında rölelerin istemeden çekmediği.
- Yüklü (kamera, projektör ve siren platformu) servo açı sınırları, hızları ve eksen yönleri.
- `hold`/`release` kapanış davranışı.
- Servoların güç verildiği andaki ilk sıçraması.
- `max_on_s` ve `min_off_s` değerleri, siren akımı, projektör kalkış akımı, sigorta değeri ve röle kontak kapasitesi.
- HC-SR505'in warm-up süresi ve tutma süresi.
