#!/bin/bash
# Builds LMStudioConfig.app for Apple silicon, then signs and notarizes the download.
#   PYTHON_HOME  a relocatable CPython (python-build-standalone) to put inside the app
#   SIGN         a signing identity; without it the app is only good for testing on this Mac
#   NOTARY       a profile saved with "xcrun notarytool store-credentials"; without it no notarizing
#   EXTRA_TAGS, LDFLAGS   for the UI check and the update rehearsal
set -euo pipefail
cd "$(dirname "$0")"
: "${PYTHON_HOME:?}"
export PATH="/usr/local/go/bin:$HOME/go/bin:/opt/homebrew/bin:$PATH" MACOSX_DEPLOYMENT_TARGET=12.0 CGO_ENABLED=1
version=$(plutil -extract info.productVersion raw -o - wails.json)
app=build/bin/LMStudioConfig.app

mkdir -p build dist
cp packaging/icon.png build/appicon.png
wails build -clean -skipbindings -platform darwin/arm64 -tags "bundled${EXTRA_TAGS:+,$EXTRA_TAGS}" -ldflags "${LDFLAGS:-}"
plist="$app/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string ai.digitalgods.lmstudioconfig "$plist"
plutil -replace CFBundleDisplayName -string lmstudio.config "$plist"
plutil -replace CFBundleName -string lmstudio.config "$plist"
plutil -replace LSMinimumSystemVersion -string 12.0 "$plist"
plutil -replace NSLocalNetworkUsageDescription -string "Finds and talks to LM Studio on your other computers." "$plist"

sdk="$app/Contents/Resources/sdk"
mkdir -p "$sdk"
ditto "$PYTHON_HOME" "$sdk/python"
lib=$(echo "$sdk"/python/lib/python3.*)
"$sdk/python/bin/python3" -m pip install -q --disable-pip-version-check --no-compile --only-binary :all: --target "$lib/site-packages" -r requirements-worker.txt
rm -rf "$lib"/{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3} "$lib"/site-packages/pip* "$lib"/config-* "$sdk"/python/{include,share} \
  "$sdk"/python/lib/{tcl*,tk*,itcl*,thread*,pkgconfig,libtcl*,libtk*} "$lib"/lib-dynload/_tkinter* "$lib"/site-packages/bin
find "$sdk/python/bin" -mindepth 1 ! -name 'python3*' -delete
rm -f "$sdk"/python/bin/*-config
find "$sdk" -name __pycache__ -type d -prune -exec rm -rf {} +
mkdir "$sdk/lmconfig"
cp lmconfig/*.py lmconfig/catalogue.json "$sdk/lmconfig/"
cp tools/sdk_worker.py "$sdk/"
python3 tools/notices.py dist/NOTICES.txt
cp LICENSE "$app/Contents/Resources/LICENSE.txt"
cp dist/NOTICES.txt "$app/Contents/Resources/"

# Every program and library inside is signed before the app that holds it.
sign() { if [ -n "${SIGN:-}" ]; then codesign --force --options runtime --timestamp --sign "$SIGN" "$@"; else codesign --force --sign - "$@"; fi; }
find "$sdk" -type f -print0 | while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q Mach-O; then sign "$f" 2>/dev/null || { echo "Signing failed: $f"; exit 1; }; fi
done
sign "$app"
codesign --verify --deep --strict "$app"
[ -n "${SIGN:-}" ] || { echo "Test build ready: $app"; exit 0; }

dmg="dist/LMStudioConfig-$version-macos-arm64.dmg"
stage=$(mktemp -d)
ditto "$app" "$stage/LMStudioConfig.app"
ln -s /Applications "$stage/Applications"
rm -f "$dmg"
hdiutil create -quiet -volname lmstudio.config -srcfolder "$stage" -format UDZO "$dmg"
rm -rf "$stage"
codesign --sign "$SIGN" --timestamp "$dmg"
[ -n "${NOTARY:-}" ] || { echo "Signed: $dmg"; exit 0; }
xcrun notarytool submit "$dmg" --keychain-profile "$NOTARY" --wait
xcrun stapler staple "$dmg"
spctl --assess --type open --context context:primary-signature --verbose "$dmg"
echo "Ready: $dmg"
