# Capture devices

OpenCapture currently ships a dedicated desktop capture and OBS bridge path for
the Elgato Game Capture 4K X. It also includes CLI device controls for the 4K S.
General capture from Linux V4L2 devices is planned. Reports on capture cards from
any manufacturer can help identify the modes and behavior to support first.
[Report a capture device](https://github.com/Scaptiq/OpenCapture/issues/new?template=capture-device.yml)

## Evidence for a capture mode

| Report as | Evidence |
| --- | --- |
| **Advertised** | The kernel lists the pixel format, resolution and frame rate on a video capture node. |
| **Captured in Linux** | A named application and version received or recorded moving video at the reported mode. State separately whether HDMI audio worked. |
| **Verified in OpenCapture** | A named OpenCapture build captured the reported mode from the real device. Include the observed frame rate, any drops or repeats you checked, and whether HDMI audio arrived. |
| **Synthetic test** | A generated signal exercised part of the software pipeline. A device result needs a separate hardware run. |

List HDMI passthrough separately from captured video. For HDR, distinguish
whether the source reported HDR, whether the capture input exposed compatible
10-bit video and HDR color information, and whether the recording preserved
it. Report unknown values as unknown.

## Gather details

If the card appears in OpenCapture, start with **Diagnostics → Copy diagnostics**.
You can also use the observed settings in another Linux app such as OBS. If you
have the optional Linux video utilities, these read-only commands show device
capabilities. Replace `/dev/videoX` with the card's video capture node.

~~~sh
uname -r
v4l2-ctl --list-devices
v4l2-ctl --device=/dev/videoX --info
v4l2-ctl --device=/dev/videoX --list-formats-ext
~~~

Some cards expose both a video node and a metadata node. If audio is in scope,
include whether the card appears as an input in the Linux sound settings and
whether it delivers sound in the capture app. For recorded HDR, a tool such as
MediaInfo or FFprobe can report the codec, bit depth, color primaries and
transfer characteristic. Share only relevant excerpts. Redact serial numbers,
hostnames and private paths.

## How wider device support should work

The planned shared Linux path discovers V4L2 capture nodes, lets the user select
their card, and offers the modes it advertises. Standard USB Video Class (UVC)
devices use the same path as other devices exposed through V4L2. The desktop
can then share preview, recording and diagnostics code across manufacturers.
The user should be able to select the matching Linux audio input if the
video/audio pairing is ambiguous.

Device-specific features such as EDID, firmware controls or a dedicated USB
transport belong in a separate adapter. An adapter should be selected using
verified identifiers, expose its own capabilities, and leave the standard path
usable for devices without that adapter. When proposing support, start with a
device report and an independently reproducible mode.
[Contribution guide](../CONTRIBUTING.md)
