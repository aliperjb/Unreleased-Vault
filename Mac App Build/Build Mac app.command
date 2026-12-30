#!/bin/bash
# ---------------------------------------------------------------------------
#  Unreleased Vault - build the Mac app
#
#  Double-click this file. It makes "Unreleased Vault.app" and a .dmg you can
#  hand to anyone, in the "Mac App Build/output" folder next to this script.
#
#  Needs: macOS 10.13+ and Python 3.9 or newer (python.org or Homebrew).
#  Everything else is downloaded into a private build folder; nothing is
#  installed into your system Python.
# ---------------------------------------------------------------------------
set -u
cd "$(dirname "$0")" || exit 1
HERE="$(pwd -P)"
SRC="$(cd .. && pwd -P)"
[ -f "$SRC/app.py" ] || { [ -d "../Unreleased Vault" ] && SRC="$(cd "../Unreleased Vault" && pwd -P)"; }
OUT="$HERE/output"
WORK="$HOME/Library/Application Support/Unreleased Vault/build-work"
APPNAME="Unreleased Vault"
QUIET="${1:-}"

say() { [ "$QUIET" = "quiet" ] || printf '%s\n' "$*"; }
die() { printf '\n!! %s\n\n' "$*"; [ "$QUIET" = "quiet" ] || { printf 'Press return to close.'; read -r _; }; exit 1; }

say ""
say "  Unreleased Vault - Mac build"
say "  ============================"
say ""

# --- find a usable Python -------------------------------------------------
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  p="$(command -v "$c" 2>/dev/null)" || continue
  "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' 2>/dev/null && { PY="$p"; break; }
done
[ -n "$PY" ] || die "Python 3.9 or newer is needed. Install it from python.org, then run this again."
say "  Python:  $PY  ($("$PY" -c 'import platform;print(platform.python_version())'))"
say "  Source:  $SRC"

for f in app.py vault.py deepsearch.py dupes.py index.html "Unreleased Vault.pyw"; do
  [ -f "$SRC/$f" ] || die "Missing $f in $SRC - keep this folder inside the app folder."
done

# --- one build at a time --------------------------------------------------
mkdir -p "$WORK" || die "Couldn't create the build folder."
LOCK="$WORK/build.lock"
if mkdir "$LOCK" 2>/dev/null; then
  trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM
else
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +45 2>/dev/null)" ]; then
    rmdir "$LOCK" 2>/dev/null; mkdir "$LOCK" 2>/dev/null
    trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM
  else
    say "  Another build is already running. Nothing to do."; exit 0
  fi
fi

# --- private environment --------------------------------------------------
VENV="$WORK/venv"
if [ ! -x "$VENV/bin/python" ]; then
  say "  Creating the build environment (first run only)..."
  "$PY" -m venv "$VENV" || die "Couldn't create the build environment."
fi
VPY="$VENV/bin/python"
say "  Fetching build tools (this can take a few minutes the first time)..."
"$VPY" -m pip install -q --upgrade pip wheel >/dev/null 2>&1
"$VPY" -m pip install -q --upgrade pyinstaller yt-dlp imageio-ffmpeg numpy || die "Couldn't download the build tools. Check your internet connection."

# --- the icon -------------------------------------------------------------
ICON="$SRC/icon_vault.icns"
[ -f "$ICON" ] || ICON=""

# PyInstaller wants a .py entry point
cp "$SRC/Unreleased Vault.pyw" "$WORK/main.py" || die "Couldn't stage the launcher."

VER="$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$SRC/app.py" | head -1)"
say "  Building version ${VER:-?} ..."

rm -rf "$WORK/build" "$WORK/dist"
# The launcher is the entry point, but it loads app/vault/deepsearch/dupes at run
# time, so PyInstaller never sees THEIR imports and leaves out what only they use
# (difflib, heapq, http.server and a dozen more). Putting the source folder on the
# analysis path and naming the four modules makes PyInstaller follow their imports
# properly, so the list stays correct by itself as the code changes.
ARGS=(
  --noconfirm --clean --windowed --onedir
  --name "$APPNAME"
  --distpath "$WORK/dist" --workpath "$WORK/build" --specpath "$WORK"
  --osx-bundle-identifier "app.unreleasedvault"
  --paths "$SRC"
  --hidden-import app --hidden-import vault --hidden-import deepsearch --hidden-import dupes
  --collect-all yt_dlp
  --hidden-import tkinter --hidden-import ssl --hidden-import sqlite3
  --hidden-import numpy
)
[ -n "$ICON" ] && ARGS+=(--icon "$ICON")
for f in app.py vault.py deepsearch.py dupes.py index.html icon.png icon_small.png icon_vault.icns; do
  [ -f "$SRC/$f" ] && ARGS+=(--add-data "$SRC/$f:.")
done
"$VPY" -m PyInstaller "${ARGS[@]}" "$WORK/main.py" || die "The build failed. The messages above say why."

APP="$WORK/dist/$APPNAME.app"
[ -d "$APP" ] || die "The build finished but produced no app bundle."

# --- version numbers Finder can see --------------------------------------
PL="$APP/Contents/Info.plist"
if [ -n "$VER" ] && [ -f "$PL" ]; then
  /usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VER" "$PL" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string $VER" "$PL" 2>/dev/null
  /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $VER" "$PL" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $VER" "$PL" 2>/dev/null
fi

# --- sign it (stops the "damaged and can't be opened" error) ---------------
# macOS Sequoia+ refuses to run *downloaded* apps with no signature at all and
# calls them "damaged". An ad-hoc signature (--sign -) needs no Apple account,
# costs nothing, and is enough for the app to launch through the normal
# right-click -> Open flow. The quarantine notice still shows once - that is
# normal for any app without a paid Apple Developer certificate.
say "  Signing the app (ad-hoc)..."
codesign --force --deep --sign - "$APP" 2>&1 | tail -2 || say "  (signing failed - continuing unsigned)"
# verify the signature actually took
if codesign --verify --deep "$APP" >/dev/null 2>&1; then
  say "  Signature OK."
else
  say "  (signature did not verify - continuing anyway)"
fi

# --- hand it over ---------------------------------------------------------
mkdir -p "$OUT"
rm -rf "$OUT/$APPNAME.app"
cp -R "$APP" "$OUT/$APPNAME.app" || die "Couldn't copy the app into the output folder."

DMG="$OUT/Unreleased Vault.dmg"
if command -v hdiutil >/dev/null 2>&1; then
  say "  Packing the disk image..."
  STAGE="$WORK/dmg"; rm -rf "$STAGE"; mkdir -p "$STAGE"
  cp -R "$APP" "$STAGE/" && ln -s /Applications "$STAGE/Applications"
  rm -f "$DMG"
  hdiutil create -volname "$APPNAME" -srcfolder "$STAGE" -ov -quiet -format UDZO "$DMG" \
    && say "  Disk image ready." || say "  (Couldn't make the .dmg - the .app above still works.)"
  rm -rf "$STAGE"
fi

printf '%s' "${VER:-?}" > "$OUT/built_version.txt"
say ""
say "  Done."
say "    App:  $OUT/$APPNAME.app"
[ -f "$DMG" ] && say "    DMG:  $DMG"
say ""
say "  Note: the app is signed ad-hoc, but not with a paid Apple certificate, so"
say "  the first time anyone opens it macOS still asks for confirmation."
say "  Right-click the app and choose Open, then Open again. Once only."
say ""
[ "$QUIET" = "quiet" ] || { printf 'Press return to close.'; read -r _; }
