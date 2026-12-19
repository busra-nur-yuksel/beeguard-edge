# Yerel simülasyon: donanım yazılımı + köprü + backend + mobil uygulama (Aşama 5C)

Her şey mock donanımla çalışır: röle, servo, PIR ve kamera simüle edilir. Raspberry Pi gerekmez ve kullanılmaz. Simülasyon cihazları backend'de `isSimulated = true` olarak işaretlidir; uygulamada "Simülasyon cihazı" olarak görünür ve gerçek saha verisi gibi sunulmaz.

Komutlar Windows'ta Git Bash için yazılmıştır. PowerShell'de yol ayırıcıları ve sanal ortam yolları buna göre değişir.

## 1. Backend yığını (`E:\beeguard`)

```bash
cd /e/beeguard
docker compose up -d --build                      # postgres, redis, backend, worker, mediamtx, mailpit
curl http://localhost:8000/api/v1/health          # {"status":"ok"}
docker compose exec -T backend python -m scripts.seed_dev --credentials-out /tmp/devices.json
docker compose cp backend:/tmp/devices.json simulator/devices.json   # git'e girmez
```

- **Örnek kullanıcılar:** şifre `BeeGuard123` (yalnızca geliştirme).
  - `demo@beeguard.dev`: SIM-DEMO-1 cihazının sahibi.
  - `komsu@beeguard.dev`: yaklaşık 2,5 km uzakta.
  - `uzak@beeguard.dev`: 5 km'nin dışında.
- **Hayvan sınıfları:** `backend/config/animal_classes.beeguard.json` dosyasından gelir (`ANIMAL_CLASS_CONFIG_PATH`). Tehdit seviyeleri başlangıç değerleridir ve yapılandırılabilir; bilimsel olarak doğrulanmış risk seviyeleri değildir.

## 2. Donanım yazılımı ve köprü (`E:\beeguard_donanim_yazilimi`)

```bash
cd /e/beeguard_donanim_yazilimi
python -m pip install -r requirements-dev.txt httpx      # httpx yalnızca köprü için
python tools/bridge_credentials.py --devices /e/beeguard/simulator/devices.json --name SIM-DEMO-1
# 1. terminal: köprü (ayrı süreç)
python bridge_main.py --config configs/sim_bridge.toml
# 2. terminal: controller simülasyonu (mock donanım)
python tools/simulate.py --config configs/sim_bridge.toml --scenario boar
```

`tools/bridge_credentials.py` cihaz anahtarını `state/sim/bridge_credentials.json` dosyasına yazar. Bu dosya git'e girmez ve anahtar ekrana yazdırılmaz.

**Senaryolar (`--scenario`):**

| Senaryo | Ne olur | Beklenen sonuç |
|---|---|---|
| `boar` | PIR uyandırır; yaban domuzu 3–15. saniyelerde görünür; caydırma uygulanır (mock röle) | Sahibine "Yaban domuzu" bildirimi (yüksek); komşuya kolektif uyarı; tehdit geçmişinde caydırma sonucu |
| `bear` | Aynı akış, ayı ile | Kritik seviye |
| `human` | Yalnızca insan | Tehdit yok. Sahibine "Arılıkta insan algılandı" bildirimi gider; komşuya hiçbir şey gitmez |
| `human_and_boar` | Önce insan, sonra hayvan | Hayvan takip edilir; Aşama 6'ya kadar hiçbir caydırıcı açılmaz (`not_applied`); ayrıca insan bildirimi gider |
| `human_during_deterrence` | Caydırma sürerken insan gelir | Doğrulanmamış çıkışlar kapanır; sonuç `unknown` |
| `camera_stall` | Çıkarım takılır → sağlık kontrolü başarısız olur → FAULT | Cihaz `detectionStatus = error`; arılık "Güvende" görünmez |
| `idle`, `sequence` | Boşta bekleme; hayvan ve ardından insan | — |

**Bağlantı kopması denemesi:** Köprüyü kapatıp bir senaryo çalıştırın, sonra köprüyü yeniden başlatın. Olaylar kuyruktan orijinal zamanlarıyla gelir. 10 dakikadan eski olaylar backend'de yalnızca geçmişe yazılır, canlı alarm üretmez.

**Simülasyon kamera yayını** (gerçek kamera yayını Aşama 6 sonrasına ertelendi):

```bash
cd /e/beeguard/simulator
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt
# ffmpeg yoksa: .venv/Scripts/python -m pip install imageio-ffmpeg; ikili dosyayı "ffmpeg.exe" adıyla PATH'teki bir klasöre kopyalayın
.venv/Scripts/python simulator.py --device SIM-DEMO-1 stream --seconds 120
```

Yayında görüntünün üzerinde "BEEGUARD SIMULASYON" yazar. Uygulamada Canlı Kamera sekmesi bu yayını SİMÜLASYON rozetiyle gösterir.

## 3. Mobil uygulama

```bash
cd /e/beeguard/mobile
npm install
# .env: EXPO_PUBLIC_APP_MODE=live, EXPO_PUBLIC_API_URL=http://<bilgisayarın LAN IP'si>:8000
npx expo start
```

- Telefonda Expo Go ile QR kodu okutun; telefon ile bilgisayar aynı Wi-Fi ağında olmalı.
- `demo@beeguard.dev` ile giriş yapın.
- Profil → Cihazlar → SIM-DEMO-1 ekranında cihaz izleme bilgileri görünür (Aşama 5D).
- Bilgisayarda backend'siz demo modu için `EXPO_PUBLIC_APP_MODE=demo` kullanın.

## 4. Otomatik uçtan uca testler

```bash
cd /e/beeguard_donanim_yazilimi
python -m pytest tests/e2e --run-backend          # backend + seed gerekir
BEEGUARD_FFMPEG_DIR=<ffmpeg.exe klasörü> python -m pytest tests/e2e --run-backend -k stream
```

Fiziksel telefon gerektiren testler ayrı listelenir ve otomatik olarak çalıştırılmaz: push bildirimi, QR eşleştirme, gerçek cihazda HLS oynatma.
