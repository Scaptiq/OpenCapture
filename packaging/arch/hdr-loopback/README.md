# P010 loopback for OpenCapture HDR

This Arch/CachyOS package provides the `v4l2loopback-dkms` dependency with P010
support for the 10-bit HDR path. It builds the same `v4l2loopback` kernel module.
The patch adds P010 to the advertised pixel formats, preserves extended V4L2
colorimetry, and marks the loaded module version with `-opencapture`.
The companion also adds dedicated loopbacks for HDR conversion and the SDR
preview so that OpenCapture and OBS can read separately.

Build the companion package with `makepkg` from this directory. Install the
resulting package through a graphical package manager's local-package installer
and confirm replacement of the standard `v4l2loopback-dkms` package. Headers
matching the active kernel are required for DKMS to build the module.

Save and close any active captures and restart Linux normally after the
installation. The running kernel keeps the old module in memory until reboot.
OpenCapture's system bridge starts as usual when Linux boots.
