# BeeGuard dağıtım dosyaları (HAZIRLANDI, UYGULANMADI)

Bu klasördeki dosyalar Raspberry Pi'ye **henüz uygulanmadı**. Kullanıcı gözetiminde, Aşama 6 (fiziksel testler ve kalibrasyon) güvenlik testlerinden sonra uygulanacak. Otomatik başlangıç servisi güvenlik testlerinden önce etkinleştirilmez (CLAUDE.md).

## Koruma katmanları (K1)

| Katman | Nerede | Neyi korur | Neyi korumaz |
|---|---|---|---|
| 1. Süreç içi | `hardware/relay.py`, `core/controller.py` | Röle `max_on_s`, röle watchdog thread'i, heartbeat, oturum süreleri | Python yorumlayıcısının veya işletim sisteminin donması |
| 2. systemd watchdog | `systemd/beeguard.service` | Kontrol döngüsü takılırsa (`WATCHDOG=1` gelmezse) systemd süreci öldürür; `ExecStopPost` ayrı bir süreçte `pinctrl` ile röleleri kapatır (`relays-off.sh`) | systemd veya çekirdek donması |
| 3. Donanım watchdog'u | `systemd/watchdog.conf` (BCM2835) | systemd veya çekirdek donarsa Pi yeniden başlar | Reset sırasında ve sonrasında GPIO durumu: bunu yalnızca `boot/config.txt.snippet` ve fiziksel kablolama (K2, gerekirse pull-up) belirler, **doğrulanmadı** |

Bu katmanların hiçbiri sigortanın ve fiziksel olarak doğrulanmış bir fail-safe'in yerini tutmaz. Harici bir güvenlik devresinin koruma sağladığı **varsayılmamıştır**.

## Kurulum adımları (gözetim altında, sonra)

1. Kodu `/home/busra/BeeGuard` dizinine kopyalayın. Sanal ortam `~/beeguard-env` olmalı.
2. Site ayarlarını yazın: `configs/site.toml`. Bu dosya git'e eklenmez. Gerçek donanım için örneğin `system.mode = "real"`, izinler ve `telemetry.device_id`.
3. `deploy/relays-off.sh` betiğini elle deneyin: `pinctrl get 17,22` çıktısı `op dh` göstermeli.
4. `boot/config.txt.snippet` içeriğini `/boot/firmware/config.txt` dosyasına ekleyin, yeniden başlatın ve `pinctrl get 17,22` ile kontrol edin. Boot sırasında rölenin hiç çekmediğini röle LED'i ve multimetreyle gözleyin.
5. `sudo cp deploy/systemd/watchdog.conf /etc/systemd/system.conf.d/beeguard-watchdog.conf`, ardından `sudo systemctl daemon-reexec`.
6. `sudo cp deploy/systemd/beeguard.service /etc/systemd/system/`, ardından `sudo systemctl daemon-reload`.
7. Servisi önce **elle** başlatın: `sudo systemctl start beeguard`. `enable` komutunu ancak güvenlik testlerinden sonra çalıştırın.
7b. Bulut köprüsü (isteğe bağlı, Aşama 5): `deploy/systemd/beeguard-bridge.service` dosyasını kopyalayın. Cihaz kimliğini `state/bridge_credentials.json` dosyasına yazın (`chmod 600`). `configs/site.toml` içinde `[bridge] enabled = true` ve `https://` backend adresi olmalı. Köprü `gpio` grubunda değildir ve `PrivateDevices=yes` ile çalışır.
8. Watchdog testi (projektör ve siren **bağlı değilken**, röle LED'iyle):
   - `sudo kill -STOP $(pidof python)`: yaklaşık 5 saniye içinde servis öldürülmeli ve `relays-off.sh` çalışmalı.
   - `kill -9` ile süreç sonlandırıldığında `ExecStopPost` çalışmalı.

## Doğrulanması gerekenler

- Süreç kapandıktan veya öldürüldükten sonra röle girişlerinin durumu (K2).
- systemd'nin `WatchdogSec` süresini READY bildiriminden sonra başlattığı. Model ısınması bu süreyi aşmamalı.
- `pinctrl` komutunun servis kullanıcısıyla (gpio grubu) çalıştığı.
- Donanım watchdog'u resetinden sonraki boot süresince rölenin hiç çekmediği.
