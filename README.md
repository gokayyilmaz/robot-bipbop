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

## Telefon Hotspot Wi-Fi Ekleme (İsteğe Bağlı)
Pi'de telefonun internet paylaşımını önceden tanımlamak için:
```bash
sudo nmcli device wifi connect "HOTSPOT_ADI" password "HOTSPOT_SIFRESI" ifname wlan0
# veya ağ şu an görünmüyorsa önceden profil oluştur:
sudo nmcli connection add type wifi con-name "TelefonHotspot" ifname wlan0 ssid "HOTSPOT_ADI" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "HOTSPOT_SIFRESI" connection.autoconnect yes
```
