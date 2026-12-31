#!/usr/bin/env bash
# Build ClassicDrop.app (PyInstaller --onedir --windowed), ad-hoc sign it and pack a DMG.
# Usage: bash build_mac.sh [python]   — run from the repo root on macOS.
set -euo pipefail

PYTHON="${1:-python3}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

VERSION="$("$PYTHON" -c "from version import __version__; print(__version__)")"
ARCH="$(uname -m)"; if [ "$ARCH" = "x86_64" ]; then ARCH="x64"; fi   # DMG naming: arm64 or x64

# Bundled FFmpeg comes from the imageio-ffmpeg mac wheel for this arch.
ENCODER="$("$PYTHON" - <<'PY'
from pathlib import Path
import imageio_ffmpeg, platform, sys
arch = "aarch64" if platform.machine() == "arm64" else "x86_64"
hits = list((Path(imageio_ffmpeg.__file__).parent / "binaries").glob(f"ffmpeg-macos-{arch}-*"))
if not hits:
    sys.exit("Install the imageio-ffmpeg macOS wheel for this architecture.")
print(hits[0])
PY
)"

# Application icon: derive an .icns from the Windows .ico with Pillow (no committed binary).
ICON="$ROOT/build/ClassicDrop.icns"
mkdir -p "$ROOT/build" "$ROOT/dist"
"$PYTHON" - "$ICON" <<'PY'
import sys
from PIL import Image
icon = Image.open("ClassicDrop.ico")
size = max(icon.info.get("sizes", {(256, 256)}))
icon.size = size
icon.save(sys.argv[1], sizes=[(s, s) for s in (16, 32, 64, 128, 256, 512)])
PY

PYI_ARGS=(
    -m PyInstaller --noconfirm --onedir --windowed --noupx
    --name ClassicDrop --paths "$ROOT/vendor"
    --workpath "$ROOT/build" --specpath "$ROOT/build" --distpath "$ROOT/dist"
    --icon "$ICON"
    --add-data "$ROOT/assets/support_qr.png:assets"
    --add-data "$ROOT/LICENSE:licenses"
    --add-data "$ROOT/vendor/COPYING.md:licenses"
    --add-data "$ROOT/vendor/PATCHES.md:licenses"
    --add-data "$ROOT/vendor/iPodDB/iTunesDB/writer/calcHashAB.NOTICE:licenses"
    --add-data "$ROOT/licenses/OpenCC-LICENSE.txt:licenses"
    --add-data "$ROOT/vendor/iPodDB/iTunesDB/writer/calcHashAB.wasm.b64:iPodDB/iTunesDB/writer"
    --add-binary "$ENCODER:imageio_ffmpeg/binaries"
    --hidden-import imageio_ffmpeg.binaries
    --collect-binaries wasmtime
    --collect-data certifi
)
for dist in mutagen imageio-ffmpeg pycryptodome pillow wasmtime whenever tkinterdnd2 tzdata certifi; do
    PYI_ARGS+=(--copy-metadata "$dist")
done
"$PYTHON" "${PYI_ARGS[@]}" "$ROOT/app.py"

APP="$ROOT/dist/ClassicDrop.app"
PLIST="$APP/Contents/Info.plist"
MIN_MACOS="12.0"
if [ "$ARCH" = "x64" ]; then MIN_MACOS="10.13"; fi
"$PYTHON" - "$PLIST" "$VERSION" "$MIN_MACOS" <<'PY'
import os, plistlib, sys
path, version, min_macos = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "rb") as f:
    info = plistlib.load(f)
# Permission prompts in English, with Chinese in zh-Hans.lproj. Listing both localizations also lets the
# system's own panels (open/save, permission prompts) follow the Mac's language.
prompts = {
    "en": {"volumes": "ClassicDrop needs to read and write the library and songs on your iPod.",
           "folders": "Used to choose music files to send to your iPod."},
    "zh-Hans": {"volumes": "ClassicDrop 需要读写 iPod 上的曲库和歌曲。",
                "folders": "用于选择要传入 iPod 的音乐文件。"},
}
KEYS = {"NSRemovableVolumesUsageDescription": "volumes", "NSDocumentsFolderUsageDescription": "folders",
        "NSDownloadsFolderUsageDescription": "folders", "NSDesktopFolderUsageDescription": "folders"}
info.update(CFBundleIdentifier="io.github.pretenderlu.classicdrop", CFBundleShortVersionString=version,
            CFBundleVersion=version.split("-")[0],  # numbers only; the short version keeps "-beta.1"
            CFBundleDisplayName="ClassicDrop", NSHighResolutionCapable=True,
            LSMinimumSystemVersion=min_macos, CFBundleDevelopmentRegion="en",
            CFBundleLocalizations=list(prompts),
            **{key: prompts["en"][name] for key, name in KEYS.items()})
with open(path, "wb") as f:
    plistlib.dump(info, f)
resources = os.path.join(os.path.dirname(path), "Resources")
for language, texts in prompts.items():
    folder = os.path.join(resources, f"{language}.lproj")
    os.makedirs(folder, exist_ok=True)
    lines = [f'"{key}" = "{texts[name]}";' for key, name in KEYS.items()]
    with open(os.path.join(folder, "InfoPlist.strings"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
PY

# Ad-hoc signature only; the DMG still needs the Gatekeeper workaround in README.
codesign --force --deep --sign - "$APP"

DMG="$ROOT/dist/ClassicDrop-macOS-$ARCH-v$VERSION.dmg"
STAGING="$ROOT/build/dmg-staging"
rm -rf "$STAGING"
mkdir -p "$STAGING"
cp -R "$APP" "$STAGING/"
ln -s /Applications "$STAGING/Applications"
hdiutil create -volname ClassicDrop -srcfolder "$STAGING" -format UDZO -ov "$DMG"
echo "Built $DMG"
