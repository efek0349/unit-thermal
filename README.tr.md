**Türkçe** | [English](README.md)

```
 ████████╗██╗  ██╗███████╗██████╗ ███╗   ███╗ █████╗ ██╗
 ╚══██╔══╝██║  ██║██╔════╝██╔══██╗████╗ ████║██╔══██╗██║
    ██║   ███████║█████╗  ██████╔╝██╔████╔██║███████║██║
    ██║   ██╔══██║██╔══╝  ██╔══██╗██║╚██╔╝██║██╔══██║██║
    ██║   ██║  ██║███████╗██║  ██║██║ ╚═╝ ██║██║  ██║███████╗
    ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝╚═╝     ╚═╝╚═╝  ╚═╝╚══════╝
         S C O P E   //   U V C   I N J E C T I O N   K I T

root@thermal:~# ./thermalscope --target=uni-t --mode=radiometric
[+] payload captured // 65536 levels // no driver surgery required
```

**ThermalScope**, UNI-T / Guide UVC termal modüllerini Windows ve Linux da *gerçek* hâline
döndüren tek dosyalık bir görüntüleyicidir. Kamera uygulamasının gördüğü şey
sadece 8-bit gri bir video akışıdır; **gerçek veri** akışın içine gömülmüştür.
Biz onu çıkarıyoruz.

Arayüz **Türkçe / English** olarak çalışma anında değiştirilebilir; seçim ayarlara
kaydedilir ve sonraki açılışta korunur. Dil seçimi panelde **Görünüm** bölümündedir.

<img src="screenshots/screenshot.png" width="30%"><img src="screenshots/about.png" width="30%"><img src="screenshots/unit-thermal-obsd.png" width="30%">


---

## `[00]` TRANSMISSION // NEDİR BU

```
 device ....... VID_0BDA:PID_5830  "USB Camera"
 uvc modes .... YUY2 256x192@25     <- kamera uygulaması bunu görür
                YUY2 256x384@25     <- gerçek veri burada
 payload ...... 16-bit sıcaklık, Kelvin x 64, küçük-endian
 decode ....... raw = (kanal1 << 8) | kanal0   (yalnızca alt yarı)
```

Cihaz 256×384 modunda üst yarıda kendi 8-bit görüntüsünü, alt yarıda piksel
başına 16-bit sıcaklık verisini gönderir. Bu depodaki kod alt yarıyı söker,
temizler, renklendirir ve santigrat dereceye çevirir.

```
 YUY2 frame 256x384
 +---------------------------+
 | rows 000..191  8-bit resim|--> yalnızca görüntünün ayrıntısı (daha keskin)
 +---------------------------+
 | rows 192..383  16-bit veri|--> raw16 = (kanal1<<8) | kanal0, bütün °C okumaları
 +---------------------------+
```

---

## `[01]` REQUIREMENTS // ÖN KOŞULLAR

```
[ ok ] Windows/Linux/OpenBSD
[ ok ] Python 3.10+          python --version
[ ok ] PySide6 + numpy       python -m pip install PySide6 numpy
[ ok ] ffmpeg (DirectShow)   winget install Gyan.FFmpeg(Windows-11)
```

Kurulum yok, servis yok, registry yok. Klasörü kopyala, çalıştır, sil.

---

## `[02]` BOOT SEQUENCE // ÇALIŞTIRMA

```
  cd ThermalScope
  python ThermalScope.pyw  :: geliştirici modu
  python ThermalScope.pyw --install-desktop :: Linux Uygulama menüsüne ekleme
```

Açılışta cihaz kendiliğinden bulunur; bulunamazsa 4 kez daha dener
(kamera bazen önceki süreçten geç serbest kalır). Akış koparsa da aynı şekilde
kendiliğinden yeniden bağlanır.

---

## `[03]` CONTROLS // KONSOL

```
 MOUSE ......... imleçteki pikselin sıcaklığı (imleç dışarıdaysa: merkez)
 PALET ......... 15 palet
 DİL ........... Türkçe / English (Görünüm bölümü)
 YÖN ........... 0/90/180/270 döndürme + yatay/dikey ayna
 KESKİNLİK ..... kenarları dikleştirir, hale eklemez
 DETAY ......... DDE: küçük sıcaklık farklarını öne çıkarır
 KONTRAST ...... S-eğrisi, uçları kesmez
 GÜRÜLTÜ ....... duran bölgede kare ortalama + çizgi deseni temizliği
 AKILLI TON .... sahnede çok bulunan sıcaklıklara daha çok renk
 AGC ........... otomatik ölçek (min. 3 K pencere)
 ALT / ÜST ..... elle sıcaklık aralığı   [ - ] [ + ]  (0,5 °C adım)
 NUC al ........ lens kapalıyken sabit desen düzeltmesi
 S ............. fotoğraf  ->  Resimler\ThermalScope\   (1024x768)
 F ............. süper fotoğraf (1536x1152): 50 kareyi birleştirir
 K ............. video     ->  Videolar\ThermalScope\   (768x576)
 C ............. ham görüntüyle karşılaştır
 M ............. maks/min işaretleri
 P / çift tık .. paneli gizle/göster     + / - ... temiz modda büyüt/küçült
 R ............. döndürmeyi çevir        H / V ... aynalar
 ESC ........... çıkış
```

---

## `[04]` PALETTE BANK // RENK CEPHANESİ

`Iron` · `Rainbow` · `RainbowHC` · `Rainbow2` · `Rainbow3` ·
`WhiteHot` · `BlackHot` · `RedHot` · `Lava` · `Lava2` ·
`Highlight5p` · `Highlight10p` ·
`Red2White` · `Green2White` · `Blue2White`

`Highlight5p` / `Highlight10p` en sıcak ve en soğuk **%5 / %10**'luk dilimi
işaretler: alt uç maviye, üst uç kırmızıya doyar, orta bant gride kalır.

Her palet **256 adım × 24-bit renk** (R8+G8+B8). Eski RGB565 tablolarındaki
32 seviyelik gri rampa bantlanması yok; `BlackHot` gerçekten beyazdan siyaha.

---

## `[05]` CALIBRATION PROTOCOL // SICAKLIK

Fabrika kalibrasyonu cihazın içinde yapılır; gelen değer doğrudan sıcaklıktır:

```
T(°C) = ham / 64 - 273,15
```

Bilinen bir referansla fark görürseniz nokta ekleyin; 4 parçalı doğrusal düzeltme
kaydedilir ve her açılışta uygulanır:

```
 [1] bilinen sıcaklıkta bir yüzey bul    (buzlu su 0 °C / vücut 36.5 °C)
 [2] Kalibrasyon... -> ortadaki turuncu çerçeveyi o yüzeyle doldur
 [3] gerçek değeri yaz -> "Noktayı ekle"
 [4] en az 5 °C uzakta ikinci nokta -> "Kaydet ve uygula"
```

İki nokta arasındaki fark ne kadar büyükse fit o kadar iyi oturur.
Windows da Ayar `%APPDATA%\ThermalScope\settings.json` içinde kalır.
Linux da Ayar `$XDG_CONFIG_HOME/ThermalScope/settings.json` içinde kalır.

---

## `[06]` SIGNAL CHAIN // İŞLEM HATTI

```
 ffmpeg (dshow / v4l2) --> YUY2 256x384 --> alt yarı, 16-bit
                                                |
                    ÖLÇÜM   NUC > bozuk piksel onarımı > hareket uyarlamalı ortalama
                                                |                    |
                                                |                    +--> bütün °C okumaları
                    GÖRÜNTÜ 8-bit yarının ince ayrıntısı sıcaklık ölçeğine taşınır >
                            çizgi deseni > kenar koruyan gürültü azaltma >
                            keskinlik > detay (DDE)
                                                |
                            döndür / ayna > AGC > ton eğrisi
                                                |
                            sıcaklık düzleminde büyütme > palet --> ekran / PNG / mp4
```

Okumalar netleştirilmiş görüntüden değil, ölçüm sinyalinden yapılır. Renk en son,
ekran çözünürlüğünde uygulanır; büyütme bulanıklık ya da sahte ara renk üretmez.

**Süper fotoğraf (F):** Kamerayı elinizde tutup 2 saniye aynı yere bakın. Elin doğal
titremesi sayesinde her kare sahneyi piksel altı kadar farklı noktalardan örnekler;
kareler hizalanıp birleştirilince tek karede görünmeyen ayrıntı ortaya çıkar. Sahne
kıpırdamamalı. Kamera tripodda ise yalnızca gürültü azalır.

---

## `[07]` KNOWN LIMITS // ZAAFİYETLER

```
[!] emissivity / mesafe / ortam sıcaklığı düzeltmesi YOK
    parlak metal gibi düşük emissivity'li yüzeylerde okuma düşük çıkar
[!] mutlak doğruluk: kalibrasyondan sonra tipik +-0.5...1 K
[!] kare hızı cihazın verdiği 25 fps ile sınırlı
[!] Windows Kamera uygulaması açıksa cihaz meşgul olur
[!] imzasız .exe'ler bazı sistemlerde kameraya erişemez -> .vbs/.cmd + Python
```

---

## `[08]` OPERATOR // İMZA

```
 operator .... efek0349  //  @efek0349
 github ...... https://github.com/efek0349
 telegram .... https://t.me/efek0349
 gpg ......... 0x2BE4D2A863E2EAB4
 license ..... MIT
 build ....... ThermalScope v1.2.1  ·  Python + PySide6 + ffmpeg
```

---

## `[09]` LEGAL // SORUMLULUK REDDİ

```
Bu araç bağımsız bir çalışmadır; UNI-T / Guide Sensmart ile resmî bağlantısı
yoktur. Cihazı yalnızca sahibi olduğunuz donanımda kullanın. Termal ölçümler
tıbbi, güvenlik veya sertifikalı ölçüm amacıyla kullanılamaz.
```

```
[ EOF ]  connection closed by remote host  //  0xDEADBEEF
```
