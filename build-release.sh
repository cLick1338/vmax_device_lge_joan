#!/bin/bash
# Vmax
set -eo pipefail

export VMAX_LEAN="${VMAX_LEAN:-true}" # lean by default: drop non-essential kernel/log debugging
delta= delta_base=
for arg; do
    case "$arg" in
        --fat) export VMAX_LEAN=false ;; # keep full kernel/log debugging
        --lean) export VMAX_LEAN=true ;;
        --delta) delta=1 ;; # only a small update for the connected phone's build
        --delta=?*) delta=1 delta_base="${arg#*=}" ;; # or for this build number
        *) echo "usage: $0 [--fat] [--delta[=BUILD]]" >&2; exit 2 ;;
    esac
done

cd "$(dirname "$(realpath "$0")")/../../.."
export LINEAGE_BUILDTYPE=RELEASE
# ccache only reaches the inline kernel build; makes lean<->full config switches cheap
if [ -z "$CCACHE_EXEC" ] && command -v ccache >/dev/null; then export CCACHE_EXEC="$(command -v ccache)"; fi
[ -n "$CCACHE_EXEC" ] && export USE_CCACHE=1
export PYTHONDONTWRITEBYTECODE=1
if [ -n "$delta" ]; then delta_base="$(python3 device/lge/joan/release.py delta-base $delta_base)"; fi
python3 device/lge/joan/release.py keys
source build/envsetup.sh
source vendor/lineage/vars/aosp_target_release
lunch "lineage_joan-${aosp_target_release}-${JOAN_BUILD_VARIANT:-userdebug}"
export BUILD_NUMBER="${BUILD_NUMBER:-$(date -u +%Y%m%d%H%M%S)}"
m "-j${JOAN_BUILD_JOBS:-$(nproc)}" target-files-package otatools
python3 device/lge/joan/release.py sign \
    "$OUT/obj/PACKAGING/target_files_intermediates/lineage_joan-target_files.zip" \
    "${JOAN_RELEASE_OUTPUT:-$OUT/release}" ${delta_base:+--delta-from "$delta_base"}
