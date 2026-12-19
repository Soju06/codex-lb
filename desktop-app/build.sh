#!/bin/bash
set -euo pipefail

source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
output_dir="${1:-$source_dir/../build}"
mkdir -p "$output_dir"
output_dir="$(cd "$output_dir" && pwd)"
app="$output_dir/Codex LB.app"

if [[ -e "$app" || -L "$app" ]]; then
    printf 'An app already exists at %s\nChoose a different output directory.\n' "$app" >&2
    exit 1
fi

staging_dir="$(mktemp -d "$output_dir/.codex-lb-app.XXXXXXXX")"
trap 'rm -rf "$staging_dir"' EXIT
staged_app="$staging_dir/Codex LB.app"
mkdir -p "$staged_app/Contents/MacOS"
cp "$source_dir/Info.plist" "$staged_app/Contents/Info.plist"
xcrun --sdk macosx swiftc -target "$(uname -m)-apple-macosx13.0" \
    -parse-as-library -O -warnings-as-errors \
    "$source_dir/CodexLBApp.swift" -o "$staged_app/Contents/MacOS/CodexLB"
codesign --force --sign - "$staged_app"
# Publish the signed bundle only if the destination is still unused.
xcrun --sdk macosx swift -e '
import Darwin
if renamex_np(CommandLine.arguments[1], CommandLine.arguments[2], UInt32(RENAME_EXCL)) != 0 {
    perror(CommandLine.arguments[2])
    exit(1)
}
' "$staged_app" "$app"
printf '%s\n' "$app"
