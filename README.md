# OpenCapture

**Open-source HDMI capture for Linux**

OpenCapture is an independent project based on [elgato4k-linux](https://github.com/13bm/elgato4k-linux). The goal is a desktop app for previewing and recording HDMI sources and configuring the capture card from one window.

OpenCapture includes a GTK desktop app, a Rust capture engine, hardware controls for the Elgato 4K X and 4K S, and an OBS bridge for the 4K X. The maintenance commands below use the `elgato4k-linux` CLI.

Download the x86-64 desktop package named
`opencapture-<version>-<release>-x86_64.pkg.tar.zst` from an OpenCapture
release. [GitHub Releases](https://github.com/Scaptiq/elgato4k-linux/releases)

In your graphical package manager, install the headers that match the running
kernel so DKMS can build the loopback module. In Octopi, choose **File →
Install local package**, select the downloaded desktop package, and confirm the
transaction. The package adds OpenCapture to the application menu and enables
the OBS bridge at boot. If the preview device is unavailable after installation
or after an upgrade that changes the loopback, restart Linux to load the module
built by DKMS. The package backs up the stock files
from the legacy CLI installer and preserves capture settings. Device settings
use the desktop administrator prompt.

OpenCapture uses your desktop's existing audio server. HDMI audio works with
PulseAudio or the PipeWire PulseAudio service. Both options are listed in the
graphical package manager if your installation needs one.

Use **Device settings** to choose an automatic or fixed capture preset
for both OpenCapture and OBS. Applying a preset restarts the bridge. Choose
**Automatic** to return to the bridge's normal configuration.
For SDR capture, the high-frame-rate presets include 1080p240, 1440p144,
and 4K144 over MJPEG. Availability depends on the modes advertised by the
connected card. To record at those rates in OBS, select MJPEG in the V4L2 source
and configure the matching resolution and frame rate in OBS.
[Elgato capture format matrix](https://help.elgato.com/hc/en-us/articles/23479175821069-Elgato-Game-Capture-4K-X-Supported-Resolutions-and-Frame-Rates)

Press **Record** to save video and available HDMI audio. The toolbar shows the
elapsed time and current file size. **Recording settings** lets you choose the
save folder, video quality, and container for the next recording. SDR uses
H.264 and HDR10 uses HEVC Main 10. MKV uses Opus audio and MP4 uses AAC audio.
For local recordings, **Diagnostics** shows video queue drops where GStreamer
reports them, plus frames dropped or repeated during timing adjustment. The
counts are available during and after the recording.

On native Linux, OpenCapture automatically tries NVIDIA NVENC or VA-API for
both SDR and HDR10 recording. On Arch and CachyOS, AMD graphics use the Mesa
VA-API driver (`mesa`) and NVIDIA NVENC uses `nvidia-utils`. If no hardware
encoder supports the incoming mode, OpenCapture encodes with x264 for SDR or
x265 for HDR10. The recording profile shows the active encoder.

Use **Snapshot** to save a PNG at the bridge's video resolution, including
during a recording. **Library** lists recent recordings and snapshots in your
current save folder and opens them with your default apps. Turn on **Monitor**
to listen to HDMI audio through your desktop output. The monitoring volume
only changes local playback. If the audio source connects later, it becomes
available automatically. A recording keeps the tracks it had when it started.
If HDMI audio disconnects during a recording, video continues and the next
recording can include the reconnected audio. Press **F11** to enlarge the preview.

### Capture HDR10 from the 4K X

1. Download `opencapture-v4l2loopback-dkms-*-any.pkg.tar.zst` from the same
   OpenCapture release. Install it through **File → Install local package** in
   Octopi, confirm the replacement of `v4l2loopback-dkms`, and restart Linux.
   [HDR loopback details](packaging/arch/hdr-loopback/README.md)
2. Set the HDMI source to HDR10. In **Device settings**, select **Automatic
   HDR10** or a fixed HDR10 preset and apply it. The bridge disables hardware
   tone mapping for HDR10 capture. 4K30, 1440p60, and 1080p120 HDR10 need the
   10 Gbps USB mode. See the [4K X capture format matrix](https://help.elgato.com/hc/en-us/articles/23479175821069-Elgato-Game-Capture-4K-X-Supported-Resolutions-and-Frame-Rates).
3. Use **Record** to save 10-bit BT.2020/PQ video. The app preview, PNG
   snapshots, and standard OBS bridge use an SDR tone map. The HDR recording
   keeps the original dynamic range. OpenCapture uses x265 to preserve mastering
   display and light-level metadata when the input supplies it. The 4K X bridge
   labels the P010 signal as PQ based on the selected HDR10 preset.

To use the card's hardware HDR-to-SDR conversion, select an SDR preset and
apply **HDR to SDR tone mapping · On**. An applied device setting restarts the
system bridge and can interrupt preview and OBS.

For a VMware test with the 4K X connected to the Windows host, OBS can send
HEVC Main 10 and AAC in MPEG-TS to UDP port 24581 on the guest's VMnet address.
Set the OBS keyframe interval to one second for a short wait when starting a
recording. The guest receiver runs with the desktop user's audio and video
permissions and takes its VMnet address through `--listen`. Start it from
`/usr/lib/opencapture/vmnet_ingress.py` using Python. Keep USB passthrough
disabled for this setup. OpenCapture shows **Source quality** while the relay
is present. Both MKV and MP4 retain the source HEVC and AAC streams. Preview
decoding and tone mapping run separately from the recording path.

## Desktop roadmap

The 4K X bridge is a system service. Once installed, it starts at boot before
desktop login and retries when the card reconnects. OBS can use the bridge
without launching OpenCapture. Closing the desktop app must leave the bridge
and any active OBS capture running.

The supported desktop workflow must work without a terminal. The Linux package
installs the bridge and its dependencies. The app shows whether the bridge is
waiting for the card, opening a stream, delivering video, or retrying after an
error. **Diagnostics** shows the bridge output rate and capture errors separately
from the app's preview, and **Copy diagnostics** copies the current report.
When a device setting requires administrator access, use the desktop
authentication prompt. Keep ordinary preview and recording unprivileged.

1. **Preview.** Detect the 4K X, show the negotiated USB speed and available modes, and display live video with an audio meter. Show received frame rate separately from the selected mode.
2. **Record.** Show capture and encoder drop counts and validate sustained 1080p60 and 4K60 on native Linux.
3. **Configure.** Bring the existing card controls into a device panel. Keep settings that interrupt capture, such as a USB mode change, behind a clear confirmation.
4. **Expand.** Verify high frame rate, HDR, and hardware encoding on native systems, then package the app for more Linux distributions.

The bridge service owns the physical video stream. It sends copies of the video
to **Elgato 4K X (Bridge)** for OBS and **OpenCapture Preview** for the
desktop app, which also uses the card's audio input. Launching the app,
opening its preview, or starting its recording must preserve the active bridge
mode. A device change that requires restarting capture must be explicit.

Before releasing the desktop app, verify that OBS receives live frames after a
reboot without ever opening the app, that opening and closing the app during an
OBS recording does not interrupt video, and that the bridge resumes delivering
frames after a USB reconnect. Check whether OBS automatically reopens the source
after a reconnect separately.

> ⚠️ **Disclaimer**: This is an unofficial, community-developed tool. It is not affiliated with, endorsed by, or supported by Elgato/Corsair.

## Features

- ✅ **HDR Tone Mapping** - Enable/disable HDR to SDR tone mapping
- ✅ **HDMI Color Range** - Fix color range mismatches (Auto/Expand/Shrink)
- ✅ **EDID Source Control** - Select EDID mode (Display/Merged/Internal)
- ✅ **Custom EDID** - Enable/disable custom EDID preset (4K X only)
- ✅ **USB Speed Switching** - Switch between 5Gbps and 10Gbps modes (4K X only)
- ✅ **Audio Input Selection** - Switch between HDMI embedded and analog audio (4K S only)
- ✅ **Video Scaler** - Enable/disable video scaling (4K S only)
- ✅ **Firmware Version** - Read firmware version from device
- ✅ **Status Reading** - Read back current settings from both 4K X and 4K S
- ✅ **Auto-detection** - Automatically detects 4K X or 4K S across all USB speed modes

## Supported Devices

| Device | USB VID:PID | Speed Mode | Protocol | Status |
|--------|-------------|------------|----------|--------|
| Elgato 4K X | `0fd9:009b` | 10Gbps / SuperSpeed+ (USB 3.2) | UVC Extension Unit | ✅ Supported |
| Elgato 4K X | `0fd9:009c` | 5Gbps / SuperSpeed (USB 3.1) | UVC Extension Unit | ✅ Fully tested |
| Elgato 4K X | `0fd9:009d` | USB 2.0 | UVC Extension Unit | ✅ Supported |
| Elgato 4K S | `0fd9:00af` | USB 3.0 | HID Output Reports | ✅ Fully tested |
| Elgato 4K S | `0fd9:00ae` | USB 2.0 | HID Output Reports | ✅ Supported |

> **Note:** The 4K X changes its PID depending on the active USB speed mode. If your device shows a different PID than expected, it's likely in a different speed mode. Use `--usb-speed` to switch modes.

## CLI installation

### Prerequisites

- Rust toolchain (install from [rustup.rs](https://rustup.rs))
- libusb development files
- Root/sudo access (or udev rules)

**Install dependencies:**

```bash
# Ubuntu/Debian
sudo apt-get install libusb-1.0-0-dev

# Fedora/RHEL
sudo dnf install libusb1-devel

# Arch
sudo pacman -S libusb
```

### Build from source

```bash
# Build the release binary from your OpenCapture checkout
cargo build --release

# Install system-wide and enable automatic plug-and-play capture bridge (4K X)
sudo cp target/release/elgato4k-linux /usr/local/bin/
sudo elgato4k-linux --install
```

> `--install` configures `udev`, `uvcvideo nodrop=0`, `v4l2loopback` (`/dev/video10` labeled `Elgato 4K X (Bridge)`), `/etc/elgato4k/capture.conf`, and `elgato4k-capture.service` so OBS works automatically on boot and hotplug (requires `v4l2loopback-dkms` installed). Remove with `sudo elgato4k-linux --uninstall`.

### Full-bandwidth 4K X capture

Start with `elgato4k-linux --diagnose` on the Linux capture host. This reads
negotiated USB speed from sysfs and lists V4L2 formats (with `v4l-utils` installed),
without detaching the video driver. A product ID alone does not prove link speed.

For full bandwidth, use a 10Gbps port/cable and a kernel containing the upstream
`USB_QUIRK_NO_BOS` fix for `0fd9:009b` (commit `2740ac33c87b`). Then close capture
applications and run `sudo elgato4k-linux --usb-speed 10g` as a separate command.
After re-enumeration, run `--diagnose` again and check for `10000 Mbps`.

**Correction:** the previously recommended `usbcore.quirks=0fd9:009b:o` does not
activate `USB_QUIRK_NO_BOS`; `o` selects `USB_QUIRK_HUB_SLOW_RESET`. Upgrade to a
kernel with the fix, or have the fix backported. A boot parameter cannot add the
missing kernel implementation. 5Gbps is a reduced-bandwidth fallback.

See [the capture guide](docs/CAPTURE.md) for kernel references, format selection,
OBS setup, `uvcvideo` `nodrop=0` guidance, and the high-throughput `--capture`
engine (which uses large async bulk URBs to bypass `uvcvideo`'s 5x16 KiB URB
bottleneck and can bridge directly into `v4l2loopback` for OBS).

## Usage

### Basic Commands

```bash
# Enable HDR tone mapping
sudo elgato4k-linux --hdr-map on

# Set HDMI color range to Full (expand limited range)
sudo elgato4k-linux --hdmi-range expand

# Set EDID source to passthrough display
sudo elgato4k-linux --edid-source display

# Enable custom EDID preset (4K X only)
sudo elgato4k-linux --custom-edid on

# Switch USB speed to 10Gbps (4K X only)
sudo elgato4k-linux --usb-speed 10g

# Switch audio input to analog (4K S only)
sudo elgato4k-linux --audio-input analog

# Enable video scaler (4K S only)
sudo elgato4k-linux --video-scaler on

# Combine multiple settings
sudo elgato4k-linux --hdr-map on --hdmi-range expand --edid-source display

# Read current device settings
sudo elgato4k-linux --status

# Read firmware version
sudo elgato4k-linux --firmware-version

# Benchmark high-throughput bulk capture (bypasses uvcvideo 5x16 KiB URB limit)
sudo elgato4k-linux --capture --format nv12 --size 3840x2160 --fps 60 --duration 5

# Bridge full-bandwidth capture into v4l2loopback for OBS Studio
sudo modprobe v4l2loopback video_nr=10 card_label="Elgato 4K X (Bridge)" exclusive_caps=1
sudo elgato4k-linux --capture --format nv12 --size 2560x1440 --fps 60 --v4l2-out /dev/video10
```

### Command Reference

#### `--hdmi-range <VALUE>` / `--edid-range <VALUE>`
Set HDMI color range (EDID range policy):
- `auto` - Respect EDID (default/safest)
- `expand` - Convert Limited (16-235) to Full (0-255) - fixes washed out colors
- `shrink` - Convert Full (0-255) to Limited (16-235) - fixes crushed blacks

#### `--edid-source <VALUE>`
Select EDID mode. This controls what EDID information the capture card presents to the source device:
- `display` - **Passthrough** your monitor's EDID to the source device. Best when you want the source to match your monitor's actual capabilities (resolution, HDR support, etc.)
- `merged` - **Combined/negotiated** EDID from all connected displays. The capture card merges capabilities to find a common set
- `internal` - **Built-in** EDID from the capture card's firmware. Use this when the source device doesn't work well with your monitor's EDID, or when no monitor is connected

#### `--hdr-map <VALUE>`
Control HDR tone mapping:
- `on` - Enable HDR to SDR tone mapping
- `off` - Disable tone mapping (passthrough)

#### `--custom-edid <VALUE>` (4K X only)
Enable/disable a custom EDID preset:
- `on` - Enable custom EDID (selects preset index 1)
- `off` - Disable custom EDID

> **Note:** This toggles a pre-configured EDID preset stored on the device. Uploading custom EDID files is not yet supported in this tool. The preset must first be configured using the official Elgato software on Windows/macOS.

#### `--audio-input <VALUE>` (4K S only)
Select audio input source:
- `embedded` - HDMI embedded audio (default)
- `analog` - Analog/line-in audio input

#### `--video-scaler <VALUE>` (4K S only)
Enable/disable video scaling:
- `on` - Enable video scaler
- `off` - Disable video scaler

#### `--usb-speed <VALUE>` (4K X only)
Switch USB speed mode:
- `5g` - 5Gbps (SuperSpeed, PID changes to `009c`)
- `10g` - 10Gbps (SuperSpeed+, PID changes to `009b`)

> **Warning:** The device will disconnect and re-enumerate with a different USB PID after changing speed. Your USB device path will change, and any active capture sessions will be interrupted.

#### `--status`
Read and display current device settings.
- **4K X**: Firmware version, USB speed mode, HDMI color range, HDR tone mapping, EDID range policy, and EDID source selection (via UVC Extension Unit reads)
- **4K S**: Firmware version, HDR tone mapping, HDMI color range, EDID mode, audio input, and video scaler state (via HID ReadI2cData protocol, discovered from EGAVDeviceSupport.dll decompilation)

#### `--firmware-version`
Read and display the device firmware version.
- **4K X**: Uses AT command `0x77` (`AT_Get_Customer_Ver`) to query the ITE UB700E chip. Version format: YYMMDD packed decimal (e.g., `25.02.10`)
- **4K S**: Uses HID read command `0x55`/`0x02` to query the MCU. Version format: DateThreeBytes BCD (e.g., `25.0c.03`)

## Running without sudo

Create a udev rule to allow your user access to the device:

```bash
# Create udev rule file
sudo nano /etc/udev/rules.d/99-elgato-capture.rules
```

Add these lines:
```
# Elgato 4K X (all speed modes)
SUBSYSTEM=="usb", ATTR{idVendor}=="0fd9", ATTR{idProduct}=="009b", MODE="0666", GROUP="plugdev"
SUBSYSTEM=="usb", ATTR{idVendor}=="0fd9", ATTR{idProduct}=="009c", MODE="0666", GROUP="plugdev"
SUBSYSTEM=="usb", ATTR{idVendor}=="0fd9", ATTR{idProduct}=="009d", MODE="0666", GROUP="plugdev"

# Elgato 4K S (all speed modes)
SUBSYSTEM=="usb", ATTR{idVendor}=="0fd9", ATTR{idProduct}=="00af", MODE="0666", GROUP="plugdev"
SUBSYSTEM=="usb", ATTR{idVendor}=="0fd9", ATTR{idProduct}=="00ae", MODE="0666", GROUP="plugdev"
```

Reload udev rules:
```bash
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Add your user to the plugdev group:
```bash
sudo usermod -a -G plugdev $USER
```

Log out and back in for changes to take effect.

## Technical Details

### Protocol Implementation

**Elgato 4K X (UVC Protocol)**
- Uses UVC Extension Unit #4 with GUID `961073c7-49f7-44f2-ab42-e940405940c2`
- Two-packet sequence: trigger (selector 0x02) + payload (selector 0x01)
- Interface 0 (VideoControl)
- Settings stored in device, persist across reboots
- AT command framing for advanced features (USB speed switching)

**Elgato 4K S (HID Protocol)**
- Uses HID SET_REPORT/GET_REPORT requests on Interface 7
- 255-byte zero-padded packets with `06 06 06 55` header
- Command byte at offset 5 selects the feature (0x0a=HDR, 0x0b=color range, 0x08=audio, 0x12=EDID, 0x19=scaler)
- Most settings require a two-packet sequence (command + confirmation `0x13 0x01`)
- Read capability uses ReadI2cData protocol: SET_REPORT `[06, 55, sub_cmd, length]` then GET_REPORT to receive response
- Read sub-commands: 0x0a=HDR state, 0x0b=color range, 0x08=audio input, 0x12=EDID mode, 0x19=scaler, 0x02=firmware version
- MCU firmware: ARM Cortex-M0 (ITE "Splitter" chip), command dispatch in main loop function

### Reverse Engineering

All protocols were reverse-engineered through:
- USB packet capture and analysis (Wireshark/USBPcap)
- Ghidra decompilation of official Windows DLLs (RTK_IO_x64.dll, RTICE_SDK_x64.dll, EGAVDeviceSupport.dll)
- Ghidra decompilation of 4K S MCU firmware (FW_4K_S_MCU.bin, ARM Cortex-M0)
- ITE UB700E chip AT command protocol analysis
- Manual testing and validation

See [LOW_CONFIDENCE_COMMANDS.md](LOW_CONFIDENCE_COMMANDS.md) for a full list of discovered firmware commands that are not yet implemented.

## Common Use Cases

### Fix Washed Out Colors (PS5/Xbox)
```bash
sudo elgato4k-linux --hdmi-range expand
```
Game consoles often output Limited range, but displays expect Full range.

### Enable HDR Capture with Tone Mapping
```bash
sudo elgato4k-linux --hdr-map on --hdmi-range auto
```
Converts HDR input to SDR for display/recording.

### Passthrough Display Capabilities
```bash
sudo elgato4k-linux --edid-source display
```
Lets source device see your display's actual capabilities.

### Use Analog Audio Input (4K S)
```bash
sudo elgato4k-linux --audio-input analog
```
Switch to the analog/line-in audio input instead of HDMI embedded audio.

### Switch to 10Gbps for Maximum Throughput
```bash
sudo elgato4k-linux --usb-speed 10g
```
Enables 10Gbps SuperSpeed+ mode for higher bandwidth capture. Requires a USB 3.2 Gen 2 port and requires a kernel that can enumerate the card at 10Gbps (see installation section).

## Known Limitations

- **Custom EDID upload**: Cannot upload custom EDID files to the device yet (only toggle pre-configured presets)
- **Firmware updates**: Not supported (use official software)
- **4K S USB speed**: The 4K S does not support USB speed switching
- **4K S audio/scaler**: Audio input and video scaler commands were discovered via Ghidra and need hardware testing
- **4K Pro/other models**: Only 4K X and 4K S are supported
- **Signal info**: HDMI signal timing and HDR infoframe data can be read but is not yet decoded (complex binary structures)

## Troubleshooting

### Device not found
```bash
# Check if device is connected
lsusb | grep 0fd9

# Expected output examples:
# Bus 002 Device 014: ID 0fd9:009b Elgato Systems GmbH   (4K X, 10Gbps)
# Bus 002 Device 014: ID 0fd9:009c Elgato Systems GmbH   (4K X, 5Gbps)
# Bus 002 Device 015: ID 0fd9:00af Elgato Systems GmbH   (4K S, USB 3.0)
```

### Permission denied
```bash
# Run with sudo
sudo elgato4k-linux --hdr-map on

# Or set up udev rules (see "Running without sudo" section)
```

### Settings not applying
- Ensure no other software is using the device (OBS, etc.)
- Try unplugging and replugging the device
- Check device is fully initialized (wait a few seconds after plugging in)

### Video stream interruption
The tool briefly detaches the kernel driver to send commands, which may cause a momentary interruption in video capture software. The driver is immediately reattached after commands are sent.

### 10Gbps mode not working
- Run `elgato4k-linux --diagnose` on the capture host.
- Check the negotiated speed, a 10Gbps-capable port/cable, and kernel USB logs.
- Use a kernel containing the `USB_QUIRK_NO_BOS` fix for the 4K X.
- Follow [the capture guide](docs/CAPTURE.md); switching to 5Gbps reduces available modes.

## Acknowledgments

- [@RadioFreeKerbin](https://github.com/RadioFreeKerbin) — Discovered the 4K X PID changes across USB speed modes
- [@AndySchroder](https://github.com/AndySchroder) — Pointed out the need for clearer EDID option documentation
- [@Tatsh2DX](https://www.reddit.com/u/Tatsh2DX) — Identified the sendATCommand(0x8e) call for USB speed switching in the macOS binary.
- [konovalov-nk](https://www.reddit.com/u/konovalov-nk) — for their comedic journey of suffering enabling 10Gbps
- [birdayz](https://reddit.com/u/birdayz) (Johannes Brüderl) — Submitted the [`USB_QUIRK_NO_BOS` kernel patch](https://lore.kernel.org/linux-usb/20251207090220.14807-1-johannes.bruederl@gmail.com/) for 10Gbps mode support

## Contributing

Contributions welcome! Areas for improvement:
- Custom EDID file upload support
- Support for other USB Elgato devices
- Desktop preview and recording
- Additional feature reverse engineering

Hardware reports for the 4K S are welcome. Include the kernel version, negotiated USB speed, capture mode, and observed result.

## License

This project remains licensed under the [GNU General Public License v3.0 or later](LICENSE).

## Disclaimer

This project is not affiliated with, endorsed by, or supported by Elgato Systems GmbH or Corsair Gaming, Inc. All product names, logos, and brands are property of their respective owners.

Use at your own risk. The authors are not responsible for any damage to hardware or data.

## See Also

- [Elgato Official Website](https://www.elgato.com)
- [OBS Studio](https://obsproject.com) - Open source streaming/recording software
- [v4l2-ctl](https://www.mankier.com/1/v4l2-ctl) - Video4Linux control utility
