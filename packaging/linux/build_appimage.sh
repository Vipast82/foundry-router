#!/usr/bin/env bash
# Build FoundryClient-<version>-x86_64.AppImage from the PyInstaller bundle.
#   bash packaging/linux/build_appimage.sh 0.133.0      (run from the repo root, after
#   `pyinstaller packaging/foundry-client.spec --noconfirm`)
set -euo pipefail
VER="${1:?version}"
ROOT="$(pwd)"
APPDIR="$ROOT/dist/FoundryClient.AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp -a "$ROOT/dist/FoundryClient" "$APPDIR/usr/lib/foundry-client"
python - <<'PY'
from foundry_client.tray import icon_image
icon_image("ok", 256).save("dist/FoundryClient.AppDir/foundry-client.png")
PY
cp "$APPDIR/foundry-client.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/foundry-client.png"
cat > "$APPDIR/foundry-client.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Name=Foundry Client
Comment=Runs the Foundry automation stack (Kilo, coordinator, Rojo) with a tray icon
Exec=FoundryClient run
Icon=foundry-client
Categories=Development;
Terminal=false
DESK
cat > "$APPDIR/AppRun" <<'RUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
# v0.181.300: the first run (no client settings yet) opens the Setup wizard by itself
# (foundry-client run sees no client.toml); `run --setup` opens it any time
case "$1" in
  run|"") if [ $# -eq 0 ]; then set -- run; fi
          exec "$HERE/usr/lib/foundry-client/FoundryClient" "$@" ;;
  *)      exec "$HERE/usr/lib/foundry-client/foundry-client" "$@" ;;
esac
RUN
chmod +x "$APPDIR/AppRun"
# B16 (v0.181.300): appimagetool at a pinned release, checked against the SHA-256 GitHub
# publishes for that asset (AppImage/appimagetool 1.9.1), never "continuous"
APPIMAGETOOL_VERSION=1.9.1
APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
TOOL="$ROOT/dist/appimagetool-$APPIMAGETOOL_VERSION"
if [ ! -x "$TOOL" ] || ! echo "$APPIMAGETOOL_SHA256  $TOOL" | sha256sum -c - >/dev/null 2>&1; then
  curl -fsSL -o "$TOOL" "https://github.com/AppImage/appimagetool/releases/download/$APPIMAGETOOL_VERSION/appimagetool-x86_64.AppImage"
  echo "$APPIMAGETOOL_SHA256  $TOOL" | sha256sum -c - >/dev/null \
    || { rm -f "$TOOL"; echo "appimagetool $APPIMAGETOOL_VERSION does not match its pinned SHA-256: stopped" >&2; exit 1; }
  chmod +x "$TOOL"
fi
ARCH=x86_64 "$TOOL" --appimage-extract-and-run "$APPDIR" "$ROOT/dist/FoundryClient-$VER-x86_64.AppImage"
echo "built dist/FoundryClient-$VER-x86_64.AppImage"
