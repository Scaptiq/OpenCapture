<p align="center">
  <img src="docs/assets/opencapture.svg" width="104" height="104" alt="">
</p>
<h1 align="center">OpenCapture</h1>
<p align="center"><strong>HDMI capture for Linux</strong></p>
<p align="center">
  <a href="https://github.com/Scaptiq/OpenCapture/releases">Download OpenCapture</a> ·
  <a href="#install-on-arch-or-cachyos">Install</a> ·
  <a href="#use-with-obs">Use with OBS</a> ·
  <a href="#capture-in-hdr10">HDR10</a> ·
  <a href="#contribute-device-support">Contribute</a>
</p>

OpenCapture is an open-source capture studio for Linux. Preview HDMI, monitor
stereo audio, and record SDR or HDR10 from one desktop app. Choose a standard
Linux V4L2 capture device or use the dedicated Elgato 4K X bridge. The 4K X
system bridge starts at boot so OBS can receive video with OpenCapture closed.

## What you can do

| Feature | In OpenCapture |
| --- | --- |
| Preview | Live picture, HDMI audio meter, playback monitoring, fullscreen, and PNG snapshots |
| Record | H.264 SDR or HEVC Main 10 HDR in MKV or MP4, with HDMI audio and a local recording library |
| Configure | Select capture presets, HDMI range, EDID source, hardware tone mapping, or USB speed. Enable or disable the 4K X's custom EDID preset. |
| Diagnose | See advertised USB modes, negotiated link speed, and frame rates along the preview and recording paths |
| Use OBS | Capture from the independent bridge in SDR or native HDR10 |

Choose **30 fps** or **60 fps** under **Signal → Preview rate** for the local
preview. The limit applies to both SDR and tone-mapped HDR preview. The
recording rate and independent OBS source follow their existing settings.

Choose **Video encoder** in **Recording settings**. **Automatic** tries compatible
GPU encoders and can fall back to the CPU before the first frame. You can also
choose **VA-API (AMD and Intel)**, **NVIDIA NVENC**, or **CPU**. A selected GPU
encoder requires support for the current capture mode. The recording panel shows
the encoder in use during capture. If the CPU cannot keep up with 4K HDR10, the
recording keeps the source timestamps and can have a variable frame rate.

Choose **MKV** to use a matching hardware encoder with HDR10 mastering-display
or content-light metadata. Matroska stores those values in the video track.
Select **Automatic** or **CPU** to preserve that metadata in an MP4 recording.
**Diagnostics → Capture** lists hardware encoder matches for the current signal
and selected container.

## Install on Arch or CachyOS

One OpenCapture package installs and updates the desktop app with its capture
library and HDR tools, device controls, diagnostics, the boot-time OBS bridge,
the native OBS SDR and HDR10 sources, and the HDR loopback driver.

1. Open the current preview and download the `opencapture-<version>-<release>-x86_64.pkg.tar.zst`
   file under **Assets**. [OpenCapture releases](https://github.com/Scaptiq/OpenCapture/releases)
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

The packaged bridge runs as **opencapture-bridge.service**. Updates can briefly
restart an active bridge as they migrate its service name. The package imports
previous capture settings when `/etc/opencapture/capture.conf` is absent.
The **Device settings** panel still controls the graphical presets.

HDMI audio uses the desktop session's existing PulseAudio or PipeWire
PulseAudio service. OpenCapture identifies the 4K X by its USB IDs when the
audio server provides them. The **HDMI audio** panel shows the left and right
channels separately. **Monitor** plays HDMI through the system's current sound
output and resumes after HDMI audio reconnects. OpenCapture remembers playback
volume and records HDMI in stereo at the source level. **Record HDMI audio** is on by
default for local recordings. OpenCapture writes silence until audio arrives,
including when a recording begins before the HDMI audio source appears. After audio arrives,
it waits for the same source if the connection drops. Clear **Record HDMI audio**
in **Recording settings** to save video only. For setup or device changes that
need administrator access, the desktop presents an authentication dialog.

## Choose a capture input

Select your card under **Capture input**. Standard Linux Video4Linux (V4L2)
devices use **Automatic** by default. In **Capture mode**, choose a resolution,
frame rate, and video format from the concrete modes the device reports. The
Signal panel shows the negotiated mode and the measured frame rate. OpenCapture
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

Select **Elgato 4K X bridge** to use the 4K X capture presets and hardware
controls. Standard V4L2 devices can also be opened directly in OBS. A device
that permits one application at a time may need to be closed in OpenCapture
before OBS can open it.

## Use with OBS

Restart OBS after installing OpenCapture and add **OpenCapture SDR** under
**Sources** in the Arch or CachyOS package of OBS Studio 33 or later. This
source waits for the bridge to publish video and reconnects when the signal or
capture mode changes. The bridge runs independently of the desktop app. Add the
card's HDMI audio as a separate OBS audio input.

The bridge is also available under **Video Capture Device (V4L2) → Elgato 4K X
(Bridge)**. When switching to **OpenCapture SDR**, remove existing V4L2 sources
that read that endpoint so the new source can claim it. In another scene, add
the existing **OpenCapture SDR** source.

For native HDR10 video in the Arch or CachyOS package of OBS Studio 33 or later:

1. Select an HDR10 capture preset in OpenCapture. The bridge keeps using the
   saved preset when you close the app.
2. Restart OBS after installing OpenCapture and add **OpenCapture HDR10** in
   **Sources**. This source uses the HDR10 resolution and frame rate from the
   bridge. To use it in another scene, add the existing source.
3. In **Settings → Advanced → Video**, select **P010**, **Rec. 2100 (PQ)** and
   **Limited**. Set the intended output resolution and frame rate in
   **Settings → Video**, and select a 10-bit HEVC or AV1 recording encoder.
   **OpenCapture SDR** provides a tone-mapped SDR signal when an HDR10 preset
   is active.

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

1. Enable HDR10 on your HDMI source and select **Automatic HDR10** or a
   fixed HDR10 preset. The 4K30, 1440p60, and 1080p120 HDR10 modes need
   a 10 Gbps USB link.
2. Record in OpenCapture to keep the 10-bit BT.2020/PQ video. The app preview,
   PNG snapshots, and standard OBS bridge use an SDR tone map.
3. To share an SDR version, open **Library** and select **Export SDR copy** on
   an HDR10 recording. The new MP4 keeps the source resolution, frame timing
   and audio. OpenCapture saves it next to the original.

For the capture card's own HDR-to-SDR conversion, use an SDR preset and set
**HDR to SDR tone mapping** to **On** in Device settings.

## Supported hardware and testing

See [capture devices](docs/CAPTURE_DEVICES.md) for documented hardware and
verification criteria. The dedicated OBS bridge targets the 4K X, and the
bridge CLI includes device controls for the 4K S.

CachyOS testing has covered graphical installation, SDR and HDR10 recording
with test signals, HDMI audio recovery with a test source, and independent
OBS capture through a temporary interruption. Native peak frame rates,
Radeon HEVC Main 10 throughput, and physical 4K X reconnect with a PS5
remain to be verified. VMware USB passthrough is disabled in our test VM
following Windows host crashes in its USB driver.

## Contribute device support

Share your card's model, whether it appears under **Capture input**, and the
modes you tested. Reports from OBS or other Linux capture apps are welcome.

- [Report a capture device](https://github.com/Scaptiq/OpenCapture/issues/new?template=capture-device.yml)
- [Contribution guide](CONTRIBUTING.md)

## Development

- [Capture engine, formats, and troubleshooting](docs/CAPTURE.md)
- [Bridge command-line reference](docs/CLI.md)
- [Arch package recipe](packaging/arch/PKGBUILD)
- [Development builds](https://github.com/Scaptiq/OpenCapture/actions/workflows/release.yml)

OpenCapture is an independent community project.
[License](LICENSE) · [Credits and third-party notices](NOTICE.md)
