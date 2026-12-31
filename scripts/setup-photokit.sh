#!/bin/bash
set -euo pipefail
umask 077

script_dir="$(cd "$(dirname "$0")" && pwd)"
app="${APPLE_PHOTOS_MCP_PHOTOKIT_APP:-$HOME/Applications/Apple Photos MCP PhotoKit.app}"
bundle_id="org.applephotosmcp.photokit-export"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT

if [[ ! -e "$app" ]]; then
  bundle="$stage/Apple Photos MCP PhotoKit.app"
  mkdir -p "$bundle/Contents/MacOS" "$(dirname "$app")"
  cat >"$bundle/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "https://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>PhotoKitExport</string>
  <key>CFBundleIdentifier</key><string>org.applephotosmcp.photokit-export</string>
  <key>CFBundleName</key><string>Apple Photos MCP PhotoKit</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
  <key>NSPhotoLibraryUsageDescription</key>
  <string>Apple Photos MCP reads Live Photo resources from your iCloud Shared Albums to export them to a folder you choose.</string>
</dict>
</plist>
PLIST
  cat >"$stage/entitlements.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "https://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.personal-information.photos-library</key><true/>
</dict>
</plist>
PLIST
  /usr/bin/swiftc -parse-as-library -swift-version 5 -O \
    "$script_dir/photokit/PhotoKitExport.swift" -o "$bundle/Contents/MacOS/PhotoKitExport"
  /usr/bin/codesign --sign - --options runtime --entitlements "$stage/entitlements.plist" "$bundle"
  /usr/bin/codesign --verify "$bundle"
  mv "$bundle" "$app"
fi

installed_id="$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$app/Contents/Info.plist")"
if [[ "$installed_id" != "$bundle_id" ]]; then
  printf 'Unexpected app at %s\n' "$app" >&2
  exit 1
fi

if [[ "${1:-}" == "--install-only" ]]; then
  printf 'Installed %s\n' "$app"
  exit
fi

printf 'Approve Apple Photos MCP PhotoKit in the macOS Photos access prompt.\n'
/usr/bin/open -n -W -a "$app" --args authorize "$stage/authorization.json"
if [[ ! -s "$stage/authorization.json" ]]; then
  printf 'The PhotoKit helper did not report an authorization result.\n' >&2
  exit 1
fi

status="$(/usr/bin/plutil -extract status raw -o - "$stage/authorization.json")"
printf 'PhotoKit authorization: %s\n' "$status"
[[ "$status" == authorized || "$status" == limited ]]
printf 'Set APPLE_PHOTOS_MCP_ENABLE_PHOTOKIT=1 in the MCP server environment to enable exports.\n'
