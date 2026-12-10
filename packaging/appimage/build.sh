#!/bin/sh
# Build a universal OpenCapture AppImage.
#
# quick-sharun (https://github.com/pkgforge-dev/Anylinux-AppImages) bundles
# Python, GTK 4, GStreamer and every library they load, so the AppImage runs
# on any x86_64 Linux distribution. Build it in a clean Arch Linux container
# (see .github/workflows/release.yml) so only the needed Python packages and
# GStreamer plugins end up inside.
#
# Usage: packaging/appimage/build.sh [output directory]
set -eu

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$(mkdir -p "${1:-$PWD}" && cd "${1:-$PWD}" && pwd)
WORK=${WORK:-$(mktemp -d)}
QUICK_SHARUN_URL=${QUICK_SHARUN_URL:-https://raw.githubusercontent.com/pkgforge-dev/Anylinux-AppImages/main/useful-tools/quick-sharun.sh}

if [ -z "${VERSION:-}" ]; then
    VERSION=$(sed -n 's/^pkgver=//p' "$ROOT/packaging/arch/PKGBUILD")-$(sed -n 's/^pkgrel=//p' "$ROOT/packaging/arch/PKGBUILD")
fi

cd "$WORK"
rm -rf AppDir
export APPDIR="$WORK/AppDir"
mkdir -p "$APPDIR/share/opencapture" "$APPDIR/bin"

# The bridge binary provides --diagnose, --capture-modes and the 4K X controls.
if [ ! -x "$ROOT/target/release/opencapture-bridge" ]; then
    (cd "$ROOT" && cargo build --release --locked)
fi

# Application code. The system services (bridge, HDR conversion, loopback
# driver) need root and stay in the distribution package.
cp "$ROOT"/desktop/*.py "$APPDIR/share/opencapture/"
mkdir -p "$APPDIR/share/opencapture/icons"
cp "$ROOT/docs/assets/opencapture.svg" "$APPDIR/share/opencapture/icons/io.github.scaptiq.OpenCapture.svg"

cat > "$APPDIR/AppRun.sh" <<'EOF'
#!/bin/sh
set -e
export PATH="$APPDIR/bin:$PATH"
case "${1:-}" in
    --bridge)
        shift
        exec "$APPDIR/bin/opencapture-bridge" "$@"
        ;;
esac
exec "$APPDIR/bin/python3" "$APPDIR/share/opencapture/opencapture.py" "$@"
EOF
chmod +x "$APPDIR/AppRun.sh"

sed 's/^Exec=.*/Exec=opencapture/' "$ROOT/desktop/io.github.scaptiq.OpenCapture.desktop" > io.github.scaptiq.OpenCapture.desktop
cp "$ROOT/docs/assets/opencapture.svg" io.github.scaptiq.OpenCapture.svg

curl -fsSL -o quick-sharun "$QUICK_SHARUN_URL"
chmod +x quick-sharun

export DESKTOP="$WORK/io.github.scaptiq.OpenCapture.desktop"
export ICON="$WORK/io.github.scaptiq.OpenCapture.svg"
export MAIN_BIN=python3
export DEPLOY_PYTHON=1 DEPLOY_GTK=1 DEPLOY_GSTREAMER=1 DEPLOY_PULSE=1 DEPLOY_OPENGL=1 DEPLOY_VULKAN=1
export STRACE_BINARY=python3
export STRACE_FLAGS="$APPDIR/share/opencapture/opencapture.py"
export OUTNAME="OpenCapture-$VERSION-x86_64.AppImage"
export OUTPATH="$OUT"

./quick-sharun \
    "$ROOT/target/release/opencapture-bridge" \
    /usr/lib/libgudev-1.0.so* \
    /usr/lib/libgtk-4.so*

# Keep only the Python packages the app imports.
for site in "$APPDIR"/lib/python3*/site-packages; do
    [ -d "$site" ] || continue
    find "$site" -mindepth 1 -maxdepth 1 \
        ! -name 'gi' ! -name 'cairo' ! -name 'PyGObject*' ! -name 'pygobject*' ! -name 'pycairo*' \
        -exec rm -rf {} +
done

./quick-sharun --make-appimage
echo "Built $OUT/$OUTNAME"
