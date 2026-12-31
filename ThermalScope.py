#!/usr/bin/env python3
"""
ThermalScope - UNI-T / Guide termal kamera goruntuleyici (Windows / Linux)

Mobil "Thermal Mobile" uygulamasinin yaptigini PC'de yapar:
  * UVC kamerasinin 256x384 YUY2 akisini acar (Windows Kamera uygulamasinin
    gri gordugu akis), alt yarisindaki 16-bit sicaklik verisini (Kelvin x 64) cozer,
  * palet + otomatik olcek (AGC) ile renkli termal goruntu uretir,
  * imlec/maks/min/merkez/ortalama sicakliklarini gosterir,
  * kalibrasyon ve fotograf kaydetme sunar.

Veri yolu: ffmpeg (Windows: DirectShow, Linux: V4L2) -> raw YUY2 -> numpy -> QImage.
Istege bagli: uti_uvc.py + libusb1 ile dogrudan USB (kalibrasyon/vendor komutlari icin).

Temiz mod (panel gizli): pencere termal goruntunun en-boy oranina kilitlenir.
Windows'ta WM_SIZING ile surukleme sirasinda oran korunur; kenardan cekince
diger boyut aninda uyar, bosluk kalmaz. Fare tekerlegi / + - tuslari ile
pencere buyutulup kucultulebilir.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict, field, fields
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

try:
    from ctypes import wintypes
except Exception:  # pragma: no cover
    wintypes = None

import numpy as np
from PySide6.QtCore import (
    QLibraryInfo, QLocale, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QTranslator, QUrl, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QConicalGradient, QDesktopServices, QFont, QIcon, QImage, QKeySequence, QLinearGradient, QPainter,
    QPainterPath, QPalette, QPen, QPixmap, QShortcut,
)
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QLabel, QPushButton, QComboBox, QCheckBox,
    QDoubleSpinBox, QVBoxLayout, QHBoxLayout, QGridLayout, QMessageBox,
    QDialog, QListWidget, QSizePolicy, QFormLayout, QSlider, QScrollArea, QFrame,
    QAbstractSpinBox,
)

# Dogrudan USB (libusb) yolu - istege bagli: pip install libusb1  (+ uti_uvc.py, uti256_usb.py)
try:
    from uti_uvc import UsbCapture, list_uvc_devices
except Exception:  # pragma: no cover
    UsbCapture = None

    def list_uvc_devices(*_args, **_kwargs):
        return []


APP_NAME = "ThermalScope"
APP_VERSION = "1.2.2"
APP_AUTHOR = "efek0349"
GITHUB_URL = "https://github.com/efek0349"
TELEGRAM_URL = "https://t.me/efek0349"
GPG_KEY = "0x2BE4D2A863E2EAB4"
FROZEN = bool(getattr(sys, "frozen", False))     # PyInstaller tek dosya (onefile) modu
# Tek dosyada kaynaklar (palettes/, ffmpeg) çalışma anında geçici klasöre (sys._MEIPASS) açılır.
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) if FROZEN \
    else Path(__file__).resolve().parent
PALETTE_DIR = BASE_DIR / "palettes"
IS_WIN = os.name == "nt"
UI_FONT = "Segoe UI" if IS_WIN else "Sans Serif"

# Arayüz dili: "tr" (Türkçe) veya "en" (English). Varsayılan sistem dilinden seçilir.
LANGUAGE = "tr"
_QT_TRANSLATOR: QTranslator | None = None


def detect_language() -> str:
    """Sistem diline göre varsayılan arayüz dili."""
    try:
        name = QLocale.system().name().lower()
    except Exception:
        return "tr"
    return "tr" if name.startswith("tr") else "en"


def set_language(lang: str) -> None:
    global LANGUAGE
    LANGUAGE = "tr" if str(lang).lower().startswith("tr") else "en"
    uvc = sys.modules.get("uti_uvc")           # isteğe bağlı libusb modülünün hata metinleri
    if uvc is not None and hasattr(uvc, "set_language"):
        uvc.set_language(LANGUAGE)


def tr(tr_text: str, en_text: str) -> str:
    """Aktif dile göre metin seçer: tr("Türkçe", "English")."""
    return tr_text if LANGUAGE == "tr" else en_text


def apply_qt_language(app: QApplication | None = None) -> None:
    """Qt'nin kendi iletişim kutusu metinlerini (Evet/Hayır/İptal) dile uydurur."""
    global _QT_TRANSLATOR
    app = app or QApplication.instance()
    if LANGUAGE == "tr":
        QLocale.setDefault(QLocale(QLocale.Turkish, QLocale.Turkey))
        if app is not None:
            if _QT_TRANSLATOR is not None:
                app.removeTranslator(_QT_TRANSLATOR)
            _QT_TRANSLATOR = QTranslator(app)
            if _QT_TRANSLATOR.load("qtbase_tr", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
                app.installTranslator(_QT_TRANSLATOR)
    else:
        QLocale.setDefault(QLocale(QLocale.English, QLocale.UnitedStates))
        if app is not None and _QT_TRANSLATOR is not None:
            app.removeTranslator(_QT_TRANSLATOR)
            _QT_TRANSLATOR = None


def _config_dir() -> Path:
    if IS_WIN:
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "ThermalScope"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "ThermalScope"


SETTINGS_DIR = _config_dir()


def user_dir(kind: str, fallback: str) -> Path:
    """Çıktı klasörü. Linux'ta XDG kullanıcı klasörlerine uyar (Türkçede 'Videolar', 'Resimler').
    kind: 'VIDEOS' | 'PICTURES'."""
    home = Path.home()
    if not IS_WIN:
        cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config")) / "user-dirs.dirs"
        try:
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith(f"XDG_{kind}_DIR="):
                    val = line.split("=", 1)[1].strip().strip('"').replace("$HOME", str(home))
                    if val and Path(val) != home:       # tanımsızsa XDG $HOME'a işaret eder
                        return Path(val)
        except OSError:
            pass
    return home / fallback


def unique_path(folder: Path, suffix: str) -> Path:
    """Aynı saniyede çekilen ikinci dosya öncekinin üstüne yazmasın."""
    stem = f"thermal_{datetime.now():%Y%m%d_%H%M%S}"
    path, n = folder / (stem + suffix), 2
    while path.exists():
        path, n = folder / f"{stem}_{n}{suffix}", n + 1
    return path


SETTINGS_FILE = SETTINGS_DIR / "settings.json"

WM_SIZING = 0x0214

# Ozel ikon kullanmak isterseniz buraya base64 PNG yapistirin.
# Bos birakilirsa ikon kodla cizilir (Iron paleti + nisangah).
ICON_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAAAq5UlEQVR4nO1dW6gfx3mfOfrL0bGlo3MUybodmZjQhwTyYiiH"
    "GvJgQR6C64dgkocI/BBDHmIo1Bg/BOMH14RUCENSHEpap62LQnAwgRjXoU6dhxTDocV9CCQPJehBUmRbrv+6WD53Tdn7XL65"
    "7szu7O78jHV25/LN7O78vvm+b2b3j3/1m18dRwghjDEp/1b/1+e6fLpMdbywsFAf0+UXFhYaebipQ8ugy8jay86PfPbIHZwJ"
    "yTPKP6WcCvR5XpbK5s/rNEqeLE3Whku+DXzKCgVCSGeypPlUMqlOoLQMBC5Hl+Hbqc8JQh9//PF9VRohBJd/82MqXcirZNRl"
    "K5EGMug+QLKgMlD+DCA6c6Eq8vNlaCJD4JWJLp3G0WNHP+GJa0PMuqwreubdEIjP99WnIrDvBEv4kO0cOXLkDq08suOPrn90"
    "MBvPFfGA+5NVqIko6zMtg65X5UP3uOQRU4aTU+fPwGuiZnJeQXAXoVIIYH59XM7+snrHjx+/1fBbPotDdaXQZqsVilObEyM/"
    "3+/QSsBK2ZgqBdxCeWTDk+BmwioVwocffHioIh7f14rYOUGLiS0/pu+f6l5ChOflV0qAb3+G8Q7dCYqUlTzGPGeUA12ON+Pp"
    "etVxcd6kNWUKuSdO3n+rOM7yNwXqC3e61TmbprYQcEti4smRv0LW/XZKgHgoB8ySvBuQg52Ns1EsK1NcF1eHl1GVRQjdf/zw"
    "7VIboPff/2CplJEllISs/i/qZRQqSJufl7M3e14ZBOz9bcqU57n85jmw+TOEtusr5kx9zjWg7gyrFCiFQdejfH36rhZTP1Pv"
    "5KkTN4vjLaoc/ST4VNpBd1MEgKPjQNzwCqB338ML+lYAVL4wuxMDWRWBZGXycBYdMWiy6owm7cSJ5VuZYnn/2odLDfHzNmor"
    "AJG7TB1eWdRlJYRnlUmRyysT3gIQyN80zgb5eAugSOPdBThQ2BAWo1OnT9wszjYbWcyNFy0Nxi0QvSuhz7wUpg0mg9cy2CMh"
    "kwLoti6xUAKkPm+SNfWl8ghnPQB1mgx04uTSrez42rUPD1czeUXsivBVO7SVUM3mjVKg26kVQnVeWwuNRdHInmWzrujnV2a4"
    "zDWgyc3X4038+spr1+D06vEbRdqGcuYtIxZUCptPn7OGgCl59Wa/maVgk2+LqSsAF3mmBNZbAmI4gJmVDdyASiEwawqNXIzQ"
    "yZNLN7Pca3+6fph1BxpS81YAYNLXwukZnrYWaHeskFVYALypzyzflX+pmRwKDFaxAQTGCsp65NTq8Rsq/74gPHfnwGNZGkRX"
    "wX8wlinx/MFU83xbJAVgL48LgoE1RJJyNr5Beyo3AKont0AyRp08tZS7wn+6+uFhQu5SsbuiHE14ejaHCN9YD421AMUNsmVA"
    "RiNA5BfjAMooP3tfcT7jz1mLnRYE31owKMfoAzkxBh43G00AsMvVALjhlroHc+68EAdA8sxyNYCe97MxLQYVxU6eOn3sZpZ0"
    "9coHy5USKJqonXh+hUC6ClBUobOKuhVAF4ANArKdhRUCHeVvrIiC/PfPEd6EZ/v6tjBZ8KytWNNnA5TQMXMFYDrfhlG6pAXn"
    "qiMkf4XqcmwVAUw6CxnSmR2asWWrA+bBQbG+etYnnJvQ1CDo9OrhG1evXF+GA4CsZdAEBZtgX/Gv6P/TaZALIETueSuBXwUQ"
    "/fzi+PTqsTnCVWQfMO9B4nJltP6/PE0Ur7A8lIQzJWMivx72U7KJElDOzlCbNSGJomWeqJbBRWF+N3ETmnazP6dXl3Il0Pj6"
    "MpMejhHQyoJfVsyOZwdwsQxI+e8SV6BxESqfni9X1X3ggWPzIq2K7kOuQX3EnRdpPAfg9QGgHEAeweYAvQuFSwHFFgxiCq40"
    "br1rMWLIZ1ddPX2qnJ6q2qRJkCz1sUtiwLZgWUt8WT5oyLRXkJ4RXdb//OrBPGh++fJHK3laSfjMo8i39dZ187/5v+Vxk5bp"
    "nvK8LN/sA5CTn7UG+CBg1Us67YEHjs6zIJ98FoPIZGLSs+2x5cxl68qb5Ju0q8d4Se4OF+UAReVdZBPjPD76T7erypPO9oay"
    "z5w5NM+VQJ3OLgXyaXULdVp+VtkA+dkM1xYAtKwHLwnSx3RaQX7K5OfK0hdpsgSnL+9GYDPyufv94eqMHXISysltozRMyhLP"
    "eRDBVUoLiCtQdc6cOTi/fPnjXAnQ/n8zoNidgfQSYaVY6LQZ3mODfeLSH58OLRMi8sCZo3O0Q41rPqBXpvFhAOTxHNwLoNMb"
    "Gh1hYOnD1dvwe8y6gfiuy3rV0pifqm1CSxNXLCCZfBpUT7ZPSJ1PXQ8vP5/YEVo9cWR+5crHK4VNXyqHqmyxCb/WGIV+oJYS"
    "8hBBFrbDzCqAwt+nOgGsAGRpD5w5kpv9RVPsTaIqc1dPl6EsCy6X9wZkvj/UKmSq64kp6wskM7G8S+3gauKLgbeiPNa2aKtJ"
    "qvbUUQdpIJDPkGiebGo+s3rf/PKVzBKgd/flf7iBRb830KSV/2JqKzACovpFi5A1UCmJgvxbwqwKBs6YExm5awHAhO9i0ivy"
    "nMiMPc3+SQH4NQ9c5RCZhrCQp47kZ8gPqamePaeKlqRnz+kyjdwzq/fOL1+Zr/D+f1G9iSHUrQKrBjNcLtOpTH7uvAn4nVme"
    "59t5q7z6Hw6cZSCW4W15ZWEwz2Q1QFXfJNkg0wJJAXSuAJREJ0pLg/fdoXLFG3zIeZbnSc8rBajMmdXF+eUrN1aapb9mOTBv"
    "FVAObAzgLh3lr/6Ky3wg+feqnrDkb2Z23sCX+NYGsQHGwIA0jc6vV7w7pNNHxnk2ZULWjxhKH90EBnVBf1xSH9OGOR08k/nt"
    "fJomNkCX4WVCbUjLUP1jdEimBE4szy9fvVEEBvMv/uT3oIr8FSsE1aDKPQIkiwGUjUrfBkTUzN9E+1ny60avaA1IXQOFDK6K"
    "5AQsLu+LtGwIRsIyR70HyGtE3wYQwwzbV5jpuk1KkBnfZFBluPwmTS6nGibZLoBcCZw+ML989eYKv+OSXiEQ3x9glwHpClKl"
    "8MCZJQX52YsU6CWd6RWjnpNjFPwDkoVcbKViNG27EBhPkvxq6BWAOhAol8twTKkEHGIIHJh9AZXfXuWBSkEShxCUj7pcoQRu"
    "lUqgMgAKTjfbf+ulwbzAAr2zj97DX5j7deSfIn9j1tuSHzrnlwmVdQBwWxbM4EC0RM5hweZ5YeEAPJWWtQ03icNcJBHYjqRc"
    "zUOcKYGMo/XOXIHHrJuPcwsAjAGU51wcYAvsXKMS1HcNW83UzCUz/WvOgVkUaF6Wozb/fTI+aQ93kJ5lEQOLQZQtWgFA+1L3"
    "oigrM/0hC4JOzzhNvxgk7hJsBuQM71HmPGfu02lnVg/N0W62xVe8BlhzYetysGKxsyggAWqiK/qhq2NczrDylPQEaVHQtK6c"
    "b2U+gfMUQTnBnVAE9OgNPXzbzJuAZV/E/kksfuatQbHs6vHZjStXP1muxNbDqvmUeRMDqL4JSO2vF2IAq6fvm9Mv9lQXzFRU"
    "QCS/mckjlS/5MLB27wGYoM0whkl8IsEWah/bt2wpOCYWp/ZBQ6nI8oSRy6SJFYX6lHJYPT27cfVPn2ZvERZ6qX4jUIgBVD4C"
    "HAPIdhzBs35ZQOKLCGnW/g58rHbMNGkG2RrjwAGJ/O0A3z/XgCz2/aRwu3EspPHWrsaKFdPLiRshdPrUvTfYLfz5//X7PkwM"
    "gN3yW/3NDJWZdpaGL1zWQ12a7KOdqurw0qH+poUmZyK/P7hN+eCmHlkknn9sSr8b9u1Bk51a6mPqyGZ4yDqo3QaxAyoLoeA3"
    "symI2Ro8w3dlxEdo9dS9N9CuPfnFTOpUmabRfCbugawvqvQ2eS7lQtUfEnyY8I6xgFZ5BCoo8UmU9SnaSsqBioH7zFiTDos6"
    "fWzx5tX3Nw4XmeV7AvnmgWJrcL0PgPX/q5QFgJuNicEeIH26TIakHGwyQfM/VI4vJG9TZazYYUoMHokWwbJZnZWvtwL4NOBd"
    "gPJACACWaUyLZSFodgfJLrUGMud/S7YfgCxA/kGG1ZOLN2oyhiS/xF+CoNwz4AoN+U39/3F/xmt8MHpaGLewdtUTld49VU1m"
    "ivQyQE67uadOLN6E9gNk/wsxgPrLIeUv+5jegCYP8LBlvIXSTXYQItMbwybYUtSO00kBxGoB2K4aYFp6PaXKBcisAzaTOlXM"
    "7vLoPtUnJh1YEqTkVHmNpc8GPYBVAIROnzxwk5enmt1lqwJQeVGgnWaVpoX07XVNpNm/F7S971g40Je2sX5NxrXV7K5xbYXJ"
    "lapz6vhnbopv9RYbgYRVALRLtDdZde+lsTlg+tdtLAJOYYtA5uOrZn+9z2GW4dkdmQRIKDnEvT1ils7M0JrgH2gUcLN5XgZY"
    "jWDTWZmypmV18ryS6+VeJsRYAHkBjNCpE/fcbPYC2JGfMwIU6QryAxekL6QmP9xZI5EmPfKCqRkR4a7XcswiA0nKQnqr12Rc"
    "NmKwl4kWyjt5/DO3yvzc2uddgDJD3qJMsK4zXIqQLnMxrGbzfr2AVpga+X1et9d7hxVJhkafjRLAUn6JSsCW7LI8/gd8Zvhu"
    "8zLQyfv338r2+9M91k2EgP6rG5d1SgqlCWDvgwmnhoMFslb05dwwVfKbmKz+ZJRxbZXZjKTVpCLBekK6/H0APlCnux75dTY2"
    "vWpfU4YTn0W3Pri+s1TlV8uAzUDEBn4zsNTgOqhrhQdZBC3JDxdSJlmXSBgCqJHq8EixIlFvpbIJwtwikWM34zeCGC4oxjy1"
    "DFh9EzD7565R3MvQJVKmi6RVPxnDYsZ1pCbc1KfkCaBYFmSnUnA2p6ZVqZUANmDxEo9iS7Bq+bIapqogYZ4PmBgYFT8HmGGG"
    "8+/6IXTiWGb+Sy4GEGyqCaE8Gfm1JLcw750UhgX5k/nvD/UYJR26Eh24Ahn0bgJVAnAJVKa9Uz5C6PjK/tsf/t/Ooew4swDK"
    "vD1r0svzOUJDVS0Iy7oD6v7oihb5YgkrtyWRP0rYbPiRlyVAYQXRNbM9d6ivgyTWQJUl0ZZivtjNOjk3/wu+158Eg/x7hash"
    "yW8cFGjWr4lsSH6JG6OsAxeikxLzEuTApq4okKjji1EdTR7WhP9VPKOThWVAmvhyqaoyDfH1Jr9ZnljIk7wWSDN33PBhyWFN"
    "0MiWtCZKQKY8ZHxqiG6oCKCJN18G3Nskx47s+wTt7ihJ4+IKuGxiaENwRjuq5HInVpz2pQCSIgm2OzA3n01dASQuzYHpdb7g"
    "uVvUVeRp+i2x/FnTnjlg8/msY4fRJx99vHcwtwC05oKDRdCa/Ko8tYIORv40+ycgaOcfneBo2tPiddwBd9tqTH8oK5MjvPKn"
    "0AfGxPcy87uY/ZIGvMz8HpEUCQzd2LGVZVwWwSc6d1eoyyW6KgGuiXaKQMIl3LgAWwjtUh/+0PQOt+iwS17Rpvyu6foNamkH"
    "9DEwJ4tgLwrZuwJK6MrwH/k0NOtN861cA6ju3t08CFh+QNzBFWhhstD5ocivqpB4OH60UrYYPATL6PNxkNnepIzCECjy77x3"
    "HFQSqpnTiGsGhfQXJS9gQn5n01/mfnhAsgD08PPJb0qeNsGsrLQa/7EOBaQ/Wlrnm8gwaMjwWmYIbRqby2bE15dq4y4MmfxR"
    "4Qvzj4S0P6wcRVOAYO8rsqgEabUyw8js1mxWUm3xFcuoNQE9dqsNQNVJdTjzQfqiU2Yl+yQ/6pn8afb3v6PPSJ5lWAHrluo0"
    "Gbr2TK7PrEwzoKyUAXUyo3cAQ4V10kx31vlxCQxkSE801xWYnIMgP/QuSE/AAVwBAUTTvqSsiULR9b9NgA8uW5QWAo6al4Vm"
    "IUnvi/jGZaQn9vweAl/HDp+WAEhabKEEsIMS8DbTN8fasrwiEPwAFjNc/uKvRJrqtBNSG8uSntj7/ZOc/XOwv/84NvSlBDK0"
    "9fvpsmYWAQsmBlAnZBYAbfZJlhFsWjKPGfgpE4L83vk6FAUQkQtQw7MbAJKWWNaxVAJ1OYN2kEU5riuSBHWdmROBW5Am2Kwf"
    "KfmHM/tPIyCoi/QbWwLIPOhnPXvbvNasiPSb1MmXAY3HaGCXwKWsrDOJ/ONxAUIoAbERZG8JWET+bc19G7+f7k5dB/QBRMzw"
    "blhiBVMSsZv9wYROzAXo0hVADkqAqmMw+bJyLIlt47oo+0IlzqQ11UlxEN+l3aGRMqE7V8CDJWAowjr4V8nNy/MJTCJchymG"
    "FTEAqJK2Ry51IyJ/CJ0wPPN/msA9K4E2iiCvwydaBBCZVQCr8dpitq/rWFay2iFoUSAYT4eoAGJ2ASzNZmu5yJM7wOU7zfAW"
    "16g1AjSyxK3AJi21GN++id+qL471lDKHSPwBIVRAEPuyBHz8OrGlRUD3BancBCYD2gcgkyZP6tVKcF2ydO2PEYasACK3AGoE"
    "WhHALSwBXbE2s3ubPimLZy8Fbf1HmeeDKJ6i695m/Y7JH+Xs/2WyLsn5PJD2R7Dkb/EaigwhlwWJcaJbsTZ9b9M3fxuBNBVC"
    "uwcxkj9ysvuX27NSCLk3QOoO+LIGHE18qXyD1QBZcf0+AJ0EfXL3vn5X6/y0/D40yyOBCO+iFH7Tg0IIaAVglXhDkpm8MdhW"
    "ESi7ZNLP7X83vI2BZlSvs76iIB4D+d0JD5FT/CAIQtAHQdza7EghBN8hiNqb3aTDayGWBeQKQDGofYz3MRC/bgNHQ3wb0pkq"
    "ABnWY1EEoZUAsc5oVdTr9WitkO1/UwcBNVnWaLXxx7LgoM3+rxiRvg252ioAHvr+vh1OGfRmCQRUBCGuixeHt9+Sxzt8wXrt"
    "30PBwc78euL7IpFvBUBjvQ9FMBQlEIMiqIB3AAUQPfHHSH418dsR5m2gs18hogJ4G4sK4Cuth8d6l4pgSEogA+n5GuUbgTok"
    "ho+lRyc5MZD/qx6J/1bLju1ayPyq8SisrmFdqvTe8qgIOlAAWNeUr80+mjp5vZbXK74N2CEhfBHfSVbf5JcTf60zwrcB37Ze"
    "IdDXtQ7eCw+KoJNvB+iW+hxYbbmU39TjHoPttYsWQMC999q6XSkSx8re6PYYSH6zwf9GQNK3sQbpfj1mrAxERfCGByVgawiQ"
    "dm21EkH8yrRVJODrwDrBoyC+pQAcjvgZ1nolvm9UfTVTBOvgPWqpCKyUAG7vOjiLULDd1SqA6svkgDEAX0NNK6cv4lsK8dLe"
    "1xxm/V/gYb8MRPf/a8TOGsgUwS/aKwE0JGsgkFUAyanPd3/mN2wSivQtqzoL8tLm1wXyqwf2zwc029vi69rhxt6rn7d3CawH"
    "OIkkFmkgpLVCaKsAfKzZd1DdSQj2T/wMa5Mkvp0iEO9bS0XgNMhJmxY9i/H4NiKNBZe+YOp/o0ItZ/0+yN8aifxqqK93zfB+"
    "GsPp7uI2LXoWY8glnna4rQXgc6muBzGxzPyJ+L6sgYG6BDS8r1K22IWId/9V/vUgI3gcv96p0MWmJB7ftCD/TxP5a3zTQgn8"
    "tAclMARF4CAc71EKQF/avT+di+161rchfyK+iyIYpRKoEHzvEnGJAXjy43Xi4xdqgER+P5DfnzXN/e5mqOCwXAg2OiTBAbz3"
    "T/rXgX33IybBXvrzhCH5X03kN8YThpbAq37eIyCdV4xCPMJ7/xje+gg+7Psk/7cY8sOD8SeJ+M74loEi+EnPSiBDn28htoDT"
    "MmAUJg3dSDfVdOSHkcjfDib3z+Q5hB4X2EcP9E345pU3BRA4XAA35ljVC8RBJ85Cifx+AN/HtRBKoNXw6jj+ZLvmD8rY+3t7"
    "y6K3YR3DNuIM3zYg/48T+b3j2+BQZZ/Fj/1+ZIT0LiBs8wtdaJm+Z/xE/pEAvq9rmufTCrjt+OmNNGb8Zd4GjGrYeuhMB9cj"
    "kv9HUd3F8SG7v98h6teKA/zEGe5hX38o0CN0odeZnYeHzgS9nu9oIv6J/N0Avs9rkufkFdjH2IqIdN6/CTja2f6vDAZVDPcy"
    "oVECPwz3GXLsezLvySoItgzYpRbsgfziwPphBOp8SoDv95q10m4JbxN5T4G27hRAgAvsyYpK5B+SEugI2PdY7Cj6ju9eCGR8"
    "BOREp3R7WuP3v5TI3zue1iwPvtT9D5eSgTTizwIIrK16iZuw5E8YKnp4jrjLnbAtGlvw0mgo8ySeYGmGNPvHipficQV6H8cy"
    "fkoax3e/b//rwKERBa2e1QT+zkfRywQazwpDmX2G57t3BSLeDpBjocsZXYbedxrqEdXASRjHc8MRjH18928PdK6IIiV5g2c3"
    "1IG/84uddifBAs9uQKnN8zy/GLVS4EHGsBEoesLb4HuJ/NE/n++CSmCQm7VwYIXg/9eB0cDxvGb2H9gASuDeFfjuxjp6YVhW"
    "gI5fbZTCDKED0yW7LV5YQW3uV0KHz+n5uaLAuJ4hDvk6cNVADAGL4Hh+ntb9p4AJPWes4W/uAoySzO3BmonPZ7N/wmCQPa8X"
    "5p2+Mjw04Op14ISEhGkijteBY8D3GLMwBf/GicYKeGG+jr67MthgoC8kBWCCZ5P5P9jndl4RDNztsjNxotUqwGhw/pomKJTu"
    "0Shxfr6Onj05aSugvw+CxAt2QDx7sreOJHiA+PwmTXgeSQEkJEwYKQagQ7o/48YumjQw+evPxfBWYn946ZI8+v/0g513JyEQ"
    "XrrEp6zXR08/OFm3IFkAKqR7Mw3soskixQASEiaMZAGokO7NNLCLJotpWwA/Uvj/30n+/6ggPs81yTiYFJIFIEO6L9PCLpok"
    "Zhtoul+4UV35lO/LWJGet4hpuwAJCRNHcgFkSPdlWthFk8RkLYDFn/x+soGfBBGLEx0PM7Sb3nTjVwA2nngovQE4QmTPdfHV"
    "9xRfCTqApobkAkBI92Sa2EWTQ/oeAIjx35PFn74rpG1882E0bRxAU8NkYwBTBkR+VXrCeJEUwMSgI3lSAtMC/vTrfzHo14EX"
    "X3v3o67a2vjGw0fRgLH4mjm5N74xbHcgjQszJAsgIWHCmG3uoEGjyw2cU7pXU7rWthjyvUqrAFaY0r2a0rVO914lFyAhYcLA"
    "H//lI4MOArpi5Y13pN8CmD92Fo0VK2+8oy0zsetfrw7mj52d3LcBZ2h3mq9BKjHiezL/6qNo5a03lfndetARYXd6151cgAmi"
    "ILl5esJ4Meu7Awn9IJE9IcNsc4IvQOiQ7sk0sTnB555cgALMu+An35b7yAnDBfBc19HEMdnvAVx75PG1k795XT4AJnpfpopr"
    "jzy+NuT1fFckCyAhYcJICiAhYcKYrAugRbov08LuNJ93sgASEiaMSSuAa18+tyZdCfjtxe47lBAMwPNcl4yDSSHtA1Ag3Ztp"
    "YHPCzzm9DqxEujfTwAE0VaTPgquQ7s00sIsmi0nHADJc+vMnpXGAB//rle47lOAdwHNclzz/ySFZADqk+zNu7KJJI8UAtEj3"
    "Z9w4gKaMZAGIyMzD2ix88H9eRpe+9FS/PUpwxoO/e5lPYt//2EWTxuRjABkufempSfuBU8Wl9NyTAnCcRRIGgPTc9JhtTPX7"
    "bxx+/6Vn1r74uwvrkBuQId2nUWCdft4oPVM0I7sI4b57MQRM3FccHdLzbFwAovh/wmCCRV/8w4X+epJgDeB5Tf7rPzyISQxg"
    "Ssrh91/IzMKEsWNKz5lo+Dvb9PweNB75rPLenz3XdzcSNHjof19U5vse8zGAxLIPgAxcIbz34HNrD116URoMTL7jILFOP180"
    "YJChLQOOzXV46JJ6dknoF2N7PiQwd/B/f+5veudkjFbCQ5eek/52YIb3HhzXQBsDHrr0nGb2fzH62Z903N5CDHP0AKyDFEEe"
    "JqJ/bqTn8b8QW+w/FmWgmy0ks01CT9A9j1hmf9L7GGd74BAD6E4pxKIMZLNJUgLDMP1jAOlsHKsmbxLqm4Ddxf67jBe8e+bF"
    "tYcvM7EAAVP+ntxQkD3HPtolA2gB/+fq+Y4mWDxYRfDw5WeUAcF3z6Rdgn3h4cvPQMn183r3zIVOyU8GJr3DtwH9GvQ9ugbr"
    "hoMwoWfydwnifTx242r39Dqwv4vqQhEAs0hSAgMgfxezP/E6/rqPekXwuwDEq2EfyjV45+SFtbPXGFdAQP/3MoF+XiHlkwgl"
    "jeCDIO01YEj9yQ0qQRmcvZasgC4guc/rXZCfjMGJjVcB0IhXEVBISiAy8ocCaT2e+t8BAAH/+mhXqwA+gKNwC85eF1wBYcZ5"
    "51haGfCNs9f15H/nmP/Zn0QgIRTwr4/+Xby9i1gRnL3+lIESSN+k84Wz158yIP/LXslPeqzdFfAvl2EFEOMLOr566OvaHp3r"
    "lcCbK0kJtMWjcz3531zxR37SY+2ugX+5/A9GPY5XIfRrDTw6f1K5SSjDmyvpJ8Zc8ej8SVlWfd/fXHnFC/lJj7W7grBn95fL"
    "PyZ9k8gPcCxKIENSBB0QPw7yExQjiN0qgNuuo7jimva98NVvYBCuWw7qhMGRn0Qx6tvuGVQsA7ZTCP3BvvWkBOLBcMjfH9pN"
    "vGxt/FruArgBR+YExNC/xw3dgQyvJ5egxuNqxcjc09c9kd8FJJJZ31c/8WsH3RXAEBRCL0rgtoUSOJSUwOO3Lch/qB/yk8iJ"
    "79o/rwogVmUQiRLIkBSBI/H7Ij+JlPi++oVfPRBGAcSoDLrux7kNOyVwcXE6SuDchh35Ly4m8pMA/cGvHni1s6uMQRH00Ydz"
    "G+eMXYIMFxcvorHi3MY5XRHmXl1cvDhpk58E7kenCiAmZdC9NSAogV4VwbmNcx8B7R0N2J6uCDDrd09+EgHxu+yD918Gsr3I"
    "vhRB1n6XbV/cf3Ht3I6gBKrzNR1pLu7vwCrwPBbO7WhJL10uze4Xmhj5SQ/tz+hG+yBjn+33oQSyvxJFsGZCpk4UQTfEh2f9"
    "HojfJ/n7VjozXWe6JEjXhOyrTRdrACJXTMrAgvRRzfp9kbBv4lftz0wLVghNlj5cg76UQPZXoQislEEpE0VKeOVHO/oifh9E"
    "jM3SmG0qKuEOvuEnR9eKoHslkOGVcvA/KSoCY6tAR8pXDBUDNBaetCe6MfGra+8D4yY+MS6BfzD7F6Z0OwqE/KgnnsTqxFOw"
    "IqDhizTCKgBCyNcqgPIaXu6R+P3MwsQgxX8bJsA/QKwCEAq4iXWqpZcwDSWQ4SmiVQQZ1iJSANr+voz7JX4sMzEJLN+mllYB"
    "9PnWfZ/WQAxKwFIZZFjrUAEY9SkG0vejAIhBih+5bWpZKwCmcsDS+prTUgKWioDHWgsF4NRmbMTvjvzEIKW9TF818PfRz0i3"
    "tPPpVOBJKQAez5DH23wO+/NA2h9dhV3Ar0dH+OGTn7SqbSJhxsZ+9QPe3xqAXW3Sg0tAIlcCF7hZ9hl3C6F129MmPzFIaScv"
    "VO1ZG3q3Uwb1QoSHGmr1MLQ9Aj5J6UMpDInswyY/6bgmyVyAfzasi6P7WLdYIxxRh6IETPEMEV8GuoDDvQzUB4ZDftJRLbHG"
    "bBMdQH7gg464VxU0NSXAw99YmIICIJ2UMK/lJku7FRi1MNB9Gvnm8pI7kNAv+YkHGWY12l8jFwRsizbENZNVydPLCkXUMSsA"
    "n2OhP8RNfuKxNTeZAV8H9jGDm8vqwxJIVsBUyU9aloiL+EwMoCvf2p04bRYAw5B1jEpgDDGAvhQAaZHb3fUAQUA+WW1460up"
    "m3d9w49EZwkkTIX8pEWuWYlw10Lsg4Ckg1eC3RSBWgmoe+JfCSRXIC7ER37S03XYqaTZpoQ+9pF781rsOoGtEmAl2PXT97uN"
    "47IuhhsCJL1vrSGtW20jwX05cYbQlpFIHyv0vOx2Myh2pKDbnkWf1x8vhqoCfK6M29duT366dpv69jbJzG98X17CvxlNHJXA"
    "uGbtBN+mP2lRso9gXztHZLbhdRmwahIH3yVQ1XXrs5sSGLva2EDjAem8PdKqtnmqWa7Tz4MT6r92INT/Yqq8Tjya065G18Mt"
    "IYzpTwZAfjWL7FomchfA3wYhcYaXz/luM3McEfnkWgwbJIoJKPQkI3zl+wn0w3sPoIN3TAX4CNypU/Q5fvvm0xVICmCYsz/p"
    "nfyhiK/q4xa6c++Ci0DfF+7rUbr1y6crkDAVEOexZkr+dqa+IU/xbItpyGYd3zV4Z7OW72JWd+MOuO5LTBj+7E8CTDT+lhKJ"
    "sZSM+7NNtIUJ2t/xN/lwRC5Am/b8yUowhf8wsivsFUEXSsD8/myjzWwVwMzUkBsv7bShz2hnyE0UfmokhAAZFflJC07JGSqT"
    "mCuALXT7YPeKoKnjc72zayUQVk5COMRKfvveuDByC31ykCCEF7J/4Kr6VXt/iiAmJWCHRPUuQUZFfsKMfvcJVJ8qK0XQrHwT"
    "AOs8B/s394paOphv5pWX8f2eX/Luhw2fk0n4tkwmQFuZsppN3e3y2CIG4LL8Z6aLTMvatRLGFbB7UMk+8IcY7iVRnKnL9kV+"
    "1e7e3AWoTrbQrUM2Am264M8HkssiExuK04IvinQVHyLGZcykugXEZTzdQrcPFa5/7gIQ7PahDnMzvylflPX9BR/9V4z8G+7J"
    "FYgTYZQz8dxeSMtYX77Y+1Nglq0BNAN6SxDh7z143WdATGXZvEHQzdbgbuVNEebzpE954V0AU5m+lcAW+0WgasbfRLeW7kFL"
    "t+waMt09qCtrKsvUknBFV8HGhNDoMtznNmubuLx+Fds2ul26+oXlP8sOCFPTxbTXly9opStrrwT8lAuJGPowZPg2skM7CcS6"
    "hirft+1TEb/CQpNYZGyhW0uN0D6CfeY30P/NUdfxvU6RMBSQUZB/u+Z2VZOwHwShFQHbgL8IqF8lMCRqDaencYBEMvuTjsuZ"
    "kt+dl/QKwWxL+BAkRlvow8P3oKWbFtLruuKRvIyJHJcW7Nry05KtzIRuFKZN2M4nwUMECOWpenk76PYS1bd6IC6Is7675uXn"
    "d3dD2kSHt5MTtm7CNEGof9VlTGXpU61c5izeh2mGZu8CVAUYRbCNbh72YTKFVQL2/XFBUgXDRLezPzEoaSoHprl4PWbXtINu"
    "LfHErzDbRpuYexWgPr8r+c2AspBwpIdb2faLcramd6hlxuQC9L+IZyuXtC7vrojc26Zr7ubf/IBkkeyLQMVBkVApgnpF4PB+"
    "bSzAZtlQXjbEz3XYIFFzeiCdS7Sxh/0oql1067BYorH0gVUA/tx3FNS0rM/HY7NE6bvthHgQcvYnPZFfPbarXCJZ5QPeBmQL"
    "7aBby2GUgElNt5vqtw8JY0QMz5pYpNpIqLBDzf7i5F6kZe8CYCx8DiAvW1UgO+j68n60dEPelB9/vDHq3d8LaFeubZ0YZI8B"
    "oehpusYe2mcPsYmNLbuDblfk51b46LT6gyBCDIAuV8UDlvdJlYA+DqB7FUiU1w1J/H6ROGGIczPpVIp9OduVhT2G/IwcaiXA"
    "LAYAVLbrjHs5n3GCNnsbEsaB9kva7RGe/CUwTH6RB7MtbqkPI1yb/o2sAtvo+so+dGgOt2cC30t3pm8iui0D+kGyItrDd0DY"
    "tgbxKDvUMmBRdg99smw6qec/DIK4fQCU4cvvD8iT9tDWyj50EFACEPr05WPx+5MCiD0m0GZVX41uV9D20B0+YC9ZxSuUQpYz"
    "20bbZcFKOjNgsxNKQpW3tbKA7pMogVCzrc12ID/vAPhBUgBxKoA2Mm3UQugVtKLeXfQpQH6hnDAY+WVAyE8o/Qm2k3fRnRXH"
    "HoMXkJDQHbpaPiatJTiQn+JrVQYmf5a+oFoi4GCoBLo11/zsovJVN2H8IJ7LId/k58tgOL3Iy5YBKTO/jgBUZK9dgiYukBWi"
    "l8gyJVC4A3ZLfXyHxmoqj/nausDYFTJxrkPMyM/U4MvOyg8EcvsAatSBQGqlHyi7tYLQvXO73+UN/zJP+DoxyR8rQioA0lE9"
    "/4HDgvzqXX6wNPCTYDpBUDqPT1fsLjXUckisGMM1dImx7N0g0ZI/w2w7twBk/MaqNMp1qNK2VxBa7Hh1wLV823p9yZ06+lsS"
    "jKPOxrJdpF/pIqAZ2kcXYt8B4PxXbJa2sYKwTAnYIMUREroCibgdqg5xIr9uI9A2t9Zf1wHSoc1BQBrJYgKYIHxA8QJRDH57"
    "euFnWOgmsh5dPIFsHuaW9qRmvz6Nexko+zkQJGz/tSQ86A7kHV9G+DM34jHXU6BvXIgxQOhZmZDt7NN82L4dWR34dwGqc8Mg"
    "ICgcg+dka9m80zE/lIS4MNZnSTjyC8D6dX6pbDEIiPZtI4MZHmqfdRHq7QL89wWzMpkSyFyCe26Oa8bvqo2E4frwDnVZ4tMb"
    "8MDdfJxowyBggZmkBxozH0iTx+CqMri+MGNFMITA3hD6mDAIJUPAGV9F/ubX9qzqNfVnEmIrlEC2O1DWn3x/kMaCoC7U2iKw"
    "RSLn+DECV4DsLMndaCsfn3cPtHXLnYCqICAQ3BPKaAhfyK/YSDhFQBDeb/GLxDp0RfikWOLEENwBgfgZVB/ghfOIbVxOtAhm"
    "aN9tuqzEGmBEUspCEg8A5UjLZihuBN53C+x3L1xLBB8fSBzNkr1DBrtrVbO5yapAGYRX18s2AkEbfMRKoLcBbQpi6unvOKbL"
    "7S3V1gSuNZMbEn8TQoC41stIL4XClxcUhe5c0QcxqVoFoMnamPRq0RqCC7M414bWQqhuWFFuYeET1BbC9SQtkUCDeAz63z3I"
    "ycDOs7tQRNkxzeYfunoRBKQLlFllII81CkxmdDcroA4uSi0QUt9Q5pYu3DGQnZBgANKiKrlXM1PLNuXoJPOWgcvsz5ahyJ+d"
    "/z+MWmbwYYGYZQAAAABJRU5ErkJggg=="
)

def make_icon_pixmap(size: int = 256) -> QPixmap:
    if ICON_PNG_B64:
        pm = QPixmap()
        if pm.loadFromData(base64.b64decode(ICON_PNG_B64), "PNG"):
            return pm

    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)

    grad = QLinearGradient(0, size, 0, 0)
    for pos, col in (
        (0.00, QColor(8, 6, 30)),
        (0.25, QColor(90, 20, 140)),
        (0.50, QColor(200, 40, 70)),
        (0.75, QColor(250, 150, 20)),
        (1.00, QColor(255, 245, 190)),
    ):
        grad.setColorAt(pos, col)
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(grad))
    r = int(size * 0.18)
    p.drawRoundedRect(QRect(0, 0, size, size), r, r)

    c = size // 2
    pen = QPen(QColor(255, 255, 255, 235), max(2, int(size * 0.028)))
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    rad = int(size * 0.17)
    p.drawEllipse(QPoint(c, c), rad, rad)
    gap = int(size * 0.07)
    arm = int(size * 0.30)
    p.drawLine(c - arm, c, c - rad - gap // 2, c)
    p.drawLine(c + rad + gap // 2, c, c + arm, c)
    p.drawLine(c, c - arm, c, c - rad - gap // 2)
    p.drawLine(c, c + rad + gap // 2, c, c + arm)
    p.end()
    return pm


def app_icon() -> QIcon:
    return QIcon(make_icon_pixmap())


def materialize_icon_file() -> Path:
    """Kısayolun kullanabilmesi için ikonu ayar klasörüne yazar (Windows: %APPDATA%, Linux: ~/.config)."""
    target = SETTINGS_DIR / "ThermalScope.png"
    try:
        if not target.exists() or target.stat().st_size < 1000:
            SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
            make_icon_pixmap().save(str(target), "PNG")
    except Exception:
        pass
    return target


def install_desktop_entry() -> Path:
    """Linux: uygulama menüsü girdisi (~/.local/share/applications/thermalscope.desktop)."""
    icon = materialize_icon_file()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    apps = Path(base) / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    target = apps / "thermalscope.desktop"
    if FROZEN:
        exec_line = f'Exec="{sys.executable}"\n'
        workdir = Path(sys.executable).resolve().parent
    else:
        script = Path(__file__).resolve()
        exec_line = f'Exec="{sys.executable}" "{script}"\n'
        workdir = script.parent
    target.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        f"Comment={tr('UNI-T / Guide termal kamera görüntüleyici', 'UNI-T / Guide thermal camera viewer')}\n"
        + exec_line +
        f"Path={workdir}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Graphics;Video;Utility;\n"
        f"StartupWMClass={APP_NAME}\n",
        encoding="utf-8",
    )
    target.chmod(0o755)
    return target


STREAM_W, STREAM_H = 256, 384          # packed 16-bit layout (two 256x192 planes)
SENSOR_W, SENSOR_H = 256, 192
ZOOM = 3                                # video büyütmesi (768x576)
PHOTO_ZOOM = 4                          # fotoğraf büyütmesi (1024x768)
# Alt yarı: 16-bit küçük-endian, Kelvin x 64  ->  T(°C) = ham/64 - 273.15  (donanımda doğrulandı)
DEFAULT_SCALE = 1.0 / 64.0              # degC per count
DEFAULT_OFFSET = -273.15                # degC at raw 0


# ----------------------------------------------------------------------------
# parçalı doğrusal sıcaklık kalibrasyonu (thermal_calibration.py ile aynı)
# ----------------------------------------------------------------------------

# Uygulamadaki parça sınırları (MainActivity.genCalibrationValue)
SEGMENT_EDGES = [(-np.inf, 0.0), (0.0, 80.0), (80.0, 150.0), (150.0, np.inf)]
SEGMENT_NAMES = ["<=0 °C", "0-80 °C", "80-150 °C", ">150 °C"]

BOUNDARY_MARGIN = 10.0   # sınıra yakın noktalar komşu parçaya da katkı verir
MIN_SPREAD = 5.0         # regresyon için noktalar arası asgari sıcaklık farkı (°C)
K_MIN, K_MAX = 0.8, 1.25

Point = Tuple[float, float]   # (ölçülen °C, gerçek °C)
Coef = Tuple[float, float]    # (k, b)


def fit_line(points: Sequence[Point]) -> Coef:
    """Uygulamadaki UTi120_cal_Method ile aynı en küçük kareler çözümü.
    x = ölçülen, y = gerçek.  Tek nokta -> (1, fark)."""
    n = len(points)
    if n == 0:
        return 1.0, 0.0
    xs = np.array([p[0] for p in points], dtype=np.float64)
    ys = np.array([p[1] for p in points], dtype=np.float64)
    if n == 1:
        return 1.0, float(ys[0] - xs[0])
    mx, my = xs.mean(), ys.mean()
    denom = float(((xs - mx) ** 2).sum())
    if denom < 1e-9:
        return 1.0, float(my - mx)
    k = float(((xs - mx) * (ys - my)).sum() / denom)
    return k, float(my - k * mx)


def _offset_only(points: Sequence[Point]) -> Coef:
    d = [t - m for m, t in points]
    return 1.0, float(np.mean(d)) if d else 0.0


def _safe_fit(points: Sequence[Point]) -> Coef:
    """Regresyon yap; nokta yetersiz/aralık dar/eğim mantıksızsa ofset düzeltmesine düş."""
    if len(points) < 2:
        return _offset_only(points)
    spread = max(p[0] for p in points) - min(p[0] for p in points)
    if spread < MIN_SPREAD:
        return _offset_only(points)
    k, b = fit_line(points)
    if not (K_MIN <= k <= K_MAX):
        return _offset_only(points)
    return k, b


class PiecewiseCalibration:
    def __init__(self, points: Iterable[Point] | None = None) -> None:
        self.points: List[Point] = [(float(m), float(t)) for m, t in (points or [])]
        self.coefs: List[Coef] = [(1.0, 0.0)] * 4
        self.fit()

    # -- kalıcılık ------------------------------------------------------
    @classmethod
    def from_settings(cls, raw) -> "PiecewiseCalibration":
        pts: List[Point] = []
        try:
            for item in raw or []:
                pts.append((float(item[0]), float(item[1])))
        except Exception:
            pts = []
        return cls(pts)

    def to_settings(self) -> list:
        return [[m, t] for m, t in self.points]

    # -- model ----------------------------------------------------------
    @property
    def active(self) -> bool:
        return len(self.points) > 0

    def set_points(self, points: Iterable[Point]) -> None:
        self.points = [(float(m), float(t)) for m, t in points]
        self.fit()

    def fit(self) -> None:
        if not self.points:
            self.coefs = [(1.0, 0.0)] * 4
            return
        global_coef = _safe_fit(self.points)
        coefs: List[Coef] = []
        for lo, hi in SEGMENT_EDGES:
            sel = [p for p in self.points
                   if lo - BOUNDARY_MARGIN <= p[0] <= hi + BOUNDARY_MARGIN]
            if len(sel) >= 2:
                coefs.append(_safe_fit(sel))
            else:
                coefs.append(global_coef)
        self.coefs = coefs

    def correct(self, temps):
        """Sıcaklık dizisini (numpy) ya da tek değeri düzeltir."""
        if not self.active:
            return temps
        t = np.asarray(temps, dtype=np.float32)
        out = t.copy()
        for (lo, hi), (k, b) in zip(SEGMENT_EDGES, self.coefs):
            mask = (t > lo) & (t <= hi) if np.isfinite(lo) else (t <= hi)
            if not np.isfinite(hi):
                mask = t > lo
            out = np.where(mask, k * t + b, out)
        if np.ndim(temps) == 0:
            return float(out)
        return out.astype(np.float32)

    def describe(self) -> str:
        if not self.active:
            return tr("Kalibrasyon: yok", "Calibration: none")
        parts = [f"{n}: k={k:.3f} b={b:+.2f}"
                 for n, (k, b) in zip(SEGMENT_NAMES, self.coefs)]
        n = len(self.points)
        head = tr(f"Kalibrasyon ({n} nokta) — ",
                  f"Calibration ({n} point{'' if n == 1 else 's'}) — ")
        return head + " | ".join(parts)


# ----------------------------------------------------------------------------
# settings
# ----------------------------------------------------------------------------

PIPELINE_V = 2


@dataclass
class Settings:
    device: str = ""
    ffmpeg: str = ""
    palette: str = "Iron"
    auto_scale: bool = True
    manual_min: float = 15.0
    manual_max: float = 40.0
    scale: float = DEFAULT_SCALE
    offset: float = DEFAULT_OFFSET
    nuc_enabled: bool = True
    denoise: bool = True
    smart_tone: bool = True
    markers: bool = True
    contrast: float = 1.0
    sharpness: float = 1.0
    detail: float = 0.6
    rotation: int = 0
    mirror_h: bool = False
    mirror_v: bool = False
    cal_points: list = field(default_factory=list)   # [[ölçülen °C, gerçek °C], ...]
    language: str = ""                                # "" = sistem dili, "tr"/"en"
    decode_v: int = 0                                 # 2 = doğru (alt yarı) çözümleme
    pipeline_v: int = 0                               # görüntü ayarlarının sürümü

    @staticmethod
    def load() -> "Settings":
        s = Settings()
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        for f in fields(Settings):
            if f.name not in data:
                continue
            value, default = data[f.name], getattr(s, f.name)
            # Bozuk tek bir değer programın açılmasını engellemesin: o alan varsayılanda kalır.
            if isinstance(default, float) and isinstance(value, int) and not isinstance(value, bool):
                value = float(value)
            if type(value) is type(default) and value == value:
                setattr(s, f.name, value)
        if s.pipeline_v < PIPELINE_V:
            # 1.0.x: "Keskinleştir" onay kutusuydu, "Detay" başka bir süzgecin gücüydü.
            s.sharpness = 1.0 if data.get("sharpen", True) else 0.0
            s.detail = Settings.detail
            s.contrast = Settings.contrast          # eski kontrast uçları kesiyordu, değeri artık aynı anlama gelmiyor
            s.pipeline_v = PIPELINE_V
        return s

    def save(self) -> None:
        """Önce geçici dosyaya yazar: yarıda kesilirse eski ayarlar bozulmaz."""
        try:
            SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
            tmp = SETTINGS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
            os.replace(tmp, SETTINGS_FILE)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# palettes
# ----------------------------------------------------------------------------

@dataclass
class Palette:
    name: str
    lut: np.ndarray  # (256, 3) uint8

    def __post_init__(self) -> None:
        self.packed = self._pack(self.lut)

    @staticmethod
    def _pack(lut: np.ndarray) -> np.ndarray:
        """256 adımı LUT_SIZE adıma ara değerleyerek 0xffRRGGBB tablosu yapar (bantlanma olmaz).
        Paletin bilerek koyduğu keskin renk geçişleri (Highlight) yumuşatılmaz."""
        x = np.linspace(0.0, 255.0, LUT_SIZE)
        i = np.minimum(x.astype(np.intp), 254)
        t = (x - i)[:, None]
        a, b = lut[i].astype(np.float64), lut[i + 1].astype(np.float64)
        t = np.where(np.abs(b - a).max(axis=1, keepdims=True) > 40, np.round(t), t)
        r, g, bl = np.round(a + (b - a) * t).astype(np.uint32).T
        return (0xFF000000 | (r << 16) | (g << 8) | bl).astype(np.uint32)

    @staticmethod
    def load_all(folder: Path) -> list["Palette"]:
        out: list[Palette] = []
        if not folder.is_dir():
            return [Palette("Gray", Palette._gray())]
        for path in sorted(folder.iterdir()):
            try:
                if path.suffix.lower() == ".rgb":
                    lut = Palette._parse_rgb(path)
                elif path.suffix.lower() == ".txt":
                    lut = Palette._parse_565(path)
                else:
                    continue
            except Exception:
                continue
            if lut is not None:
                out.append(Palette(path.stem, lut))
        if not out:
            out.append(Palette("Gray", Palette._gray()))
        return out

    @staticmethod
    def _gray() -> np.ndarray:
        g = np.arange(256, dtype=np.uint8)
        return np.stack([g, g, g], axis=1)

    @staticmethod
    def _parse_rgb(path: Path) -> np.ndarray | None:
        """24-bit palet: 256 satır, her satır 'RRGGBB' (mobil uygulama 4.1.2'den)."""
        rows: list[tuple[int, int, int]] = []
        for line in path.read_text(encoding="ascii", errors="ignore").splitlines():
            line = line.strip().lstrip("#")
            if len(line) < 6:
                continue
            rows.append((int(line[0:2], 16), int(line[2:4], 16), int(line[4:6], 16)))
            if len(rows) == 256:
                break
        if len(rows) != 256:
            return None
        return np.array(rows, dtype=np.uint8)

    @staticmethod
    def _parse_565(path: Path) -> np.ndarray | None:
        """Eski RGB565 palet (3.x sürümünden); 24-bit yoksa yedek yol."""
        text = path.read_text(encoding="utf-8", errors="ignore")
        values = [int(m, 16) for m in re.findall(r"0x([0-9A-Fa-f]{1,4})", text)]
        if len(values) != 256:
            return None
        v = np.array(values, dtype=np.uint32)
        r = ((v >> 11) & 0x1F) * 255 // 31
        g = ((v >> 5) & 0x3F) * 255 // 63
        b = (v & 0x1F) * 255 // 31
        return np.stack([r, g, b], axis=1).astype(np.uint8)


# ----------------------------------------------------------------------------
# capture
# ----------------------------------------------------------------------------

def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_ffmpeg(configured: str = "") -> str | None:
    exe = "ffmpeg.exe" if IS_WIN else "ffmpeg"
    candidates: list[str] = []
    if configured:
        candidates.append(configured)
    if FROZEN:                                   # pakete gömülü ffmpeg öncelikli
        candidates.append(str(BASE_DIR / exe))
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if part:
            candidates.append(str(Path(part) / exe))
    candidates.append(str(BASE_DIR / exe))
    candidates.append(str(BASE_DIR / "vendor" / exe))   # build.py'nin indirdiği kopya
    if IS_WIN:
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.append(str(Path(local) / "Microsoft" / "WinGet" / "Links" / exe))
        candidates.append(r"C:\ffmpeg\bin\ffmpeg.exe")
    else:
        candidates += ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/snap/bin/ffmpeg"]
    for c in candidates:
        try:
            if Path(c).is_file():
                return c
        except OSError:
            continue
    return None


def _list_dshow_devices(ffmpeg: str) -> list[str]:
    args = [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
    try:
        res = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            encoding="utf-8",
            errors="replace",
            creationflags=_no_window_flags(),
        )
        text = (res.stderr or "") + (res.stdout or "")
    except Exception:
        return []

    names: list[str] = []
    for line in text.splitlines():
        m = re.search(r'"([^"]+)"\s*\((video|none|audio)\)', line)
        if not m:
            continue
        if m.group(2) == "audio":
            continue
        if m.group(1) not in names:
            names.append(m.group(1))
    return names


def list_v4l2_devices(sys_root: Path = Path("/sys/class/video4linux"),
                      dev_root: Path = Path("/dev")) -> list[str]:
    """Linux: V4L2 görüntü yakalama düğümleri -> 'Ad (/dev/videoN)'."""
    def num(p: Path) -> int:
        digits = re.sub(r"\D", "", p.name)
        return int(digits) if digits else 0

    out: list[str] = []
    try:
        nodes = sorted((n for n in sys_root.iterdir() if n.name.startswith("video")), key=num)
    except OSError:
        nodes = []

    for node in nodes:
        try:                                  # index 0 = asıl görüntü düğümü (diğerleri metadata)
            if (node / "index").read_text().strip() != "0":
                continue
        except OSError:
            pass
        try:                                  # V4L2_CAP_VIDEO_CAPTURE biti
            if not int((node / "device_caps").read_text().strip(), 16) & 0x1:
                continue
        except (OSError, ValueError):
            pass
        try:
            name = (node / "name").read_text(errors="replace").strip() or node.name
        except OSError:
            name = node.name
        out.append(f"{name} ({dev_root / node.name})")

    if not out:                               # sysfs okunamazsa /dev/video* ile dene
        try:
            for dev in sorted(dev_root.glob("video*"), key=num):
                out.append(f"{dev.name} ({dev})")
        except OSError:
            pass
    return out


def v4l2_path(device: str) -> str:
    m = re.search(r"\((/dev/[^)]+)\)\s*$", device)
    return m.group(1) if m else device


def list_devices(ffmpeg: str) -> list[str]:
    return _list_dshow_devices(ffmpeg) if IS_WIN else list_v4l2_devices()


def ffmpeg_missing_hint() -> str:
    if IS_WIN:
        return tr("ffmpeg kurun (winget install Gyan.FFmpeg) veya ayarlarda yolunu belirtin.",
                  "Install ffmpeg (winget install Gyan.FFmpeg) or set its path in the settings.")
    return tr("ffmpeg kurun (Debian/Ubuntu: sudo apt install ffmpeg, Fedora: sudo dnf install ffmpeg, "
              "Arch: sudo pacman -S ffmpeg).",
              "Install ffmpeg (Debian/Ubuntu: sudo apt install ffmpeg, Fedora: sudo dnf install ffmpeg, "
              "Arch: sudo pacman -S ffmpeg).")


def build_capture_args(ffmpeg: str, device: str) -> list[str]:
    size = f"{STREAM_W}x{STREAM_H}"
    if IS_WIN:
        src = [
            "-f", "dshow", "-rtbufsize", "256M",
            "-video_size", size, "-framerate", "25",
            "-i", f"video={device}",
        ]
    else:
        # V4L2: ham YUY2'yi dönüştürmeden iste (radyometrik veri bozulmasın)
        src = [
            "-f", "v4l2", "-input_format", "yuyv422",
            "-video_size", size,
            "-i", v4l2_path(device),
        ]
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-fflags", "nobuffer", "-flags", "low_delay",
        *src,
        "-an", "-f", "rawvideo", "-pix_fmt", "yuyv422", "-",
    ]


class Capture(threading.Thread):
    """Reads packed YUY2 frames from ffmpeg and publishes the latest 16-bit frame."""

    def __init__(self, ffmpeg: str, device: str, on_error):
        super().__init__(daemon=True)
        self.ffmpeg = ffmpeg
        self.device = device
        self.on_error = on_error
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.latest: np.ndarray | None = None      # (192,256) uint16, Kelvin x 64
        self.latest_image: np.ndarray | None = None   # aynı karenin kameradan gelen 8-bit görüntüsü
        self.fps = 0.0
        self.frame_count = 0
        self._proc: subprocess.Popen | None = None
        self._errors: deque[str] = deque(maxlen=20)

    def run(self) -> None:
        args = build_capture_args(self.ffmpeg, self.device)
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=_no_window_flags(),
            )
        except Exception as exc:  # pragma: no cover
            self.on_error(tr(f"ffmpeg başlatılamadı: {exc}", f"failed to start ffmpeg: {exc}"))
            return
        self._proc = proc
        # Uyarılar okunmazsa boru dolar ve ffmpeg (dolayısıyla görüntü) donar.
        drain = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        drain.start()
        try:
            self._read_frames(proc)
        finally:
            # stop() ffmpeg daha açılmadan çağrılmış olsa bile süreç geride kalıp kamerayı tutmasın
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            drain.join(timeout=1)
            for pipe in (proc.stdout, proc.stderr):
                pipe.close()
        if not self.stop_event.is_set():
            self.on_error(self._explain())

    def _drain(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self._errors.append(text)
        except (OSError, ValueError):
            pass

    def _read_frames(self, proc: subprocess.Popen) -> None:
        frame_size = STREAM_W * STREAM_H * 2
        t_last = time.monotonic()
        frames = 0
        while not self.stop_event.is_set():
            buf = bytearray()
            while len(buf) < frame_size:
                chunk = proc.stdout.read(frame_size - len(buf))
                if not chunk:
                    return
                buf.extend(chunk)

            plane = np.frombuffer(buf, dtype=np.uint8).reshape(STREAM_H, STREAM_W, 2)
            # alt yarı (satır 192-383): kanal0 = düşük bayt, kanal1 = yüksek bayt (Kelvin x 64)
            # üst yarı kameranın kendi 8-bit görüntüsüdür: ölçüme girmez, ayrıntısı görüntüde kullanılır.
            lo = plane[SENSOR_H:STREAM_H, :, 0].astype(np.uint16)
            hi = plane[SENSOR_H:STREAM_H, :, 1].astype(np.uint16)
            raw = (hi << 8) | lo

            with self.lock:
                self.latest = raw
                self.latest_image = plane[:SENSOR_H, :, 0].copy()
                self.frame_count += 1
            frames += 1

            now = time.monotonic()
            if now - t_last >= 1.0:
                self.fps = frames / (now - t_last)
                frames = 0
                t_last = now

    def _explain(self) -> str:
        text = "\n".join(self._errors)
        low = text.lower()
        if "permission denied" in low:
            return tr("Kameraya erişim izni yok. Kullanıcıyı 'video' grubuna ekleyin: "
                      "sudo usermod -aG video $USER (sonra oturumu yeniden açın)",
                      "No permission to access the camera. Add the user to the 'video' group: "
                      "sudo usermod -aG video $USER (then log in again)")
        if any(k in low for k in ("could not run", "i/o error", "resource busy", "already in use")):
            return tr("Kamera açılamadı. Başka bir program (ör. Windows Kamera) kullanıyor olabilir.",
                      "Could not open the camera. Another program (e.g. Windows Camera) may be using it.")
        if "could not set video options" in low:
            return tr(
                f"Seçilen kamera {STREAM_W}x{STREAM_H} termal akışını desteklemiyor. Listeden doğru kamerayı seçin.",
                f"The selected camera does not support the {STREAM_W}x{STREAM_H} thermal stream. "
                "Select the correct camera from the list.")
        return tr("Kamera akışı durdu", "Camera stream stopped") + (
            f": {self._errors[-1]}" if self._errors else ".")

    def snapshot(self) -> np.ndarray | None:
        with self.lock:
            return self.latest            # her kare yeni dizidir, üzerine yazılmaz

    def snapshot_pair(self) -> tuple[np.ndarray | None, np.ndarray | None]:
        """(sıcaklık, 8-bit görüntü) - ikisi de aynı karenin."""
        with self.lock:
            return self.latest, self.latest_image

    def stop(self) -> None:
        """Durdurur ve ffmpeg'in kamerayı gerçekten bırakmasını bekler."""
        self.stop_event.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=3)


def has_encoder(ffmpeg: str, name: str) -> bool:
    try:
        res = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True,
                             timeout=10, errors="replace", creationflags=_no_window_flags())
        return name in (res.stdout or "")
    except Exception:
        return False


class Recorder:
    """Renkli termal kareleri ffmpeg'e yollayıp mp4 yazar.

    Yazma ayrı bir iş parçacığında yapılır; kodlayıcı yavaşlarsa arayüz donmaz,
    kuyruk dolunca kare atlanır. Zaman damgası duvar saatinden alınır, yani video
    gerçek hızda oynar."""

    def __init__(self, ffmpeg: str, path: Path, width: int, height: int,
                 fps: int = 25) -> None:
        self.ffmpeg = ffmpeg
        self.path = Path(path)
        self.width, self.height = width, height
        self.fps = fps
        self.frames = 0
        self.dropped = 0
        self.failed = False
        self._q: queue.Queue = queue.Queue(maxsize=50)      # 2 sn, ~90 MB
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._err = tempfile.TemporaryFile()

    def start(self) -> None:
        if has_encoder(self.ffmpeg, "libx264"):
            enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
        else:
            enc = ["-c:v", "mpeg4", "-q:v", "3"]
        w, h = self.width, self.height
        args = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-use_wallclock_as_timestamps", "1",
            "-f", "rawvideo", "-pix_fmt", "bgr0", "-s", f"{w}x{h}", "-i", "-",
            "-vf", f"fps={self.fps}",
            *enc, "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(self.path),
        ]
        self._proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=self._err, creationflags=_no_window_flags())
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        while True:
            item = self._q.get()
            if item is None:
                break
            try:
                self._proc.stdin.write(item)
            except (BrokenPipeError, OSError, ValueError):
                self.failed = True
                break
        try:
            self._proc.stdin.close()
        except Exception:
            pass

    def push(self, pixels: np.ndarray) -> None:
        """pixels: (h, w) uint32, 0xffRRGGBB (bellekte B, G, R, boş)."""
        if self.failed:
            return
        try:
            self._q.put_nowait(pixels.tobytes())
            self.frames += 1
        except queue.Full:
            self.dropped += 1

    def stop(self) -> tuple[bool, str]:
        """(başarılı mı, hata metni)"""
        proc = self._proc
        if proc is None:
            return False, tr("başlatılmadı", "not started")
        try:
            self._q.put(None, timeout=3)
        except queue.Full:
            self.failed = True
            try:
                proc.kill()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=20)
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = -1
        err = ""
        try:
            self._err.seek(0)
            err = self._err.read().decode("utf-8", "replace").strip()
            self._err.close()
        except Exception:
            pass
        ok = code == 0 and not self.failed and self.path.exists() and self.frames > 0
        if not ok and not err:
            err = tr("ffmpeg kodlamayı tamamlayamadı", "ffmpeg could not finish encoding") if self.frames \
                else tr("hiç kare yazılmadı", "no frames were written")
        return ok, (err.splitlines()[-1] if err else "")


# ----------------------------------------------------------------------------
# görüntü işleme
# ----------------------------------------------------------------------------
# Kareden iki ayrı sinyal üretilir:
#   ölçüm   : onarım + zamansal süzme. Bütün sıcaklık okumaları yalnızca bundan yapılır.
#   görüntü : aynı sinyalin netleştirilmiş hâli. Yalnızca renk üretir. Ayrıntısının çoğu,
#             kameranın aynı karede gönderdiği 8-bit görüntüden gelir: o yarı sıcaklık
#             verisinden belirgin biçimde daha keskin ve daha az gürültülüdür.
# Bütün işlemler kayan noktalıdır; 8 bite ancak en sonda, renk tablosunda inilir.

COUNTS_PER_K = 64.0                     # 1 K = 64 sayım (Kelvin x 64)


def fmt(value: float, digits: int = 1) -> str:
    """Aktif dile göre ondalık ayırıcılı sayı (Türkçe: virgül, İngilizce: nokta)."""
    out = f"{value:.{digits}f}"
    return out.replace(".", ",") if LANGUAGE == "tr" else out


def _pad_edge(a: np.ndarray, n: int, axis: int) -> np.ndarray:
    first, last = (a[:1], a[-1:]) if axis == 0 else (a[:, :1], a[:, -1:])
    return np.concatenate([np.repeat(first, n, axis), a, np.repeat(last, n, axis)], axis)


def smooth3(a: np.ndarray, step: int = 1) -> np.ndarray:
    """Ayrılabilir 1-2-1 yumuşatma. step > 1: aynı çekirdeğin seyrek (à trous) hâli."""
    p = _pad_edge(a, step, 0)
    a = (p[:-2 * step] + p[2 * step:]) * 0.25 + a * 0.5
    p = _pad_edge(a, step, 1)
    return (p[:, :-2 * step] + p[:, 2 * step:]) * 0.25 + a * 0.5


@lru_cache(maxsize=32)
def _box_matrix(n: int, r: int) -> np.ndarray:
    m = np.zeros((n, n), np.float32)
    rows = np.arange(n)
    for off in range(-r, r + 1):
        np.add.at(m, (rows, np.clip(rows + off, 0, n - 1)), 1.0 / (2 * r + 1))
    return m


def box_mean(a: np.ndarray, r: int) -> np.ndarray:
    if r == 1:
        p = _pad_edge(a, 1, 0)
        a = (p[:-2] + p[1:-1] + p[2:]) * (1 / 3)
        p = _pad_edge(a, 1, 1)
        return (p[:, :-2] + p[:, 1:-1] + p[:, 2:]) * (1 / 3)
    return _box_matrix(a.shape[0], r) @ a @ _box_matrix(a.shape[1], r).T


@lru_cache(maxsize=64)
def _resize_taps(n_out: int, n_in: int, cubic: bool):
    """[(kaynak satırı, ağırlık)] - Catmull-Rom (4 örnek) ya da doğrusal (2 örnek)."""
    x = (np.arange(n_out) + 0.5) * n_in / n_out - 0.5
    i0 = np.floor(x).astype(np.intp)
    t = x - i0
    if cubic:
        k = [(-1, ((-0.5 * t + 1.0) * t - 0.5) * t), (0, (1.5 * t - 2.5) * t * t + 1.0),
             (1, ((-1.5 * t + 2.0) * t + 0.5) * t), (2, (0.5 * t - 0.5) * t * t)]
    else:
        k = [(0, 1.0 - t), (1, t)]
    return [(np.clip(i0 + off, 0, n_in - 1), w[:, None].astype(np.float32)) for off, w in k]


def _resize_rows(a: np.ndarray, n: int, cubic: bool) -> np.ndarray:
    out = None
    for i, w in _resize_taps(n, a.shape[0], cubic):
        part = a[i]
        part *= w
        out = part if out is None else np.add(out, part, out=out)
    return out


def resize(a: np.ndarray, h: int, w: int, cubic: bool = False) -> np.ndarray:
    return _resize_rows(np.ascontiguousarray(_resize_rows(a.T.copy(), w, cubic).T), h, cubic)


def smooth_along_edges(a: np.ndarray, noise: np.ndarray | float) -> np.ndarray:
    """Dört yönden yalnızca sıcaklığın değişmediği yönlerde ortalama alır: kenar boyunca
    yumuşatır, kenarı kesen yönde dokunmaz (düz çizgiler tırtıklı görünmez)."""
    h, w = a.shape
    p = _pad_edge(_pad_edge(a, 1, 0), 1, 1)
    n2 = noise * noise
    total, weight = a * 0.35, 0.35
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        u = p[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]
        v = p[1 - dy:1 - dy + h, 1 - dx:1 - dx + w]
        change = box_mean((u - v) ** 2, 1)
        k = n2 / (n2 + 1.5 * np.maximum(change - 2.0 * n2, 0.0))
        total = total + k * (u + v + a) * (1 / 3)
        weight = weight + k
    return total / weight


def guided_small(a: np.ndarray, eps: np.ndarray | float) -> np.ndarray:
    """3x3 kılavuzlu süzgeç: gürültüyü siler, sqrt(eps)'ten büyük kenarlara dokunmaz."""
    m = box_mean(a, 1)
    var = np.maximum(box_mean(a * a, 1) - m * m, 0.0)
    k = var / (var + eps)
    return box_mean(k, 1) * a + box_mean(m * (1.0 - k), 1)


def guided_base(a: np.ndarray, r: int, eps: float) -> np.ndarray:
    """Geniş yarıçaplı kılavuzlu süzgeç (katsayılar yarı çözünürlükte: hızlı).
    Sıcak bir cismin kenarı tabanda kaldığı için cismin çevresinde hale oluşmaz."""
    h, w = a.shape
    s = (a[0::2, 0::2] + a[1::2, 0::2] + a[0::2, 1::2] + a[1::2, 1::2]) * 0.25
    m = box_mean(s, r // 2)
    var = np.maximum(box_mean(s * s, r // 2) - m * m, 0.0)
    k = var / (var + eps)
    b = box_mean(m * (1.0 - k), r // 2)
    return resize(box_mean(k, r // 2), h, w) * a + resize(b, h, w)


def local_min_max(a: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    p = _pad_edge(a, 1, 0)
    lo = np.minimum(np.minimum(p[:-2], a), p[2:])
    hi = np.maximum(np.maximum(p[:-2], a), p[2:])
    p = _pad_edge(lo, 1, 1)
    lo = np.minimum(np.minimum(p[:, :-2], lo), p[:, 2:])
    p = _pad_edge(hi, 1, 1)
    return lo, np.maximum(np.maximum(p[:, :-2], hi), p[:, 2:])


def core(d: np.ndarray, noise: float) -> np.ndarray:
    """Gürültü boyundaki ayrıntıyı bastırır, gerçek ayrıntıyı geçirir."""
    q = d * d
    return d * (q / (q + noise * noise + 1e-9))


def repair_pixels(img: np.ndarray, threshold: float = COUNTS_PER_K) -> np.ndarray:
    """
    Bozuk (sürekli sıcak/soğuk) pikselleri onarır.

    Lens gerçek bir noktayı mutlaka komşu piksellere de yayar. Bu yüzden yalnızca
    sekiz komşusundan da belirgin ayrılan VE çevresinde hiç yayılma izi olmayan piksel
    bozuk sayılır; küçük ama gerçek sıcak noktalar (ve "Maks" okuması) korunur.
    """
    h, w = img.shape
    p = np.pad(img, 1, mode="reflect")
    around = [p[dy:dy + h, dx:dx + w] for dy in range(3) for dx in range(3) if (dy, dx) != (1, 1)]
    hi = lo = around[0]
    for a in around[1:]:
        hi, lo = np.maximum(hi, a), np.minimum(lo, a)
    ys, xs = np.nonzero((img - hi > threshold) | (lo - img > threshold))
    if ys.size == 0:
        return img
    near = np.stack([a[ys, xs] for a in around])
    med = np.median(near, axis=0)
    centre = img[ys, xs]
    skirt = np.where(centre > med, near.max(0) - med, med - near.min(0))
    bad = skirt < 0.12 * np.abs(centre - med)
    if not bad.any():
        return img
    out = img.copy()
    out[ys[bad], xs[bad]] = med[bad]
    return out


class ImagePipeline:
    """Kareler arası durumu (zamansal ortalama, gürültü düzeyi, çizgi deseni) tutar."""

    MAX_FRAMES = 10.0          # duran pikselde en çok bu kadar kare ortalanır
    LINE_LIMIT = 14.0          # çizgi düzeltmesi en çok ±0,22 K

    def __init__(self) -> None:
        self.sigma = 6.0       # sensör gürültüsü (sayım); akıştan sürekli ölçülür
        self.reset()

    def reset(self) -> None:
        self._prev: np.ndarray | None = None
        self._mean: np.ndarray | None = None
        self._age: np.ndarray | None = None
        self._col: np.ndarray | None = None
        self._row: np.ndarray | None = None
        self._n = 0
        self._image: np.ndarray | None = None              # 8-bit görüntünün zamansal ortalaması
        self._weight: np.ndarray | float = 1.0             # son karede yeni verinin payı

    # -- ölçüm sinyali ---------------------------------------------------
    def measure(self, raw: np.ndarray, nuc: np.ndarray | None, denoise: bool) -> np.ndarray:
        cur = raw.astype(np.float32)
        if nuc is not None:
            cur = cur - nuc
        cur = repair_pixels(cur)
        self._track_noise(cur)
        if not denoise:
            self._mean = None
            return cur
        return self._average(cur)

    def _track_noise(self, cur: np.ndarray) -> None:
        prev, self._prev = self._prev, cur
        if prev is None or prev.shape != cur.shape:
            return
        h, w = cur.shape
        blocks = np.abs(cur - prev).reshape(h // 8, 8, w // 8, 8).mean((1, 3))
        level = float(np.clip(np.median(blocks) * 0.886, 1.5, 24.0))    # |fark| ortalaması -> sigma
        self.sigma += (level - self.sigma) * 0.1

    def _average(self, cur: np.ndarray) -> np.ndarray:
        """Hareket uyarlamalı ortalama. Hareket, farkın komşularla yumuşatılmış hâlinden
        anlaşılır; tek pikselin gürültüsü hareket sanılmaz, hareketli cisim de iz bırakmaz."""
        if self._mean is None or self._mean.shape != cur.shape:
            self._mean = cur.copy()
            self._age = np.ones_like(cur)
            self._weight = 1.0
            return self._mean
        diff = cur - self._mean
        motion = np.abs(smooth3(smooth3(diff))) / self.sigma
        motion = np.clip((motion - 0.95) / 1.4, 0.0, 1.0)
        # Geçen kenarın çevresi de yenilensin; yoksa ardında soluk bir çizgi kalıyor.
        motion = local_min_max(local_min_max(motion)[1])[1]
        self._age = np.minimum(self._age * (1.0 - motion) + 1.0, self.MAX_FRAMES)
        self._weight = np.maximum(1.0 / self._age, motion)
        self._mean = self._mean + self._weight * diff
        return self._mean

    def _average_image(self, image8: np.ndarray, denoise: bool) -> np.ndarray:
        """8-bit görüntünün aynı ağırlıklarla ortalaması. Kamera kendi parlaklık ayarını
        kareden kareye değiştirir; eski ortalama önce yeni kareye uydurulur."""
        new, old = image8.astype(np.float32), self._image
        if not denoise or old is None or old.shape != new.shape:
            self._image = new
            return new
        a, b = old[::3, ::3], new[::3, ::3]
        am, bm = float(a.mean()), float(b.mean())
        gain = float(((a - am) * (b - bm)).mean()) / max(float(((a - am) ** 2).mean()), 1e-3)
        if not 0.5 < gain < 2.0:                           # sahne tamamen değişti
            self._image = new
            return new
        old = gain * (old - am) + bm
        self._image = old + self._weight * (new - old)
        return self._image

    # -- görüntü sinyali -------------------------------------------------
    @staticmethod
    def _fuse(meas: np.ndarray, image: np.ndarray) -> np.ndarray:
        """
        8-bit görüntünün ince ayrıntısını sıcaklık ölçeğine taşır.

        Kaba yapı sıcaklık verisinden, ince yapı 8-bit görüntüden gelir. "1 parlaklık adımı kaç
        sayım" oranı geniş komşulukta, iki veri aynı bulanıklığa getirilerek bulunur; dar
        komşulukta bulunsaydı keskin ayrıntı, bulanık verinin gücüne kısılırdı.
        """
        level = float(meas.mean())
        t = meas - level                                   # float32 duyarlığı için ortalamadan arındır
        soft = smooth3(image)

        d = soft - soft.mean()
        k = float((d * t).mean()) / max(float((d * d).mean()), 0.5)     # bütün karenin oranı
        if k <= 0.0:
            return meas
        mt, mi = box_mean(t, 8), box_mean(soft, 8)
        cov = box_mean(soft * t, 8) - mi * mt
        var = np.maximum(box_mean(soft * soft, 8) - mi * mi, 0.0)
        scale = np.clip((cov + k * 4.0) / (var + 4.0), 0.4 * k, 2.5 * k)  # düz yerde genel orana döner

        low_t, low_i = smooth3(smooth3(t), 2), smooth3(soft, 2)
        # Orta ölçekte iki veri sensör pürüzü kadar ayrılıyorsa daha temiz olan 8-bit yarı,
        # belirgin ayrılıyorsa sıcaklık verisi geçerlidir (düz yüzeyler pütürlü görünmez).
        wide_t = smooth3(smooth3(low_t, 4), 4)
        wide_i = smooth3(smooth3(low_i, 4), 4)
        gap = (low_t - wide_t) - scale * (low_i - wide_i)
        rough = float(np.clip(1.48 * np.median(np.abs(gap[::2, ::2])), 0.5, 4.0))
        base = low_t - (gap - core(gap, 3.0 * rough))
        joint = base + scale * (image - low_i)
        # Kamera kendi görüntüsünü keskinleştirirken güçlü kenarlara parlak/koyu çerçeve ekliyor.
        # Bu yüzden sonuç 5x5 komşuluktaki gerçek sıcaklıkları aşamaz; yalnızca sıcaklık verisinde de
        # tepe/çukur olan yerler (ince çizgi, yarık) en çok 0,25 K aşabilir.
        lo, hi = local_min_max(t)
        lo, hi = local_min_max(lo)[0], local_min_max(hi)[1]
        ridge = np.abs(t - low_t) / (hi - lo + 1.0)
        over = 0.25 * COUNTS_PER_K * np.clip((ridge - 0.22) / 0.15, 0.0, 1.0)
        joint = np.clip(joint, lo - over, hi + over)
        # İki veri birbirini yalanlıyor mu? Fark, sensörün piksel deseninden ve kenarların
        # bulanıklık farkından büyükse o yerde sıcaklık verisi kalır.
        gap = t - low_t - scale * (soft - low_i)
        usual = 1.48 * float(np.median(np.abs(gap[::2, ::2]))) + 0.5
        excess = box_mean(gap * gap, 1) / (4.0 * usual * usual + (0.25 * (hi - lo)) ** 2)
        trust = np.clip(2.0 - excess, 0.0, 1.0)
        # Doymuş (0/255) piksellerin ayrıntısı yoktur: orada sıcaklık verisi kalır.
        clipped = ((image <= 1.0) | (image >= 254.0)).astype(np.float32)
        trust *= 1.0 - np.minimum(1.0, 4.0 * smooth3(clipped))
        return level + t + trust * (joint - t)

    def enhance(self, meas: np.ndarray, image8: np.ndarray | None, denoise: bool,
                sharpness: float, detail: float) -> np.ndarray:
        noise = level = self.sigma
        img = meas
        fused = image8 is not None and image8.shape == meas.shape
        if fused:
            img = self._fuse(meas, self._average_image(image8, denoise))
        if denoise:
            # Hareketli yerde az kare ortalanır, gürültü orada daha yüksektir: süzgeç de orada güçlenir.
            level = self.sigma * np.maximum(0.35, 1.0 / np.sqrt(smooth3(self._age)))
            noise = self.sigma * 0.35
            if fused:                                      # 8-bit yarının gürültüsü bunun yaklaşık yarısı
                level, noise = level * 0.6, noise * 0.6
            img = self._remove_lines(img)
            img = guided_small(smooth_along_edges(img, level), (0.8 * level) ** 2)
        if sharpness > 0.01:
            img = self._sharpen(img, 0.8 * sharpness, level)
        return self.local_contrast(img, detail, noise)

    @staticmethod
    def local_contrast(img: np.ndarray, detail: float, noise: float, radius: int = 10) -> np.ndarray:
        """DDE: küçük sıcaklık farklarını büyütür, güçlü kenarlara dokunmaz."""
        if detail <= 0.01:
            return img
        lo, hi = np.percentile(img[::2, ::2], (0.5, 99.7))
        span = max(float(hi - lo), 3.0 * COUNTS_PER_K)
        local = img - guided_base(img, radius, (0.05 * span) ** 2)
        # Sensörün hiç değişmeyen piksel deseni kare gürültüsünde görünmez; görüntünün
        # kendi pürüzünden ölçülür ki düz yüzeyler lekeli büyütülmesin.
        grain = float(np.clip(1.5 * np.median(np.abs(local[::2, ::2])), noise, 6.0))
        local = core(local, 2.0 * grain)
        limit = 0.16 * span
        return img + limit * np.tanh(local * (2.0 * detail / limit))

    @staticmethod
    def _sharpen(img: np.ndarray, amount: float, noise: np.ndarray | float) -> np.ndarray:
        """İki ölçekli keskinleştirme. Güç, komşuluktaki ayrıntının gürültüye oranından gelir.
        Sonuç 3x3 komşuluğun sınırlarını aşamaz: kenar dikleşir ama çevresine
        koyu/parlak çerçeve eklenmez."""
        fine = smooth3(img)
        coarse = smooth3(fine, 2)
        mid = fine - coarse
        energy = smooth3(mid * mid)
        gain = amount * energy / (energy + 0.7 * noise * noise + 1e-9)
        out = img + gain * (img - fine + mid)
        lo, hi = local_min_max(img)
        margin = 0.05 * (hi - lo)
        return np.clip(out, lo - margin, hi + margin)

    def _remove_lines(self, img: np.ndarray) -> np.ndarray:
        """Sensörün satır/sütun çizgilerini (sabit desen) kestirip çıkarır."""
        self._n += 1
        if self._col is None or self._n % 4 == 1:
            col = self._line_offsets(img, self.LINE_LIMIT)[None, :]
            row = self._line_offsets(img.T, self.LINE_LIMIT)[:, None]
            if self._col is None:
                self._col, self._row = col, row
            else:
                gain = 0.7 if self._n <= 12 else max(0.12, 1.0 / (1.0 + self._n / 4.0))
                self._col += (col - self._col) * gain
                self._row += (row - self._row) * gain
        return img - self._col - self._row

    @staticmethod
    def _line_offsets(img: np.ndarray, limit: float) -> np.ndarray:
        """Komşu sütun farklarının ortalaması; gerçek kenarların geçtiği yerler sayılmaz."""
        h = img.shape[0]
        diff = img[:, 1:] - img[:, :-1]
        along = _box_matrix(h, 4) @ diff
        along = np.abs(along - np.median(along, axis=0))
        limit_flat = max(1.0, 2.0 * float(np.median(along)))   # sensörün kendi piksel desenine göre
        flat = (along < limit_flat).astype(np.float32)
        flat = (_box_matrix(h, 3) @ flat > 0.99).astype(np.float32)
        count = flat.sum(0)
        step = np.where(count > 0.15 * h, (diff * flat).sum(0) / np.maximum(count, 1.0), 0.0)
        profile = np.concatenate([[0.0], np.cumsum(step)])
        k = np.hanning(23)[1:-1]
        slow = np.convolve(np.pad(profile, 10, mode="reflect", reflect_type="odd"), k / k.sum(), "valid")
        return np.clip(core(profile - slow, 0.7), -limit, limit).astype(np.float32)


def orient(arr: np.ndarray, rotation: int = 0, mirror_h: bool = False,
           mirror_v: bool = False) -> np.ndarray:
    """
    Görüntü yönü: ayna + saat yönünde döndürme (0/90/180/270).
    Kamera yatay tutulduğunda görüntüyü dik hâle getirmek için kullanılır.
    """
    out = arr
    if mirror_h:
        out = out[:, ::-1]
    if mirror_v:
        out = out[::-1, :]
    k = (int(rotation) // 90) % 4
    if k:
        out = np.rot90(out, -k)          # -k => saat yönünde
    return np.ascontiguousarray(out)


class AutoGain:
    """
    Görüntünün renk aralığını sahneye uydurur (AGC).

    lo..hi sahnenin asıl aralığıdır ve renklerin çoğunu alır. Dışarıda kalan küçük sıcak/soğuk
    noktalar (bottom..lo, hi..top) paletin uçlarındaki dar paya sıkıştırılır; tek renge
    patlamadıkları için içlerindeki ayrıntı görünür kalır.
    """

    MIN_SPAN = 3.0             # K; düz sahnede gürültü büyütülmesin
    EDGE = 0.08                # uçlara ayrılan renk payı

    def __init__(self) -> None:
        self.lo, self.hi = 15.0, 40.0
        self.bottom, self.top = self.lo, self.hi
        self._primed = False

    def reset(self) -> None:
        self._primed = False

    def update(self, temps: np.ndarray) -> None:
        sample = temps[::2, ::2]
        lo, hi = (float(v) for v in np.percentile(sample, (0.5, 99.5)))
        bottom, top = float(temps.min()), float(temps.max())
        if hi - lo < self.MIN_SPAN:
            mid = (hi + lo) / 2.0
            lo, hi = mid - self.MIN_SPAN / 2.0, mid + self.MIN_SPAN / 2.0
        target = np.array([lo, hi, min(bottom, lo), max(top, hi)])
        if self._primed:
            now = np.array([self.lo, self.hi, self.bottom, self.top])
            jump = np.abs(target - now)[:2].max() / max(self.hi - self.lo, 0.1)
            target = now + (target - now) * (0.45 if jump > 0.3 else 0.15)   # sahne değişince çabuk, dururken sakin
        self.lo, self.hi, self.bottom, self.top = (float(v) for v in target)
        self._primed = True

    def stops(self) -> tuple[list[float], list[float]]:
        """(sıcaklık, renk konumu 0..1) kırılma noktaları."""
        whole = max(self.top - self.bottom, 1e-3)
        low = min(self.EDGE, (self.lo - self.bottom) / whole)
        high = min(self.EDGE, (self.top - self.hi) / whole)
        return ([self.bottom - 1e-3, self.lo, self.hi, self.top + 1e-3], [0.0, low, 1.0 - high, 1.0])


LUT_SIZE = 1024


class ToneMapper:
    """
    Sıcaklık -> renk eşlemesini tek tabloda toplar (akıllı ton + kontrast + palet).

    Eşleme yalnızca sıcaklığa bağlı ve hep artandır; renk çubuğu aynı tablodan
    çizildiği için ekrandaki renk ile çubuktaki sıcaklık her zaman tutar.
    """

    SMART_WEIGHT = 0.25

    def __init__(self) -> None:
        self._cdf: np.ndarray | None = None

    def reset(self) -> None:
        self._cdf = None

    def lut(self, index: np.ndarray, palette: "Palette", contrast: float, smart: bool) -> np.ndarray:
        curve = np.linspace(0.0, 1.0, LUT_SIZE)
        if smart:
            curve += self.SMART_WEIGHT * (self._equalised(index) - curve)
        else:
            self._cdf = None
        curve = self._s_curve(curve, contrast)
        return palette.packed[np.clip(curve * (LUT_SIZE - 1) + 0.5, 0, LUT_SIZE - 1).astype(np.intp)]

    def _equalised(self, index: np.ndarray) -> np.ndarray:
        """Sınırlı histogram eşitleme: sahnede çok bulunan sıcaklıklara daha çok renk ayırır."""
        bins = np.clip(index, 0, LUT_SIZE - 1).astype(np.intp).ravel()
        hist = np.bincount(bins, minlength=LUT_SIZE).astype(np.float64)
        hist = np.minimum(hist, 3.0 * bins.size / LUT_SIZE)
        k = np.hanning(33)
        cdf = np.cumsum(np.convolve(hist, k / k.sum(), "same"))
        cdf = (cdf - cdf[0]) / max(cdf[-1] - cdf[0], 1e-9)
        self._cdf = cdf if self._cdf is None else self._cdf + (cdf - self._cdf) * 0.15
        return self._cdf

    @staticmethod
    def _s_curve(x: np.ndarray, gain: float) -> np.ndarray:
        """gain > 1: uçları kesmeyen S-eğrisi, gain < 1: yumuşatma."""
        if abs(gain - 1.0) < 0.02:
            return x
        if gain < 1.0:
            return 0.5 + (x - 0.5) * gain
        k = (3.4 * (gain - 1.0)) ** 0.5
        return 0.5 + 0.5 * np.tanh(k * (2.0 * x - 1.0)) / np.tanh(k)


Stops = Tuple[List[float], List[float]]        # artan sıcaklıklar ve karşılık gelen renk konumları (0..1)


def temps_to_index(temps: np.ndarray, stops: Stops) -> np.ndarray:
    """°C -> renk tablosu konumu (kayan noktalı)."""
    where, colour = stops
    if len(where) == 2:
        return ((temps - where[0]) * ((LUT_SIZE - 1) / max(where[1] - where[0], 1e-3))).astype(np.float32)
    return (np.interp(temps, where, colour) * (LUT_SIZE - 1)).astype(np.float32)


def render_index(index: np.ndarray, h: int, w: int, lut: np.ndarray) -> np.ndarray:
    """
    Sıcaklık düzleminde büyütür (Catmull-Rom), rengi EN SON uygular -> (h, w) 0xffRRGGBB.

    Önce renklendirip sonra büyütmek kenarlarda sahnede olmayan ara renkler ve
    bulanıklık üretir. Küçük satır blokları işlemci önbelleğinde kalsın diye kullanılır.
    """
    wide = np.ascontiguousarray(_resize_rows(index.T.copy(), w, True).T)
    taps = _resize_taps(h, index.shape[0], True)
    out = np.empty((h, w), np.uint32)
    top = len(lut) - 1
    for y in range(0, h, 24):
        block = None
        for i, k in taps:
            part = wide[i[y:y + 24]]
            part *= k[y:y + 24]
            block = part if block is None else np.add(block, part, out=block)
        np.clip(block, 0, top, out=block)
        out[y:y + 24] = lut[block.astype(np.intp)]
    return out


def to_qimage(pixels: np.ndarray) -> QImage:
    """0xffRRGGBB dizisi -> QImage (kopyalar; dizi serbest kalabilir)."""
    h, w = pixels.shape
    return QImage(pixels.data, w, h, 4 * w, QImage.Format_RGB32).copy()


# ----------------------------------------------------------------------------
# süper fotoğraf: çok kareden tek net kare
# ----------------------------------------------------------------------------
# Elde tutulan kamera kareden kareye piksel altı kadar kayar; her kare sahneyi biraz farklı
# noktalardan örnekler. Kareler hizalanıp ince bir ızgaraya dağıtılınca sensörün tek karede
# göremediği ayrıntı ölçülmüş olur (uydurulmaz), gürültü ve sabit piksel deseni de ortalanır.

SUPER_FRAMES = 50                       # ~2 sn
SUPER_GRID = 3                          # ince ızgara: sensörün 3 katı


def _sample(a: np.ndarray, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """İki doğrultulu doğrusal örnekleme (kenarda sabitlenir)."""
    h, w = a.shape
    x = np.clip(x, 0.0, w - 1.001)
    y = np.clip(y, 0.0, h - 1.001)
    i, j = y.astype(np.intp), x.astype(np.intp)
    fy, fx = (y - i).astype(np.float32), (x - j).astype(np.float32)
    flat = a.ravel()
    k = i * w + j
    top = flat[k] * (1 - fx) + flat[k + 1] * fx
    low = flat[k + w] * (1 - fx) + flat[k + w + 1] * fx
    return top * (1 - fy) + low * fy


class _Motion:
    """Kareyi başvuru karesine oturtan benzerlik dönüşümü: kayma, dönme, ölçek."""

    def __init__(self, ref: np.ndarray) -> None:
        self.h, self.w = ref.shape
        gy, gx = np.mgrid[10:self.h - 10:2, 10:self.w - 10:2].astype(np.float32)
        self.x, self.y = gx, gy
        self.u, self.v = gx - self.w / 2, gy - self.h / 2
        self.levels = []
        for passes in (4, 1):                            # önce kaba, sonra ince yapı
            r = self._prepare(ref, passes)
            dx = (np.roll(r, -1, 1) - np.roll(r, 1, 1)) * 0.5
            dy = (np.roll(r, -1, 0) - np.roll(r, 1, 0)) * 0.5
            pick = (slice(10, self.h - 10, 2), slice(10, self.w - 10, 2))
            ix, iy = dx[pick], dy[pick]
            jac = np.stack([ix, iy, iy * self.u - ix * self.v, ix * self.u + iy * self.v], -1)
            self.levels.append((passes, r[pick], jac))

    @staticmethod
    def _prepare(a: np.ndarray, passes: int) -> np.ndarray:
        fine = a
        for _ in range(passes):
            fine = smooth3(fine)
        wide = smooth3(smooth3(smooth3(fine, 2), 4), 4)
        d = fine - wide
        scale = float(np.sqrt(np.mean(d * d))) + 1e-6
        return np.clip(d / scale, -4.0, 4.0)             # parlaklık ayarı değişse de aynı kalır

    def warp(self, p: np.ndarray, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Başvuru koordinatı -> kare koordinatı."""
        u, v = x - self.w / 2, y - self.h / 2
        return x + p[0] - p[2] * v + p[3] * u, y + p[1] + p[2] * u + p[3] * v

    def inverse(self, p: np.ndarray, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        u, v = x - self.w / 2 - p[0], y - self.h / 2 - p[1]
        a, b = 1.0 + p[3], p[2]
        n = a * a + b * b
        return (a * u + b * v) / n + self.w / 2, (a * v - b * u) / n + self.h / 2

    def fit(self, frame: np.ndarray, start: np.ndarray) -> tuple[np.ndarray, float]:
        """(dönüşüm, kalan fark). Ağırlıklı Gauss-Newton; başka yöne hareket eden cisimler sayılmaz."""
        p, left = start.astype(np.float64).copy(), 9.0
        for passes, ref, jac in self.levels:
            cur = self._prepare(frame, passes)
            for _ in range(12):
                x, y = self.warp(p, self.x, self.y)
                diff = _sample(cur, x, y) - ref
                spread = 1.5 * float(np.median(np.abs(diff))) + 0.02
                wj = jac / (1.0 + (diff / (2.0 * spread)) ** 2)[..., None]
                a = np.tensordot(wj, jac, ([0, 1], [0, 1])).astype(np.float64)
                b = np.tensordot(wj, diff, ([0, 1], [0, 1])).astype(np.float64)
                step = np.linalg.solve(a + np.eye(4) * 1e-6 * np.trace(a), b)
                p -= step
                if abs(step[:2]).max() + abs(step[2:]).max() * 100 < 0.004:
                    break
            left = float(np.median(np.abs(diff)))
        return p, left


def _spread(shape: tuple[int, int], x: np.ndarray, y: np.ndarray, values: Sequence[np.ndarray],
            weight: np.ndarray) -> tuple[np.ndarray, list[np.ndarray]]:
    """Dağınık örnekleri ızgaranın dört komşu noktasına paylaştırır -> (ağırlık, ağırlıklı toplamlar)."""
    h, w = shape
    keep = (x >= 0) & (y >= 0) & (x < w - 1) & (y < h - 1)
    x, y, weight = x[keep], y[keep], weight[keep]
    i, j = y.astype(np.intp), x.astype(np.intp)
    fy, fx = y - i, x - j
    total = np.zeros(h * w)
    sums = [np.zeros(h * w) for _ in values]
    vals = [v[keep] for v in values]
    for di, dj, share in ((0, 0, (1 - fy) * (1 - fx)), (0, 1, (1 - fy) * fx), (1, 0, fy * (1 - fx)), (1, 1, fy * fx)):
        k, s = (i + di) * w + j + dj, share * weight
        total += np.bincount(k, s, h * w)
        for acc, v in zip(sums, vals):
            acc += np.bincount(k, s * v, h * w)
    return total.reshape(h, w), [a.reshape(h, w) for a in sums]


def _middle(a: np.ndarray) -> np.ndarray:
    return smooth3(smooth3(a))


def _wide(a: np.ndarray) -> np.ndarray:
    return smooth3(smooth3(smooth3(a), 2))


def _filter(a: np.ndarray, response) -> np.ndarray:
    """Frekans düzleminde süzgeç; kenarlar yansıtılır. response(f²) -> çarpan, f: çevrim/ızgara adımı."""
    m = 24
    p = np.pad(a, m, mode="reflect")
    fy = np.fft.fftfreq(p.shape[0])[:, None]
    fx = np.fft.rfftfreq(p.shape[1])[None, :]
    out = np.fft.irfft2(np.fft.rfft2(p) * response(fy * fy + fx * fx), s=p.shape)
    return out[m:-m, m:-m]


def _deblur(seen: np.ndarray, sigma2: float, smoothness: float, rounds: int = 24) -> np.ndarray:
    """
    "Bulanıklaşınca gördüğümüzü veren" en sade görüntüyü arar (toplam değişim öncüllü).
    Doğrudan ters süzgeç kenarlarda halkalanma ve kumlanma üretir; bu yöntem düz yeri düz,
    kenarı tek kenar bırakır.
    """
    m = 24
    y = np.pad(seen, m, mode="reflect").astype(np.float32)
    fy = np.fft.fftfreq(y.shape[0])[:, None]
    fx = np.fft.rfftfreq(y.shape[1])[None, :]
    otf = np.exp(-2.0 * np.pi ** 2 * sigma2 * (fy * fy + fx * fx)).astype(np.float32)
    blurred = np.fft.rfft2(y) * otf                        # H'y ; H bakışımlı
    x, ahead, speed = y, y, 1.0
    for _ in range(rounds):
        grad = np.fft.irfft2(np.fft.rfft2(ahead) * otf * otf - blurred, s=y.shape).astype(np.float32)
        for axis_shift in ((0, 1), (1, 0), (1, 1), (1, -1)):
            back = (-axis_shift[0], -axis_shift[1])
            d = ahead - np.roll(ahead, axis_shift, (0, 1))
            d = d / np.sqrt(d * d + 0.09)
            grad += smoothness * (d - np.roll(d, back, (0, 1)))
        new = ahead - 0.8 * grad
        faster = (1.0 + (1.0 + 4.0 * speed * speed) ** 0.5) / 2.0
        ahead = new + ((speed - 1.0) / faster) * (new - x)
        x, speed = new, faster
    return x[m:-m, m:-m]


@dataclass
class SuperResult:
    counts: np.ndarray          # (192*3, 256*3) sıcaklık sayımı
    used: int                   # birleştirilen kare
    motion: float               # kareler arası kaymanın yayılımı (piksel)
    gain: float                 # görüntünün ince ızgarada gerçekten örneklenen payı (0..1)


def super_resolve(frames: Sequence[tuple[np.ndarray, np.ndarray]], nuc: np.ndarray | None,
                  blur: float = 0.45, smoothness: float = 0.02) -> SuperResult:
    """
    frames: [(ham sıcaklık, 8-bit görüntü)]. blur: 8-bit görüntünün kalan bulanıklığı (piksel, sigma).
    """
    g = SUPER_GRID
    temps = [repair_pixels(r.astype(np.float32) - (0.0 if nuc is None else nuc)) for r, _ in frames]
    images = [i.astype(np.float32) for _, i in frames]
    h, w = temps[0].shape

    # 1) ortadaki kareye hizala
    mid = len(frames) // 2
    motion = _Motion(images[mid])
    shifts: dict[int, tuple[np.ndarray, float]] = {mid: (np.zeros(4), 0.0)}
    for order in (range(mid + 1, len(frames)), range(mid - 1, -1, -1)):
        p = np.zeros(4)
        for k in order:
            p, left = motion.fit(images[k], p)
            shifts[k] = (p, left)
    lefts = np.array([shifts[k][1] for k in range(len(frames))])
    limit = 2.0 * float(np.median(lefts)) + 0.05
    good = [k for k in range(len(frames)) if lefts[k] <= limit and np.abs(shifts[k][0][:2]).max() < 24]

    # 2) kameranın kareden kareye değişen parlaklık ayarını ve sıcaklık kaymasını eşitle
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ref_i, ref_t = smooth3(images[mid]), smooth3(temps[mid])
    where = {}
    for k in good:
        x, y = motion.inverse(shifts[k][0], xx, yy)
        where[k] = (x, y)
        inside = ((x > 2) & (y > 2) & (x < w - 3) & (y < h - 3))[::2, ::2]
        a = _sample(ref_i, x[::2, ::2], y[::2, ::2])[inside]
        b = smooth3(images[k])[::2, ::2][inside]
        gain = float(((a - a.mean()) * (b - b.mean())).mean() / max(float(b.var()), 1e-3))
        gain = gain if 0.5 < gain < 2.0 else 1.0
        images[k] = (images[k] - float(np.median(b))) * gain + float(np.median(a))
        ta = _sample(ref_t, x[::2, ::2], y[::2, ::2])[inside]
        temps[k] = temps[k] + float(np.median(ta - smooth3(temps[k])[::2, ::2][inside]))

    # 3) ince ızgarada kareleri açıklayan görüntüyü kur. Her turda karelerle tahmin arasındaki FARK
    #    dağıtılır; önce geniş, sonra dar çekirdekle. Dar çekirdek yalnızca komşu hücreleri de
    #    örneklenmiş yerde kullanılır: kamera az oynadıysa boş hücreye ayrıntı uydurulmaz.
    shape = (h * g, w * g)
    xy = np.array([shifts[k][0][:2] for k in good])
    moved = float(np.sqrt(xy.var(0).sum()))
    grids = [resize(smooth3(a), *shape, cubic=True) for a in (images[mid], temps[mid])]
    pattern = [np.zeros((h, w), np.float32), np.zeros((h, w), np.float32)]
    dense = 0.2 * len(good) / (g * g)                     # bir hücre için yeterli örnek
    trust = np.zeros(shape, np.float32)
    for turn, spread in enumerate((_wide, _wide, _middle, smooth3, smooth3)):
        total, sums = np.zeros(shape), [np.zeros(shape), np.zeros(shape)]
        resid = [np.zeros((h, w)), np.zeros((h, w))]
        count = np.full((h, w), 1e-6)
        for k in good:
            x, y = where[k]
            gx, gy = (x + 0.5) * g - 0.5, (y + 0.5) * g - 0.5
            err = [v[k] - q - _sample(e, gx, gy) for v, q, e in zip((images, temps), pattern, grids)]
            scale = 1.48 * float(np.median(np.abs(err[1]))) + 1.0       # başka yöne giden cisim karışmasın
            weight = 1.0 / (1.0 + (smooth3(err[1]) / (2.5 * scale)) ** 2) ** 2
            if turn > 1:
                # Karenin geneldeki parlaklık sapması çıkarılır. Izgaranın her hücresi başka
                # karelerden dolduğu için bu sapma, yüzeyde kafes gibi bir doku bırakırdı.
                near = box_mean(weight, 5) + 1e-3
                err = [e - box_mean(e * weight, 5) / near for e in err]
            for r, e in zip(resid, err):
                r += e * weight
            count += weight
            part, ps = _spread(shape, gx, gy, err, weight)
            total += part
            for s_, q in zip(sums, ps):
                s_ += q
        mass = spread(total.astype(np.float32))
        if spread is smooth3:
            # Bir hücre ancak kendisi ve sekiz komşusu gerçekten örneklenmişse güvenilir.
            trust = smooth3(smooth3(np.clip(local_min_max(total.astype(np.float32))[0] / dense, 0.0, 1.0)))
        for n, s_ in enumerate(sums):
            step = spread(s_.astype(np.float32)) / (mass + 0.05 * dense)
            grids[n] = grids[n] + (step * trust if spread is smooth3 else step)
        if turn >= 1 and moved > 0.7:                     # desen ancak sahne üstünde gezinirse ayrılabilir
            for n in (0, 1):
                e = (resid[n] / count).astype(np.float32)
                pattern[n] = pattern[n] + (e - smooth3(smooth3(e), 2))
    image, temp = grids

    # 4) kalan bulanıklığı geri al. Yeterince örneklenmeyen yerde yalnızca hafifçe: orada sensörün
    #    çözünürlüğünden ince bilgi yoktur, zorlamak kenarları basamak basamak gösterir.
    pixel = (g * g) / 12.0
    crisp = _deblur(image, (blur * g) ** 2 + pixel, smoothness)
    if float(trust.mean()) < 0.98:
        calm = _middle(_middle(image))                    # sensör ızgarasının kendi izini siler
        mild = _deblur(calm, 2.0 + 0.4 * ((blur * g) ** 2 + pixel), 3.0 * smoothness)
        crisp = mild + trust * (crisp - mild)

    # 5) 8-bit ayrıntıyı sıcaklık ölçeğine taşı (canlı görüntüdeki birleştirmenin ince ızgara hâli)
    low = lambda a: _filter(a, lambda f2: np.exp(-2 * (np.pi * 1.7 * g) ** 2 * f2)).astype(np.float32)
    small_i = image.reshape(h, g, w, g).mean((1, 3))
    small_t = temp.reshape(h, g, w, g).mean((1, 3))
    level = float(small_t.mean())
    t0 = small_t - level
    mi, mt = box_mean(small_i, 8), box_mean(t0, 8)
    var = np.maximum(box_mean(small_i * small_i, 8) - mi * mi, 0.0)
    cov = box_mean(small_i * t0, 8) - mi * mt
    d = small_i - small_i.mean()
    k = max(float((d * t0).mean()) / max(float((d * d).mean()), 0.5), 0.0)
    ratio = resize(np.clip((cov + k * 4.0) / (var + 4.0), 0.4 * k, 2.5 * k), *shape)
    out = low(temp) + ratio * (crisp - low(image))

    # 6) kenarlara eklenen çerçeveyi kırp: ince çizgiler dışında gerçek sıcaklık aralığı aşılmaz.
    #    Sınırlar ince ızgarada bulunur; kaba sınırlar kenarda basamak bırakırdı.
    lo = hi = temp
    for _ in range(2 * g):
        lo, hi = local_min_max(lo)[0], local_min_max(hi)[1]
    lo, hi = smooth3(smooth3(lo), 2), smooth3(smooth3(hi), 2)
    ridge = np.abs(temp - low(temp)) / (hi - lo + 1.0)
    over = (hi - lo + 0.1 * COUNTS_PER_K) * (0.03 + 0.5 * np.clip((ridge - 0.18) / 0.15, 0.0, 1.0))
    out = np.clip(out, lo - over, hi + over)
    return SuperResult(out.astype(np.float32), len(good), moved, float(trust.mean()))


# ----------------------------------------------------------------------------
# widgets
# ----------------------------------------------------------------------------

C_BG = "#0d0e11"           # görüntü çevresi
C_PANEL = "#17191e"        # panel zemini
C_FIELD = "#22252c"        # kutu / düğme
C_LINE = "#31353e"         # ince çizgi, çerçeve
C_TEXT = "#e9eaee"
C_MUTED = "#969ba7"
C_ACCENT = "#ff9436"       # simgedeki Iron paletinden
C_HOT = "#ff6a57"
C_COLD = "#62b5ff"

APP_QSS = f"""
    QWidget {{ background:{C_PANEL}; color:{C_TEXT}; font-size:12px; }}
    QLabel {{ background:transparent; }}
    QToolTip {{ background:{C_FIELD}; color:{C_TEXT}; border:1px solid {C_LINE}; padding:4px 6px; }}

    QComboBox, QDoubleSpinBox, QListWidget {{
        background:{C_FIELD}; border:1px solid {C_LINE}; border-radius:6px;
        padding:3px 8px; min-height:20px;
        selection-background-color:{C_ACCENT}; selection-color:#1a1206;
    }}
    QComboBox:hover, QDoubleSpinBox:hover {{ border-color:#4a505d; }}
    QComboBox:focus, QDoubleSpinBox:focus {{ border-color:{C_ACCENT}; }}
    QComboBox::drop-down {{ border:0; width:24px; }}
    QComboBox::down-arrow {{ image:none; }}
    QComboBox QAbstractItemView {{
        background:{C_FIELD}; border:1px solid {C_LINE}; outline:0; padding:3px;
        selection-background-color:#3a3f4a; selection-color:{C_TEXT};
    }}

    QPushButton {{
        background:{C_FIELD}; border:1px solid {C_LINE}; border-radius:6px;
        padding:5px 10px; min-height:20px;
    }}
    QPushButton:hover {{ background:#2b2f38; border-color:#4a505d; }}
    QPushButton:pressed {{ background:#1b1e24; }}
    QPushButton:focus {{ border-color:{C_ACCENT}; }}
    QPushButton:checked {{ background:#4a3319; border-color:{C_ACCENT}; color:#ffd2a6; }}
    QPushButton:disabled {{ color:#5c616c; background:#1b1d22; border-color:#262a31; }}
    QPushButton#primary {{ background:{C_ACCENT}; border-color:{C_ACCENT}; color:#1a1206; font-weight:600; }}
    QPushButton#primary:hover {{ background:#ffa85c; border-color:#ffa85c; }}
    QPushButton#recording {{ background:#a12a20; border-color:#d3503f; color:#ffffff; font-weight:600; }}
    QPushButton#recording:hover {{ background:#b8342a; }}
    QPushButton#step {{ font-size:16px; font-weight:700; padding:0; }}

    QSlider {{ background:transparent; min-height:18px; }}
    QSlider::groove:horizontal {{ height:4px; background:{C_LINE}; border-radius:2px; }}
    QSlider::sub-page:horizontal {{ background:{C_ACCENT}; border-radius:2px; }}
    QSlider::handle:horizontal {{
        background:#f4f4f6; width:14px; height:14px; margin:-5px 0; border-radius:7px;
    }}

    QScrollArea {{ border:0; }}
    QScrollBar:vertical {{ background:transparent; width:8px; margin:0; }}
    QScrollBar::handle:vertical {{ background:#3a3f4a; border-radius:4px; min-height:32px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height:0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background:transparent; }}

    #stage {{ background:{C_BG}; }}
    #footer {{ background:#121419; }}
    #section {{ color:{C_MUTED}; font-size:11px; font-weight:600; }}
    #muted, #status {{ color:{C_MUTED}; font-size:11px; }}
"""


class PanelCombo(QComboBox):
    """Açılır liste; ok işareti temaya uygun çizilir, tekerlek seçimi kazara değiştirmez."""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(C_MUTED), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 14, self.height() / 2
        p.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()


class Switch(QCheckBox):
    """Açık/kapalı durumu bir bakışta okunan anahtar."""

    TRACK_W, TRACK_H = 30, 16

    def __init__(self, text: str, tip: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        if tip:
            self.setToolTip(tip)

    def sizeHint(self) -> QSize:
        return QSize(self.TRACK_W + 8 + self.fontMetrics().horizontalAdvance(self.text()) + 2,
                     max(22, self.fontMetrics().height() + 4))

    minimumSizeHint = sizeHint

    def hitButton(self, pos) -> bool:  # noqa: N802
        return self.rect().contains(pos)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        on = self.isChecked()
        y = (self.height() - self.TRACK_H) / 2
        track = QRectF(0.5, y + 0.5, self.TRACK_W - 1, self.TRACK_H - 1)
        p.setPen(QPen(QColor(C_ACCENT if on or self.hasFocus() else "#4a505d"), 1))
        p.setBrush(QColor(C_ACCENT if on else C_FIELD))
        p.drawRoundedRect(track, self.TRACK_H / 2, self.TRACK_H / 2)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#1a1206" if on else C_MUTED))
        cx = track.right() - 7.5 if on else track.left() + 7.5
        p.drawEllipse(QPointF(cx, track.center().y()), 4.5, 4.5)
        p.setPen(QColor(C_TEXT if self.isEnabled() else "#5c616c"))
        p.drawText(self.rect().adjusted(self.TRACK_W + 8, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, self.text())


class TempSpin(QDoubleSpinBox):
    """°C kutusu: ondalık ayırıcı olarak hem virgül hem nokta kabul eder."""

    def __init__(self, value: float, lo: float, hi: float, tip: str = "", parent=None) -> None:
        super().__init__(parent)
        self.apply_language()
        self.setRange(lo, hi)
        self.setDecimals(1)
        self.setSingleStep(0.5)
        self.setValue(value)
        self.setSuffix(" °C")
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.setAlignment(Qt.AlignCenter)
        self.setKeyboardTracking(False)           # "35" yazarken ara değer "3" uygulanmasın
        self.setToolTip(tip)
        self.lineEdit().returnPressed.connect(self.clearFocus)
        self._lang_ready = True

    # Bazı Qt sürümleri (ör. 6.12.0) biçimlendirilmiş, düğmesiz kutuda yazı alanını
    # 1 piksele sıkıştırıyor ve sayı görünmüyor; alan burada açıkça yerleştirilir.
    def _place_text(self) -> None:
        self.lineEdit().setGeometry(self.rect().adjusted(8, 2, -8, -2))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_text()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._place_text()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        self._place_text()

    def apply_language(self) -> None:
        self.setLocale(QLocale(QLocale.Turkish, QLocale.Turkey) if LANGUAGE == "tr"
                       else QLocale(QLocale.English, QLocale.UnitedStates))
        if getattr(self, "_lang_ready", False):
            # Qt locale değişince görünen metni kendiliğinden yeniden biçimlendirmez.
            self.lineEdit().setText(self.textFromValue(self.value()))

    def _normalize(self, text: str) -> str:
        sep = "," if LANGUAGE == "tr" else "."
        return text.replace(",", sep).replace(".", sep)

    def validate(self, text: str, pos: int):
        return super().validate(self._normalize(text), pos)

    def valueFromText(self, text: str) -> float:  # noqa: N802
        return super().valueFromText(self._normalize(text))

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()                             # panel kaydırılırken değer değişmesin


class PanelSlider(QSlider):
    def __init__(self) -> None:
        super().__init__(Qt.Horizontal)
        self.setFocusPolicy(Qt.TabFocus)

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()                             # panel kaydırılırken değer değişmesin


class PanelHandle(QWidget):
    """strip=True: görüntü ile panel arasında ince şerit (görüntüyü örtmez).
    strip=False: temiz modda kenara yaklaşınca çıkan küçük sekme."""

    clicked = Signal()
    hoverChanged = Signal(bool)

    def __init__(self, parent=None, strip: bool = False) -> None:
        super().__init__(parent)
        self._strip = strip
        if strip:
            self.setFixedWidth(14)
            self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        else:
            self.setFixedSize(18, 64)
            self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self._arrow_left = True
        self._hover = False
        self.setAttribute(Qt.WA_Hover, True)

    def set_arrow_left(self, left: bool) -> None:
        self._arrow_left = left
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.hoverChanged.emit(True)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.hoverChanged.emit(False)
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.clicked.emit()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        if self._strip:
            painter.fillRect(self.rect(), QColor(C_FIELD if self._hover else C_PANEL))
            painter.setPen(QPen(QColor(C_LINE), 1))
            painter.drawLine(0, 0, 0, self.height())
        else:
            bg = QColor(C_FIELD if self._hover else C_PANEL)
            bg.setAlpha(235 if self._hover else 200)
            painter.setBrush(bg)
            painter.setPen(QPen(QColor(C_ACCENT if self._hover else "#4a505d"), 1))
            painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

        painter.setPen(QPen(QColor(C_TEXT if self._hover else C_MUTED), 2))
        cx, cy = self.width() // 2, self.height() // 2
        d = 5
        if self._arrow_left:
            pts = [QPoint(cx + d // 2, cy - d), QPoint(cx - d // 2, cy), QPoint(cx + d // 2, cy + d)]
        else:
            pts = [QPoint(cx - d // 2, cy - d), QPoint(cx + d // 2, cy), QPoint(cx - d // 2, cy + d)]
        painter.drawPolyline(pts)


Mark = Tuple[int, int, float]           # x, y (kaynak piksel), °C


class ThermalView(QWidget):
    """Termal görüntü + üzerindeki renk çubuğu, imleç ve maks/min işaretleri."""

    spotMoved = Signal(float, float)
    spotLeft = Signal()
    edgeHover = Signal()
    doubleClicked = Signal()
    sourceSizeChanged = Signal()
    wheelZoom = Signal(int)

    MAX_RENDER = 1280          # uzun kenar; ötesini ekran kartı/Qt büyütür

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.ClickFocus)
        self._image: QImage | None = None
        self._src_size: tuple[int, int] = (SENSOR_W, SENSOR_H)
        self._spot: tuple[float, float] | None = None
        self._spot_text = ""
        self._mode_text = ""
        self._bar: QImage | None = None
        self._stops: Stops = ([15.0, 40.0], [0.0, 1.0])
        self._marks: tuple[Mark, Mark] | None = None
        self._target = False
        self._clean = False
        self._rec_text = ""
        self._rec_blink = True
        self._banner = ""
        self._idle = (
            tr("Kamera bekleniyor", "Waiting for camera"),
            tr("Kamerayı takın, listeden seçin ve Başlat'a basın.",
               "Connect the camera, select it from the list, and press Start."),
        )

    # -- veri ------------------------------------------------------------
    def set_rec_text(self, text: str, blink_on: bool = True) -> None:
        if text != self._rec_text or blink_on != self._rec_blink:
            self._rec_text, self._rec_blink = text, blink_on
            self.update()

    def set_banner(self, text: str) -> None:
        """Üst ortada kısa bilgi (süper fotoğraf ilerlemesi)."""
        if text != self._banner:
            self._banner = text
            self.update()

    def set_scale(self, lut: np.ndarray, stops: Stops) -> None:
        """Renk çubuğu: görüntüde kullanılan tablonun kendisi (sıcak üstte)."""
        self._bar = to_qimage(np.ascontiguousarray(lut[::-4]).reshape(-1, 1))
        self._stops = stops

    def set_marks(self, marks: tuple[Mark, Mark] | None) -> None:
        self._marks = marks

    def set_target(self, on: bool) -> None:
        """Kalibrasyon sırasında ölçülen orta bölgeyi çerçeveler."""
        self._target = on
        self.update()

    def set_idle(self, title: str, hint: str) -> None:
        """Görüntü yokken ortada yazan metin."""
        self._idle = (title, hint)
        self.update()

    def set_clean(self, clean: bool) -> None:
        """Temiz mod: boşluksuz, yazısız, küçülebilir görüntü."""
        self._clean = clean
        self.setMinimumSize(*((160, 120) if clean else (320, 240)))
        self.update()

    def source_size(self) -> tuple[int, int]:
        return self._src_size

    def render_size(self, src_w: int, src_h: int) -> tuple[int, int]:
        """Görüntünün ekranda kaplayacağı gerçek piksel boyutu: ikinci bir ölçekleme
        (ve onun bulanıklığı) olmasın."""
        rect = self._fit_rect(src_w, src_h)
        dpr = self.devicePixelRatioF()
        w, h = rect.width() * dpr, rect.height() * dpr
        k = min(1.0, self.MAX_RENDER / max(w, h, 1.0))
        return max(src_w, round(w * k)), max(src_h, round(h * k))

    def set_frame(self, pixels: np.ndarray, src_w: int, src_h: int, spot_text: str, mode_text: str) -> None:
        self._image = to_qimage(pixels)
        changed = (src_w, src_h) != self._src_size
        self._src_size = (src_w, src_h)
        self._spot_text = spot_text
        self._mode_text = mode_text
        self.update()
        if changed:
            self.sourceSizeChanged.emit()

    def clear(self) -> None:
        self._image = None
        self._marks = None
        self._spot = None
        self._banner = ""
        self.update()

    # -- fare ------------------------------------------------------------
    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.doubleClicked.emit()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._clean:
            self.wheelZoom.emit(event.angleDelta().y())
            event.accept()
        else:
            event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._clean and event.position().x() > self.width() - 56:
            self.edgeHover.emit()
        if self._image is None:
            return
        rect = self._image_rect()
        pos = event.position().toPoint()
        if not rect.contains(pos):
            self._drop_spot()
            return
        x = (pos.x() - rect.x()) * self._src_size[0] / max(rect.width(), 1)
        y = (pos.y() - rect.y()) * self._src_size[1] / max(rect.height(), 1)
        self._spot = (x, y)
        self.spotMoved.emit(x, y)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._drop_spot()

    def _drop_spot(self) -> None:
        if self._spot is not None:
            self._spot = None
            self.spotLeft.emit()
            self.update()

    # -- çizim -----------------------------------------------------------
    def _fit_rect(self, iw: int, ih: int) -> QRect:
        pad = 0 if self._clean else 12
        scale = max(0.05, min((self.width() - 2 * pad) / iw, (self.height() - 2 * pad) / ih))
        w, h = round(iw * scale), round(ih * scale)
        return QRect((self.width() - w) // 2, (self.height() - h) // 2, w, h)

    def _image_rect(self) -> QRect:
        return QRect() if self._image is None else self._fit_rect(*self._src_size)

    def _to_widget(self, rect: QRect, x: float, y: float) -> tuple[float, float]:
        sx = rect.width() / max(self._src_size[0], 1)
        sy = rect.height() / max(self._src_size[1], 1)
        return rect.x() + x * sx, rect.y() + y * sy

    @staticmethod
    def _outlined(painter: QPainter, color: QColor, width: float, draw) -> None:
        """Açık ve koyu zeminde aynı ölçüde okunan çizgi: altta koyu, üstte renkli."""
        painter.setBrush(Qt.NoBrush)
        for pen in (QPen(QColor(0, 0, 0, 150), width + 2.0), QPen(color, width)):
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            draw()

    @staticmethod
    def _pill(painter: QPainter, box: QRectF, text: str, color: QColor, align=Qt.AlignCenter) -> None:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(10, 11, 14, 185))
        painter.drawRoundedRect(box, 5, 5)
        painter.setPen(color)
        painter.drawText(box.adjusted(7, 0, -7, 0), align | Qt.AlignVCenter, text)

    def _label_near(self, painter: QPainter, rect: QRect, cx: float, cy: float, text: str, color: QColor) -> None:
        """Noktanın yanına etiket; kenara gelince öbür yana geçer, görüntüden taşmaz."""
        m = painter.fontMetrics()
        w, h = m.horizontalAdvance(text) + 14, m.height() + 5
        right = rect.right() - (70 if self._bar is not None and rect.width() > 300 else 4)   # renk çubuğunun yeri
        x = cx + 14 if cx + 14 + w <= right else cx - 14 - w
        y = cy + 12 if cy + 12 + h <= rect.bottom() - 4 else cy - 12 - h
        x = min(max(x, rect.left() + 4), right - w)
        y = min(max(y, rect.top() + 4), rect.bottom() - 4 - h)
        self._pill(painter, QRectF(x, y, w, h), text, color)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(C_BG))
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if self._image is None:
            self._paint_idle(painter)
            return
        rect = self._image_rect()
        painter.drawImage(rect, self._image)
        self._paint_marks(painter, rect)
        self._paint_bar(painter, rect)
        self._paint_spot(painter, rect)

        if self._mode_text and not self._clean:
            painter.setFont(QFont(UI_FONT, 8))
            m = painter.fontMetrics()
            w, h = m.horizontalAdvance(self._mode_text) + 14, m.height() + 6
            self._pill(painter, QRectF(rect.x() + 10, rect.bottom() - h - 9, w, h), self._mode_text,
                       QColor(214, 216, 222))
        if self._banner:
            painter.setFont(QFont(UI_FONT, 11, QFont.DemiBold))
            m = painter.fontMetrics()
            w, h = m.horizontalAdvance(self._banner) + 28, m.height() + 12
            self._pill(painter, QRectF(rect.center().x() - w / 2, rect.y() + 14, w, h), self._banner, QColor(C_ACCENT))
        if self._rec_text:
            painter.setFont(QFont(UI_FONT, 10, QFont.Bold))
            m = painter.fontMetrics()
            w, h = m.horizontalAdvance(self._rec_text) + 36, m.height() + 8
            box = QRectF(rect.x() + 10, rect.y() + 10, w, h)
            self._pill(painter, box, self._rec_text, QColor(255, 255, 255), Qt.AlignRight)
            if self._rec_blink:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(235, 52, 44))
                painter.drawEllipse(QPointF(box.x() + 14, box.center().y()), 5.5, 5.5)

    def _paint_idle(self, painter: QPainter) -> None:
        title, hint = self._idle
        cx, cy = self.width() / 2, self.height() / 2
        grad = QConicalGradient(QPointF(cx, cy - 62), 90)
        for pos, col in ((0.0, "#ffe9a8"), (0.25, "#ff9436"), (0.5, "#c62f5b"), (0.75, "#4a1a7d"), (1.0, "#ffe9a8")):
            grad.setColorAt(pos, QColor(col))
        painter.setPen(QPen(QBrush(grad), 4))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QPointF(cx, cy - 62), 26, 26)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(C_ACCENT))
        painter.drawEllipse(QPointF(cx, cy - 62), 5, 5)
        painter.setPen(QColor(C_TEXT))
        painter.setFont(QFont(UI_FONT, 13, QFont.DemiBold))
        painter.drawText(QRectF(16, cy - 18, self.width() - 32, 28), Qt.AlignHCenter | Qt.AlignTop, title)
        painter.setPen(QColor(C_MUTED))
        painter.setFont(QFont(UI_FONT, 10))
        w = min(460.0, self.width() - 32.0)
        painter.drawText(QRectF(cx - w / 2, cy + 14, w, 120), Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap, hint)

    def _paint_bar(self, painter: QPainter, rect: QRect) -> None:
        if self._bar is None or rect.height() < 110:
            return
        bar = QRectF(rect.right() - 24, rect.y() + 18, 11, rect.height() - 36)
        clip = QPainterPath()
        clip.addRoundedRect(bar, 5, 5)
        painter.save()
        painter.setClipPath(clip)
        painter.drawImage(bar, self._bar)
        painter.restore()
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 170), 1))
        painter.drawPath(clip)

        where, colour = self._stops
        steps = 4 if bar.height() > 260 else 2
        digits = 1 if where[-1] - where[0] < 12 else 0
        painter.setFont(QFont(UI_FONT, 8, QFont.DemiBold))
        m = painter.fontMetrics()
        for i in range(steps + 1):
            text = f"{fmt(float(np.interp(1.0 - i / steps, colour, where)), digits)}°"
            y = bar.top() + bar.height() * i / steps
            w, h = m.horizontalAdvance(text) + 12, m.height() + 2
            box = QRectF(bar.left() - 6 - w, min(max(y - h / 2, bar.top()), bar.bottom() - h), w, h)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(10, 11, 14, 165))
            painter.drawRoundedRect(box, 4, 4)
            painter.setPen(QColor(244, 244, 247))
            painter.drawText(box, Qt.AlignCenter, text)

    def _paint_marks(self, painter: QPainter, rect: QRect) -> None:
        if self._marks is None or self._clean:
            return
        painter.setFont(QFont(UI_FONT, 9, QFont.DemiBold))
        for (x, y, temp), color, name in zip(self._marks, (C_HOT, C_COLD),
                                              (tr("Maks", "Max"), tr("Min", "Min"))):
            cx, cy = self._to_widget(rect, x + 0.5, y + 0.5)
            self._outlined(painter, QColor(color), 2.0,
                           lambda: painter.drawEllipse(QPointF(cx, cy), 6, 6))
            self._label_near(painter, rect, cx, cy, f"{name} {fmt(temp)}°", QColor(color))

    def _paint_spot(self, painter: QPainter, rect: QRect) -> None:
        w, h = self._src_size
        if self._target:                       # kalibrasyon: ortadaki 5x5 piksel
            x0, y0 = self._to_widget(rect, w // 2 - 2, h // 2 - 2)
            x1, y1 = self._to_widget(rect, w // 2 + 3, h // 2 + 3)
            self._outlined(painter, QColor(C_ACCENT), 2.0,
                           lambda: painter.drawRect(QRectF(QPointF(x0, y0), QPointF(x1, y1))))
            return
        if self._spot is None:                 # imleç dışarıdayken okunan yer: merkez
            if not self._clean:
                cx, cy = self._to_widget(rect, w // 2 + 0.5, h // 2 + 0.5)
                self._cross(painter, cx, cy, 3, 8, QColor(255, 255, 255, 190))
            return
        cx, cy = self._to_widget(rect, *self._spot)
        self._cross(painter, cx, cy, 5, 15, QColor(255, 255, 255))
        if self._spot_text:
            painter.setFont(QFont(UI_FONT, 11, QFont.Bold))
            self._label_near(painter, rect, cx, cy, self._spot_text, QColor(255, 255, 255))

    def _cross(self, painter: QPainter, cx: float, cy: float, gap: int, arm: int, color: QColor) -> None:
        def draw() -> None:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                painter.drawLine(QPointF(cx + dx * gap, cy + dy * gap), QPointF(cx + dx * arm, cy + dy * arm))
        self._outlined(painter, color, 1.5, draw)


# ----------------------------------------------------------------------------
# calibration dialog
# ----------------------------------------------------------------------------

class CalibrationDialog(QDialog):
    """Noktalar (ölçülen °C, gerçek °C) olarak saklanır; açılışta otomatik uygulanır."""

    def __init__(self, parent, points, temp_getter):
        super().__init__(parent)
        self.setWindowTitle(tr("Sıcaklık kalibrasyonu", "Temperature calibration"))
        self.resize(460, 520)
        self.temp_getter = temp_getter
        self.points: list[tuple[float, float]] = [(float(m), float(t)) for m, t in points]
        self.result_points: list[tuple[float, float]] | None = None

        self.live = QLabel("—")
        self.live.setFont(QFont(UI_FONT, 13, QFont.Bold))
        self.temp = TempSpin(20.0, -40, 600)
        add = QPushButton(tr("Noktayı ekle", "Add point"))
        add.clicked.connect(self.add_point)
        remove = QPushButton(tr("Seçiliyi sil", "Remove selected"))
        remove.clicked.connect(self.remove_point)
        self.list = QListWidget()
        apply_btn = QPushButton(tr("Kaydet ve uygula", "Save and apply"))
        apply_btn.setObjectName("primary")
        apply_btn.clicked.connect(self.apply)
        clear_btn = QPushButton(tr("Kalibrasyonu sil", "Clear calibration"))
        clear_btn.clicked.connect(self.clear_all)
        close_btn = QPushButton(tr("Kapat", "Close"))
        close_btn.clicked.connect(self.reject)

        hint = QLabel(tr(
            "Kamerayı sıcaklığını güvenilir biçimde bildiğiniz mat bir yüzeye tutun\n"
            "(turuncu çerçevenin içi tamamen o yüzey olsun), gerçek değeri yazıp\n"
            "\"Noktayı ekle\" deyin. Kamerayı 5-10 dk ısındırın. Noktalar kaydedilir ve\n"
            "program açılınca otomatik uygulanır. En az 2 nokta, birbirinden en az 5 °C\n"
            "uzakta olmalı; tek nokta yalnızca ofset düzeltir. Kızılötesi termometre\n"
            "referans olarak yetersizdir (±1-2 °C): mümkünse temas termometresi kullanın.",
            "Point the camera at a matte surface whose temperature you know reliably\n"
            "(the area inside the orange frame must be completely that surface), enter the\n"
            "actual value and click \"Add point\". Let the camera warm up for 5-10 min.\n"
            "Points are saved and applied automatically when the program starts. Use at\n"
            "least 2 points at least 5 °C apart; a single point only applies an offset.\n"
            "Infrared thermometers are poor reference (±1-2 °C): use a contact\n"
            "thermometer if possible.",
        ))
        hint.setWordWrap(True)

        form = QFormLayout()
        form.addRow(tr("Kameranın ölçtüğü:", "Measured by camera:"), self.live)
        form.addRow(tr("Gerçek sıcaklık:", "Actual temperature:"), self.temp)
        form.addRow(add)

        row1 = QHBoxLayout()
        row1.addWidget(remove)
        row1.addWidget(clear_btn)
        row2 = QHBoxLayout()
        row2.addWidget(apply_btn)
        row2.addWidget(close_btn)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(QLabel(tr("Kalibrasyon noktaları:", "Calibration points:")))
        layout.addWidget(self.list)
        layout.addLayout(row1)
        layout.addWidget(hint)
        layout.addLayout(row2)

        self._refresh_list()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_live)
        self.timer.start(250)
        self.update_live()

    def update_live(self) -> None:
        t = self.temp_getter()
        self.live.setText(tr("veri yok", "no data") if t is None else f"{fmt(t, 2)} °C")

    def _refresh_list(self) -> None:
        self.points.sort()
        self.list.clear()
        for m, t in self.points:
            sign = "+" if t >= m else ""
            self.list.addItem(
                tr(f"ölçülen {fmt(m)} °C  →  gerçek {fmt(t)} °C   ({sign}{fmt(t - m, 2)})",
                   f"measured {fmt(m)} °C  →  actual {fmt(t)} °C   ({sign}{fmt(t - m, 2)})"))

    def add_point(self) -> None:
        m = self.temp_getter()
        if m is None:
            QMessageBox.information(self, tr("Kalibrasyon", "Calibration"),
                                    tr("Şu anda veri yok.", "No data right now."))
            return
        self.points.append((float(m), float(self.temp.value())))
        self._refresh_list()

    def remove_point(self) -> None:
        row = self.list.currentRow()
        if 0 <= row < len(self.points):
            del self.points[row]
            self._refresh_list()

    def apply(self) -> None:
        self.result_points = list(self.points)
        self.accept()

    def clear_all(self) -> None:
        self.result_points = []
        self.accept()


# ----------------------------------------------------------------------------
# about
# ----------------------------------------------------------------------------

class SuperDialog(QDialog):
    """Biten süper fotoğrafı gösterir."""

    def __init__(self, parent, image: QImage, path: Path, note: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Süper fotoğraf", "Super photo"))
        self._pixmap = QPixmap.fromImage(image)
        self._view = QLabel()
        self._view.setAlignment(Qt.AlignCenter)
        self._view.setMinimumSize(320, 240)
        text = QLabel(f"{note}\n{path}")
        text.setObjectName("muted")
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        folder = QPushButton(tr("Klasörü aç", "Open folder"))
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))))
        close = QPushButton(tr("Kapat", "Close"))
        close.setObjectName("primary")
        close.setDefault(True)
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addWidget(text, 1)
        row.addWidget(folder)
        row.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self._view, 1)
        layout.addLayout(row)
        room = self.screen().availableGeometry().size() * 0.8
        size = image.size().scaled(room, Qt.KeepAspectRatio).boundedTo(image.size())
        self.resize(size.width() + 24, size.height() + 80)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        dpr = self.devicePixelRatioF()
        pm = self._pixmap.scaled(self._view.size() * dpr, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pm.setDevicePixelRatio(dpr)
        self._view.setPixmap(pm)


class AboutDialog(QDialog):
    """Hakkında penceresi - geliştirici bilgileri ve teknik özet."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("ThermalScope hakkında", "About ThermalScope"))
        self.setWindowIcon(app_icon())
        self.setFixedWidth(520)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header = QHBoxLayout()
        logo = QLabel()
        pm = make_icon_pixmap()
        logo.setPixmap(pm.scaled(76, 76, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo.setFixedSize(78, 78)

        title = QLabel(
            f"<div style='font-size:18px;font-weight:700;color:#ffffff'>ThermalScope "
            f"<span style='font-size:12px;color:#8f8f8f'>v{APP_VERSION}</span></div>"
            "<div style='color:#b9b9b9'>"
            + tr("UNI-T / Guide UVC termal kamera görüntüleyici",
                 "UNI-T / Guide UVC thermal camera viewer")
            + "</div>"
            "<div style='color:#8f8f8f;font-size:11px'>Windows / Linux · Python + PySide6 · "
            + tr("ffmpeg (DirectShow / V4L2) veya libusb", "ffmpeg (DirectShow / V4L2) or libusb")
            + "</div>"
        )
        header.addWidget(logo)
        header.addSpacing(8)
        header.addWidget(title, 1)
        layout.addLayout(header)

        if LANGUAGE == "tr":
            how = (
                "<b>Nasıl çalışıyor?</b><br>"
                "Kamera 256×384 YUY2 akışı gönderir: üst yarı kameranın kendi 8-bit görüntüsü, "
                "alt yarı ise piksel başına 16-bit sıcaklık verisidir (küçük-endian, Kelvin × 64). "
                "Uygulama alt yarıyı çözer, bozuk piksel onarımı ve hareket uyarlamalı gürültü "
                "azaltma uygular; ölçümler yalnızca bu süzülmüş veriden yapılır. Keskinlik, detay ve "
                "büyütme yalnızca görüntüyü etkiler; renk en son, ekran çözünürlüğünde uygulanır.<br><br>"
                "Sıcaklık <b>T(°C) = ham/64 − 273,15</b> ile hesaplanır; fabrika kalibrasyonu "
                "cihazın içinde yapılır. Bilinen bir referansla fark görürseniz <b>Kalibrasyon</b> "
                "penceresinden nokta ekleyin: 4 parçalı doğrusal düzeltme kaydedilir ve her açılışta "
                "otomatik uygulanır."
            )
            disclaimer = ("Bu uygulama bağımsız bir araçtır; UNI-T / Guide Sensmart ile resmî "
                          "bağlantısı yoktur.")
        else:
            how = (
                "<b>How does it work?</b><br>"
                "The camera sends a 256×384 YUY2 stream: the upper half is the camera's own 8-bit "
                "image, and the lower half is 16-bit per-pixel temperature data (little-endian, "
                "Kelvin × 64). The application decodes the lower half, applies defective-pixel "
                "repair and motion-adaptive noise reduction; all measurements come only from this "
                "filtered data. Sharpness, detail and zoom affect only the image; color is applied "
                "last at screen resolution.<br><br>"
                "Temperature is computed as <b>T(°C) = raw/64 − 273.15</b>; factory calibration "
                "is done inside the device. If you see a difference against a known reference, "
                "add points in the <b>Calibration</b> window: a 4-segment linear correction is "
                "saved and applied automatically on every launch."
            )
            disclaimer = ("This application is an independent tool and is not officially "
                          "affiliated with UNI-T / Guide Sensmart.")

        body = QLabel(
            "<table cellspacing='0' cellpadding='3'>"
            f"<tr><td style='color:#9a9a9a'>{tr('Geliştirici', 'Developer')}</td>"
            f"<td><b>{APP_AUTHOR}</b> &nbsp;"
            f"<span style='color:#8f8f8f'>(@efek0349)</span></td></tr>"
            f"<tr><td style='color:#9a9a9a'>GitHub</td>"
            f"<td><a href='{GITHUB_URL}' style='color:#ff9436'>{GITHUB_URL}</a></td></tr>"
            f"<tr><td style='color:#9a9a9a'>Telegram</td>"
            f"<td><a href='{TELEGRAM_URL}' style='color:#ff9436'>{TELEGRAM_URL}</a></td></tr>"
            f"<tr><td style='color:#9a9a9a'>GPG</td><td><code style='color:#c8c8c8'>{GPG_KEY}</code></td></tr>"
            f"<tr><td style='color:#9a9a9a'>{tr('Lisans', 'License')}</td><td>MIT</td></tr>"
            "</table>"
            "<hr style='border:0;border-top:1px solid #3a3a46;margin:10px 0'>"
            f"<div style='color:#b9b9b9'>{how}</div>"
            f"<div style='color:#7f7f7f;font-size:11px;margin-top:8px'>{disclaimer}</div>"
        )
        body.setTextFormat(Qt.RichText)
        body.setOpenExternalLinks(True)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextBrowserInteraction)
        body.setStyleSheet("color:#d6d6d6;font-size:12px;")
        layout.addWidget(body)

        close_btn = QPushButton(tr("Kapat", "Close"))
        close_btn.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_btn)
        layout.addLayout(row)


# ----------------------------------------------------------------------------
# main window
# ----------------------------------------------------------------------------

class MainWindow(QMainWindow):
    captureFailed = Signal(object, str)      # yakalama iş parçacığından arayüze (kuyruklu)
    superReady = Signal(object, str)         # (SuperResult | None, hata)

    RETRIES = 4

    def __init__(self) -> None:
        super().__init__()
        self.setWindowIcon(app_icon())

        self.settings = Settings.load()
        set_language(self.settings.language or detect_language())
        apply_qt_language()
        self._lang_appliers: list = []
        self._idle_spec = None
        self._apply_window_title()
        if self.settings.decode_v < 2:
            # Eski sürüm üst yarıdan yüksek bayt alıyordu (yanlış). O çözümlemeyle yapılmış
            # kalibrasyon noktalarını ve NUC dosyasını at.
            self.settings.cal_points = []
            self.settings.decode_v = 2
            try:
                self._nuc_file().unlink(missing_ok=True)
            except Exception:
                pass
            self.settings.save()
        self.settings.scale = DEFAULT_SCALE
        self.settings.offset = DEFAULT_OFFSET
        self.cal = PiecewiseCalibration.from_settings(self.settings.cal_points)   # açılışta otomatik
        self.palettes = Palette.load_all(PALETTE_DIR)
        self.palette = next((p for p in self.palettes if p.name == self.settings.palette), self.palettes[0])
        self.agc = AutoGain()
        self.pipeline = ImagePipeline()
        self.tone = ToneMapper()
        self.capture: Capture | None = None
        self.ffmpeg = find_ffmpeg(self.settings.ffmpeg)
        self.last_temps: np.ndarray | None = None   # ölçüm (süzülmüş, kalibre) °C
        self.last_base: np.ndarray | None = None    # kalibrasyon öncesi °C
        self._last_index: np.ndarray | None = None  # ekrandaki kare: renk tablosu konumu + tablo
        self._last_lut: np.ndarray | None = None
        self.spot: tuple[float, float] | None = None
        self.nuc: np.ndarray | None = self._load_nuc()
        self._nuc_frames: list[np.ndarray] | None = None   # NUC toplanırken dolar
        self._nuc_deadline = 0.0
        self._super_frames: list[tuple[np.ndarray, np.ndarray]] | None = None   # süper fotoğraf toplanırken dolar
        self._super_busy = False
        self._frame_no = 0
        self._frame_time = 0.0
        self._retries_left = self.RETRIES
        self._marks: tuple[Mark, Mark] | None = None

        # panel gizle/göster durumu
        self._panel_visible = True
        self._saved_window_size: QSize | None = None

        # temiz modda pencereyi görüntü oranına oturtma
        self._fit_anchor = "width"
        self._target_view_w: int | None = None
        self._clean_anchor: QPoint | None = None
        self._recorder: Recorder | None = None
        self._rec_start = 0.0
        self._rec_shape: tuple[int, int] | None = None
        self._notice = ""
        self._notice_until = 0.0
        self._density = -1
        self._density_need: list[int] = []
        self._saved_window_pos: QPoint | None = None
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_to_image)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(lambda: self.hover_tab.hide())
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry_start)
        self.captureFailed.connect(self.on_capture_error, Qt.QueuedConnection)
        self.superReady.connect(self._show_super, Qt.QueuedConnection)

        self._build_ui()
        self._build_shortcuts()
        avail = self.screen().availableGeometry()
        self.resize(min(1220, avail.width() - 40), min(800, avail.height() - 60))

        # Kare gelir gelmez işlensin diye kameradan sık yoklanır; yeni kare yoksa iş yapılmaz.
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.on_tick)
        self.timer.start(8)
        QTimer.singleShot(0, self._first_start)

    # -- dil ------------------------------------------------------------
    def _apply_window_title(self) -> None:
        self.setWindowTitle(
            f"ThermalScope v{APP_VERSION} — "
            + tr("UNI-T termal kamera görüntüleyici", "UNI-T thermal camera viewer"))

    def _tr_text(self, widget, tr_text: str, en_text: str) -> None:
        """widget metnini aktif dile göre ayarlar ve dil değişimine bağlar."""
        def apply() -> None:
            widget.setText(tr(tr_text, en_text))
            widget.update()
        self._lang_appliers.append(apply)
        apply()

    def _tr_tip(self, widget, tr_text: str, en_text: str) -> None:
        def apply() -> None:
            widget.setToolTip(tr(tr_text, en_text))
        self._lang_appliers.append(apply)
        apply()

    def _tr_items(self, combo: QComboBox, pairs: list[tuple[str, str]]) -> None:
        def apply() -> None:
            combo.blockSignals(True)
            for i, (t_text, e_text) in enumerate(pairs):
                combo.setItemText(i, tr(t_text, e_text))
            combo.blockSignals(False)
        self._lang_appliers.append(apply)
        apply()

    def on_language(self, index: int) -> None:
        lang = "tr" if index == 0 else "en"
        if lang == LANGUAGE:
            return
        set_language(lang)
        self.settings.language = lang
        self.settings.save()
        apply_qt_language()
        self._retranslate_ui()

    def _retranslate_ui(self) -> None:
        """Dil değişince tüm pencereyi yeniden çevirir (yeniden başlatma gerekmez)."""
        self._apply_window_title()
        for apply in self._lang_appliers:
            apply()
        self.min_spin.apply_language()
        self.max_spin.apply_language()
        self.start_btn.setText(tr("Durdur", "Stop") if self.capture else tr("Başlat", "Start"))
        self._style_record_button(self._recorder is not None)
        self._update_nuc_label()
        self._apply_idle()
        if self.last_temps is not None:
            self._update_readout(self.last_temps)
        else:
            self._clear_readout()
        self._notice_until = 0.0
        if self.capture and self.last_temps is not None:
            self._refresh_status()
        else:
            title = self._idle_spec()[0] if self._idle_spec is not None else None
            self.status.setText(title or tr("Hazır", "Ready"))
            self.status.setToolTip("")
        self._measure_density()

    def _set_idle(self, spec) -> None:
        """Görüntü yokken gösterilen metni dile göre yeniden üretilebilir tutar."""
        self._idle_spec = spec
        self._apply_idle()

    def _apply_idle(self) -> None:
        if self._idle_spec is not None:
            self.view.set_idle(*self._idle_spec())

    def _first_start(self) -> None:
        self.refresh_devices()
        if self.device_combo.count() > 0:
            self.start_capture()
        elif self.ffmpeg is None:
            if IS_WIN:
                body = tr("Görüntü DirectShow üzerinden ffmpeg ile alınır.\n",
                          "Image is captured via DirectShow using ffmpeg.\n")
            else:
                body = tr("Görüntü V4L2 üzerinden ffmpeg ile alınır.\n",
                          "Image is captured via V4L2 using ffmpeg.\n")
            QMessageBox.warning(self, tr("ffmpeg bulunamadı", "ffmpeg not found"),
                                body + ffmpeg_missing_hint())
        else:
            # kamera henüz serbest kalmamış olabilir: kısa aralıklarla yeniden dene
            self._schedule_retry()

    def _schedule_retry(self) -> bool:
        if self._retries_left <= 0:
            return False
        self._retries_left -= 1
        self._retry_timer.start(1800)
        return True

    def _retry_start(self) -> None:
        if self.capture:
            return
        self.refresh_devices()
        if self.device_combo.count() > 0:
            self.start_capture()
        else:
            self._schedule_retry()

    # -- ui -------------------------------------------------------------
    def _step_button(self, spin: QDoubleSpinBox, direction: int) -> QPushButton:
        btn = QPushButton("−" if direction < 0 else "+")
        btn.setObjectName("step")
        btn.setFixedWidth(34)
        btn.setFocusPolicy(Qt.TabFocus)
        btn.setAutoRepeat(True)
        btn.setAutoRepeatDelay(350)
        btn.setAutoRepeatInterval(80)
        if direction < 0:
            self._tr_tip(btn, "0,5 °C azalt", "Decrease by 0.5 °C")
        else:
            self._tr_tip(btn, "0,5 °C artır", "Increase by 0.5 °C")
        btn.clicked.connect(lambda: spin.setValue(round(spin.value() + direction * 0.5, 1)))
        return btn

    def _button(self, text: str, slot, tip: str = "", checkable: bool = False,
                en_text: str = "", en_tip: str = "") -> QPushButton:
        btn = QPushButton(text)
        btn.setFocusPolicy(Qt.TabFocus)          # fareyle basınca odak kalmasın: boşluk tuşu tekrar basar
        btn.setCheckable(checkable)
        self._tr_text(btn, text, en_text or text)
        self._tr_tip(btn, tip, en_tip or tip)
        btn.clicked.connect(lambda *_: slot())
        return btn

    def _section(self, text: str, en_text: str = "") -> QLabel:
        label = QLabel(text)
        label.setObjectName("section")
        self._tr_text(label, text, en_text or text)
        self._panel.addWidget(label)
        self._headings.append(label)
        return label

    def _slider_row(self, grid: QGridLayout, row: int, text: str, en_text: str, lo: int, hi: int,
                    value: float, attr: str, tip: str, en_tip: str) -> QSlider:
        name = QLabel(text)
        self._tr_text(name, text, en_text)
        self._tr_tip(name, tip, en_tip)
        slider = PanelSlider()
        slider.setRange(lo, hi)
        slider.setValue(int(round(value * 100)))
        self._tr_tip(slider, tip, en_tip)
        shown = QLabel(f"%{slider.value()}")
        shown.setFixedWidth(38)
        shown.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        def changed(v: int) -> None:
            setattr(self.settings, attr, v / 100.0)
            shown.setText(f"%{v}")
        slider.valueChanged.connect(changed)
        grid.addWidget(name, row, 0)
        grid.addWidget(slider, row, 1)
        grid.addWidget(shown, row, 2)
        return slider

    def _switch(self, text: str, en_text: str, attr: str, tip: str, en_tip: str, after=None) -> Switch:
        sw = Switch(text, tip)
        self._tr_text(sw, text, en_text)
        self._tr_tip(sw, tip, en_tip)
        sw.setChecked(bool(getattr(self.settings, attr)))

        def changed(on: bool) -> None:
            setattr(self.settings, attr, on)
            if after:
                after()
        sw.toggled.connect(changed)
        return sw

    def _build_readout(self) -> QWidget:
        """Panelin başındaki sıcaklık göstergesi."""
        box = QWidget()
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(0)
        self.spot_name = QLabel(tr("Merkez", "Center"))
        self.spot_name.setObjectName("section")
        self.spot_label = QLabel(tr("--,- °C", "--.- °C"))
        self.spot_label.setFont(QFont(UI_FONT, 26, QFont.Bold))
        self.spot_label.setStyleSheet("font-size:34px;font-weight:700;")
        grid.addWidget(self.spot_name, 0, 0, 1, 3)
        grid.addWidget(self.spot_label, 1, 0, 1, 3)
        self.stat_values: list[QLabel] = []
        for col, (name, en_name, color) in enumerate((
                ("Maks", "Max", C_HOT), ("Min", "Min", C_COLD), ("Ortalama", "Avg", C_MUTED))):
            head = QLabel(name)
            self._tr_text(head, name, en_name)
            head.setStyleSheet(f"color:{color};font-size:11px;font-weight:600;")
            value = QLabel(tr("--,-", "--.-"))
            value.setStyleSheet("font-size:15px;font-weight:600;")
            grid.addWidget(head, 2, col)
            grid.addWidget(value, 3, col)
            grid.setColumnStretch(col, 1)
            self.stat_values.append(value)
        return box

    def _palette_icon(self, pal: "Palette") -> QIcon:
        strip = np.ascontiguousarray(pal.packed[::16]).reshape(1, -1)
        return QIcon(QPixmap.fromImage(to_qimage(strip).scaled(64, 14, Qt.IgnoreAspectRatio,
                                                               Qt.SmoothTransformation)))

    def _build_ui(self) -> None:
        s = self.settings
        self.view = ThermalView()
        self._set_idle(lambda: (
            tr("Kamera bekleniyor", "Waiting for camera"),
            tr("Kamerayı takın, listeden seçin ve Başlat'a basın.",
               "Connect the camera, select it from the list, and press Start."),
        ))
        self.view.spotMoved.connect(self.on_spot)
        self.view.spotLeft.connect(self.on_spot_left)
        self.view.doubleClicked.connect(self.toggle_panel)
        self.view.edgeHover.connect(self._show_hover_tab)
        self.view.sourceSizeChanged.connect(self._on_source_changed)
        self.view.wheelZoom.connect(self._zoom_window)

        central = QWidget()
        central.setObjectName("stage")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        stage_row = QHBoxLayout()
        stage_row.setContentsMargins(0, 0, 0, 0)
        stage_row.setSpacing(0)
        stage_row.addWidget(self.view, 1)
        root.addLayout(stage_row, 1)

        right = QWidget()
        panel = QVBoxLayout(right)
        self._panel = panel
        self._headings: list[QLabel] = []

        # --- sıcaklık ---
        self.readout = self._build_readout()
        panel.addWidget(self.readout)

        # --- kamera ---
        self._section("Kamera", "Camera")
        dev_row = QHBoxLayout()
        dev_row.setSpacing(6)
        self.device_combo = PanelCombo()
        self.device_combo.setMinimumWidth(120)
        self.device_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._tr_tip(self.device_combo, "Kaynak kamera", "Source camera")
        self.refresh_btn = self._button("⟳", self.refresh_devices, "Kamera listesini yenile",
                                        en_tip="Refresh camera list")
        self.refresh_btn.setFixedWidth(34)
        self.start_btn = self._button("Başlat", self.toggle_capture, en_text="Start")
        self.start_btn.setFixedWidth(78)
        dev_row.addWidget(self.device_combo, 1)
        dev_row.addWidget(self.refresh_btn)
        dev_row.addWidget(self.start_btn)
        panel.addLayout(dev_row)

        # --- görünüm ---
        self._section("Görünüm", "View")
        look = QGridLayout()
        look.setHorizontalSpacing(6)
        look.setVerticalSpacing(6)
        self.palette_combo = PanelCombo()
        self.palette_combo.setIconSize(QSize(64, 14))
        for p in self.palettes:
            self.palette_combo.addItem(self._palette_icon(p), p.name)
        self.palette_combo.setCurrentText(self.palette.name)
        self._tr_tip(self.palette_combo, "Renk paleti", "Color palette")
        self.palette_combo.currentTextChanged.connect(self.on_palette)
        self.rot_combo = PanelCombo()
        self.rot_combo.addItems(["Döndürme yok", "90° sağa", "180°", "90° sola"])
        self.rot_combo.setCurrentIndex((int(s.rotation) // 90) % 4)
        self._tr_items(self.rot_combo, [
            ("Döndürme yok", "No rotation"), ("90° sağa", "90° right"),
            ("180°", "180°"), ("90° sola", "90° left"),
        ])
        self._tr_tip(self.rot_combo, "Görüntüyü döndür (R)", "Rotate image (R)")
        self.rot_combo.currentIndexChanged.connect(self.on_rotation)
        self.mirror_h_btn = self._button("⇄", self.on_orientation_toggle, "Yatay ayna (H)", True,
                                         en_tip="Horizontal mirror (H)")
        self.mirror_h_btn.setChecked(bool(s.mirror_h))
        self.mirror_h_btn.setFixedWidth(34)
        self.mirror_v_btn = self._button("⇅", self.on_orientation_toggle, "Dikey ayna (V)", True,
                                         en_tip="Vertical mirror (V)")
        self.mirror_v_btn.setChecked(bool(s.mirror_v))
        self.mirror_v_btn.setFixedWidth(34)
        self.lang_combo = PanelCombo()
        self.lang_combo.addItems(["Türkçe", "English"])
        self.lang_combo.setCurrentIndex(0 if LANGUAGE == "tr" else 1)
        self._tr_tip(self.lang_combo, "Arayüz dili", "Interface language")
        self.lang_combo.currentIndexChanged.connect(self.on_language)
        look.addWidget(self.palette_combo, 0, 0, 1, 3)
        look.addWidget(self.rot_combo, 1, 0)
        look.addWidget(self.mirror_h_btn, 1, 1)
        look.addWidget(self.mirror_v_btn, 1, 2)
        look.addWidget(self.lang_combo, 2, 0, 1, 3)
        look.setColumnStretch(0, 1)
        panel.addLayout(look)

        # --- netlik ---
        self._section("Netlik", "Clarity")
        sliders = QGridLayout()
        sliders.setHorizontalSpacing(8)
        sliders.setVerticalSpacing(2)
        sliders.setColumnStretch(1, 1)
        self.sharp_slider = self._slider_row(
            sliders, 0, "Keskinlik", "Sharpness", 0, 200, s.sharpness, "sharpness",
            "Kenarları dikleştirir. Gürültüyü büyütmez, kenara çerçeve eklemez.",
            "Steepens edges. Does not amplify noise or add halos.")
        self.detail_slider = self._slider_row(
            sliders, 1, "Detay", "Detail", 0, 150, s.detail, "detail",
            "Küçük sıcaklık farklarını öne çıkarır (DDE): damar, duvar içi, kablo gibi.",
            "Highlights small temperature differences (DDE): veins, pipes in walls, cables.")
        self.contrast_slider = self._slider_row(
            sliders, 2, "Kontrast", "Contrast", 60, 160, s.contrast, "contrast",
            "Orta tonları açar. Uçlardaki ayrıntıyı kesmez.",
            "Opens up midtones. Does not clip detail at the extremes.")
        panel.addLayout(sliders)

        switches = QGridLayout()
        switches.setHorizontalSpacing(8)
        switches.setVerticalSpacing(2)
        self.smooth_check = self._switch(
            "Gürültü azaltma", "Noise reduction", "denoise",
            "Duran bölgelerde kareleri ortalar, sensörün çizgi desenini siler. Hareket iz bırakmaz.",
            "Averages frames in static areas and removes the sensor's line pattern. No motion trails.",
            self.pipeline.reset)
        self.tone_check = self._switch(
            "Akıllı ton", "Smart tone", "smart_tone",
            "Sahnede çok bulunan sıcaklıklara daha çok renk ayırır (yalnızca otomatik ölçekte).",
            "Allocates more colors to temperatures common in the scene (auto scale only).")
        self.marks_check = self._switch(
            "Maks/min işareti", "Max/min markers", "markers",
            "En sıcak ve en soğuk noktayı görüntüde göster (M)",
            "Show the hottest and coldest points on the image (M)")
        self.compare_check = Switch("Ham görüntü", "Netleştirmeyi geçici olarak kapatır; farkı görmek için (C)")
        self._tr_text(self.compare_check, "Ham görüntü", "Raw image")
        self._tr_tip(self.compare_check,
                     "Netleştirmeyi geçici olarak kapatır; farkı görmek için (C)",
                     "Temporarily disables enhancement to compare (C)")
        switches.addWidget(self.smooth_check, 0, 0)
        switches.addWidget(self.tone_check, 0, 1)
        switches.addWidget(self.marks_check, 1, 0)
        switches.addWidget(self.compare_check, 1, 1)
        panel.addLayout(switches)

        # --- ölçek ---
        self._section("Sıcaklık ölçeği", "Temperature scale")
        self.agc_check = Switch("Otomatik ölçek (AGC)", "Renk aralığını sahnedeki sıcaklıklara uydurur")
        self.agc_check.setChecked(bool(s.auto_scale))
        self.agc_check.toggled.connect(self.on_agc)
        self._tr_text(self.agc_check, "Otomatik ölçek (AGC)", "Auto scale (AGC)")
        self._tr_tip(self.agc_check,
                     "Renk aralığını sahnedeki sıcaklıklara uydurur",
                     "Fits the color range to the temperatures in the scene")
        panel.addWidget(self.agc_check)
        self.min_spin = TempSpin(s.manual_min, -40, 599,
                                 "Rengin başladığı sıcaklık. Değiştirince otomatik ölçek kapanır.")
        self.max_spin = TempSpin(s.manual_max, -39, 600,
                                 "Rengin bittiği sıcaklık. Değiştirince otomatik ölçek kapanır.")
        self._tr_tip(self.min_spin,
                     "Rengin başladığı sıcaklık. Değiştirince otomatik ölçek kapanır.",
                     "Temperature where the color starts. Editing it turns off auto scale.")
        self._tr_tip(self.max_spin,
                     "Rengin bittiği sıcaklık. Değiştirince otomatik ölçek kapanır.",
                     "Temperature where the color ends. Editing it turns off auto scale.")
        self.min_spin.valueChanged.connect(lambda _v: self.on_span(self.min_spin))
        self.max_spin.valueChanged.connect(lambda _v: self.on_span(self.max_spin))
        span_grid = QGridLayout()
        span_grid.setHorizontalSpacing(6)
        span_grid.setVerticalSpacing(5)
        for row, (name, en_name, spin) in enumerate((
                ("Alt", "Low", self.min_spin), ("Üst", "High", self.max_spin))):
            label = QLabel(name)
            self._tr_text(label, name, en_name)
            span_grid.addWidget(label, row, 0)
            span_grid.addWidget(self._step_button(spin, -1), row, 1)
            span_grid.addWidget(spin, row, 2)
            span_grid.addWidget(self._step_button(spin, +1), row, 3)
        span_grid.setColumnStretch(2, 1)
        panel.addLayout(span_grid)

        # --- işlemler ---
        self._section("Kayıt ve düzeltme", "Capture & correction")
        btn_grid = QGridLayout()
        btn_grid.setHorizontalSpacing(6)
        btn_grid.setVerticalSpacing(6)
        shot = self._button("Fotoğraf (S)", self.save_snapshot, "Ekrandaki görüntüyü PNG olarak kaydet",
                            en_text="Photo (S)", en_tip="Save the current image as PNG")
        shot.setObjectName("primary")
        self.super_btn = self._button(
            "Süper (F)", self.start_super,
            "2 saniyelik kareleri birleştirip tek karede görünmeyen ayrıntıyı çıkarır.\n"
            "Kamerayı elinizde tutup aynı yere bakın; sahne kıpırdamasın.",
            en_text="Super (F)",
            en_tip="Combines 2 seconds of frames to reveal detail invisible in a single frame.\n"
                   "Hold the camera in your hand and aim at the same spot; the scene must not move.")
        self.rec_btn = self._button("● Video (K)", self.toggle_recording,
                                    "Renkli termal görüntüyü mp4 olarak kaydet",
                                    en_text="● Video (K)",
                                    en_tip="Record the color thermal image as mp4")
        calib = self._button("Kalibrasyon…", self.open_calibration, "Bilinen bir sıcaklıkla okumayı düzelt",
                             en_text="Calibration…",
                             en_tip="Correct the reading using a known temperature")
        self.nuc_btn = self._button("NUC al", self.acquire_nuc, en_text="Acquire NUC")
        self.nuc_clear_btn = self._button("NUC sil", self.clear_nuc, en_text="Clear NUC")
        btn_grid.addWidget(shot, 0, 0, 1, 2)
        btn_grid.addWidget(self.super_btn, 0, 2, 1, 2)
        btn_grid.addWidget(self.rec_btn, 0, 4, 1, 2)
        btn_grid.addWidget(calib, 1, 0, 1, 2)
        btn_grid.addWidget(self.nuc_btn, 1, 2, 1, 2)
        btn_grid.addWidget(self.nuc_clear_btn, 1, 4, 1, 2)
        for col in range(6):
            btn_grid.setColumnStretch(col, 1)
        panel.addLayout(btn_grid)
        self._update_nuc_label()

        self.status = QLabel(tr("Hazır", "Ready"))
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        panel.addStretch(1)
        panel.addWidget(self.status)

        self.panel_scroll = QScrollArea()
        self.panel_scroll.setWidget(right)
        self.panel_scroll.setWidgetResizable(True)
        self.panel_scroll.setFixedWidth(330)
        self.panel_scroll.setMinimumHeight(320)
        self.panel_scroll.setFrameShape(QFrame.NoFrame)
        self.panel_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        # panel kenarındaki şerit (görüntünün DIŞINDA, üstüne binmez)
        self.panel_handle = PanelHandle(strip=True)
        self._tr_tip(self.panel_handle, "Ayarlar panelini gizle (P)", "Hide settings panel (P)")
        self.panel_handle.set_arrow_left(False)       # '>' : sağa doğru kapat
        self.panel_handle.clicked.connect(self.toggle_panel)
        stage_row.addWidget(self.panel_handle)
        stage_row.addWidget(self.panel_scroll)

        # temiz modda kenara yaklaşınca çıkan geçici sekme
        self.hover_tab = PanelHandle(self.view)
        self._tr_tip(self.hover_tab, "Ayarlar panelini göster (P)", "Show settings panel (P)")
        self.hover_tab.set_arrow_left(True)           # '<' : paneli dışarı çek
        self.hover_tab.clicked.connect(self.toggle_panel)
        self.hover_tab.hoverChanged.connect(
            lambda inside: self._hover_timer.stop() if inside else self._hover_timer.start(900))
        self.hover_tab.hide()

        # --- alt bilgi çubuğu (panel açıkken görünür) ---
        self.footer = QWidget()
        self.footer.setObjectName("footer")
        frow = QHBoxLayout(self.footer)
        frow.setContentsMargins(12, 4, 12, 4)
        frow.setSpacing(8)
        credit = QLabel()
        credit.setObjectName("muted")
        credit.setTextFormat(Qt.RichText)
        credit.setOpenExternalLinks(True)

        def apply_credit() -> None:
            credit.setText(
                f"ThermalScope v{APP_VERSION} · {tr('geliştirici', 'developer')}: "
                f"<b>{APP_AUTHOR}</b> (<a href='{GITHUB_URL}' style='color:{C_ACCENT}'>@efek0349</a>)")

        self._lang_appliers.append(apply_credit)
        apply_credit()
        frow.addWidget(credit)
        frow.addStretch(1)
        frow.addWidget(self._button("Hakkında", lambda: AboutDialog(self).exec(), en_text="About"))
        root.addWidget(self.footer)

        self.setCentralWidget(central)
        self._measure_density()

    def _build_shortcuts(self) -> None:
        """Pencere düzeyinde kısayollar: odak listede ya da kaydırıcıda olsa da çalışır."""
        for keys, slot in (
            ("S", self.save_snapshot), ("F", self.start_super), ("K", self.toggle_recording), ("P", self.toggle_panel),
            ("R", self.cycle_rotation), ("H", self.mirror_h_btn.click), ("V", self.mirror_v_btn.click),
            ("M", self.marks_check.toggle), ("C", self.compare_check.toggle), ("Esc", self._escape),
        ):
            sc = QShortcut(QKeySequence(keys), self)
            sc.setAutoRepeat(False)
            sc.activated.connect(slot)
        for keys, delta in (("+", 120), ("=", 120), ("-", -120)):
            QShortcut(QKeySequence(keys), self).activated.connect(lambda d=delta: self._zoom_window(d))

    def _escape(self) -> None:
        if self._panel_visible:
            self.close()
        else:
            self.toggle_panel()

    # -- panel gizle/göster --------------------------------------------
    def _show_hover_tab(self) -> None:
        if self._panel_visible:
            return
        self.hover_tab.move(self.view.width() - self.hover_tab.width() - 4,
                            (self.view.height() - self.hover_tab.height()) // 2)
        self.hover_tab.show()
        self.hover_tab.raise_()
        self._hover_timer.start(1500)

    def toggle_panel(self) -> None:
        """Panel gizlenince yalnızca termal görüntü kalır; pencere görüntünün
        oranına kilitlenir (kenarlarda boşluk kalmaz). Başlık çubuğu korunur."""
        if self._panel_visible:
            if self.isMaximized() or self.isFullScreen():
                self.showNormal()
            self._saved_window_size = self.size()
            self._saved_window_pos = self.pos()
            # pencere, görüntünün ekranda o an kapladığı alana sarılsın (büyüme olmaz)
            rect = self.view._image_rect()
            if rect.width() > 0 and rect.height() > 0:
                self._target_view_w = rect.width()
                self._clean_anchor = self.view.mapToGlobal(rect.topLeft())
            else:
                self._target_view_w = self.view.width()
                self._clean_anchor = None
            self._panel_visible = False

            self.panel_scroll.setVisible(False)
            self.panel_handle.setVisible(False)
            self.footer.setVisible(False)
            self.view.set_clean(True)
            self._fit_timer.start(30)
        else:
            self._panel_visible = True
            self._fit_timer.stop()
            self.hover_tab.hide()
            self.view.set_clean(False)
            self.panel_scroll.setVisible(True)
            self.panel_handle.setVisible(True)
            self.footer.setVisible(True)
            if self._saved_window_size is not None:
                self.resize(self._saved_window_size)
            else:
                self.resize(self.width() + self.panel_scroll.width() + 14, self.height())
            if self._saved_window_pos is not None:
                self.move(self._saved_window_pos)

    def _fit_to_image(self) -> None:
        """Temiz modda pencereyi görüntünün en-boy oranına tam oturtur."""
        if self._panel_visible or self.isMaximized() or self.isFullScreen():
            return
        self.centralWidget().layout().activate()
        iw, ih = self.view.source_size()
        extra_w = self.width() - self.view.width()      # çerçeve payı
        extra_h = self.height() - self.view.height()

        if self._target_view_w:
            vw = max(160, self._target_view_w)
            vh = round(vw * ih / iw)
            self._target_view_w = None
        elif self._fit_anchor == "width":
            vw = self.view.width()
            vh = round(vw * ih / iw)
        else:
            vh = self.view.height()
            vw = round(vh * iw / ih)

        avail = self.screen().availableGeometry()       # ekrana sığdır
        if vw + extra_w > avail.width():
            vw = avail.width() - extra_w
            vh = round(vw * ih / iw)
        if vh + extra_h > avail.height():
            vh = avail.height() - extra_h
            vw = round(vh * iw / ih)

        target = QSize(vw + extra_w, vh + extra_h)
        if target != self.size():
            self.resize(target)
        if self._clean_anchor is not None:
            delta = self._clean_anchor - self.centralWidget().mapToGlobal(QPoint(0, 0))
            self.move(self.pos() + delta)
            self._clean_anchor = None

    def _on_source_changed(self) -> None:
        """Döndürme gibi oran değişimlerinde pencere alanı korunur (büyüme olmaz)."""
        if not self._panel_visible:
            iw, ih = self.view.source_size()
            area = max(1, self.view.width() * self.view.height())
            self._target_view_w = max(160, int((area * iw / ih) ** 0.5))
        self._fit_timer.start(40)

    def _zoom_window(self, delta: int) -> None:
        """Temiz modda fare tekerleği / +,- tuşları ile pencereyi büyütüp küçültür."""
        if self._panel_visible or self.isMaximized() or self.isFullScreen() or delta == 0:
            return
        factor = 1.08 ** (delta / 120.0)
        self._target_view_w = max(160, int(self.view.width() * factor))
        self._fit_timer.start(0)

    # -- Windows: sürükleme sırasında en-boy oranı kilidi ----------------
    def nativeEvent(self, eventType, message):  # noqa: N802
        if (os.name == "nt" and wintypes is not None and not self._panel_visible
                and bytes(eventType) == b"windows_generic_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_SIZING and self._lock_aspect(msg):
                    return True, 1
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _lock_aspect(self, msg) -> bool:
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        wr, cr = wintypes.RECT(), wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(wr))
        user32.GetClientRect(hwnd, ctypes.byref(cr))
        nc_w = (wr.right - wr.left) - (cr.right - cr.left)   # çerçeve + başlık payı
        nc_h = (wr.bottom - wr.top) - (cr.bottom - cr.top)

        iw, ih = self.view.source_size()
        if iw <= 0 or ih <= 0:
            return False

        rect = ctypes.cast(msg.lParam, ctypes.POINTER(wintypes.RECT)).contents
        edge = int(msg.wParam)   # 1 sol,2 sağ,3 üst,4 sol-üst,5 sağ-üst,6 alt,7 sol-alt,8 sağ-alt

        cw = max(160, (rect.right - rect.left) - nc_w)
        ch = max(120, (rect.bottom - rect.top) - nc_h)

        if edge in (1, 2):
            width_driven = True
        elif edge in (3, 6):
            width_driven = False
        else:  # köşe: daha büyük istenen boyuta uy
            width_driven = cw >= round(ch * iw / ih)

        if width_driven:
            ch = max(120, round(cw * ih / iw))
        else:
            cw = max(160, round(ch * iw / ih))
        total_w, total_h = cw + nc_w, ch + nc_h

        # karşı kenarı sabit tut
        if edge in (1, 4, 7):
            rect.left = rect.right - total_w
        else:
            rect.right = rect.left + total_w
        if edge in (3, 4, 5):
            rect.top = rect.bottom - total_h
        else:
            rect.bottom = rect.top + total_h
        return True

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._panel_visible:
            self._update_density(event.size().height())
        elif os.name != "nt":
            # Windows dışında sürükleme sonrası oranı düzelt
            old = event.oldSize()
            if old.isValid():
                dw = abs(self.width() - old.width())
                dh = abs(self.height() - old.height())
                self._fit_anchor = "width" if dw >= dh else "height"
            self._fit_timer.start(40)

    # -- ayarlar panelini pencere yüksekliğine uydurma -------------------
    def _set_density(self, lvl: int) -> None:
        """0 = rahat, 1 = sıkı, 2 = çok sıkı. Daha alçak pencerede panel kayar."""
        if lvl == self._density:
            return
        self._density = lvl
        self._panel.setSpacing((8, 5, 3)[lvl])
        self._panel.setContentsMargins(*((14, 12, 14, 8), (14, 8, 14, 6), (14, 6, 14, 4))[lvl])
        for head in self._headings:
            head.setContentsMargins(0, (8, 4, 1)[lvl], 0, 0)
        self.panel_scroll.widget().setStyleSheet((
            "",
            "QPushButton{padding:3px 8px;} QComboBox,QDoubleSpinBox{padding:2px 8px;}",
            "QPushButton{padding:1px 8px;min-height:18px;} QComboBox,QDoubleSpinBox{padding:0 8px;min-height:18px;}",
        )[lvl])
        self.spot_label.setStyleSheet(f"font-size:{(34, 28, 24)[lvl]}px;font-weight:700;")
        self.status.setFixedHeight((46, 44, 30)[lvl])

    def _measure_density(self) -> None:
        """Her sıkılık düzeyinin gereken yüksekliğini ölçer."""
        self._density_need = []
        right = self.panel_scroll.widget()
        for lvl in (0, 1, 2):
            self._set_density(lvl)
            for w in [right] + right.findChildren(QWidget):
                w.ensurePolished()
            self._panel.invalidate()
            self._density_need.append(self._panel.sizeHint().height())
        self._update_density(self.height())

    def _update_density(self, height: int) -> None:
        if not self._density_need or not self._panel_visible:
            return
        avail = height - self.footer.sizeHint().height()
        self._set_density(next((i for i, n in enumerate(self._density_need) if n <= avail), 2))

    # -- capture --------------------------------------------------------
    def refresh_devices(self) -> None:
        wanted = self.device_combo.currentText() or self.settings.device
        devices: list[str] = []
        if self.ffmpeg is not None:
            devices += list_devices(self.ffmpeg)
        # doğrudan USB (libusb) girişleri: "usb:VID:PID ..."
        # libusb ile açık bir akış varken cihaz yeniden açılamaz; o durumda açılabilirlik denetimi atlanır
        usb_live = UsbCapture is not None and isinstance(self.capture, UsbCapture)
        devices += [f"usb:{v:04x}:{p:04x} (libusb, {lbl})"
                    for lbl, v, p in list_uvc_devices(only_openable=not usb_live)]
        self.device_combo.clear()
        self.device_combo.addItems(devices)
        if devices:
            for name in (wanted, self.settings.device):
                if name in devices:
                    self.device_combo.setCurrentText(name)
                    break
            n = len(devices)
            self._flash(tr(f"{n} kamera bulundu.", f"{n} camera{'s' if n != 1 else ''} found."), 3.0)
        elif self.ffmpeg is None:
            self._flash(tr("ffmpeg bulunamadı.", "ffmpeg not found."))
            self._set_idle(lambda: (tr("ffmpeg bulunamadı", "ffmpeg not found"), ffmpeg_missing_hint()))
        else:
            self._flash(tr("Kamera bulunamadı.", "No camera found."))
            self._set_idle(lambda: (
                tr("Kamera bulunamadı", "No camera found"),
                tr("Kamerayı takın, ⟳ ile listeyi yenileyin ve Başlat'a basın.",
                   "Connect the camera, refresh the list with ⟳, and press Start.")))

    def toggle_capture(self) -> None:
        self._retry_timer.stop()
        self._retries_left = self.RETRIES
        if self.capture:
            self.stop_capture()
        else:
            self.start_capture()

    def start_capture(self) -> None:
        device = self.device_combo.currentText()
        if not device:
            self._flash(tr("Önce bir kamera seçin.", "Select a camera first."))
            return
        if self.capture:
            self.stop_capture()
        if device.startswith("usb:"):
            if UsbCapture is None:
                self._flash(tr("libusb yolu için: pip install libusb1 (uti_uvc.py ve "
                               "uti256_usb.py bu dosyayla aynı klasörde olmalı).",
                               "For the libusb path: pip install libusb1 (uti_uvc.py and "
                               "uti256_usb.py must be in the same folder as this file)."), 12.0)
                return
            cap = UsbCapture(int(device[4:8], 16), int(device[9:13], 16), None)
        else:
            if self.ffmpeg is None:
                self._flash(ffmpeg_missing_hint(), 12.0)
                return
            cap = Capture(self.ffmpeg, device, None)
        # Hata başka iş parçacığından gelir: arayüze doğrudan dokunma, sinyalle taşı.
        cap.on_error = lambda message, c=cap: self.captureFailed.emit(c, message)
        self.settings.device = device
        self.capture = cap
        self._frame_no = 0
        self._frame_time = time.monotonic()
        self.agc.reset()
        self.tone.reset()
        self.pipeline.reset()
        self._marks = None
        self.start_btn.setText(tr("Durdur", "Stop"))
        self._set_idle(lambda d=device: (tr("Kamera açılıyor", "Opening camera"), d))
        self._flash(tr("Başlatılıyor…", "Starting…"), 3.0)
        cap.start()

    def stop_capture(self) -> str:
        """Yakalamayı durdurur; süren kayıt varsa kapatıp iletisini döndürür."""
        rec_msg = self.stop_recording()
        self._cancel_nuc()
        self._super_frames = None
        self._update_super_button()
        cap, self.capture = self.capture, None
        if cap:
            cap.stop()
        self.start_btn.setText(tr("Başlat", "Start"))
        self.last_temps = self.last_base = self._last_index = self._last_lut = None
        self.spot = None
        self._clear_readout()
        self._set_idle(lambda: (
            tr("Durduruldu", "Stopped"),
            tr("Yeniden görüntü almak için Başlat'a basın.", "Press Start to resume the image.")))
        self.view.clear()
        self._flash(tr("Durduruldu.", "Stopped.") + (f"\n{rec_msg}" if rec_msg else ""), 10.0)
        return rec_msg

    def on_capture_error(self, source: object, message: str) -> None:
        if source is not self.capture:
            return                                 # kullanıcı bu arada durdurmuş ya da değiştirmiş
        rec_msg = self.stop_capture()
        again = self._schedule_retry()

        def idle_spec(msg: str = message, retry: bool = again) -> tuple[str, str]:
            tail = tr("\n\nYeniden deneniyor…", "\n\nRetrying…") if retry else tr(
                "\n\nKamerayı kontrol edip Başlat'a basın.",
                "\n\nCheck the camera and press Start.")
            return tr("Kamera bağlantısı kesildi", "Camera connection lost"), msg + tail

        self._set_idle(idle_spec)
        self._flash(message + (f"\n{rec_msg}" if rec_msg else ""), 15.0)

    # -- rendering ------------------------------------------------------
    def on_tick(self) -> None:
        cap = self.capture
        if cap is None:
            return
        now = time.monotonic()
        number = cap.frame_count
        if number == self._frame_no:               # yeni kare yok: aynı kareyi yeniden işleme
            if now - self._frame_time > 4.0:
                self._flash(tr("Kameradan kare gelmiyor. Kabloyu kontrol edin ya da Durdur/Başlat deneyin.",
                               "No frames from the camera. Check the cable or try Stop/Start."), 1.0)
            self._refresh_status()
            return
        raw, image8 = cap.snapshot_pair()
        if raw is None:
            return
        self._frame_no, self._frame_time = number, now
        self._retries_left = self.RETRIES
        if self._nuc_frames is not None:
            self._collect_nuc(raw)
        if self._super_frames is not None and image8 is not None:
            self._collect_super(raw, image8)
        self._process(raw, image8)

    def _process(self, raw: np.ndarray, image8: np.ndarray | None) -> None:
        s = self.settings
        denoise, plain = s.denoise, self.compare_check.isChecked()

        # Okumalar netleştirilmemiş ölçüm sinyalinden yapılır; netleştirme yalnızca rengi etkiler.
        meas = self.pipeline.measure(raw, self.nuc if s.nuc_enabled else None, denoise)
        # "Highlight" paletleri aralığın uçtaki %5/%10'unu işaretler: detay ve ton o sınırı kaydırmasın.
        exact = self.palette.name.startswith("Highlight")
        if plain:
            shown = raw.astype(np.float32)
        else:
            shown = self.pipeline.enhance(meas, image8, denoise, s.sharpness, 0.0 if exact else s.detail)

        def place(a: np.ndarray) -> np.ndarray:
            return orient(a, s.rotation, s.mirror_h, s.mirror_v)

        base = meas * s.scale + s.offset                         # kalibrasyon öncesi °C
        self.last_base = place(base)
        self.last_temps = temps = place(self.cal.correct(base))
        disp = place(self.cal.correct(shown * s.scale + s.offset))

        if s.auto_scale:
            self.agc.update(disp)
            self._show_span(self.agc.lo, self.agc.hi)
            stops = ([self.agc.lo, self.agc.hi], [0.0, 1.0]) if exact else self.agc.stops()
        else:
            stops = ([self.min_spin.value(), self.max_spin.value()], [0.0, 1.0])

        index = temps_to_index(disp, stops)
        smart = s.smart_tone and s.auto_scale and not plain and not exact
        lut = self.tone.lut(index, self.palette, 1.0 if plain else s.contrast, smart)
        self._last_index, self._last_lut = index, lut

        height, width = disp.shape
        out_w, out_h = self.view.render_size(width, height)
        spot_text = self._update_readout(temps)
        self.view.set_scale(lut, stops)
        self.view.set_marks(self._marks if s.markers else None)
        self.view.set_frame(render_index(index, out_h, out_w, lut), width, height, spot_text, self._mode_text(plain))
        self._rec_push(index, lut)
        self._refresh_status()

    def _mode_text(self, plain: bool) -> str:
        parts = [tr("Ham görüntü", "Raw image")] if plain else []
        if self.cal.active:
            n = len(self.cal.points)
            parts.append(tr(f"Kalibrasyon: {n} nokta",
                            f"Calibration: {n} point{'' if n == 1 else 's'}"))
        if self.nuc is not None and self.settings.nuc_enabled:
            parts.append("NUC")
        return " · ".join(parts)

    def _show_span(self, lo: float, hi: float) -> None:
        """Otomatik ölçekte bulunan aralığı kutularda gösterir (kullanıcı yazmıyorsa)."""
        for spin, value in ((self.min_spin, lo), (self.max_spin, hi)):
            if not spin.hasFocus() and abs(spin.value() - value) >= 0.05:
                spin.blockSignals(True)
                spin.setValue(value)
                spin.blockSignals(False)

    def _update_readout(self, temps: np.ndarray) -> str:
        """Göstergeleri günceller; imleç metnini döndürür."""
        height, width = temps.shape
        if self.spot is not None:
            x = min(max(int(self.spot[0]), 0), width - 1)
            y = min(max(int(self.spot[1]), 0), height - 1)
            name = tr("İmleç", "Cursor")
        else:
            x, y, name = width // 2, height // 2, tr("Merkez", "Center")
        text = f"{fmt(temps[y, x])} °C"
        self.spot_name.setText(name)
        self.spot_label.setText(text)

        ym, xm = divmod(int(np.argmax(temps)), width)
        yn, xn = divmod(int(np.argmin(temps)), width)
        found = ((xm, ym, float(temps[ym, xm])), (xn, yn, float(temps[yn, xn])))
        self._marks = tuple(self._steady_mark(temps, old, new)
                            for old, new in zip(self._marks or (None, None), found))
        for label, value in zip(self.stat_values, (found[0][2], found[1][2], float(temps.mean()))):
            label.setText(f"{fmt(value)}°")
        return text if self.spot is not None else ""

    @staticmethod
    def _steady_mark(temps: np.ndarray, old: Mark | None, new: Mark) -> Mark:
        """İşaret, neredeyse eşit iki nokta arasında zıplamasın (0,2 K pay)."""
        if old is None or old[1] >= temps.shape[0] or old[0] >= temps.shape[1]:
            return new
        here = float(temps[old[1], old[0]])
        return (old[0], old[1], here) if abs(here - new[2]) < 0.2 else new

    def _clear_readout(self) -> None:
        self._marks = None
        self.spot_name.setText(tr("Merkez", "Center"))
        self.spot_label.setText(tr("--,- °C", "--.- °C"))
        placeholder = tr("--,-", "--.-")
        for label in self.stat_values:
            label.setText(placeholder)

    def _refresh_status(self) -> None:
        if time.monotonic() < self._notice_until:
            text = self._notice
        elif self.last_temps is not None and self.capture:
            h, w = self.last_temps.shape
            if self.cal.active:
                n = len(self.cal.points)
                cal_text = tr(f"Kalibrasyon: {n} nokta",
                              f"Calibration: {n} point{'' if n == 1 else 's'}")
            else:
                cal_text = tr("Kalibrasyon yok", "No calibration")
            text = (f"{w}×{h} · {self.capture.fps:.0f} fps · {tr('gürültü', 'noise')} ≈ "
                    f"{fmt(self.pipeline.sigma / COUNTS_PER_K, 2)} K\n" + cal_text)
        else:
            return
        if self.status.text() != text:
            self.status.setText(text)
            self.status.setToolTip("")

    # -- events ---------------------------------------------------------
    def on_spot(self, x: float, y: float) -> None:
        self.spot = (x, y)

    def on_spot_left(self) -> None:
        self.spot = None

    def on_rotation(self, index: int) -> None:
        self.settings.rotation = int(index) * 90
        self._orientation_changed()

    def on_orientation_toggle(self) -> None:
        self.settings.mirror_h = self.mirror_h_btn.isChecked()
        self.settings.mirror_v = self.mirror_v_btn.isChecked()
        self._orientation_changed()

    def _orientation_changed(self) -> None:
        self.settings.save()
        self._marks = None
        self.spot = None

    def cycle_rotation(self) -> None:
        if self.rot_combo.isEnabled():
            self.rot_combo.setCurrentIndex((self.rot_combo.currentIndex() + 1) % 4)

    def on_palette(self, name: str) -> None:
        pal = next((p for p in self.palettes if p.name == name), None)
        if pal:
            self.palette = pal
            self.settings.palette = name

    def on_agc(self, auto: bool) -> None:
        self.settings.auto_scale = auto
        if auto:
            self.agc.reset()
            self.tone.reset()
        else:
            self._store_span()        # kutularda zaten son otomatik aralık var: görüntü sıçramaz

    def on_span(self, changed: TempSpin) -> None:
        """Aralık elle değişti: otomatik ölçekten çık, Alt < Üst kalsın."""
        if self.agc_check.isChecked():
            self.agc_check.setChecked(False)
        lo, hi = self.min_spin, self.max_spin
        if hi.value() - lo.value() < 1.0:
            other, value = (hi, lo.value() + 1.0) if changed is lo else (lo, hi.value() - 1.0)
            other.blockSignals(True)
            other.setValue(value)
            other.blockSignals(False)
        self._store_span()

    def _store_span(self) -> None:
        self.settings.manual_min = self.min_spin.value()
        self.settings.manual_max = self.max_spin.value()

    # -- NUC (flat field) ------------------------------------------------
    NUC_FRAMES = 50

    def _nuc_file(self) -> Path:
        return SETTINGS_DIR / "nuc.npy"

    def _load_nuc(self) -> np.ndarray | None:
        try:
            arr = np.load(self._nuc_file())
            if arr.shape == (SENSOR_H, SENSOR_W) and np.isfinite(arr).all():
                return arr.astype(np.float32)
        except Exception:
            pass
        return None

    def _update_nuc_label(self) -> None:
        """NUC durumunu düğme ipuçlarına yansıtır (panelde ayrı satır tutmuyoruz)."""
        self.nuc_btn.setToolTip(
            tr("Lensi kapatıp sabit desen düzeltmesi al (gölgelenmeyi siler)",
               "Close the lens to capture a flat-field correction (removes shading)")
            if self.nuc is None else
            tr("NUC etkin. Yeniden almak için tıklayın.",
               "NUC active. Click to capture it again."))
        self.nuc_clear_btn.setEnabled(self.nuc is not None)

    def acquire_nuc(self) -> None:
        if not self.capture or self.last_temps is None:
            QMessageBox.information(self, "NUC", tr("Önce kamerayı başlatın.", "Start the camera first."))
            return
        answer = QMessageBox.question(
            self, "NUC (flat field)",
            tr("Kameranın lensini tamamen kapatın (elinizle ya da kapağıyla),\n"
               "yüzeyin her yeri aynı sıcaklıkta olsun.\n\n"
               "Hazır olduğunuzda Tamam'a basın; 2 saniyelik referans alınacak.",
               "Completely cover the camera lens (with your hand or its cap)\n"
               "so the whole surface is at the same temperature.\n\n"
               "When ready press OK; a 2-second reference will be captured."),
            QMessageBox.Ok | QMessageBox.Cancel)
        if answer != QMessageBox.Ok or not self.capture:
            return
        self.nuc_btn.setEnabled(False)
        self._nuc_frames = []
        self._nuc_deadline = time.monotonic() + 6.0
        self._flash(tr("NUC alınıyor, lensi kapalı tutun…", "Capturing NUC, keep the lens covered…"), 7.0)

    def _cancel_nuc(self) -> None:
        self._nuc_frames = None
        self.nuc_btn.setEnabled(True)

    def _collect_nuc(self, raw: np.ndarray) -> None:
        """Her YENİ kare bir kez eklenir; arayüz bu sırada donmaz."""
        frames = self._nuc_frames
        assert frames is not None
        frames.append(raw.astype(np.float32))
        if len(frames) < self.NUC_FRAMES and time.monotonic() < self._nuc_deadline:
            return
        self._cancel_nuc()
        if len(frames) < 5:
            self._flash(tr("NUC alınamadı: yeterli kare gelmedi.",
                           "NUC failed: not enough frames arrived."))
            return
        reference = np.mean(np.stack(frames), axis=0)
        QTimer.singleShot(0, lambda: self._apply_nuc(reference - float(np.median(reference)), len(frames)))

    def _apply_nuc(self, offset_map: np.ndarray, count: int) -> None:
        spread = float(np.std(offset_map)) / COUNTS_PER_K
        if spread > 1.0:
            answer = QMessageBox.question(
                self, "NUC",
                tr(f"Referans düzgün değil: yüzeyde {fmt(spread)} K dalgalanma var.\n"
                   "Lens tam kapanmamış olabilir. Bu referans sıcaklık okumalarını da bozar.\n\n"
                   "Yine de kullanılsın mı?",
                   f"Reference is not uniform: there is a {fmt(spread)} K variation across the surface.\n"
                   "The lens may not be fully covered. This reference will also distort temperature readings.\n\n"
                   "Use it anyway?"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                self._flash(tr("NUC iptal edildi, önceki düzeltme geçerli.",
                               "NUC cancelled, previous correction kept."))
                return
        self.nuc = offset_map.astype(np.float32)
        try:
            SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
            np.save(self._nuc_file(), self.nuc)
            message = tr(f"NUC alındı ({count} kare).", f"NUC captured ({count} frames).")
        except OSError as exc:
            message = tr(f"NUC etkin ama dosyaya yazılamadı: {exc}",
                         f"NUC active but could not be written to disk: {exc}")
        self._nuc_changed(message)

    def clear_nuc(self) -> None:
        self.nuc = None
        try:
            self._nuc_file().unlink(missing_ok=True)
        except OSError:
            pass
        self._nuc_changed(tr("NUC silindi.", "NUC cleared."))

    def _nuc_changed(self, message: str) -> None:
        self.pipeline.reset()
        self.agc.reset()
        self._update_nuc_label()
        self._flash(message)

    def open_calibration(self) -> None:
        def temp_getter():
            # Hep görüntünün ORTASI okunur. Fare bu pencereye gelirken görüntüden çıktığı için
            # imlecin son yeri hedef değil, görüntünün kenarı olurdu.
            base = self.last_base
            if base is None:
                return None
            cy, cx = base.shape[0] // 2, base.shape[1] // 2
            return float(base[cy - 2:cy + 3, cx - 2:cx + 3].mean())   # 5x5, kalibrasyon ÖNCESİ değer

        dlg = CalibrationDialog(self, self.cal.points, temp_getter)
        self.view.set_target(True)
        try:
            accepted = dlg.exec() == QDialog.Accepted
        finally:
            self.view.set_target(False)
        if accepted and dlg.result_points is not None:
            self.cal.set_points(dlg.result_points)
            self.settings.cal_points = self.cal.to_settings()
            self.settings.save()
            self.agc.reset()
            self._flash(self.cal.describe())

    # -- video kaydı ----------------------------------------------------
    def _flash(self, message: str, seconds: float = 6.0) -> None:
        """Durum satırında mesajı birkaç saniye sabit tutar (her karede ezilmesin)."""
        self._notice = message
        self._notice_until = time.monotonic() + seconds
        self.status.setText(message)
        self.status.setToolTip(message)

    def toggle_recording(self) -> None:
        if self._recorder:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self) -> None:
        if self.ffmpeg is None or not self.capture or self.last_temps is None:
            self._flash(tr("Video kaydı için önce kamerayı başlatın.",
                           "Start the camera first to record video."))
            return
        height, width = self.last_temps.shape
        out_dir = user_dir("VIDEOS", "Videos") / "ThermalScope"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            rec = Recorder(self.ffmpeg, unique_path(out_dir, ".mp4"), width * ZOOM, height * ZOOM)
            rec.start()
        except Exception as exc:
            self._flash(tr(f"Kayıt başlatılamadı: {exc}", f"Could not start recording: {exc}"))
            return
        self._recorder = rec
        self._rec_start = time.monotonic()
        self._rec_shape = (height, width)
        self._style_record_button(True)
        for w in (self.rot_combo, self.mirror_h_btn, self.mirror_v_btn):
            w.setEnabled(False)       # kayıt sırasında kare boyutu değişmesin
        self.view.set_rec_text("00:00", True)

    def _style_record_button(self, active: bool) -> None:
        self.rec_btn.setText(tr("■ Durdur (K)", "■ Stop (K)") if active
                             else tr("● Video (K)", "● Video (K)"))
        self.rec_btn.setObjectName("recording" if active else "")
        self.rec_btn.style().unpolish(self.rec_btn)
        self.rec_btn.style().polish(self.rec_btn)

    def stop_recording(self) -> str:
        rec = self._recorder
        if rec is None:
            return ""
        self._recorder = None
        self.view.set_rec_text("")
        self._style_record_button(False)
        for w in (self.rot_combo, self.mirror_h_btn, self.mirror_v_btn):
            w.setEnabled(True)
        seconds = time.monotonic() - self._rec_start
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ok, err = rec.stop()          # kodlayıcının son kareleri yazmasını bekler
        finally:
            QApplication.restoreOverrideCursor()
        if ok:
            msg = tr(f"Video kaydedildi ({seconds:.0f} sn):\n{rec.path}",
                     f"Video saved ({seconds:.0f} s):\n{rec.path}")
            if rec.dropped:
                msg += tr(f"\n({rec.dropped} kare atlandı)", f"\n({rec.dropped} frames dropped)")
        else:
            msg = tr(f"Video kaydı başarısız: {err}", f"Video recording failed: {err}")
        self._flash(msg, 10.0)
        return msg

    def _rec_push(self, index: np.ndarray, lut: np.ndarray) -> None:
        rec = self._recorder
        if rec is None:
            return
        h, w = index.shape
        if (h, w) == self._rec_shape:
            rec.push(render_index(index, h * ZOOM, w * ZOOM, lut))
        t = time.monotonic() - self._rec_start
        self.view.set_rec_text(f"{int(t) // 60:02d}:{int(t) % 60:02d}", int(t * 2) % 2 == 0)
        if rec.failed:
            self.stop_recording()

    # -- süper fotoğraf --------------------------------------------------
    def _update_super_button(self) -> None:
        self.super_btn.setEnabled(self._super_frames is None and not self._super_busy)

    def start_super(self) -> None:
        if self._super_busy or self._super_frames is not None:
            return
        if not self.capture or self.last_temps is None:
            self._flash(tr("Süper fotoğraf için önce kamerayı başlatın.",
                           "Start the camera first for super photo."))
            return
        self._super_frames = []
        self._update_super_button()

    def _collect_super(self, raw: np.ndarray, image8: np.ndarray) -> None:
        frames = self._super_frames
        assert frames is not None
        frames.append((raw, image8))
        self.view.set_banner(tr(f"Süper fotoğraf {len(frames)}/{SUPER_FRAMES} · aynı yere bakın",
                                 f"Super photo {len(frames)}/{SUPER_FRAMES} · keep aiming at the same spot"))
        if len(frames) < SUPER_FRAMES:
            return
        self._super_frames, self._super_busy = None, True
        self._update_super_button()
        self.view.set_banner(tr("Süper fotoğraf hazırlanıyor…", "Preparing super photo…"))
        nuc = self.nuc if self.settings.nuc_enabled else None

        def work() -> None:                    # birkaç saniye sürer: canlı görüntü bu sırada akmaya devam eder
            try:
                self.superReady.emit(super_resolve(frames, nuc), "")
            except Exception as exc:
                self.superReady.emit(None, f"{type(exc).__name__}: {exc}")
        threading.Thread(target=work, daemon=True).start()

    def _show_super(self, result: "SuperResult | None", error: str) -> None:
        self._super_busy = False
        self._update_super_button()
        self.view.set_banner("")
        if result is None:
            self._flash(tr(f"Süper fotoğraf hazırlanamadı: {error}",
                           f"Super photo failed: {error}"))
            return
        if result.used < SUPER_FRAMES // 3:
            self._flash(tr("Süper fotoğraf olmadı: kamera ya da sahne çok hareketliydi. "
                           "Aynı yere bakarak yeniden deneyin.",
                           "Super photo failed: the camera or scene moved too much. "
                           "Try again aiming at the same spot."), 10.0)
            return
        s = self.settings
        exact = self.palette.name.startswith("Highlight")
        counts = ImagePipeline.local_contrast(result.counts, 0.0 if exact else s.detail, 1.0, 10 * SUPER_GRID)
        disp = orient(self.cal.correct(counts * s.scale + s.offset), s.rotation, s.mirror_h, s.mirror_v)
        if s.auto_scale:
            gain = AutoGain()
            gain.update(disp)
            stops = ([gain.lo, gain.hi], [0.0, 1.0]) if exact else gain.stops()
        else:
            stops = ([self.min_spin.value(), self.max_spin.value()], [0.0, 1.0])
        index = temps_to_index(disp, stops)
        lut = ToneMapper().lut(index, self.palette, s.contrast, s.smart_tone and s.auto_scale and not exact)
        image = to_qimage(render_index(index, disp.shape[0] * 2, disp.shape[1] * 2, lut))
        path = self._save_image(image, "_super.png")
        if path is None:
            return
        if result.gain < 0.3:
            note = tr("Kamera neredeyse hiç oynamadığı için yalnızca gürültü azaldı. "
                      "Ek ayrıntı için kamerayı elinizde tutun, sahne sabit kalsın.",
                      "The camera barely moved, so only noise was reduced. "
                      "For extra detail hold the camera in your hand while keeping the scene still.")
        else:
            note = tr(f"{result.used} kare birleştirildi.", f"{result.used} frames combined.")
        SuperDialog(self, image, path, note).exec()

    def _save_image(self, image: QImage, suffix: str) -> Path | None:
        out_dir = user_dir("PICTURES", "Pictures") / "ThermalScope"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._flash(tr(f"Klasör oluşturulamadı: {exc}", f"Could not create folder: {exc}"))
            return None
        path = unique_path(out_dir, suffix)
        if not image.save(str(path)):
            self._flash(tr(f"Fotoğraf yazılamadı:\n{path}", f"Could not write image:\n{path}"))
            return None
        self._flash(tr(f"Kaydedildi:\n{path}", f"Saved:\n{path}"))
        return path

    def save_snapshot(self) -> None:
        if self._last_index is None or self._last_lut is None:
            self._flash(tr("Fotoğraf için önce kamerayı başlatın.",
                           "Start the camera first to take a photo."))
            return
        h, w = self._last_index.shape
        self._save_image(to_qimage(render_index(self._last_index, h * PHOTO_ZOOM, w * PHOTO_ZOOM, self._last_lut)),
                         ".png")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._retry_timer.stop()
        self.timer.stop()
        self.stop_capture()
        self.settings.save()
        super().closeEvent(event)


def apply_theme(app: QApplication) -> None:
    """Bütün pencerelerde (iletişim kutuları dahil) aynı koyu görünüm."""
    app.setStyle("Fusion")
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme"):           # Qt 6.8+: Windows başlık çubuğu da koyu olur
        hints.setColorScheme(Qt.ColorScheme.Dark)
    pal = QPalette()
    for role, color in (
        (QPalette.Window, C_PANEL), (QPalette.WindowText, C_TEXT), (QPalette.Base, C_FIELD),
        (QPalette.AlternateBase, C_PANEL), (QPalette.Text, C_TEXT), (QPalette.Button, C_FIELD),
        (QPalette.ButtonText, C_TEXT), (QPalette.Highlight, C_ACCENT), (QPalette.HighlightedText, "#1a1206"),
        (QPalette.ToolTipBase, C_FIELD), (QPalette.ToolTipText, C_TEXT), (QPalette.PlaceholderText, C_MUTED),
        (QPalette.Link, C_ACCENT),
    ):
        pal.setColor(role, QColor(color))
    app.setPalette(pal)
    app.setStyleSheet(APP_QSS)


def main() -> int:
    app = QApplication(sys.argv)
    saved = Settings.load()
    set_language(saved.language or detect_language())
    apply_qt_language(app)
    apply_theme(app)
    app.setApplicationName(APP_NAME)
    if not IS_WIN:
        app.setDesktopFileName("thermalscope")     # Wayland/GNOME'da ikon ve görev çubuğu eşleşmesi
    app.setWindowIcon(app_icon())
    materialize_icon_file()          # kısayol ikonu için ayar klasörüne kopyala
    if "--install-desktop" in sys.argv:
        if IS_WIN:
            print(tr("--install-desktop yalnızca Linux içindir.",
                     "--install-desktop is only for Linux."))
            return 1
        print(tr(f"Uygulama menüsü girdisi oluşturuldu: {install_desktop_entry()}",
                 f"Application menu entry created: {install_desktop_entry()}"))
        return 0
    win = MainWindow()
    win.show()

    if "--smoke" in sys.argv:
        def grab_and_quit() -> None:
            try:
                win.grab().save("smoke.png")
                Path("smoke_state.txt").write_text(win.status.text(), encoding="utf-8")
                dlg = AboutDialog(win)
                dlg.show()
                app.processEvents()
                dlg.grab().save("smoke_about.png")
                dlg.close()
            except Exception as exc:  # pragma: no cover
                Path("smoke_state.txt").write_text(f"error: {exc}", encoding="utf-8")
            app.quit()

        QTimer.singleShot(5000, grab_and_quit)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
