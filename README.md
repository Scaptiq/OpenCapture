<p align="center">
  <img src="docs/assets/opencapture.svg" width="128" height="128" alt="OpenCapture logo">
</p>
<h1 align="center">OpenCapture</h1>
<p align="center"><strong>HDMI capture for Linux. Plug in your console, see it, record it.</strong></p>
<p align="center">
  <a href="https://github.com/Scaptiq/OpenCapture/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/Scaptiq/OpenCapture?include_prereleases&label=release&color=e5484d"></a>
  <a href="LICENSE"><img alt="License: GPL-3.0" src="https://img.shields.io/badge/license-GPL--3.0-3d8bfd"></a>
  <img alt="Linux x86_64" src="https://img.shields.io/badge/platform-Linux%20x86__64-23262c">
</p>
<p align="center">
  <a href="#install">Install</a> ·
  <a href="#use-with-obs">OBS</a> ·
  <a href="#capture-in-hdr10">HDR10</a> ·
  <a href="#supported-hardware-and-testing">Hardware</a> ·
  <a href="#contribute-device-support">Contribute</a>
</p>

OpenCapture is an open-source capture app for Linux. It shows your HDMI source
with sound, records SDR or true 10-bit HDR10, and feeds OBS. It works with
standard Linux (V4L2) capture cards and has a dedicated driver bridge for the
**Elgato 4K X** that gets 4K60 and 4K HDR10 out of the card.

## Highlights

- **Follows your console.** With the Elgato 4K X, OpenCapture reads what the
  HDMI source sends (resolution, frame rate, HDR, device name) the same way
  Elgato's own software does. The capture mode switches by itself: 4K60 for SDR,
  4K30 HDR10 for HDR, or 4K60 SDR if you choose **Convert to SDR**.
- **Low latency preview.** The picture goes straight to the GPU; GTK tone maps
  HDR10 for SDR screens. Fullscreen shows nothing but the picture.
- **Real HDR10 recording.** HEVC Main 10 with BT.2020/PQ and mastering metadata
  through NVENC, VA-API (AMD/Intel) or the CPU, in MKV or MP4.
- **OBS without the app.** A system bridge starts at boot and publishes SDR and
  native HDR10 sources for OBS Studio, even with OpenCapture closed.
- **Simple by default.** Sound on, one level meter, three quality steps.
  Encoders, capture modes and diagnostics live under **Advanced**.

## Install

### AppImage (any distribution)

Download `OpenCapture-<version>-x86_64.AppImage` from the
[releases](https://github.com/Scaptiq/OpenCapture/releases), make it executable
and run it:

```sh
chmod +x OpenCapture-*-x86_64.AppImage
./OpenCapture-*-x86_64.AppImage
```

The AppImage brings Python, GTK 4 and GStreamer with it and works with any
V4L2 capture card. The Elgato 4K X bridge, its loopback driver and the OBS
sources run as system services, so they come with the Arch package. Run the
bridge tools from the AppImage with `./OpenCapture-*.AppImage --bridge --help`.

### Arch Linux and CachyOS (full setup)

One package installs the app, the Elgato 4K X bridge, the HDR tools, the OBS
SDR and HDR10 sources and the HDR loopback driver.

1. Download `opencapture-<version>-<release>-x86_64.pkg.tar.zst` from the
   [releases](https://github.com/Scaptiq/OpenCapture/releases).
2. Open **Octopi** and install the kernel headers that match your running
   kernel. On CachyOS, you can get Octopi from Shelly.
3. If Octopi lists a separately installed **opencapture-v4l2loopback-dkms**
   or **v4l2loopback-dkms**, select it for removal. If an older OpenCapture
   installation depends on that package, select **opencapture** as well.
   Right-click the selection, choose **Remove**, then **Apply** and **Yes**.
4. Choose **File &rarr; Install local package…**, select the downloaded
   OpenCapture file, and choose **Yes**.
5. Restart Linux to load the driver built by DKMS, then open **OpenCapture**
   from the application menu.

Or from a terminal: `sudo pacman -U opencapture-*-x86_64.pkg.tar.zst`.

The packaged bridge runs as **opencapture-bridge.service**. The package imports
previous capture settings when `/etc/opencapture/capture.conf` is absent.

## Using OpenCapture

The side panel shows what is connected and keeps the everyday choices in one
place:

| Section | What it does |
| --- | --- |
| Source | The connected device in plain words, for example *PlayStation 5 · 4K · 59.94 fps · HDR*. With the 4K X, **HDR games** chooses **Keep HDR** (true HDR10, 4K at 30 fps) or **Convert to SDR** (the card tone maps, 4K at 60 fps). |
| Sound | **Hear game sound** plays HDMI audio on this computer. **Include sound in recordings** is on by default. |
| Recordings | **Smaller**, **Balanced** or **Best** quality, and the folder recordings go to. |
| Advanced | Capture input and mode, audio input, preview rate, format and encoder, device settings and diagnostics. |

The bar under the picture has the volume and level meter, **Snapshot**,
**Record** with the running time, the free disk space and **Fullscreen**.
Double-click the picture or press **F11** for fullscreen; **Esc** leaves it.
**Library** lists your recordings. Shortcuts: **Ctrl+Shift+R** record,
**Ctrl+Shift+S** snapshot, **Ctrl+L** library.

### Recording details

Choose **Video encoder** in **Advanced → Recording format and encoder**.
**Automatic** tries compatible GPU encoders and can fall back to the CPU before
the first frame. You can also choose **VA-API (AMD and Intel)**, **NVIDIA
NVENC**, or **CPU**. If the CPU cannot keep up with 4K HDR10, the recording
keeps the source timestamps and can have a variable frame rate.

Choose **MKV** to use a matching hardware encoder with HDR10 mastering-display
or content-light metadata. Select **Automatic** or **CPU** to preserve that
metadata in an MP4 recording.

HDMI audio uses the desktop session's PulseAudio or PipeWire service.
OpenCapture records HDMI in stereo at the source level and writes silence until
audio arrives, including when a recording begins before the HDMI audio source
appears. If the connection drops, it waits for the same source.

### HDMI signal detection (Elgato 4K X)

The bridge polls the card once per second with the same read-only commands
Elgato's software uses and publishes the result in `/run/opencapture/signal`.
Read it yourself with:

```sh
sudo opencapture-bridge --device 4k-x --signal
# 3840x2160p@59.94 Hz HDR10 from SCEI PS5
```

With the **Match source** preset (the default) the bridge reopens the capture
in the matching mode when the source changes.

## Choose a capture input

Open **Advanced** and select your card under **Capture input**. Standard Linux Video4Linux (V4L2)
devices use **Automatic** by default. In **Capture mode**, choose a resolution,
frame rate, and video format from the concrete modes the device reports. The
**Advanced** section shows the negotiated mode and the measured frame rate. OpenCapture
remembers the choice for that device when it reconnects to the same port.
Choose **Automatic** again if the selected mode stops working or the device
only reports ranges.

Open **Device settings** while the input is open to adjust the standard image
controls the device reports, such as brightness and contrast. **Load defaults**
fills in the driver's default values. Use **Apply changes** to send the values
to the device and see what it accepted. Adjustment is paused during recording.

For these devices, use **Audio input** to choose the card's Linux audio source.
**Automatic (same device)** uses an audio source only when it can match one
unambiguous source on the same USB device. Choose the appropriate source
manually if your card exposes more than one or uses a separate audio device.

Select **Elgato 4K X bridge** to use the 4K X capture presets, signal
detection and hardware controls. Standard V4L2 devices can also be opened directly in OBS. A device
that permits one application at a time may need to be closed in OpenCapture
before OBS can open it.

## Use with OBS

Restart OBS after installing OpenCapture and add **OpenCapture** under
**Sources** (Arch or CachyOS package of OBS Studio 33 or later). This is the
lowest-latency way to use the card in OBS:

- It reads the bridge directly and without OBS's frame buffering.
- When the source sends HDR, it passes the HDR10 picture to OBS. On an SDR
  canvas OBS tone maps it on the GPU, so the bridge's separate SDR conversion
  (about two frames of delay) is skipped.
- It waits for the bridge, follows signal and mode changes, and runs
  independently of the desktop app.

Add the card's HDMI audio as a separate OBS audio input. To use the source in
another scene, add the existing **OpenCapture** source.

The bridge also appears as **Video Capture Device (V4L2) → Elgato 4K X
(Bridge)** for OBS and other apps. That device carries tone-mapped SDR while the
source sends HDR, and OBS buffers V4L2 sources by default. If you use it, turn
off **Use buffering** in its properties. OpenCapture's internal devices are
read-only and do not show up in device lists.

For HDR10 output in OBS, set **Settings → Advanced → Video** to **P010**,
**Rec. 2100 (PQ)** and **Limited**, set the output resolution and frame rate in
**Settings → Video**, and select a 10-bit HEVC or AV1 recording encoder. Scenes
that still contain the earlier **OpenCapture HDR10** or **OpenCapture SDR**
sources keep working.

To change the shared preset, open **Device settings**, select **Capture preset**
and a new value, then select **Apply setting**. End any recording before
applying a change. If a standard V4L2 source holds the old loopback format,
remove or close that source so the bridge can retry. On a 5 Gbps link, 4K SDR options
include uncompressed 4K30 or 4K60, 4K120, and 4K144 over MJPEG when advertised
by the card. Uncompressed 4K60 and the highest HDR10 presets require a 10 Gbps
link. OpenCapture checks known USB speeds before applying those presets. Set the
intended recording frame rate in OBS.
[Elgato's capture format matrix](https://help.elgato.com/hc/en-us/articles/23479175821069-Elgato-Game-Capture-4K-X-Supported-Resolutions-and-Frame-Rates)

If the 4K X reconnects at 5 Gbps with a saved 10 Gbps preset, the bridge tries an
advertised mode in the same dynamic range. It prefers uncompressed 4K30 as the
fallback for uncompressed 4K60 to preserve the OBS pixel format. OpenCapture
shows when a fallback is active and keeps the saved preset for the next reconnect.

Use **Device settings → Read current settings** to read the card's firmware,
USB mode, HDMI range, and hardware HDR tone mapping. End any recording first.
The read briefly pauses an active bridge so the app can access the USB controls.

Open **Diagnostics** and select **USB modes** to see which formats,
resolutions, and frame rates the card currently advertises. **Capture** shows
the V4L2 buffers received before decoding, decoded frames, and frames accepted
by the active preview sink. The preview sink rate is subject to the preview
limit and measures the feed to GTK. The 4K X bridge also reports USB transfer
rate, complete frames assembled, and writes to its primary loopback.

During recording, OpenCapture shows the rate of encoded frames sent to the
file muxer. Diagnostics reports when the recording feed queue filled up and
how many frames were dropped or repeated farther along the recording path.

If an interrupted recording leaves a partial file, select **Recover copy** in
**Library** to save any playable video and audio as a separate recording. The
partial file stays in the capture folder. MP4 recovery requires a readable index.

**OBS and driver** shows whether the bridge is enabled at boot, the status of
the independent HDR tone mapper, the installed and loaded loopback module, and
the current modes of the named V4L2 devices. **Copy diagnostics** includes all
three views so you can share a setup or capture problem.

## Capture in HDR10

1. Enable HDR10 on your HDMI source. With **Match source** and **Keep HDR**,
   OpenCapture switches to HDR10 by itself. You can also pick **Automatic
   HDR10** or a fixed HDR10 preset. The 4K30, 1440p60, and 1080p120 HDR10
   modes need a 10 Gbps USB link.
2. Record in OpenCapture to keep the 10-bit BT.2020/PQ video. The app preview,
   PNG snapshots, and standard OBS bridge use an SDR tone map.
3. To share an SDR version, open **Library** and select **Export SDR copy** on
   an HDR10 recording. The new MP4 keeps the source resolution, frame timing
   and audio. OpenCapture saves it next to the original.

For the capture card's own HDR-to-SDR conversion choose **Convert to SDR**
under **HDR games**. With a fixed SDR preset, set **HDR to SDR tone mapping**
to **On** in Device settings instead.

## Supported hardware and testing

See [capture devices](docs/CAPTURE_DEVICES.md) for documented hardware and
verification criteria. The dedicated OBS bridge targets the 4K X, and the
bridge CLI includes device controls for the 4K S.

Tested on CachyOS with an Elgato 4K X on a 10 Gbps port and a PlayStation 5:
4K60 SDR without gaps, 4K30 HDR10 (P010), live HDR10 MKV recording with NVENC
and VA-API, HDMI signal detection, graphical installation, HDMI audio recovery
and independent OBS capture through an interruption. Radeon HEVC Main 10
throughput and physical reconnects remain to be verified.

## Contribute device support

Share your card's model, whether it appears under **Capture input**, and the
modes you tested. Reports from OBS or other Linux capture apps are welcome.

- [Report a capture device](https://github.com/Scaptiq/OpenCapture/issues/new?template=capture-device.yml)
- [Contribution guide](CONTRIBUTING.md)

## About the 4K X protocol

The 4K X has no public control documentation. OpenCapture talks to it through
the card's USB control interface using command IDs and response layouts that
were worked out for interoperability: from the earlier
[elgato4k-linux](https://github.com/13bm/elgato4k-linux) project, from
analysing how Elgato's Windows software talks to the card, and from checking
every field against live responses. OpenCapture contains no Elgato code,
firmware or other files, and only sends commands known to be safe. Signal
detection uses read-only queries.

OpenCapture is an independent project and is not affiliated with or endorsed
by Elgato or Corsair. Elgato and 4K X are trademarks of Corsair Memory, Inc.

## Development

- [Capture engine, formats, and troubleshooting](docs/CAPTURE.md)
- [Bridge command-line reference](docs/CLI.md)
- [Arch package recipe](packaging/arch/PKGBUILD)
- [AppImage build script](packaging/appimage/build.sh)
- [Development builds](https://github.com/Scaptiq/OpenCapture/actions/workflows/release.yml)

OpenCapture is an independent community project.
[License](LICENSE) · [Credits and third-party notices](NOTICE.md)
