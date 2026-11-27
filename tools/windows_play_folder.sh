#!/bin/bash
# Windows (MSYS2 UCRT64): a folder to play from by double-clicking vacuum.exe, from this checkout's build.
#   tools/windows_play_folder.sh <game files folder> [out folder, default "../LM2 Recomp": beside the checkout]
# The game files folder is the one with exefs/ and romfs/ in it. Run `make` first (the game code, build/lm2game.dll).
# The out folder gets: a release exe (no console window; the log is lm2recomp.log next to it), the game code, the
# DLLs both load (MSYS2's: for this machine, not for handing out - `make dist` is the release), the fonts and icon,
# and extracted/ with links (junctions) to the game files' exefs/ and romfs/ - nothing is copied or changed there.
# It is the data folder too (runtime/paths.h): saves and settings stay in it; the first time, those of build/ (where
# `build/lm2recomp.exe` keeps them) are copied in. Run it again after a new build: everything else is kept.
set -euo pipefail
[ $# -ge 1 ] || { echo "usage: $0 <game files folder> [out folder]"; exit 1; }
GAME=$1
OUT=${2:-../LM2 Recomp}
[ -f "$GAME/exefs/main" ] && [ -d "$GAME/romfs" ] || { echo "$GAME has no exefs/main and romfs/"; exit 1; }
[ -f build/lm2game.dll ] || { echo "no build/lm2game.dll: run make first"; exit 1; }

make -j"$(nproc)" B=build/win-play RELEASE=1 build/win-play/lm2recomp.exe
mkdir -p "$OUT"
cp build/win-play/lm2recomp.exe build/lm2game.dll build/lm2game.dll.id "$OUT/"
# vacuum.exe: a launcher with the icon that starts lm2recomp.exe (the game code links to the exe by that name)
windres -I docs/icon -i runtime/platform/windows.rc -o build/win-play/vacuum_rc.o
clang -O2 -mwindows -o "$OUT/vacuum.exe" tools/vacuum_launcher.c build/win-play/vacuum_rc.o
rm -f "$OUT/Play LM2 Recomp (text flicker test).bat"
printf '%s\r\n' '@echo off' 'rem Double-click vacuum.exe, or this, to play.' 'cd /d "%~dp0"' \
    'start "" "%~dp0vacuum.exe"' > "$OUT/Play LM2 Recomp.bat"
# the DLLs the exe loads from MSYS2 (vulkan-1.dll comes with the graphics driver)
ldd build/win-play/lm2recomp.exe | awk '(/ucrt64/ || /clangarm64/) && !/vulkan-1/ {print $3}' | sort -u | while read -r f; do cp -u "$f" "$OUT/"; done
cp docs/icon/icon_1024.png "$OUT/icon.png"
cp third_party/fonts/Baloo2/Baloo2-SemiBold.ttf third_party/fonts/DejaVu/DejaVuSans.ttf \
   third_party/fonts/DejaVu/DejaVuSans-Bold.ttf "$OUT/"

# the game files: linked, not copied
mkdir -p "$OUT/extracted"
for d in exefs romfs; do
    [ -e "$OUT/extracted/$d" ] || powershell.exe -NoProfile -Command "New-Item -ItemType Junction -Path '$(cygpath -aw "$OUT/extracted/$d")' -Target '$(cygpath -aw "$GAME/$d")'" >/dev/null
done

# saves and settings: build/'s, the first time only
[ -e "$OUT/save" ] || { [ -d build/save ] && cp -R build/save "$OUT/save"; } || true
[ -e "$OUT/lm2recomp.ini" ] || { [ -f build/lm2recomp.ini ] && cp build/lm2recomp.ini "$OUT/"; } || true
echo "$OUT/vacuum.exe"
