#!/usr/bin/env bash
# 编译三 AI 桌宠，装到 ~/Applications/AI桌宠.app。只用系统自带的 Swift 命令行工具，不需要 Xcode。
# 用法：bash build.sh            编译并安装
#       bash build.sh --no-install  只编译到 pet/build
set -euo pipefail
cd "$(dirname "$0")"
APP_NAME="AI桌宠"
OUT="build/${APP_NAME}.app"
rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
swiftc -O -swift-version 5 -target "$(uname -m)-apple-macos13.0" \
  Sources/*.swift -o "$OUT/Contents/MacOS/AIPet"
cp Resources/*.png "$OUT/Contents/Resources/"
cat > "$OUT/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>${APP_NAME}</string>
  <key>CFBundleDisplayName</key><string>三 AI 桌宠</string>
  <key>CFBundleIdentifier</key><string>com.aiworkflow.pet</string>
  <key>CFBundleExecutable</key><string>AIPet</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
PLIST
codesign --force --sign - "$OUT" >/dev/null 2>&1 || true
echo "编译好了：$OUT"
if [[ "${1:-}" != "--no-install" ]]; then
  DEST="$HOME/Applications/${APP_NAME}.app"
  mkdir -p "$HOME/Applications"
  # 同名位置已有东西但不是桌宠：不动它，免得误删
  if [[ -e "$DEST" ]] && [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$DEST/Contents/Info.plist" 2>/dev/null)" != "com.aiworkflow.pet" ]]; then
    echo "$DEST 已存在且不是桌宠，没有覆盖。请先移走它再安装。" >&2; exit 1
  fi
  # 先复制到旁边，成功了再替换，复制失败时旧版还在
  STAGE="$HOME/Applications/.${APP_NAME}.app.new"
  rm -rf "$STAGE"
  cp -R "$OUT" "$STAGE"
  pkill -x AIPet 2>/dev/null || true
  rm -rf "$DEST"
  mv "$STAGE" "$DEST"
  echo "已安装：$DEST"
fi
