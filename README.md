# Robot BipBop 🤖

Ece'nin anaokulu sınıfı için **Raspberry Pi 3B + Sense HAT + Bluetooth Hoparlör** konuşan robot ve mobil uyumlu GitHub Pages kontrol paneli.

## Mimari
- **Kontrol Paneli (`docs/`):** GitHub Pages üzerinden yayınlanan mobil öncelikli PWA.
- **Gerçek Zamanlı Köprü:** Firebase Realtime Database (SHA-256 PIN hash ile korumalı).
- **Robot Servisi (`pi/`):**
  - Hibrit Türkçe TTS: yerel önbellek → `edge-tts` (`tr-TR-EmelNeural`) → çevrimdışı `piper-tts` yedek + hafif robot tınısı (`ffmpeg`)
  - Sense HAT 8×8 RGB LED yüz animasyonları (ses yüksekliğine senkronize ağız hareketi, göz kırpma, kalp, yıldız, şaşkın, uykulu, parti gökkuşağı)
  - Sentezlenmiş ses efektleri (`bip_bop`, `laugh`, `applause`, `tada`, `bell`)
  - PipeWire (`pw-play`) Bluetooth hoparlör gözetleyicisi ve uyku engelleyici keep-alive
  - `systemd --user` servisi olarak açılışta otomatik başlar.

## Kurulum

### 1. Sistem Bağımlılıkları (Raspberry Pi)
```bash
sudo apt update
sudo apt install -y python3-venv python3-sense-hat ffmpeg pipewire-bin wireplumber bluez network-manager curl
```

### 2. Yapılandırma (`pi/config.json`)
Örnek dosyayı kopyalayıp kendi değerlerinizi doldurun (`pi/config.json` git'e eklenmemelidir):
```bash
cp pi/config.example.json pi/config.json
# PIN'in SHA-256 özetini üretmek için:
printf '%s' 'GIZLI_PININIZ' | sha256sum
```

### 3. Firebase RTDB Yetkilendirme ve Kurallar
Firebase Console → Realtime Database altında:
- `_meta/allowed/<pinHash>` değerini `true` olarak ekleyin.
- `database.rules.json` kurallarını dağıtın:
  ```bash
  firebase deploy --only database
  ```

### 4. Robot Servisi Kurulumu
```bash
bash pi/install.sh
```

## Telefon Hotspot Wi-Fi Ekleme (İsteğe Bağlı)
Pi'de telefonun internet paylaşımını önceden tanımlamak için:
```bash
sudo nmcli device wifi connect "HOTSPOT_ADI" password "HOTSPOT_SIFRESI" ifname wlan0
# veya ağ şu an görünmüyorsa önceden profil oluştur:
sudo nmcli connection add type wifi con-name "TelefonHotspot" ifname wlan0 ssid "HOTSPOT_ADI" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "HOTSPOT_SIFRESI" connection.autoconnect yes
```

### `wifi-keepalive` Kurulumu / Kaldırma (İsteğe Bağlı)
Hotspot bağlantısı koptuğunda otomatik yeniden denemek için:
```bash
sudo cp pi/wifi-keepalive.sh /usr/local/bin/wifi-keepalive.sh
sudo chmod +x /usr/local/bin/wifi-keepalive.sh
# pi/wifi-keepalive.service içindeki bağlantı adını kendi profil adınızla güncelleyin:
sudo cp pi/wifi-keepalive.service /etc/systemd/system/wifi-keepalive.service
sudo systemctl daemon-reload
sudo systemctl enable --now wifi-keepalive.service
```
Kaldırmak için:
```bash
sudo systemctl disable --now wifi-keepalive.service
sudo rm -f /etc/systemd/system/wifi-keepalive.service /usr/local/bin/wifi-keepalive.sh
sudo systemctl daemon-reload
```
