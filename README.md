# BeeGuard

BeeGuard, arı kovanlarına yaklaşan hayvanları kamera ve YOLO ile algılayan, pan-tilt platformuyla hedefe yönelen ve projektör/siren ile **zarar vermeden** caydıran Raspberry Pi 4 tabanlı bir prototiptir. Proje kuralları ve donanım referansı için [CLAUDE.md](CLAUDE.md) dosyasına bakın.

> **Durum: Aşama 1 (donanım kontrol katmanı).** Yazılım yalnızca Windows üzerinde mock backend'lerle test edildi. Raspberry Pi üzerinde henüz çalıştırılmadı. Hiçbir fiziksel güvenlik parametresi doğrulanmış değildir.

## Klasör yapısı

```text
main.py                 Aşama 1 donanım öz-denetimi (açılış → sağlık → güvenli kapanış)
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
vision/, core/          Aşama 2–4 için ayrılmış paketler (henüz boş)
tests/                  Donanımsız unit testler
tests/physical/         Opt-in fiziksel testler (--run-physical)
models/, logs/          Depoya eklenmez (.gitignore)
```

## Kurulum

**Windows (geliştirme):** Python 3.11 veya üstü gerekir.

```bash
pip install -r requirements-dev.txt
python -m pytest
python main.py            # mock + dry-run öz-denetimi
```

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
