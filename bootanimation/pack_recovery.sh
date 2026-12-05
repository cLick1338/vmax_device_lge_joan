#!/bin/bash
# Vmax
# Recovery copy of pack.sh: export 30 full-size PNGs without bootanimation ZIP cropping.
# PNGQUANT=/path/to/pngquant: use the boot animation's quality 90-100 palette compression.
set -euo pipefail

if [ "$#" -ne 2 ]; then
    printf 'Usage: %s <render dir> <output images dir>\n' "$0" >&2
    exit 2
fi
render=$1
output=$2
quantizer=${PNGQUANT:-$(command -v pngquant || true)}
if [ -n "$quantizer" ]; then
    "$quantizer" --version >/dev/null
fi
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
quantized=0
before_bytes=0
after_bytes=0

for ((frame=0; frame<30; frame++)); do
    printf -v name 'loop%05d.png' "$frame"
    if [ "$(identify -format '%wx%h' "$render/$name")" != '800x800' ]; then
        printf 'Expected an 800x800 frame: %s\n' "$render/$name" >&2
        exit 1
    fi
    convert "$render/$name" -alpha off -depth 8 "PNG24:$staging/$name"
    before_bytes=$((before_bytes + $(stat -c %s "$staging/$name")))
    if [ -n "$quantizer" ]; then
        if "$quantizer" --quality=90-100 --speed 1 --strip --force \
                --output "$staging/$name" "$staging/$name" 2>/dev/null; then
            quantized=$((quantized + 1))
        fi
    fi
    after_bytes=$((after_bytes + $(stat -c %s "$staging/$name")))
done
mkdir -p "$output"
cp "$staging"/loop*.png "$output/"
printf 'Exported 30 recovery frames to %s (%d quantized, %d RGB; %d -> %d bytes)\n' \
    "$output" "$quantized" "$((30 - quantized))" "$before_bytes" "$after_bytes"
