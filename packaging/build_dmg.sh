#!/bin/bash
# Build a double-clickable macOS installer: PyInstaller binary -> .pkg -> .dmg
#
#   ./packaging/build_dmg.sh
#
# Optional signing (otherwise the build is unsigned and Gatekeeper will warn;
# users right-click -> Open to get past it):
#   DEVELOPER_ID_APP="Developer ID Application: You (TEAMID)" \
#   DEVELOPER_ID_INSTALLER="Developer ID Installer: You (TEAMID)" \
#   ./packaging/build_dmg.sh
set -euo pipefail

VERSION="${VERSION:-0.1.0}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="$ROOT/build"
PKG_ID="com.agent-bridge.pkg"
PYINSTALLER="${PYINSTALLER:-$BUILD/venv/bin/pyinstaller}"

say() { printf "\n\033[1m==> %s\033[0m\n" "$1"; }

[ -x "$PYINSTALLER" ] || {
    echo "PyInstaller not found at $PYINSTALLER"
    echo "Create the build venv first:"
    echo "  /usr/bin/python3 -m venv build/venv && build/venv/bin/pip install pyinstaller"
    exit 1
}

say "Cleaning"
rm -rf "$BUILD/dist" "$BUILD/work" "$BUILD/pkgroot" "$BUILD/stage" \
       "$BUILD/payload.pkg" "$BUILD/distribution.xml"
mkdir -p "$ROOT/dist"

say "Building the binary (PyInstaller)"
"$PYINSTALLER" \
    --noconfirm --clean --log-level WARN \
    --name agent-bridge \
    --onedir --console \
    --distpath "$BUILD/dist" \
    --workpath "$BUILD/work" \
    --specpath "$BUILD" \
    --paths "$ROOT" \
    --hidden-import agent_bridge.bot \
    --hidden-import agent_bridge.va_watch \
    --hidden-import agent_bridge.cli \
    --hidden-import agent_bridge.envfile \
    --hidden-import agent_bridge.backends \
    "$ROOT/packaging/entry.py"

BINARY="$BUILD/dist/agent-bridge/agent-bridge"
[ -x "$BINARY" ] || { echo "build failed: $BINARY missing"; exit 1; }
echo "built: $(file -b "$BINARY" | head -c 70)"

if [ -n "${DEVELOPER_ID_APP:-}" ]; then
    say "Signing the binary"
    codesign --force --deep --options runtime --timestamp \
        --sign "$DEVELOPER_ID_APP" "$BUILD/dist/agent-bridge"
fi

say "Assembling the package payload"
mkdir -p "$BUILD/pkgroot/usr/local/agent-bridge"
cp -R "$BUILD/dist/agent-bridge/." "$BUILD/pkgroot/usr/local/agent-bridge/"
chmod -R go-w "$BUILD/pkgroot/usr/local/agent-bridge"
chmod +x "$ROOT/packaging/scripts/preinstall" "$ROOT/packaging/scripts/postinstall"

say "pkgbuild"
pkgbuild \
    --root "$BUILD/pkgroot" \
    --scripts "$ROOT/packaging/scripts" \
    --identifier "$PKG_ID" \
    --version "$VERSION" \
    --install-location / \
    "$BUILD/payload.pkg" >/dev/null
echo "payload.pkg: $(du -h "$BUILD/payload.pkg" | cut -f1)"

say "productbuild"
sed "s/VERSION/$VERSION/" "$ROOT/packaging/distribution.xml" > "$BUILD/distribution.xml"
mkdir -p "$BUILD/stage"
PKG_OUT="$BUILD/stage/Install agent-bridge.pkg"
productbuild \
    --distribution "$BUILD/distribution.xml" \
    --resources "$ROOT/packaging/resources" \
    --package-path "$BUILD" \
    "$PKG_OUT" >/dev/null

if [ -n "${DEVELOPER_ID_INSTALLER:-}" ]; then
    say "Signing the installer"
    productsign --sign "$DEVELOPER_ID_INSTALLER" "$PKG_OUT" "$PKG_OUT.signed"
    mv "$PKG_OUT.signed" "$PKG_OUT"
    if [ -n "${NOTARY_PROFILE:-}" ]; then
        say "Notarizing (this takes a few minutes)"
        xcrun notarytool submit "$PKG_OUT" --keychain-profile "$NOTARY_PROFILE" --wait
        xcrun stapler staple "$PKG_OUT"
    fi
fi

say "Staging the disk image"
cp "$ROOT/packaging/uninstall.command" "$BUILD/stage/Uninstall agent-bridge.command"
chmod +x "$BUILD/stage/Uninstall agent-bridge.command"
cat > "$BUILD/stage/READ ME FIRST.txt" <<EOF
agent-bridge $VERSION — talk to Claude Code from Telegram
=========================================================

INSTALL
  Double-click "Install agent-bridge.pkg".

  If macOS says the package is from an unidentified developer:
  right-click it -> Open -> Open. (This build is not signed with an
  Apple Developer ID.)

WHAT YOU NEED
  1. A Telegram bot token — message @BotFather, send /newbot.
  2. Claude Code installed on this Mac, plus a token from:
       claude setup-token

SECURITY — PLEASE READ
  Claude runs here unattended with NO permission prompts: it can run any
  shell command as you. The Telegram allowlist is the only gate. Allowlist
  only your own Telegram user ID. Never put the bot in a group chat.

AFTER INSTALLING
  Message your bot once; it replies with your user ID. Then:
     agent-bridge config TELEGRAM_ALLOWED_USER_IDS=<that id>
     agent-bridge restart

  Other commands:
     agent-bridge status | logs -f | stop | restart | config

UNINSTALL
  Double-click "Uninstall agent-bridge.command".
EOF

say "hdiutil"
DMG="$ROOT/dist/agent-bridge-$VERSION.dmg"
rm -f "$DMG"
hdiutil create \
    -volname "agent-bridge $VERSION" \
    -srcfolder "$BUILD/stage" \
    -ov -format UDZO \
    "$DMG" >/dev/null

say "Done"
echo "$DMG"
du -h "$DMG" | cut -f1
