# BeeGuard donanım yazılımı ↔ backend veri sözleşmesi (Aşama 5A)

Durum: Windows üzerinde mock donanım ve simülasyonla test edildi. Raspberry Pi'de çalıştırılmadı.

## Mimari

```
beeguard.service (güvenlik süreci, AĞ KODU YOK)        beeguard-bridge.service (ayrı süreç)
  controller ──► logs/events-*.jsonl (döndürmeli) ───► olay okuyucu (konum SQLite'ta saklanır)
             ──► state/status.json (atomik, 5 sn) ────► heartbeat + cihaz durumu (5D)
                                                       eşleme ► SQLite kuyruk ► HTTPS /api/v1/device-api
```

- Controller hiçbir zaman ağ beklemez ve köprüden komut almaz.
- `status()` dosya sistemine veya ağa dokunmaz. Durum dosyasını ve olay kaydını arka plandaki yazıcı thread'leri yazar.
- Mobil uygulamadan cihaza uzaktan aktüatör komutu yoktur.

## Bölüm (episode) kimliği

| Tür | Biçim | Başlar | Biter |
|---|---|---|---|
| Hayvan tehdidi | `a-<run_id>-<n>` | `target_confirmed` (çok karede doğrulanmış hedef; PIR tek başına asla) | Uyanıklık bitince: COOLDOWN, IDLE, FAULT veya SHUTDOWN → `episode_ended` |
| İnsan | `h-<run_id>-<n>` | `human_detected` (`human_safety.notify_min_confidence` eşiğinde) | `human_cleared` |

- `run_id` her süreç başlangıcında rastgele üretilir; bu yüzden kimlikler yeniden başlatmalar arasında çakışmaz.
- Kimlik, backend'in `externalEventId` alanıdır. Backend `(device_id, external_event_id)` ile idempotenttir; aynı kayıt tekrar gönderilirse yeni kayıt oluşmaz.
- Biçim `^[A-Za-z0-9\-_:.]{1,64}$` kuralına uyar.
- Aynı uyanıklıkta hedef kaybolup yeniden doğrulanırsa (örneğin arama sonrası) aynı bölüm devam eder.

## Olay → backend çağrısı

| Controller olayı | Backend |
|---|---|
| `target_confirmed` | `POST /device-api/threats` {externalEventId, animalClass, modelClassId?, confidence, detectedAt, lastSeenAt} |
| `deterrence_started` | `PATCH /device-api/threats/{id}` {deterrenceApplied: true, deterrenceMethod, deterrenceResult: "applied"} |
| `status` (bölüm varken) | `PATCH` {lastSeenAt, confidence}; en sık `bridge.update_interval_s` (10 sn) aralıkla. Backend 300 sn güncelleme görmezse tehdidi "süresi doldu" yapar. |
| `episode_ended` | `PATCH` {status: "resolved", resolvedAt, lastSeenAt, deterrenceApplied, deterrenceMethod, deterrenceResult} |
| `human_detected` | `POST /device-api/human-detections` {externalEventId, detectedAt, confidence, duringDeterrence}. Yalnızca sahibine bildirim gider; kolektif uyarı yoktur. |
| `human_cleared` | `PATCH /device-api/human-detections/{id}` {endedAt} |
| Diğerleri (`motion`, `state`, `deterrence_denied` ...) | Gönderilmez. |

**`deterrenceMethod`:** projektör → `light`, siren → `sound`, ikisi birden → `light_sound`.

**`deterrenceResult`:** Dürüst bir sonuçtur; "uzaklaştırıldı" asla denmez.

| Sonuç | Ne zaman |
|---|---|
| `not_applied` | Caydırma uygulanmadı. |
| `no_longer_visible` | Caydırma, hedef kaybolduğu için bitti. |
| `still_detected` | Caydırma planlanan süresinde bitti ve hedef o anda hâlâ görünüyordu. |
| `unknown` | Diğer bütün bitişler: insan güvenliği, kamera, arıza, kapanış. |

**`modelClassId`:** `vision.wildlife_model.expected_classes` ve `label_map` tablolarından türetilir: badger 0, bear 1, wild_boar 2, hedgehog 3, marten 4.

**İnsan gizliliği:** İnsan için konum, kutu, görüntü ve sayı gönderilmez. Durum mesajındaki `human` alanı yalnızca sistem durumudur: `present`, `tracking_allowed`, `notify`.

## Zaman kuralları (`bridge/timebase.py`)

Raspberry Pi'de RTC yoktur. Her olay `boot_id`, `mono`, `wall` ve `clock_synced` taşır. Köprü olayın zamanını şu sırayla belirler:

1. **Aynı boot ve saat şimdi senkronize:** `utc = şimdiki_duvar − (şimdiki_mono − olay_mono)`. Olay NTP'den önce kaydedilmiş olsa bile doğrudur.
2. **Olay senkronize saatle kaydedilmiş:** olayın kendi `wall` değeri kullanılır.
3. **Hiçbiri sağlanmıyorsa:**
   - aynı boot'taki olay NTP senkronu gelene kadar kuyrukta bekler;
   - başka bir boot'tan gelen ve senkronsuz kaydedilmiş olay gönderilmez ve sayılır. Yanlış tarihli bir kayıt, eksik kayıttan daha kötüdür.

Ek kurallar:
- Windows'ta NTP durumu bilinmez (`clock_synced = null`). `bridge.assume_clock_synced_if_unknown` yalnızca simülasyon içindir; field profili bu ayarı reddeder.
- Linux dışında `boot_id` sistem açılış zamanından türetilir. Böylece controller ve köprü aynı boot'ta olduklarını anlayabilir.

## Durum mesajı `beeguard.status/3`

- **Şema:** `docs/telemetry/status.schema.json`.
- **Yeni alanlar (v2'ye göre):**
  - `run_id`;
  - `mode` (`system_mode`, `dry_run`, `profile`, `simulated`, `vision_source`, `deterrence_enabled`);
  - `episode` (kimlik, tür, güven, son görülme; caydırma uygulandı mı);
  - `permissions` (`servo_motion`, `human_tracking`, `light`, `siren`; etkin izinler);
  - `human` (eski `servo.human_lock` alanının yerine);
  - `health_alerts`;
  - `loop` (tick sayısı, en uzun döngü aralığı, `loop_stall` ve aşım sayıları).
- **Servo açıları:** `servo.position_source = "commanded"`. MG996R konum bildirmediği için bu değerler hız sınırlı komut açılarıdır; ölçülmüş konum değildir.
- **Yazılma zamanı:** `state/status.json` her durumda (IDLE ve FAULT dahil) `telemetry.status_interval_s` aralıkla yazılır. Kapanışta durum SHUTDOWN olarak son kez yazılır.

## Heartbeat eşlemesi (köprü, Aşama 5B)

| Status dosyası | `cameraStatus` | `detectionStatus` |
|---|---|---|
| Yok, okunamıyor veya `bridge.status_stale_s`'ten eski | `unknown` | `error` (controller çalışmıyor) |
| `SHUTDOWN` | `offline` | `stopped` |
| `FAULT` | vision sağlığına göre | `error` |
| Vision sağlığı kötü | `error` | `error` |
| Vision henüz kontrol edilmedi | `unknown` | `running` |
| Normal | `online` | `running` |

Bayat veya eksik durum dosyası hiçbir zaman "sağlıklı" olarak bildirilmez.
