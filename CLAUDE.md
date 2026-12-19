# BeeGuard — Project Instructions

## 1. Proje amacı ve çalışma kapsamı
BeeGuard, arı kovanlarına yaklaşan tehditleri kamera ve yapay zekâ ile algılayan, pan-tilt mekanizmasıyla yönelen ve ışık/ses ile caydıran Raspberry Pi tabanlı bir sistemdir. Arılara, insanlara ve yaban hayvanlarına zarar vermemek temel gereksinimdir. Proje yürütücüsü donanım ve yazılımı tek başına geliştirmektedir.

Bu aşamada hedef, mevcut prototipin donanım kontrol yazılımını ve bütünleşik çalışma mimarisini geliştirmektir. Nihai donanımın çalışır durumda olacağı varsayımıyla tasarla; fiziksel testlerin tamamlandığını varsayma. Gelecekteki saha özelliklerini mevcut prototip gereksinimleriyle karıştırma.

## 2. Donanım ve kesin bağlantılar
| Bileşen | Bağlantı / özellik |
|---|---|
| Raspberry Pi 4 | Raspberry Pi OS, ayrı adaptör, Python 3 |
| HC-SR505 PIR | OUT: BCM GPIO27 (fiziksel pin 13), VCC: 5 V pin 4, GND: pin 14 |
| İki kanallı 5 V röle | IN1: BCM GPIO17 (pin 11), IN2: BCM GPIO22 (pin 15); Active LOW |
| Röle beslemesi | VCC: 3.3 V pin 1, JD-VCC: 5 V pin 2, GND: pin 6; JD-VCC/VCC jumper çıkarılmış |
| Projektör | Helios Opto HS 3827, 50 W, 12–24 V, IP66; yaklaşık 1 kg; röle kanal 1 COM/NO |
| Siren | 12 V aktif siren, röle kanal 2 COM/NO; ses dosyası veya amplifikatör gerekmez |
| Servo sürücü | Waveshare PCA9685 Servo Driver HAT, I2C bus 1, adres 0x40; 0x70 de taramada görüldü |
| Pan servo | MG996R, PCA9685 kanal 0, turuncu sinyal kablosu |
| Tilt servo | MG996R, PCA9685 kanal 1, turuncu sinyal kablosu |
| Akü | 12 V, ölçülen 12.77 V |
| Buck converter | XL4015, aküden 6 V servo beslemesi; ölçülen 6.02 V |
| Kamera | Raspberry Pi Camera Module 2 NoIR (IMX219), CSI, libcamera/Picamera2 hedefi |

Kamera, projektör ve 12 V siren aynı hareketli platform üzerindedir ve pan-tilt ile birlikte hareket eder.

Servo kırmızı kabloları buck OUT+, kahverengi kabloları OUT−, OUT− ayrıca PCA9685 GND pinine bağlıdır. HAT yeşil VIN/GND klemensi boş kalır. Raspberry Pi, projektör ve siren buck üzerinden beslenmez. Projektör ve siren aküden uygun sigorta üzerinden röle COM/NO ile beslenir. NC kullanılmaz. GPIO numaralandırması BCM'dir.

Röle mantığı: HIGH = OFF, LOW = ON. Başlangıçta, hata halinde ve kapanışta iki çıkış OFF olmalıdır. Yazılım tek başına boot, güç kaybı veya donanım arızasında güvenli durumu garanti edemez; fiziksel fail-safe ve uygun sigorta ayrıca doğrulanmalıdır. Röleyle PWM/dimming yapma. Siren akımı, projektör kalkış akımı ve sigorta/temas kapasitesi henüz doğrulanmış kabul edilmez.

## 3. Mevcut test durumu (18 Aralık 2026)
- PIR lo/hi geçişi doğrulandı.
- GPIO17 röle ve projektör açma/kapatma testi başarılı.
- GPIO22 siren fiziksel testi kullanıcı tarafından başarıyla tamamlandı.
- PCA9685 I2C algılandı; iki servo ayrı ayrı ve birlikte yüksüz çalıştı.
- Servolar 90 derece merkezlendi; 75–105 derece aralığı yüksüz denendi. Bu aralık yüklü mekanizma için güvenlik garantisi değildir.
- Kamera sensörü algılanıyor ancak frame start timeout nedeniyle görüntü alınamıyor. Kamera adaptörü, kayıtlı video ve mock kaynakları ile geliştirme devam etmeli.
- Projektör mekanik montajı, yüklü servo testi, kablo sabitleme, bütünleşik güç/işlev testi bekliyor.
- Aşama 1 (donanım katmanı), Aşama 2 (controller, durum makinesi, politika, olay kaydı), Aşama 3 (kamera/video/görüntü kaynakları, kalite kapısı, YOLO adaptörleri, insan güvenlik dedektörü, ölçüm araçları) Aşama 4 (çok hedefli takip, kapalı çevrimli yönelme, yeniden arama, durum olayları) ve teknik denetim düzeltmeleri (19 Aralık 2026) ile Aşama 5 (bulut köprüsü, backend ve mobil entegrasyonu, 19 Aralık 2026) yazılımı yalnızca Windows'ta mock backend'ler, simülasyon ve yerel Docker backend'iyle test edildi; Raspberry Pi üzerinde henüz çalıştırılmadı. Picamera2 kaynağı yalnızca sahte kütüphaneyle test edildi.
- YOLO modelleri Windows'ta gerçek çıkarımla çalıştırıldı (entegrasyon). Veri seti görüntüleri üzerindeki ölçümler saha doğrulaması değildir; görüntülerin eğitimde kullanılıp kullanılmadığı bilinmiyor.
- Fiziksel test sonucu olmadan PASS yazma. Donanım arızasını yazılımla gizleme.

## 4. Mevcut geliştirme ortamı
**Karar (18 Aralık 2026):** Raspberry Pi bilinçli olarak kapalı ve donanımlar bağlı değil. Bütün yazılım geliştirme aşamaları Windows üzerinde mock backend ve simülasyon testleriyle tamamlanacak; Pi'ye bağlanmaya çalışılmaz. Gerçek donanım testleri, kalibrasyon ve Pi üzerindeki performans ölçümleri yazılım geliştirme bittikten sonra kullanıcı gözetiminde yapılacak. Pi erişilebilir olduğunda salt okunur ortam incelemesi ve `~/beeguard-env` içine pytest kurulumu onaylıdır.

Kod Windows proje dizininde (`E:\beeguard_donanim_yazilimi`) geliştirilir ve mock backend'lerle test edilir; hedef çalışma ortamı Raspberry Pi 4'tür. Yerel git deposu kullanılır; kullanıcı onayı olmadan GitHub'a/uzak depoya yükleme yapılmaz. Onaylı kütüphaneler: gpiozero, lgpio, adafruit-circuitpython-servokit, pytest; yapılandırma TOML (`configs/default.toml`, Python 3.11+ `tomllib`).

SSH: `ssh busra@BeeGuard.local` (yerel ağda erişim doğrulanmalı). Pi üzerinde yalnızca salt okunur ortam incelemesine izin var; GPIO çıkışı değiştirme, servo hareketi, röle tetikleme ve sistem yapılandırması değişikliği kullanıcının açık onayını gerektirir. Bağlantı kurulamazsa geliştirme mock ile sürer.
Sanal ortam: `source ~/beeguard-env/bin/activate`.
Ortam `python3 -m venv --system-site-packages ~/beeguard-env` ile oluşturuldu. `adafruit-circuitpython-servokit` kuruldu ve import doğrulandı. Python sürümünü ve mevcut bağımlılıkları önce incele. Raspberry Pi OS sürümü, kamera API uyumluluğu ve GPIO kütüphanesini kontrol et; sistem Python'una zorla pip kurma.

Bilinen manuel testler (otomatik çalıştırma; yalnızca kullanıcı fiziksel test için hazır olduğunda):
```bash
pinctrl get 27
pinctrl set 17 op dh && pinctrl set 22 op dh
# Aktif test: projektör ve siren açılır
pinctrl set 17 op dl && pinctrl set 22 op dl
# Test sonrası mutlaka kapat
pinctrl set 17 op dh && pinctrl set 22 op dh
```
ServoKit(channels=16), servo[0] pan, servo[1] tilt. Manuel testte 75, 105, 90 derece kullanıldı. Fiziksel testlerde başlangıçta projektör/siren devre dışı, hareket alanı boş ve kullanıcı gözetimi olmalı.

## 5. Hedef çalışma akışı
1. Güvenli başlangıç ve donanım sağlık kontrolü; röleler kapalı.
2. PIR ile hareket olayı al; kamera görüntüsünü değerlendir.
3. YOLO ile tehdit sınıflandırması, güven skoru ve bounding box üret.
4. Hedef doğrulama ve önceliklendirme; tek kareye dayanarak caydırma başlatma.
5. Kamera koordinatlarını kalibre edilmiş pan/tilt kontrolüne dönüştür. Kamera montajı, görüş alanı, eksen yönleri ve projektör hizası ölçülmeden kesin dönüşüm varsayma.
6. Güvenli hedef ve geçerli politika varsa sınırlı süreli caydırma uygula; hedef kaybı, hata veya timeout durumunda çıkışları kapat. İnsan algısında, güvenliği doğrulanmamış her çıkışı kapat.
7. Cooldown, olay kaydı, izleme ve bekleme durumuna dönüş.

Önerilen durum makinesi: IDLE, DETECTING, TRACKING, DETERRENCE, COOLDOWN, FAULT, SHUTDOWN. Geçişler test edilebilir ve açık olmalı. PIR tek başına siren/ışık tetiklemez. Kamera yoksa gerçek caydırma devre dışı; mock testleri fiziksel çıkışları varsayılan olarak çalıştırmaz.

## 6. Algılama ve caydırma gereksinimleri
Kullanıcının özel YOLO modeli hedeflenen 5 hayvan sınıfı için eğitilmiştir; yeniden eğitim yapılmayacaktır. Model dosyası ve sınıf isimleri entegrasyon aşamasında (Aşama 3) sağlanacaktır; o zamana kadar sınıf eşlemesi yapılandırılabilir kalır. Pi 4 üzerinde performans ölçmeden FPS veya model boyutu garantileme; kayıtlı videolarla FPS, çıkarım gecikmesi, CPU, RAM ve işlemci sıcaklığı ölçülecek, kamera düzelince canlı görüntü ve uçtan uca gecikme ayrıca test edilecek. Daha önce listelenen aday sınıflar: ayı, yaban domuzu, sansar, porsuk, kirpi, tilki/köpek, insan, kemirgen (hangi 5 sınıfın modelde olduğu henüz bildirilmedi). Özel modelin insan algılama yeteneği ayrıca doğrulanacaktır; doğrulanmadan insan yokluğu varsayılmaz. Bilinmeyen sınıf ve düşük güven durumunda caydırma yok. Yalnızca insan algılandığında caydırma yapılmaz (siren ve projektör kapalı); kayıt/bildirim yapılır. İnsan görüntülerinin kalıcı kaydı ve aktarımı varsayılan olarak kapalıdır. İnsan ve hayvan aynı karedeyse hayvan takibi önceliklidir, caydırıcılar ise yalnızca insan güvenliği doğrulanmışsa çalışır (ayrıntı: 6a, 19 Aralık 2026 nihai insan güvenliği kararı).

Mevcut prototipte bütün uygun hayvanlar için aynı 12 V siren kullanılır. Hayvan türüne özel ses dosyaları, ultrason, ses frekansı üretimi veya ışık parlaklığı kontrolü mevcut donanımın yeteneği değildir. Röleyle hızlı strobe üretme. Işık/ses süreleri, cooldown, güven eşikleri ve izin verilen açı aralıkları yapılandırılabilir; doğrulanmamış değerler saha kullanımına açılmaz. Hayvan türlerine göre caydırma izinleri ve süreleri yapılandırılabilir olur; doğrulanmamış caydırma politikaları gerçek donanımda etkinleştirilmez. Kamera çalışmıyorsa veya görüntü güvenilir değilse otomatik caydırma yapılmaz. Süresiz aktivasyon yasak; monotonic clock ve bağımsız zaman aşımı mekanizması tasarla. Arı stresi ve hayvan refahı açısından saha parametreleri ayrıca onaylanmalı.

Gelecek Ar-Ge kapsamı (şimdilik arayüz/extension point, fiziksel olarak mevcut kabul etme): türe özel yönlü ses/ışık, IR gece görüşü (NoIR kamera için IR aydınlatıcı ileride eklenecek), 360° kapsama (mevcut prototipte MG996R ve tek HC-SR505 kullanılır), çoklu PIR/farklı hareket sensörleri ve farklı motor tipleri, 2–5 günlük anti-habituasyon varyasyonları, tek kovanda mikrofon/sıcaklık/nem/ivme ile stres kontrolü, LoRaWAN/MQTT ve bildirim, güneş paneli/batarya enerji yönetimi. CO2 sensörü ve su püskürtme kapsam dışıdır. Gelecekte stres algılanırsa sessiz mod. İnsan için siren yok.

## 6a. Kesinleşen kararlar (18 Aralık 2026, kullanıcı onaylı)
- Mimari, geliştirme planı ve güvenlik yaklaşımı onaylandı; Aşama 1 başlatıldı. Sonraki aşamaya kullanıcı onayı olmadan geçilmez.
- Kapalı çevrimli görsel hedef takibi kullanılacak (kamera hareketli platform üzerinde).
- Şimdilik yeni donanım alınmayacak, mevcut bağlantılar değişmeyecek. Hareket algılama ve motor katmanları ileride farklı sensör/çoklu PIR/farklı motorlara geçişe izin verecek kadar soyut, ama gereksiz karmaşıklıktan uzak tutulacak (`MotionSource`, `PositionAxis` arayüzleri).
- Yazılımsal watchdog kullanılır; işletim sistemi kilitlenmesi, süreç öldürülmesi veya güç kaybına karşı garanti sağlamadığı belgelenir.
- Boot güvenliği önerisi (`/boot/firmware/config.txt` içinde `gpio=17,22=op,dh`) kabul edildi ancak şimdi uygulanmayacak; ileride kullanıcı gözetiminde uygulanıp test edilecek.
- Röleler Active LOW; açılış, kapanış, hata ve zaman aşımında OFF.
- Servo açıları, hızları, eksen yönleri ve mekanik sınırlar yapılandırılabilir. Güvenli değerler fiziksel yük testleriyle belirlenecek; o zamana kadar `validated = false` ve saha (`profile = "field"`) için onaylı değildir.
- Servo kapanış davranışı (`hold`/`release`) yapılandırılabilir; fiziksel testlerden sonra kesinleştirilecek.
- Geçici hatalarda sınırlı otomatik toparlanma, kritik hatalarda manuel müdahale (röle fault'u yalnızca açık `reset_fault()` ile temizlenir).
- Mevcut prototipte tek tip siren ve aç/kapa kontrollü projektör kullanılır.
- Denetim sonrası kararlar (19 Aralık 2026):
  - K1: systemd watchdog (`Type=notify`, `WatchdogSec`, `ExecStopPost` ile `deploy/relays-off.sh`) ve BCM2835 donanım watchdog'u birlikte kullanılacak; dosyalar `deploy/` altında hazır, Pi'ye **uygulanmadı**. Harici güvenlik devresinin koruma sağladığı varsayılmaz.
  - K2: GPIO/röle durumu (süreç dışı, boot, reset) Aşama 6'da fiziksel olarak doğrulanacak; gerekirse pull-up eklenecek. Şimdilik donanım değişikliği yok.
  - Y5: Siren sistemde kalır. Gerçek donanımda projektör ve siren için ayrı izinler var (`[permissions] light`, `siren`); otomatik siren ayrıca `vision.human_detection_validated` ve `permissions.siren_environment_validated` gerektirir.
  - ~~İnsan algılandığında hiçbir otomatik servo hareketi yok (insan kilidi).~~ 19 Aralık 2026 nihai insan güvenliği kararıyla değişti (aşağıda). Gerçek servo hareketi `permissions.servo_motion` ile ayrıca açılır; izin yoksa servolara hiç komut gitmez.
  - Kamera zaman damgası sensör zamanından alınır (Picamera2 `SensorTimestamp`); doğrulanamayan zaman damgalı kare reddedilir.
  - Kontrol döngüsü zamanlaması (19 Aralık 2026): yük altında görülen 0.42 sn'lik döngü aralığının iki nedeni bulundu.
    - Büyük heap'te tam GC duraklaması. Düzeltme: `controller.gc_freeze` ile başlangıç heap'i `gc.freeze()` ile dondurulur.
    - Testlerin kapatmadan bıraktığı 64 `relay-watchdog` thread'i. Düzeltme: `tests/conftest.py` içindeki fixture bu kartları kapatır.
    - Döngü aralığı `loop_stall` olayı ve `shutdown.max_loop_gap_s` ile izlenir. Test eşiği gevşetilmedi, sıkılaştırıldı: en uzun aralık < heartbeat süresinin yarısı ve ≥ 20 tick/sn, `TIME_SCALE` ölçeklemesi yok. Pi'deki değerler henüz ölçülmedi.
  - Hatalı veya artık geçersiz davranışı doğrulayan eski testler gerekçeli olarak güncellendi (commit mesajında listelendi).
  - YOLO modeli yeniden eğitilmeyecek; açık algılama konuları `docs/detection_todo.md`.
- **İnsan güvenliği (nihai karar, 19 Aralık 2026; önceki "insan kilidi" kararının yerine geçer):**
  - Yalnızca insan algılandığında siren ve projektör hiçbir zaman çalışmaz.
  - İnsan algılandığında kamerayla servo takibi, mobil bildirim, olay kaydı ve görüntü aktarımı desteklenir. Her biri ayrı yönetilir: `[human_safety] track`, `notify`, `share_images`; gerçek donanımda ayrıca `permissions.human_tracking`. Gerçek donanım izinleri fiziksel doğrulama bitene kadar kapalıdır; `share_images` varsayılan olarak kapalıdır.
  - İnsan ve hayvan aynı anda algılanırsa hayvan takibi önceliklidir; insan için ayrıca bildirim gönderilir. Onaylı bir hayvan hedefi varken veya çıkışlar açıkken platform insana dönmez.
  - Hayvan caydırması sürerken insan algılanırsa caydırma koşulsuz durmaz. Her çıkış ayrı değerlendirilir: güvenlik koşulları doğrulanmış çıkış devam eder, doğrulanamayan çıkış kapanır ve o oturumda yeniden açılmaz.
  - Güvenlik koşulları: siren için `siren_with_human_validated` (güvenli ses şiddeti ve maruz kalma mesafesi, Aşama 6); projektör için `light_with_human_validated` ve insanın ışın eksenine `light_beam_clearance` kadar uzak olması (yer tutucu değer). İkisi de varsayılan olarak `false`; bu yüzden Aşama 6'ya kadar insan görüldüğünde iki çıkış da kapanır.
  - İnsan kontrolünden geçmemiş karede güvenlik doğrulanamaz; caydırma başlamaz veya kapanır.
  - Watchdog, süre sınırları, cooldown, saatlik sınır, servo hız ve açı sınırları değişmedi. İnsan varken otomatik merkeze dönüş ve yeniden arama yapılmaz.
- Aşama 5 kararları ve sonuçları (19 Aralık 2026):
  - **Köprü.** `bridge/` ve `bridge_main.py` ayrı bir süreçtir; HTTPS REST ile mevcut FastAPI cihaz API'sini kullanır, MQTT yoktur. Güvenlik süreci ağ kodu içermez (testle doğrulanır). Köprü yalnızca olay kaydını ve `state/status.json` dosyasını okur; cihaza komut göndermez. systemd servisinde `gpio` grubu yoktur ve `PrivateDevices=yes` ayarlıdır.
  - **Sözleşme.** `docs/integration/contract.md`; telemetri şeması `beeguard.status/3`.
    - Hayvan bölümü kimliği `episode_id`, backend'in `externalEventId` alanıdır ve idempotent davranılır.
    - Caydırma sonucu dürüst bildirilir (`not_applied` / `no_longer_visible` / `still_detected` / `unknown`).
    - PIR tek başına ve insan hiçbir zaman tehdit olarak gönderilmez.
  - **Zaman.** Pi'de RTC yok. Aynı boot'ta NTP senkronu beklenir; başka bir boot'tan gelen senkronsuz olay gönderilmez ve sayılır. Field profili `https://` ister ve `assume_clock_synced_if_unknown` ayarını reddeder.
  - **Kuyruk.** Kalıcı SQLite, boyutu sınırlı, üstel geri çekilmeli. Bayat veya eksik durum dosyası hiçbir zaman "sağlıklı" bildirilmez.
  - **Mobil platform (`E:\beeguard`) değişiklikleri.**
    - U3: "Güvende" için çevrimiçi cihaz ve çalışan kamera ile algılama gerekir.
    - U4: `backend/config/animal_classes.beeguard.json`: ayı kritik, yaban domuzu yüksek, porsuk yüksek, sansar orta, kirpi düşük. Bunlar yapılandırılabilir başlangıç değerleridir, bilimsel olarak doğrulanmış değildir. Tilki tutuldu ama model sınıfı olarak gösterilmez.
    - U11: cihaz başına hız sınırı.
    - İnsan bildirimi yalnızca sahibine gider, kolektif uyarı yoktur.
    - 5D: heartbeat `systemStatus` (beyaz liste) ve mobil "Sistem izleme" kartı.
  - **Ertelenenler.** Gerçek görüntü yükleme kapalı (`bridge.upload_snapshots = false`, `human_safety.share_images = false`); cihazda anlık görüntü hattı henüz yok. Gerçek kamera yayını Aşama 6 sonrasına ertelendi (simülasyon yayınıyla test edildi). Edge ajanı Pi'de çalıştırılmaz.
  - **Döngü zamanlama testi.** Ortalama tick hızı karşılaştırması kaldırıldı: Docker/WSL çalışırken eski, daha önce geçen commit'te de 12–23 tick/sn arasında oynadı, yani makineyi ölçüyordu. Yerine p95 aralık < heartbeat süresinin dörtte biri geldi. Bu ölçütün GC duraklamasını yakaladığı kanıtlandı: freeze kapalıyken p95 = 0,187 sn. Mutlak en uzun aralık sınırı (< heartbeat süresinin yarısı) değişmedi.
- Geliştirme sırası değişikliği (19 Aralık 2026, kullanıcı onaylı): Teknik denetim ve hata düzeltme aşaması onaylandı. Sıra şöyle değişti: Aşama 5 mobil uygulama entegrasyonu (simülasyon), Aşama 6 fiziksel testler ve kalibrasyon, Aşama 7 uçtan uca sistem testleri. Daha önce "Aşama 5" olarak anılan fiziksel test işleri artık Aşama 6'dır. Mobil uygulamanın kaynak kodu kullanıcı tarafından verilecek; entegrasyon kodu, iki projenin mimarisi incelenip plan onaylanmadan yazılmaz.
- Aşama 4 kararları (18 Aralık 2026):
  - Kapalı çevrimli yönelme: pinhole modeliyle piksel→açı, yakalama anındaki platform pozisyonuna göre gecikme telafisi, kazanç ≤ 1, kare başı adım sınırı, deadband (1°) < devam histerezisi (2°) < nişan toleransı (3°), iz merkezinde EMA. Tüm kalibrasyon değerleri yer tutucudur; `aiming.calibrated = false` iken gerçek donanımda caydırma reddedilir.
  - Hedefe nişan alınmadan (3 kare art arda) veya hedef mekanik menzil dışındayken caydırma yok. Caydırma sırasında takip sürer; nişan 1 sn kaybedilirse çıkışlar kapanır. Caydırma sırasında hedef değiştirilmez (kilit).
  - Hedef seçimi skor + histerezis (öncelik baskın); benzer hayvanlar arasında geçiş yapılmaz.
  - Yeniden arama yalnızca caydırma öncesi kayıplarda, sınırlı süre/açı/hızla. Caydırma sırasında kayıpta COOLDOWN (hayvan kovalanmaz). İnsan görünürken yeniden arama ve merkeze dönüş yapılmaz (insan takibi için 19 Aralık 2026 kararına bakın). IDLE/COOLDOWN'da merkeze dönüş.
  - `status` olayı (şema `beeguard.status/1`) mobil uygulamaya aktarılabilecek biçimde; ağ entegrasyonu yok.
  - İnsan dedektörü çözünürlüğü (640/960/daha yüksek) Pi üzerinde ölçülecek; `human_detection_validated = false` kalır. Model yeniden eğitilmeyecek.
- Aşama 3 kararları (18 Aralık 2026):
  - Yaban hayatı modeli: YOLO11n, `models/beeguard_yolo11n_wildlife_best.pt` (orijinali `E:\bear_project1\beeguard_yolo11n_wildlife_best.pt`, değiştirilmez). Metadata'dan doğrulanan sınıflar: 0 Badger, 1 Bear, 2 Boar, 3 Hedgehog, 4 Marten → BeeGuard etiketleri badger, bear, wild_boar, hedgehog, marten. Modelde insan sınıfı yok. Dedektör sınıf tablosu birebir eşleşmezse başlamaz.
  - Beş türün tamamı caydırma hedefidir (kullanıcı kararı). İleride caydırılması yasak bir tür tanımlanırsa (`allowed = false`) varlığında caydırma engellenir.
  - İnsan güvenlik dedektörü: standart COCO YOLO11n (`models/yolo11n.pt`, yalnızca `person`). İnsan modeli yapılandırılmışsa veya gerçek çıkışlar kullanılıyorsa, insan kontrolünden geçmemiş karede caydırma yapılmaz; `human_detection_validated = false` iken gerçek donanımda caydırma reddedilir.
  - Kalite kapısı: geçersiz, bayat, karanlık, aşırı parlak, düz ve bulanık kareler reddedilir. Kamera çalışıp görüntü kullanılamıyorsa (UNUSABLE) caydırma yapılmaz ama bu kamera arızası sayılmaz. Görüntü tazeliği yakalanma anına göre ölçülür.
  - Yapılandırma katmanlı: `configs/default.toml` + overlay'ler (`configs/wildlife.toml`, yerel dosyalar). Model ağırlıkları Git'e girmez.
  - FAULT'tan çıkış şimdilik programı yeniden başlatmakla yapılır.
- Aşama 2 kararları: caydırma `deterrence.enabled` ile ayrıca açılır (varsayılan kapalı); varsayılan config'te tür tanımı yoktur (model sınıfları Aşama 3'te gelecek). Gerçek çıkışlarda caydırma; donanım/politika parametreleri, insan algılama ve hedefe yönelme kalibrasyonu (Aşama 4) doğrulanmadan reddedilir. Bilinmeyen sınıf ve `allowed = false` türler `unknown_block_confidence` üstünde caydırmayı engeller (ışın içindeki hedef dışı hayvanları korumak için). Caydırma kapalıyken (`enabled = false`) politika doğrulaması gerekmez; sistem yalnızca izler.

## 7. Önerilen depo mimarisi
Mevcut depo varsa önce incele, kullanıcı kodunu koru. Aşağıdaki yapı başlangıç önerisiydi; Aşama 1'de buna ek olarak `hardware/interfaces.py` (sözleşmeler), `hardware/mock.py`, `hardware/real.py` (gerçek backend'ler, lazy import), `hardware/factory.py` (backend seçimi ve güvenli açılış/kapanış sırası), `configs/default.toml`, `pyproject.toml` (pytest ayarları), `requirements-dev.txt` ve `tests/physical/` (opt-in, `--run-physical`) eklendi.
```text
BeeGuard/
  CLAUDE.md
  README.md
  main.py
  config.py
  hardware/
    __init__.py
    pir.py
    servo.py
    relay.py
    light.py
    siren.py
  vision/
    __init__.py
    camera.py
    detector.py
    tracking.py
  core/
    __init__.py
    controller.py
    deterrence.py
  tests/
  models/
  logs/
  requirements.txt
  .gitignore
```
Donanım erişimini arayüz/adaptörlerle soyutla; gerçek ve mock backend aynı sözleşmeyi kullansın. Röle sürücüsünü tek sahip yönetsin. Servo kontrolü açı clamp, hız sınırlama, deadband ve kalibrasyon içersin. Güvenli varsayılan: mock/dry-run; gerçek donanım açıkça seçilmeli, caydırma ayrıca açıkça etkinleştirilmeli. Donanım modülleri import edildiğinde GPIO/I2C işlemi başlatmasın. Merkezi controller güvenlik politikasının tek karar noktası olsun. Kamera hatası, I2C hatası, GPIO hatası, SIGINT/SIGTERM ve istisnalarda güvenli kapanış uygulanmalı. Fiziksel güvenlik yazılımsal cleanup'a bağımlı bırakılmamalı.

## 8. Geliştirme sırası ve kabul kriterleri
- Aşama 1: depo/ortam incelemesi, config, donanım arayüzleri, mock backend, PIR/röle/servo modülleri ve unit testler. Kamera veya YOLO kurulumu bu aşamanın ön koşulu değildir.
- Aşama 2: merkezi durum makinesi, zaman aşımı, cooldown, güvenli kapanış, simüle olaylarla entegrasyon testleri.
- Aşama 3: kamera/video/mock kaynakları ve YOLO adaptörü, sınıf eşlemesi, performans ölçümü.
- Aşama 4: hedef takibi, kamera/servo kalibrasyonu ve güvenli caydırma politikası.
- Aşama 5: mobil uygulama entegrasyonu. Simülasyon ortamında, fiziksel donanımın tamamlanması beklenmeden yapılır. Mevcut BeeGuard mobil uygulaması sıfırdan yazılmaz; tasarımı ve işlevleri mümkün olduğunca korunur. Önce iki projenin mimarisi incelenir, entegrasyon planı kullanıcıyla birlikte oluşturulur ve onaylanır, sonra kod yazılır. Bu aşamada gerçek donanım kontrolü etkinleştirilmez ve mevcut güvenlik mekanizmaları gevşetilmez. Onaylı plan (19 Aralık 2026):
  - 5A veri sözleşmesi: status/2 → backend eşlemesi, `episode_id`, IDLE dahil periyodik durum özeti, saat senkronu.
  - 5B bulut köprüsü: ayrı süreç, kalıcı ve sınırlı SQLite kuyruğu, backoff, idempotency, bayat durumda "sağlıklı" göndermeme.
  - 5C backend ve mobil: U3 "güvende" düzeltmesi, U4 hayvan sınıfları, U11 cihaz başına rate limit, Docker yığınıyla uçtan uca simülasyon.
  - 5D gelişmiş cihaz izleme: genişletilmiş heartbeat, migration, mobil cihaz detayı.
  - Protokol HTTPS REST, mevcut FastAPI cihaz API'si; MQTT yok. Eski edge ajanı Pi'de çalıştırılmaz. Kamera, YOLO, PIR, servo, projektör ve sirenin tek yetkili kontrolcüsü bu donanım yazılımıdır. Mobil uygulamadan uzaktan aktüatör komutu yok. Gerçek görüntü yükleme kapalı. Canlı yayın Aşama 6 sonrasına ertelendi; simülasyon yayınıyla test edilir.
- Aşama 6: kullanıcı gözetiminde fiziksel testler ve kalibrasyon: GPIO/röle boot ve reset durumu, yüklü servo testi, servo gecikmesi, kamera/Picamera2 doğrulaması, yönelme kalibrasyonu, Pi performans ölçümleri, `deploy/` dosyalarının uygulanması.
- Aşama 7: uçtan uca sistem testleri. Pi, gerçek donanım ve mobil uygulama birlikte test edilir; eş zamanlı sistem testi ve saha güvenlik doğrulaması bu aşamadadır.

Testler: active-low dönüşümü, açılış/kapanış OFF, hata/timeout OFF, insan/bilinmeyen sınıf engeli, düşük güven, açı sınırları, hedef kaybı, cooldown, mock izolasyonu, kamera kesintisi, tekrarlı PIR olayları. Testler donanım olmadan çalışabilmeli. Fiziksel testleri ayrı ve opt-in tut. Çalıştırılan testleri, sonuçları ve çalıştırılamayan testleri ayrı raporla.

## 9. Claude Code çalışma kuralları
- Kullanıcıyla Türkçe iletişim kur; kod tanımlayıcıları İngilizce, anlaşılır ve tutarlı olsun.
- İlk oturumda depo, işletim sistemi, Python ortamı ve mevcut dosyaları incele; kısa plan ve belirsizlikleri bildir. Önce Aşama 1 ile sınırla; sonraki aşamalara kendiliğinden geçme.
- Kullanıcının onayı olmadan pinleri, voltajları, bağlantıları, mekanik sınırları veya proje kapsamını değiştirme. Eksik bilgiyi uydurma.
- Basit, modüler, type hint içeren ve test edilebilir Python yaz. Gereksiz framework ve bağımlılık ekleme.
- Gerçek GPIO, röle, servo, siren ve projektör testlerini kullanıcı hazır olduğunu söylemeden çalıştırma. SSH erişimi veya fiziksel donanım varmış gibi davranma.
- sudo, sistem paketleri, servis kurulumu, reboot, silme ve uzak makinede değişiklikler için önceden onay al. Otomatik başlangıç servisini güvenlik testlerinden önce etkinleştirme.
- Git commit mesajlarına Claude, Claude Code veya Anthropic adına co-author satırı, imza ya da tanıtım metni ekleme; yalnızca kullanıcının yapılandırılmış Git kimliğini kullan.
- Mevcut değişiklikleri koru; izinsiz git reset/force push yapma. Gizli anahtarları, kişisel verileri, ham kayıtları ve büyük model dosyalarını depoya ekleme.
- Her aşama sonunda değişen dosyaları, mimari kararları, test komutlarını, gerçek sonuçları, açık riskleri ve sonraki adımı bildir. README ve bağımlılık listesini güncel tut.
- Bu dosyada öneri olarak belirtilen mimari kararlar kullanıcı onayıyla değişebilir. Donanım doğrulaması ve yeni kararlar geldikçe bu dosyayı kullanıcıyla birlikte güncelle.
