#!/bin/bash
set -euo pipefail
umask 077

script_dir="$(cd "$(dirname "$0")" && pwd)"
app="${APPLE_PHOTOS_MCP_PHOTOKIT_APP:-$HOME/Applications/Apple Photos MCP PhotoKit.app}"
bundle_id="org.applephotosmcp.photokit-export"
sources=("$script_dir/photokit/PhotoKitExport.swift" "$script_dir/photokit/PhotoKitWorkspace.swift")
build_hash="$(cat "$script_dir/setup-photokit.sh" "${sources[@]}" | /usr/bin/shasum -a 256 | cut -d ' ' -f1)"
parent="$(dirname "$app")"
mkdir -p "$parent"
lock="$app.install-lock"
if ! mkdir "$lock"; then
  printf 'Another setup is using %s. Try again after it finishes.\n' "$app" >&2
  exit 1
fi

stage=""
request=""
cleanup() {
  if [[ -n "$request" ]]; then
    rm -rf "$request"
  fi
  if [[ -n "$stage" ]]; then
    if [[ -d "$stage/previous.app" && ! -e "$app" ]] && ! mv "$stage/previous.app" "$app"; then
      printf 'Previous helper retained at %s\n' "$stage/previous.app" >&2
    else
      rm -rf "$stage"
    fi
  fi
  rmdir "$lock"
}
trap cleanup EXIT

installed_hash=""
if [[ -e "$app" || -L "$app" ]]; then
  if [[ -L "$app" ]] ||
    [[ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$app/Contents/Info.plist" 2>/dev/null || true)" != "$bundle_id" ]]; then
    printf 'Unexpected app at %s\n' "$app" >&2
    exit 1
  fi
  installed_hash="$(/usr/libexec/PlistBuddy -c 'Print ApplePhotosMCPBuildHash' "$app/Contents/Info.plist" 2>/dev/null || true)"
fi

if [[ "$installed_hash" != "$build_hash" ]] || ! /usr/bin/codesign --verify "$app" 2>/dev/null; then
  stage="$(mktemp -d "$parent/.apple-photos-photokit-build.XXXXXX")"
  bundle="$stage/Apple Photos MCP PhotoKit.app"
  mkdir -p "$bundle/Contents/MacOS"
  cat >"$bundle/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "https://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>PhotoKitExport</string>
  <key>CFBundleIdentifier</key><string>org.applephotosmcp.photokit-export</string>
  <key>CFBundleName</key><string>Apple Photos MCP PhotoKit</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>ApplePhotosMCPPhotoKitProtocol</key><integer>2</integer>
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
  /usr/libexec/PlistBuddy -c "Add :ApplePhotosMCPBuildHash string $build_hash" "$bundle/Contents/Info.plist"
  /usr/bin/swiftc -parse-as-library -swift-version 5 -O \
    "${sources[@]}" -o "$bundle/Contents/MacOS/PhotoKitExport"
  /usr/bin/codesign --sign - --options runtime --entitlements "$stage/entitlements.plist" "$bundle"
  /usr/bin/codesign --verify "$bundle"
  if [[ -e "$app" ]]; then
    mv "$app" "$stage/previous.app"
    printf 'Helper rebuilt and re-signed. macOS may ask for Photos access again.\n'
  fi
  mv "$bundle" "$app"
fi

if [[ "${1:-}" == "--install-only" ]]; then
  printf 'Installed %s\n' "$app"
  exit
fi

temp_root="$(/usr/bin/getconf DARWIN_USER_TEMP_DIR)"
request="$(mktemp -d "${temp_root%/}/apple-photos-photokit-XXXXXX")"
printf 'Approve Apple Photos MCP PhotoKit if macOS requests Photos access.\n'
/usr/bin/open -n -W -a "$app" --args authorize "$request"
if [[ ! -s "$request/result.json" ]]; then
  printf 'The PhotoKit helper did not report an authorization result.\n' >&2
  exit 1
fi

status="$(/usr/bin/plutil -extract status raw -o - "$request/result.json")"
printf 'PhotoKit authorization: %s\n' "$status"
[[ "$status" == authorized || "$status" == limited ]]
printf 'Set APPLE_PHOTOS_MCP_ENABLE_PHOTOKIT=1 in the MCP server environment to enable exports.\n'
