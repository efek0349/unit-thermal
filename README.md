[Türkçe](README.tr.md) | **English**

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

**ThermalScope** is a single-file viewer that turns UNI-T / Guide UVC thermal modules
back into their *real* self on Windows and Linux. What the camera app sees is only an
8-bit grayscale video stream; the **real data** is embedded inside the stream.
We extract it.

The interface can be switched between **Türkçe / English** at runtime; the choice is
saved to settings and restored on the next launch. The language selector is in the
**View** section of the panel.

<img src="screenshots/screenshot.png" width="30%"><img src="screenshots/about.png" width="30%"><img src="screenshots/unit-thermal-obsd.png" width="30%">


---

## `[00]` TRANSMISSION // WHAT IS THIS

```
 device ....... VID_0BDA:PID_5830  "USB Camera"
 uvc modes .... YUY2 256x192@25     <- what the camera app sees
                YUY2 256x384@25     <- the real data is here
 payload ...... 16-bit temperature, Kelvin x 64, little-endian
 decode ....... raw = (channel1 << 8) | channel0   (lower half only)
```

In 256×384 mode the device sends its own 8-bit image in the upper half and
per-pixel 16-bit temperature data in the lower half. The code in this repository
strips the lower half, cleans it, colorizes it and converts it to degrees Celsius.

```
 YUY2 frame 256x384
 +---------------------------+
 | rows 000..191  8-bit image|--> image detail only (sharper)
 +---------------------------+
 | rows 192..383  16-bit data|--> raw16 = (channel1<<8) | channel0, all °C readings
 +---------------------------+
```

---

## `[01]` REQUIREMENTS

```
[ ok ] Windows/Linux/OpenBSD
[ ok ] Python 3.10+          python --version
[ ok ] PySide6 + numpy       python -m pip install PySide6 numpy
[ ok ] ffmpeg (DirectShow)   winget install Gyan.FFmpeg(Windows-11)
```

No installation, no service, no registry. Copy the folder, run it, delete it.

---

## `[02]` BOOT SEQUENCE // RUNNING

```
  cd ThermalScope
  python ThermalScope.pyw  :: developer mode
  python ThermalScope.pyw --install-desktop :: add to Linux application menu
```

On startup the device is found automatically; if it is not found, it retries 4 more
times (the camera is sometimes released late by a previous process). If the stream
drops, it reconnects automatically in the same way.

---

## `[03]` CONTROLS // CONSOLE

```
 MOUSE ......... temperature of the pixel under the cursor (center if outside)
 PALETTE ....... 15 palettes
 LANGUAGE ...... Türkçe / English (View section)
 ROTATION ...... 0/90/180/270 rotation + horizontal/vertical mirror
 SHARPNESS ..... steepens edges, adds no halos
 DETAIL ........ DDE: highlights small temperature differences
 CONTRAST ...... S-curve, does not clip the extremes
 NOISE ......... frame averaging in static areas + line pattern cleanup
 SMART TONE .... more colors for temperatures common in the scene
 AGC ........... auto scale (min. 3 K window)
 LOW / HIGH .... manual temperature range   [ - ] [ + ]  (0.5 °C steps)
 NUC acquire ... flat-field correction with the lens covered
 S ............. photo  ->  Pictures\ThermalScope\   (1024x768)
 F ............. super photo (1536x1152): combines 50 frames
 K ............. video  ->  Videos\ThermalScope\   (768x576)
 C ............. compare with raw image
 M ............. max/min markers
 P / double-click .. hide/show panel     + / - ... zoom in/out in clean mode
 R ............. cycle rotation        H / V ... mirrors
 ESC ........... exit
```

---

## `[04]` PALETTE BANK

`Iron` · `Rainbow` · `RainbowHC` · `Rainbow2` · `Rainbow3` ·
`WhiteHot` · `BlackHot` · `RedHot` · `Lava` · `Lava2` ·
`Highlight5p` · `Highlight10p` ·
`Red2White` · `Green2White` · `Blue2White`

`Highlight5p` / `Highlight10p` mark the hottest and coldest **5% / 10%** slices:
the low end saturates to blue, the high end to red, and the middle band stays gray.

Every palette is **256 steps × 24-bit color** (R8+G8+B8). There is no 32-level gray
ramp banding like in the old RGB565 tables; `BlackHot` really goes from white to black.

---

## `[05]` CALIBRATION PROTOCOL // TEMPERATURE

Factory calibration is performed inside the device; the incoming value is temperature
directly:

```
T(°C) = raw / 64 - 273.15
```

If you see a difference against a known reference, add a point; a 4-segment
piecewise-linear correction is saved and applied on every launch:

```
 [1] find a surface at a known temperature   (ice water 0 °C / body 36.5 °C)
 [2] Calibration... -> fill the orange frame in the center with that surface
 [3] enter the real value -> "Add point"
 [4] second point at least 5 °C away -> "Save and apply"
```

The larger the difference between the two points, the better the fit.
On Windows settings stay in `%APPDATA%\ThermalScope\settings.json`.
On Linux settings stay in `$XDG_CONFIG_HOME/ThermalScope/settings.json`.

---

## `[06]` SIGNAL CHAIN

```
 ffmpeg (dshow / v4l2) --> YUY2 256x384 --> lower half, 16-bit
                                                |
                    MEASURE  NUC > bad pixel repair > motion-adaptive averaging
                                                |                    |
                                                |                    +--> all °C readings
                    IMAGE    fine detail of the 8-bit half is moved to temperature scale >
                            line pattern > edge-preserving noise reduction >
                            sharpness > detail (DDE)
                                                |
                            rotate / mirror > AGC > tone curve
                                                |
                            magnification in temperature plane > palette --> screen / PNG / mp4
```

Readings are taken from the measurement signal, not the enhanced image. Color is
applied last, at screen resolution; magnification produces no blur or fake
intermediate colors.

**Super photo (F):** Hold the camera in your hand and aim at the same spot for
2 seconds. Thanks to the natural shake of your hand, each frame samples the scene
from slightly sub-pixel-shifted points; once the frames are aligned and combined,
detail invisible in a single frame emerges. The scene must not move. If the camera
is on a tripod, only noise is reduced.

---

## `[07]` KNOWN LIMITS

```
[!] NO emissivity / distance / ambient temperature correction
    readings are low on low-emissivity surfaces such as shiny metal
[!] absolute accuracy: typically +-0.5...1 K after calibration
[!] frame rate is limited to the 25 fps provided by the device
[!] if the Windows Camera app is open, the device is busy
[!] unsigned .exe files cannot access the camera on some systems -> .vbs/.cmd + Python
```

---

## `[08]` OPERATOR // SIGNATURE

```
 operator .... efek0349  //  @efek0349
 github ...... https://github.com/efek0349
 telegram .... https://t.me/efek0349
 gpg ......... 0x2BE4D2A863E2EAB4
 license ..... MIT
 build ....... ThermalScope v1.2.1  ·  Python + PySide6 + ffmpeg
```

---

## `[09]` LEGAL // DISCLAIMER

```
This tool is an independent project; it is not officially affiliated with
UNI-T / Guide Sensmart. Use the device only on hardware you own. Thermal
measurements cannot be used for medical, safety, or certified measurement purposes.
```

```
[ EOF ]  connection closed by remote host  //  0xDEADBEEF
```
