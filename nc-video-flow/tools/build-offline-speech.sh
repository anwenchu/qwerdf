#!/bin/bash
set -eu
source_dir="$(cd "$(dirname "$0")" && pwd)"
target_dir="${1:-$source_dir/../work/OfflineSpeech.app}"
mkdir -p "$target_dir/Contents/MacOS" /private/tmp/video-flow-swift-cache /private/tmp/video-flow-clang-cache
CLANG_MODULE_CACHE_PATH=/private/tmp/video-flow-clang-cache swiftc -module-cache-path /private/tmp/video-flow-swift-cache \
  "$source_dir/OfflineSpeech.swift" -framework Foundation -framework Speech -o "$target_dir/Contents/MacOS/OfflineSpeech"
cat > "$target_dir/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.video-flow.offline-speech</string>
<key>CFBundleExecutable</key><string>OfflineSpeech</string>
<key>CFBundleName</key><string>OfflineSpeech</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>NSSpeechRecognitionUsageDescription</key><string>仅在你主动启用时，在本机转录短剧音频以辅助核对台词。</string>
</dict></plist>
EOF
/usr/bin/codesign --force --sign - "$target_dir" >/dev/null 2>&1
echo "$target_dir/Contents/MacOS/OfflineSpeech"
