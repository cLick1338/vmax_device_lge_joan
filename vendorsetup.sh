# Vmax
# Loaded by build/envsetup.sh, so module builds and build-release.sh use the same settings.
# Changing one of these forces a near-full rebuild.
export VMAX_LEAN="${VMAX_LEAN:-true}" # drop non-essential kernel/log debugging
export LINEAGE_BUILDTYPE=RELEASE
# ccache only reaches the inline kernel build; makes lean<->full config switches cheap
if [ -z "$CCACHE_EXEC" ] && command -v ccache >/dev/null; then export CCACHE_EXEC="$(command -v ccache)"; fi
if [ -n "$CCACHE_EXEC" ]; then export USE_CCACHE=1; fi
