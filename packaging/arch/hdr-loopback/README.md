# OpenCapture's P010 loopback patch

The [OpenCapture Arch package](../PKGBUILD) bundles v4l2loopback with the
[P010 patch](../p010.patch). It adds P010 to the available pixel formats, preserves
extended V4L2 colorimetry and marks the loaded module version with
`-opencapture`. DKMS builds the module using the installed kernel headers.

The package configures separate loopbacks for the OBS bridge, OpenCapture
preview, HDR conversion and tone-mapped SDR preview. See the [installation
guide](../../../README.md#install-on-arch-or-cachyos) for the upgrade from the
previous companion package.
