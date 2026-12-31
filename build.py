#!/usr/bin/env python3
"""
ThermalScope -> single-file (standalone) executable.

    python build.py

On Windows:  dist/ThermalScope.exe
On Linux:    dist/ThermalScope

IMPORTANT: No cross-compilation. Build the Windows exe on Windows and the Linux
binary on Linux (or let .github/workflows/build.yml build both on GitHub).

ffmpeg is downloaded automatically (static build) and embedded in the package,
so users do not need ffmpeg installed. To use your own ffmpeg, place it at
vendor/ffmpeg(.exe).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IS_WIN = os.name == "nt"


def _force_utf8_console() -> None:
    """Prevents UnicodeEncodeError with non-ASCII characters on stdout
    environments like Windows CI using cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


# Force console output to UTF-8.
_force_utf8_console()

EXE = "ffmpeg.exe" if IS_WIN else "ffmpeg"
VENDOR = ROOT / "vendor"
BASE = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
FFMPEG_URL = BASE + ("ffmpeg-master-latest-win64-gpl.zip" if IS_WIN
                     else "ffmpeg-master-latest-linux64-gpl.tar.xz")


def ensure_ffmpeg() -> None:
    target = VENDOR / EXE
    if target.is_file():
        print(f"[build] ffmpeg ready: {target}")
        return
    VENDOR.mkdir(exist_ok=True)
    archive = VENDOR / FFMPEG_URL.rsplit("/", 1)[1]
    print(f"[build] downloading ffmpeg: {FFMPEG_URL}")
    urllib.request.urlretrieve(FFMPEG_URL, archive)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            member = next(n for n in z.namelist() if n.endswith("/bin/" + EXE))
            with z.open(member) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive) as t:
            member = next(m for m in t.getmembers() if m.name.endswith("/bin/" + EXE))
            src = t.extractfile(member)
            assert src is not None
            with src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    target.chmod(0o755)
    archive.unlink()
    print(f"[build] ffmpeg extracted: {target} ({target.stat().st_size // 2**20} MB)")


def main() -> int:
    for need in ("ThermalScope.pyw", "uti_uvc.py", "uti256_usb.py", "palettes"):
        if not (ROOT / need).exists():
            sys.exit(f"[build] ERROR: '{need}' not found. build.py must be run in the "
                     f"original project folder ({ROOT}).")
    ensure_ffmpeg()
    sep = ";" if IS_WIN else ":"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
        "--name", "ThermalScope", "--noupx",                    # UPX: slow startup + antivirus false positives
        "--add-data", f"{ROOT / 'palettes'}{sep}palettes",      # palettes (if missing, app silently falls back to Gray)
        "--add-binary", f"{VENDOR / EXE}{sep}.",                # embedded ffmpeg
        "--collect-binaries", "usb1",                           # libusb (if installed)
        "--hidden-import", "uti_uvc", "--hidden-import", "uti256_usb",
    ]
    for mod in ("pygame", "qt_material", "yaml", "psutil", "tkinter", "matplotlib", "scipy", "pandas"):
        cmd += ["--exclude-module", mod]                         # unrelated modules leaking from the global environment
    if IS_WIN:
        cmd.append("--noconsole")
        ico = ROOT / "ThermalScope.ico"
        if ico.is_file():
            cmd += ["--icon", str(ico)]
        else:
            print("[build] WARNING: ThermalScope.ico missing, building with the default icon.")
    cmd.append(str(ROOT / "ThermalScope.pyw"))
    print("[build] " + " ".join(cmd))
    subprocess.check_call(cmd, cwd=ROOT)
    out = ROOT / "dist" / ("ThermalScope.exe" if IS_WIN else "ThermalScope")
    print(f"\n[build] DONE -> {out}  ({out.stat().st_size // 2**20} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
