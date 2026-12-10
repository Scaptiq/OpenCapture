#!/usr/bin/env python3
"""OpenCapture desktop preview and recording workspace."""

from dataclasses import dataclass
from pathlib import Path
import json
import os
import re
from threading import Event, Lock, Thread
import time
import uuid

import gi

# GTK's Vulkan renderer and its mipmapped downscaling upload and filter each
# 4K frame on the CPU with some drivers. The GL renderer without mipmaps keeps
# the same HDR handling at a fraction of the main-thread time.
os.environ.setdefault("GSK_RENDERER", "gl")
os.environ.setdefault("GSK_GPU_DISABLE", "mipmap")

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
gi.require_version("Gsk", "4.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gdk, Gio, GLib, Gsk, Gst, GstVideo, Gtk, Pango

from capture_devices import (
    BRIDGE_INPUT, CaptureDevices, VideoMode, VideoModeProbeError, audio_inputs, automatic_video_caps,
    video_mode_from_caps, video_modes,
)
from hdr import (
    AVIF_ENCODER, configure_va_encoder, encoder_options, encoded_color_caps, hardware_video_format, has_hdr_metadata,
    hdr_colorimetry, is_hdr10, keep_main10_profile, recording_hardware_encoders,
)
from image_controls import ImageControlsWindow
from recordings import show_recordings
from snapshot import save_snapshot
from workspace import CSS, PREVIEW_RATES, build_workspace, show_chrome, sync_simple_panel, sync_source

Gst.init(None)

ELGATO_VENDOR_ID = 0x0FD9
ELGATO_4K_X_PRODUCTS = {0x009B, 0x009C, 0x009D}
LEGACY_4K_X_AUDIO_PREFIX = "alsa_input.usb-Elgato_Elgato_4K_X"
BRIDGE_LABEL = "OpenCapture Preview"
OBS_LABEL = "Elgato 4K X (Bridge)"
OBS_HDR_PLUGIN = Path("/usr/lib/obs-modules/plugins/opencapture-hdr.so")
OBS_HDR_LABEL = "OpenCapture OBS HDR"
HDR_CONVERSION_LABEL = "OpenCapture HDR Conversion"
BRIDGE_SERVICE = "opencapture-bridge.service"
LEGACY_BRIDGE_SERVICE = "elgato4k-capture.service"
HDR_OBS_SERVICE = "opencapture-hdr-obs.service"
BRIDGE_UNIT = f"/usr/lib/systemd/system/{BRIDGE_SERVICE}"
BRIDGE_MODE = Path("/etc/opencapture/bridge-mode.conf")
HDMI_SIGNAL = Path("/run/opencapture/signal")
CAPTURE_CONFIG = Path("/etc/opencapture/capture.conf")
LEGACY_CAPTURE_CONFIG = Path("/etc/elgato4k/capture.conf")
SDR_PREVIEW_LABEL = "OpenCapture SDR Preview"
HDR_PREVIEW_READY = Path("/run/opencapture-hdr-obs/preview-ready")
HDR_RELAY_READY = Path(GLib.get_user_runtime_dir()) / "opencapture-vmnet" / "hdr-ready"
HDR_RELAY_PORT = 24582
BRIDGE_MESSAGES = {
    "usb-wait": ("4K X not detected", "Connect the capture card to a SuperSpeed USB port."),
    "usb-error": ("4K X connection failed", "Check the USB connection. The bridge will retry."),
    "loopback-wait": (
        "Waiting for the video device",
        "Check the kernel headers and restart Linux after installing the package.",
    ),
    "mode-error": ("Capture mode unavailable", "Choose another preset in Device settings."),
    "hdr-loopback-error": (
        "HDR10 video device unavailable",
        "Restart Linux to load the OpenCapture driver, or select an SDR preset.",
    ),
    "hdr-control-error": ("Could not configure HDR10", "Check the USB connection. The bridge will retry."),
    "opening": ("Opening the capture card", "Wait for the bridge to open the video stream."),
    "input-wait": ("Waiting for video frames", "Check that the HDMI source is on and sending video."),
    "output-wait": ("Preparing capture output", "Waiting for the bridge to publish video frames."),
    "retrying": ("Capture interrupted", "The bridge will retry automatically. Open Diagnostics for details."),
    "config-error": ("Bridge settings are invalid", "Open Diagnostics for details."),
    "mode-error": ("Capture mode unavailable", "Choose a supported capture preset in Device settings."),
}
QUALITY = {"compact": ("Compact", 28), "balanced": ("Balanced", 23), "high": ("High quality", 18)}
FORMATS = {"mkv": "MKV", "mp4": "MP4"}
AUDIO_CODECS = {"mkv": "Opus", "mp4": "AAC"}
ENCODERS = {"auto": "Automatic", "cpu": "CPU", "va": "VA-API (AMD and Intel)", "nv": "NVIDIA NVENC"}
HARDWARE_START_TIMEOUT_SECONDS = 5
CAPTURE_PRESETS = {
    "auto": "Match source (automatic)",
    "auto-sdr": "Match source, HDR as SDR",
    "720p120": "720p120 SDR",
    "1080p60": "1080p60 SDR",
    "1080p120": "1080p120 SDR",
    "1080p144": "1080p144 SDR (MJPEG)",
    "1080p240": "1080p240 SDR (MJPEG)",
    "1440p60": "1440p60 SDR",
    "1440p120": "1440p120 SDR (MJPEG)",
    "1440p144": "1440p144 SDR (MJPEG)",
    "2160p30": "4K30 SDR",
    "2160p60": "4K60 SDR (10 Gbps)",
    "2160p60-mjpeg": "4K60 SDR (MJPEG)",
    "2160p120": "4K120 SDR (MJPEG)",
    "2160p144": "4K144 SDR (MJPEG)",
    "hdr-auto": "Automatic HDR10",
    "hdr-720p120": "720p120 HDR10",
    "hdr-1080p60": "1080p60 HDR10",
    "hdr-1080p120": "1080p120 HDR10 (10 Gbps)",
    "hdr-1440p30": "1440p30 HDR10",
    "hdr-1440p60": "1440p60 HDR10 (10 Gbps)",
    "hdr-2160p30": "4K30 HDR10 (10 Gbps)",
}
TEN_GIGABIT_PRESETS = {"2160p60", "hdr-1080p120", "hdr-1440p60", "hdr-2160p30"}
DEVICE_SETTINGS = (
    ("Capture preset", "capture-mode", CAPTURE_PRESETS,
     "Enable HDR on your HDMI source before choosing an HDR10 preset."),
    ("HDMI range", "hdmi-range", {"auto": "Automatic", "expand": "Expand", "shrink": "Shrink"},
     "Match the color range of the HDMI source."),
    ("EDID source", "edid-source", {"display": "Passthrough display", "merged": "Merged", "internal": "Internal"},
     "Choose which display capabilities the 4K X advertises to the HDMI source."),
    ("Custom EDID preset", "custom-edid", {"on": "On", "off": "Off"},
     "Enable or disable the preset stored on the 4K X."),
    ("HDR to SDR tone mapping", "hdr-map", {"on": "On", "off": "Off"},
     "Select an SDR capture preset before turning on the card's tone mapping."),
    ("USB mode", "usb-speed", {"5g": "5 Gbps", "10g": "10 Gbps"},
     "Changing USB mode temporarily disconnects the 4K X."),
)
VIDEO_SOURCE = "v4l2src name=input io-mode=mmap"
BRIDGE_INPUT_LABEL = "Elgato 4K X bridge"
HDMI_STEREO = "audio/x-raw,rate=48000,channels=2,channel-mask=(bitmask)0x3"
HDMI_AUDIO_FORMAT = HDMI_STEREO + ",format=S16LE,layout=interleaved"
AUDIO_CHAIN = (
    "pulsesrc name=audio provide-clock=false ! audioconvert ! audioresample"
    f" ! {HDMI_AUDIO_FORMAT}"
    " ! level interval=100000000"
    " ! appsink name=audio_frames emit-signals=true sync=false async=false max-buffers=8 drop=true"
)
DISPLAY_CHAIN = (
    " ! queue leaky=downstream max-size-buffers=2 ! videorate name=display_rate drop-only=true max-rate={rate}"
    # GTK scales and converts YUV on the GPU. Pass full-resolution frames to keep the preview sharp and current.
    " ! videoconvertscale n-threads=4 ! video/x-raw,pixel-aspect-ratio=1/1{format}"
    # Keep the scaled frames in system memory for virtual display drivers.
    " ! identity drop-allocation=true ! gtk4paintablesink name=screen sync=false async=false"
)
BUFFER_COPY_FLAGS = (
    Gst.BufferCopyFlags.FLAGS | Gst.BufferCopyFlags.TIMESTAMPS
    | Gst.BufferCopyFlags.META | Gst.BufferCopyFlags.MEMORY
)


def retimestamped_buffer(buffer, pts):
    # PyGObject Buffer.copy() takes another reference to the same buffer.
    # Copy its header while sharing the image or audio memory across branches.
    copy = buffer.copy_region(BUFFER_COPY_FLAGS, 0, buffer.get_size())
    if copy is not None:
        copy.pts = pts
        copy.dts = Gst.CLOCK_TIME_NONE
    return copy


@dataclass(frozen=True)
class RecordingVideoCounts:
    frames_to_mux: int
    feed_overruns: int
    input_queue_drops: int | None
    timing_drops: int
    repeated_frames: int


def configured_capture_preset(service, path=BRIDGE_MODE, config_path=CAPTURE_CONFIG, legacy_path=LEGACY_CAPTURE_CONFIG):
    fragment = service.get("FragmentPath")
    if fragment != BRIDGE_UNIT or service.get("DropInPaths"):
        return "Custom service" if fragment else "Unavailable"
    try:
        lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        return "Unavailable"
    entries = [line for line in lines if not line.startswith(("#", ";"))]
    key = "auto"
    is_mjpeg = False
    if entries:
        if len(entries) != 1:
            return "Custom arguments"
        match = re.fullmatch(r'OPENCAPTURE_MODE="([^"]*)"', entries[0])
        if not match:
            return "Custom arguments"
        args = match[1].split()
        if args == ["--format", "p010"]:
            key = "hdr-auto"
        elif args == ["--hdr-as-sdr"]:
            key = "auto-sdr"
        elif args:
            mode = re.fullmatch(
                r"--format (yu12|mjpg|p010) --size (1280x720|1920x1080|2560x1440|3840x2160) --fps (30|60|120|144|240)",
                " ".join(args),
            )
            if not mode:
                return "Custom arguments"
            color, size, fps = mode.groups()
            key = ("hdr-" if color == "p010" else "") + size.split("x")[1] + "p" + fps
            is_mjpeg = color == "mjpg"
            if is_mjpeg and key == "2160p60":
                key = "2160p60-mjpeg"
    if key in {"auto", "auto-sdr", "hdr-auto"}:
        capture_options = []
        for candidate in (config_path, legacy_path):
            try:
                capture_options = candidate.read_text().splitlines()
                break
            except FileNotFoundError:
                if candidate.is_symlink():
                    return "Unavailable"
            except (OSError, UnicodeError):
                return "Unavailable"
        inherited = {"SIZE", "FPS"}
        if key in {"auto", "auto-sdr"}:
            inherited.add("FORMAT")
        for line in capture_options:
            field, _, value = line.partition("=")
            if field.strip().upper() in inherited and value.strip().strip("\"'").strip().lower() != "auto":
                return "Custom bridge configuration"
    label = CAPTURE_PRESETS.get(key)
    return label if label and label.endswith(" (MJPEG)") == is_mjpeg else "Custom arguments"


def read_hdmi_signal(path=HDMI_SIGNAL):
    """The bridge's latest reading of the HDMI input, or None while unknown."""
    try:
        fields = dict(item.partition("=")[::2] for item in path.read_text().split())
    except (OSError, UnicodeError):
        return None
    return fields if fields.get("signal") in {"locked", "none"} else None


def friendly_source_name(raw):
    """Turn the source product description into the name people know."""
    if not raw:
        return None
    vendor, _, product = raw.replace("_", " ").partition(" ")
    product = product.strip()
    console = re.fullmatch(r"PS(\d)", product, re.IGNORECASE)
    if vendor.upper() in {"SCEI", "SIE", "SONY"} and console:
        return f"PlayStation {console[1]}"
    if vendor.upper() in {"MSFT", "MICROSOFT"} and product:
        return product
    if vendor.upper() == "NINTENDO":
        return f"Nintendo {product}".strip()
    return f"{vendor} {product}".strip()


def loopback_device(label):
    for entry in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if (entry / "name").read_text().strip() == label:
                candidate = Path("/dev") / entry.name
                if candidate.exists():
                    return str(candidate)
        except OSError:
            continue
    return None


def bridge_device():
    return loopback_device(BRIDGE_LABEL)


# The internal loopback devices are read-only for users so that OBS, browsers
# and other camera apps do not list them (they open devices read-write).
# GStreamer's v4l2src also opens read-write, so OpenCapture reads them with
# read() through fdsrc and takes the format from sysfs.
LOOPBACK_MODE = re.compile(r"([A-Z0-9]{4}):([1-9][0-9]*)x([1-9][0-9]*)@([1-9][0-9]*)/([1-9][0-9]*)")
LOOPBACK_CAPS = {
    "P010": "video/x-raw,format=P010_10LE,colorimetry=bt2100-pq",
    "YU12": "video/x-raw,format=I420,colorimetry=bt709",
    "NV12": "video/x-raw,format=NV12,colorimetry=bt709",
    "YUYV": "video/x-raw,format=YUY2,colorimetry=bt709",
    "BGR3": "video/x-raw,format=BGR,colorimetry=sRGB",
    "MJPG": "image/jpeg",
}
loopback_fds = {}


def loopback_mode(device):
    if not device:
        return None
    try:
        return (Path("/sys/class/video4linux") / Path(device).name / "format").read_text().strip()
    except OSError:
        return None


def loopback_caps(mode):
    match = LOOPBACK_MODE.fullmatch(mode or "")
    if not match or match[1] not in LOOPBACK_CAPS:
        raise RuntimeError(f"Unsupported loopback format {mode or 'unknown'}.")
    width, height, numerator, denominator = map(int, match.groups()[1:])
    caps = Gst.Caps.from_string(
        f"{LOOPBACK_CAPS[match[1]]},width={width},height={height},"
        f"framerate={numerator}/{denominator},pixel-aspect-ratio=1/1"
    )
    if match[1] == "MJPG":
        return caps, width * height * 2
    info = GstVideo.VideoInfo.new_from_caps(caps)
    if info is None:
        raise RuntimeError(f"Unsupported loopback format {mode}.")
    return caps, info.size


def open_loopback(pipeline, device, mode):
    """Attach a read-only descriptor for device to the pipeline's fdsrc "input"."""
    caps, frame_size = loopback_caps(mode)
    source = pipeline.get_by_name("input")
    source.set_property("blocksize", frame_size)
    pipeline.get_by_name("input_caps").set_property("caps", caps)
    descriptor = os.open(device, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        # v4l2loopback only reports readable frames to poll(), which fdsrc
        # waits on, after the descriptor has read once.
        os.read(descriptor, 1)
    except BlockingIOError:
        pass
    except OSError:
        os.close(descriptor)
        raise
    os.set_blocking(descriptor, True)
    source.set_property("fd", descriptor)
    loopback_fds[pipeline.get_name()] = descriptor


LOOPBACK_SOURCE = "fdsrc name=input do-timestamp=true ! capsfilter name=input_caps"


def preview_can_read(device):
    if not device:
        return False
    try:
        state = Path("/sys/class/video4linux") / Path(device).name / "state"
        return state.read_text().strip() != "output"
    except OSError:
        # Older loopback modules may not expose this attribute.
        return True


def sysfs_text(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def service_properties(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def service_report(output):
    services = {}
    for block in output.split("\n\n"):
        properties = service_properties(block)
        if "Id" in properties:
            services.setdefault(properties["Id"], properties)
    return services


def managed_bridge_name(services):
    # The canonical name and its compatibility alias have the same Id.
    # A different loaded unit is an administrator's retained legacy bridge.
    return next(
        (name for name, status in services.items()
         if name not in {BRIDGE_SERVICE, HDR_OBS_SERVICE} and status.get("LoadState") != "not-found"),
        BRIDGE_SERVICE,
    )


def obs_diagnostics(kernel, systemd_output, module_path):
    services = service_report(systemd_output)
    bridge_name = managed_bridge_name(services)

    def service_status(service):
        status = services.get(service, {})
        if status.get("LoadState") == "not-found":
            return "Missing"
        state = status.get("ActiveState") or "Unavailable"
        if status.get("SubState"):
            state += f" ({status['SubState']})"
        if status.get("Result") not in {None, "", "success"}:
            state += f" · {status['Result']}"
        return state

    loaded_module = Path("/sys/module/v4l2loopback")
    has_headers = (Path("/lib/modules") / kernel / "build" / "Makefile").is_file()
    loaded_version = sysfs_text(loaded_module / "version")
    boot = services.get(bridge_name, {}).get("UnitFileState") or "Unavailable"
    info = [
        f"Capture bridge: {service_status(bridge_name)}",
        f"Capture bridge at boot: {boot}",
        f"Capture bridge unit: {bridge_name}",
        f"OBS SDR and HDR10 plugin file: {'Installed' if OBS_HDR_PLUGIN.is_file() else 'Unavailable'}",
        f"HDR to SDR service: {service_status(HDR_OBS_SERVICE)}",
    ]
    if services.get(HDR_OBS_SERVICE, {}).get("ActiveState") == "active":
        converted = "Reported by the service" if HDR_PREVIEW_READY.is_file() else "Waiting for HDR video"
        info.append(f"Tone-mapped frame: {converted}")
    info += [
        "",
        f"Running kernel: {kernel}",
        f"Matching kernel headers: {'Found' if has_headers else 'Build files unavailable'}",
        f"Installed loopback module: {module_path or 'Unavailable for this kernel'}",
    ]
    if loaded_module.is_dir():
        info.append(f"Loaded loopback module: {loaded_version or 'Version unavailable'}")
    else:
        info.append("Loaded loopback module: Not loaded")
    if not has_headers and not module_path and not loaded_version.endswith("-opencapture"):
        info.append("Install matching kernel headers, reinstall OpenCapture, then restart Linux.")
    elif loaded_version and not loaded_version.endswith("-opencapture"):
        info.append("HDR10 uses the OpenCapture loopback module. Restart Linux after installing OpenCapture.")

    info.append("")
    for description, label in (
        ("Packaged OBS source", OBS_LABEL), ("Desktop preview", BRIDGE_LABEL),
        ("HDR conversion input", HDR_CONVERSION_LABEL), ("Tone-mapped desktop preview", SDR_PREVIEW_LABEL),
        ("Native HDR10 OBS output", OBS_HDR_LABEL),
    ):
        device = loopback_device(label)
        if not device:
            info.append(f"{description}: {label} · Device unavailable")
            continue
        node = Path("/sys/class/video4linux") / Path(device).name
        state = sysfs_text(node / "state") or "State unavailable"
        video_format = sysfs_text(node / "format")
        line = f"{description}: {label} · {device} · {state}"
        info.append(f"{line} · {video_format}" if video_format else line)
    return "\n".join(info)


def usb_cards():
    for node in Path("/sys/bus/usb/devices").glob("*"):
        try:
            vendor = int((node / "idVendor").read_text(), 16)
            if vendor == ELGATO_VENDOR_ID and int((node / "idProduct").read_text(), 16) in ELGATO_4K_X_PRODUCTS:
                yield node
        except (OSError, ValueError):
            continue


def usb_card():
    return next(usb_cards(), None)


def preset_link_issue(preset, bridge):
    if preset not in TEN_GIGABIT_PRESETS or bridge.get("FragmentPath") != BRIDGE_UNIT or bridge.get("DropInPaths"):
        return ""
    cards = tuple(usb_cards())
    if len(cards) != 1:
        return ""
    try:
        speed = int(sysfs_text(cards[0] / "speed"))
    except ValueError:
        return ""
    if 0 < speed < 10000:
        return f"This preset needs a 10 Gbps USB link. The 4K X is connected at {speed} Mbps."
    return ""


def hdmi_audio(expected_device=None):
    # Resolve the address in the same audio server namespace used by pulsesrc.
    provider = Gst.DeviceProviderFactory.get_by_name("pulsedeviceprovider")
    if not provider:
        return None
    fallback = None
    for device in provider.get_devices():
        if not device.has_classes("Audio/Source"):
            continue
        props = device.get_properties()
        vendor = product = None
        if props is not None:
            if props.get_string("device.class") == "monitor":
                continue
            vendor_id = props.get_string("device.vendor.id")
            product_id = props.get_string("device.product.id")
            try:
                # PulseAudio supplies bare hexadecimal IDs and PipeWire prefixes them with 0x.
                vendor = int(vendor_id, 16) if vendor_id else None
                product = int(product_id, 16) if product_id else None
            except ValueError:
                continue
        if vendor not in (None, ELGATO_VENDOR_ID) or (product is not None and product not in ELGATO_4K_X_PRODUCTS):
            continue
        source = device.create_element(None)
        name = source.get_property("device") if source else None
        if not name or name.endswith(".monitor") or (expected_device and name != expected_device):
            continue
        if vendor is not None and product is not None:
            return name
        if fallback is None and name.startswith(LEGACY_4K_X_AUDIO_PREFIX):
            fallback = name
    return fallback


def hdr_relay_pipeline(muxer):
    pipeline = Gst.parse_launch(
        f"udpsrc address=127.0.0.1 port={HDR_RELAY_PORT} reuse=false"
        " buffer-size=4194304 timeout=5000000000"
        " caps=video/mpegts,systemstream=true,packetsize=188"
        " ! tsdemux latency=120 name=transport"
        " transport. ! video/x-h265 ! queue ! h265parse"
        " ! video/x-h265,profile=main-10,stream-format=hvc1,alignment=au"
        " ! queue name=relay_video ! mux.video_0"
        " transport. ! audio/mpeg,mpegversion=4 ! queue ! aacparse"
        " ! queue name=relay_audio ! mux.audio_0"
        f" {muxer} name=mux ! filesink name=file"
    )
    first_pts = None
    keyframe_at = None

    def wait_for_keyframe(_pad, info):
        nonlocal first_pts, keyframe_at
        if first_pts is None:
            buffer = info.get_buffer()
            excluded = Gst.BufferFlags.DELTA_UNIT | Gst.BufferFlags.CORRUPTED | Gst.BufferFlags.DECODE_ONLY
            if buffer.pts == Gst.CLOCK_TIME_NONE or buffer.get_flags() & excluded:
                return Gst.PadProbeReturn.DROP
            first_pts = buffer.pts
            keyframe_at = time.monotonic()
        return Gst.PadProbeReturn.OK

    def align_audio(_pad, info):
        pts = info.get_buffer().pts
        if first_pts is None or pts == Gst.CLOCK_TIME_NONE or pts < first_pts:
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    pipeline.get_by_name("relay_video").get_static_pad("sink").add_probe(
        Gst.PadProbeType.BUFFER, wait_for_keyframe
    )
    pipeline.get_by_name("relay_audio").get_static_pad("sink").add_probe(
        Gst.PadProbeType.BUFFER, align_audio
    )
    return pipeline, lambda: keyframe_at


class CaptureWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="OpenCapture")
        self.set_default_size(1120, 760)
        self.preview = self.recording = self.record_input = self.record_audio = None
        self.record_audio_device = None
        self.record_origin = 0
        self.device = self.audio = self.destination = None
        self.preview_mode = None
        self.stop_pending = self.close_pending = False
        self.control_pending = False
        self.image_controls_window = self.image_controls_readback = None
        self.capture_rate_sample = self.preview_rate_sample = None
        self.input_buffers_per_sec = self.preview_fps = None
        self.received_fps = 0.0
        self.last_video = self.last_audio = 0.0
        self.mode = ""
        self.hdr_input = False
        self.hdr_relay = False
        self.record_relay = None
        self.record_hardware = self.record_backend = None
        self.last_recording_video_counts = None
        self.record_feed_overruns = 0
        self.recording_rate_sample = (0, 0.0)
        self.recording_fps = None
        self.audio_capture = None
        self.audio_started = self.audio_check_after = 0.0
        self.audio_check_pending = False
        self.audio_error = None
        self.tonemapped_preview = None
        self.tonemapped_retry_after = 0.0
        self.retry_after = 0.0
        self._preview_error = None
        self.bridge_state = {}
        self.device_preset_label = None
        self.bridge_check_after = 0.0
        self.bridge_check_pending = False
        self.record_started = None
        self.record_partial = None
        self.snapshot_lock = Lock()
        self.snapshot_target = None
        self.snapshot_busy = False
        self.monitor_pipeline = None
        self.monitor_input = None
        self.monitor_save_source = 0
        self.closed = False
        videos = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS)
        self.folder = Path(videos) if videos and Path(videos).is_dir() else Path.home()
        self.settings_path = Path(GLib.get_user_config_dir()) / "opencapture" / "settings.json"
        self.container, self.quality, self.listen_level = "mkv", "balanced", 70
        self.encoder = "auto"
        self.include_hdmi_audio = True
        self.hdr_snapshots = True
        self.syncing_panel = False
        self.preview_rate = PREVIEW_RATES[0]
        self.capture_input_key = BRIDGE_INPUT
        self.capture_input_name = BRIDGE_INPUT_LABEL
        self.capture_mode_overrides = {}
        self.capture_mode_target = self.capture_mode_probe = None
        self.capture_modes = None
        self.capture_mode_wait_until = self.capture_mode_retry_after = 0.0
        self.capture_mode_probe_error = None
        self.audio_input_overrides = {}
        self.video_devices = {}
        self.audio_devices = ()
        self.capture_choice_keys = self.capture_mode_keys = self.audio_choice_keys = ()
        self.load_preferences()

        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        build_workspace(self)
        # Hear the source by default. Recording volume is unaffected.
        self.listen.set_active(True)
        self.capture_input_handler = self.capture_input.connect("notify::selected", self.change_capture_input)
        self.capture_mode_handler = self.capture_mode.connect("notify::selected", self.change_capture_mode)
        self.audio_input_handler = self.audio_input.connect("notify::selected", self.change_audio_input)
        self.capture_devices = CaptureDevices(self.refresh_capture_inputs)
        self.refresh_capture_inputs()
        self.sync_audio_inputs()
        self.sync_preferences()
        self.connect("notify::fullscreened", self.sync_panel)
        for action_name, shortcut, callback in (
            ("record", "<Control><Shift>r", self.toggle_record),
            ("snapshot", "<Control><Shift>s", self.take_snapshot),
            ("library", "<Control>l", self.show_library),
            ("fullscreen", "F11", self.toggle_fullscreen),
            ("exit-fullscreen", "Escape", self.exit_fullscreen),
        ):
            action = Gio.SimpleAction.new(action_name, None)
            action.connect("activate", lambda action, _parameter, handler=callback: handler(action))
            self.add_action(action)
            app.set_accels_for_action(f"win.{action_name}", [shortcut])
        self.connect("close-request", self.close_request)
        self.tick_source = GLib.timeout_add_seconds(1, self.tick)

    def sync_panel(self, *_args):
        fullscreen = self.is_fullscreen()
        self.controls_panel.set_reveal_child(self.panel_toggle.get_active() and not fullscreen)
        show_chrome(self, not fullscreen)

    def toggle_fullscreen(self, _button):
        self.unfullscreen() if self.is_fullscreen() else self.fullscreen()

    def exit_fullscreen(self, _action):
        if self.is_fullscreen():
            self.unfullscreen()

    def show_library(self, _button):
        show_recordings(self, self.folder)

    def using_bridge(self):
        return self.capture_input_key == BRIDGE_INPUT

    def selected_video_node(self):
        if self.using_bridge():
            return bridge_device()
        selected = self.video_devices.get(self.capture_input_key)
        return selected.node if selected else None

    @staticmethod
    def select_input_row(dropdown, handler, choices, selected):
        keys, labels = zip(*choices)
        model = dropdown.get_model()
        existing = tuple(model.get_string(index) for index in range(model.get_n_items()))
        dropdown.handler_block(handler)
        try:
            if existing != labels:
                dropdown.set_model(Gtk.StringList.new(labels))
            dropdown.set_selected(keys.index(selected))
        finally:
            dropdown.handler_unblock(handler)
        return keys

    def refresh_capture_inputs(self):
        if self.closed:
            return
        self.video_devices = {device.key: device for device in self.capture_devices.video_inputs()}
        selected = self.video_devices.get(self.capture_input_key)
        if selected:
            self.capture_input_name = selected.label
        choices = [(BRIDGE_INPUT, BRIDGE_INPUT_LABEL)]
        choices.extend((key, device.label) for key, device in self.video_devices.items())
        if not self.using_bridge() and selected is None:
            choices.append((self.capture_input_key, f"{self.capture_input_name} (disconnected)"))
        self.capture_choice_keys = self.select_input_row(
            self.capture_input, self.capture_input_handler, choices, self.capture_input_key,
        )
        self.capture_mode_control.set_visible(not self.using_bridge())
        target = (selected.key, selected.node) if selected else None
        if target != self.capture_mode_target:
            self.capture_mode_target = target
            self.capture_modes = None
            self.capture_mode_probe_error = None
            self.capture_mode_retry_after = 0.0
            self.capture_mode_wait_until = time.monotonic() + 3
        self.sync_capture_modes()

    def selected_capture_mode(self):
        return self.capture_mode_overrides.get(self.capture_input_key)

    def sync_capture_modes(self):
        saved = self.selected_capture_mode()
        choices = [("", "Automatic")]
        choices.extend((mode.key, mode.label) for mode in self.capture_modes or ())
        if saved and all(key != saved.key for key, _label in choices):
            suffix = ""
            if self.capture_mode_target is None:
                suffix = " (disconnected)"
            elif self.capture_modes is not None:
                suffix = " (not listed)"
            choices.append((saved.key, saved.label + suffix))
        self.capture_mode_keys = self.select_input_row(
            self.capture_mode, self.capture_mode_handler, choices, saved.key if saved else "",
        )
        self.sync_input_sensitivity()

    def probe_capture_modes(self, now):
        target = self.capture_mode_target
        if (target is None or self.capture_mode_probe is not None or self.capture_modes is not None
                or self.preview or self.recording or now < self.capture_mode_retry_after):
            return
        self.capture_mode_probe = target

        def finish(modes, error):
            self.capture_mode_probe = None
            if not self.closed and self.capture_mode_target is target:
                self.capture_modes = modes
                self.capture_mode_probe_error = error
                self.capture_mode_retry_after = time.monotonic() + 5
                self.sync_capture_modes()
            return GLib.SOURCE_REMOVE

        def worker():
            try:
                modes = video_modes(target[1])
            except VideoModeProbeError as error:
                GLib.idle_add(finish, None, str(error))
            else:
                GLib.idle_add(finish, modes, None)

        Thread(target=worker, daemon=True).start()

    def sync_audio_inputs(self):
        self.audio_input_control.set_visible(not self.using_bridge())
        chosen = self.audio_input_overrides.get(self.capture_input_key, "")
        choices = [("", "Automatic (same device)")]
        choices.extend((device.name, device.label) for device in self.audio_devices)
        if chosen and all(name != chosen for name, _label in choices):
            choices.append((chosen, "Selected audio input (disconnected)"))
        self.audio_choice_keys = self.select_input_row(
            self.audio_input, self.audio_input_handler, choices, chosen,
        )

    def sync_input_sensitivity(self):
        editable = not self.recording and not self.control_pending
        self.capture_input.set_sensitive(editable)
        self.capture_mode.set_sensitive(editable and len(self.capture_mode_keys) > 1)
        self.audio_input.set_sensitive(editable)

    def change_capture_input(self, dropdown, _property):
        index = dropdown.get_selected()
        if index >= len(self.capture_choice_keys):
            return
        key = self.capture_choice_keys[index]
        if key == self.capture_input_key:
            return
        if self.recording or self.control_pending:
            self.refresh_capture_inputs()
            return
        self.reset_capture_preview("The capture input changed.")
        self.capture_input_key = key
        self.capture_input_name = BRIDGE_INPUT_LABEL
        self.audio_devices = ()
        self.refresh_capture_inputs()
        self.sync_audio_inputs()
        self.save_preferences()

    def change_capture_mode(self, dropdown, _property):
        index = dropdown.get_selected()
        if self.using_bridge() or index >= len(self.capture_mode_keys):
            return
        if self.recording or self.control_pending:
            self.sync_capture_modes()
            return
        key = self.capture_mode_keys[index]
        previous = self.selected_capture_mode()
        if key == (previous.key if previous else ""):
            return
        if key:
            mode = next((mode for mode in self.capture_modes or () if mode.key == key), None)
            if mode is None:
                return
            self.capture_mode_overrides[self.capture_input_key] = mode
        else:
            self.capture_mode_overrides.pop(self.capture_input_key, None)
        self.reset_capture_preview("The capture mode changed.")
        self.save_preferences()

    def reset_capture_preview(self, snapshot_error):
        self.stop_preview()
        with self.snapshot_lock:
            pending_snapshot = self.snapshot_target
            self.snapshot_target = None
        if pending_snapshot:
            self.snapshot_finished(pending_snapshot, snapshot_error)
        self._preview_error = None
        self.retry_after = self.tonemapped_retry_after = self.audio_check_after = 0.0
        self.record.set_sensitive(False)
        self.snapshot.set_sensitive(False)

    def change_audio_input(self, dropdown, _property):
        index = dropdown.get_selected()
        if self.using_bridge() or index >= len(self.audio_choice_keys):
            return
        if self.recording or self.control_pending:
            self.sync_audio_inputs()
            return
        name = self.audio_choice_keys[index]
        if name == self.audio_input_overrides.get(self.capture_input_key, ""):
            return
        if name:
            self.audio_input_overrides[self.capture_input_key] = name
        else:
            self.audio_input_overrides.pop(self.capture_input_key, None)
        self.stop_audio_capture()
        self.audio_check_after = 0.0
        self.save_preferences()

    def load_preferences(self):
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            folder = data.get("folder")
            if isinstance(folder, str) and Path(folder).is_absolute() and Path(folder).is_dir():
                self.folder = Path(folder)
            container, quality = data.get("container"), data.get("quality")
            if isinstance(container, str) and container in FORMATS:
                self.container = container
            if isinstance(quality, str) and quality in QUALITY:
                self.quality = quality
            encoder = data.get("encoder")
            if isinstance(encoder, str) and encoder in ENCODERS:
                self.encoder = encoder
            audio = data.get("include_hdmi_audio")
            if isinstance(audio, bool):
                self.include_hdmi_audio = audio
            hdr_snapshots = data.get("hdr_snapshots")
            if isinstance(hdr_snapshots, bool):
                self.hdr_snapshots = hdr_snapshots
            volume = data.get("monitor_volume")
            if type(volume) is int and 0 <= volume <= 100:
                self.listen_level = volume
            preview_rate = data.get("preview_rate")
            if isinstance(preview_rate, int) and preview_rate in PREVIEW_RATES:
                self.preview_rate = preview_rate
            source = data.get("capture_input")
            if isinstance(source, str) and source:
                self.capture_input_key = source
            label = data.get("capture_input_name")
            if not self.using_bridge():
                self.capture_input_name = label if isinstance(label, str) and label else "Capture device"
            modes = data.get("capture_modes")
            if isinstance(modes, dict):
                self.capture_mode_overrides = {
                    key: mode for key, value in modes.items()
                    if key != BRIDGE_INPUT and (mode := VideoMode.from_key(value)) is not None
                }
            overrides = data.get("audio_inputs")
            if isinstance(overrides, dict):
                self.audio_input_overrides = {
                    key: name for key, name in overrides.items() if isinstance(name, str) and name
                }
        except (OSError, ValueError):
            pass

    def save_preferences(self):
        path = self.settings_path
        temporary = path.with_name(f".settings-{uuid.uuid4().hex}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps({
                "folder": str(self.folder), "container": self.container, "quality": self.quality,
                "encoder": self.encoder,
                "include_hdmi_audio": self.include_hdmi_audio,
                "hdr_snapshots": self.hdr_snapshots,
                "monitor_volume": self.listen_level,
                "preview_rate": self.preview_rate,
                "capture_input": self.capture_input_key,
                "capture_input_name": self.capture_input_name,
                "capture_modes": {key: mode.key for key, mode in self.capture_mode_overrides.items()},
                "audio_inputs": self.audio_input_overrides,
            }), encoding="utf-8")
            temporary.replace(path)
        except OSError as err:
            self.note.set_label(f"Settings could not be saved. {err}")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def sync_preferences(self):
        relay = self.hdr_relay or self.record_relay
        video_codec = "HEVC Main 10 · HDR10" if self.hdr_input or relay else "H.264 · SDR"
        audio_codec = AUDIO_CODECS[self.container] if self.include_hdmi_audio else "Video only"
        if relay:
            audio_codec = "AAC"
        quality = "Source quality" if relay else QUALITY[self.quality][0]
        if self.record_backend:
            quality += f" · {self.record_backend}"
        elif not relay and self.encoder != "auto":
            quality += f"\n{ENCODERS[self.encoder]}"
        self.record_profile.set_label(
            f"{FORMATS[self.container]} · {audio_codec}\n{video_codec}\n{quality}"
        )
        self.destination_label.set_label(str(self.folder))
        sync_simple_panel(self)

    def set_preview_rate(self, rate):
        self.preview_rate = rate
        # Adjust the display branches without rebuilding the capture pipelines.
        for pipeline in (self.preview, self.tonemapped_preview):
            if pipeline:
                pipeline.get_by_name("display_rate").set_property("max-rate", rate)
        self.save_preferences()

    def show_recording_settings(self, _button):
        dialog = Gtk.Window(title="Recording settings", modal=True, transient_for=self,
                            destroy_with_parent=True)
        dialog.set_default_size(420, -1)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        relay = self.hdr_relay or self.record_relay
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(18)
        dialog.set_child(content)
        for label, choices, current, on_change in (
            ("File format", FORMATS, self.container, lambda key: setattr(self, "container", key)),
            ("Video quality", {k: QUALITY[k][0] for k in QUALITY}, self.quality,
             lambda key: setattr(self, "quality", key)),
            ("Video encoder", ENCODERS, self.encoder, lambda key: setattr(self, "encoder", key)),
        ):
            content.append(Gtk.Label(label=label, xalign=0))
            select = Gtk.DropDown.new_from_strings(list(choices.values()))
            select.update_property([Gtk.AccessibleProperty.LABEL], [label])
            if (relay and label != "File format") or (self.recording and label == "Video encoder"):
                select.set_sensitive(False)
            keys = list(choices)
            select.set_selected(keys.index(current))

            def changed(widget, _property, keys=keys, on_change=on_change):
                index = widget.get_selected()
                if index < len(keys):
                    on_change(keys[index])
                    self.sync_preferences()
                    self.save_preferences()

            select.connect("notify::selected", changed)
            content.append(select)
        include_audio = Gtk.CheckButton(label="Record HDMI audio", active=bool(relay or self.include_hdmi_audio))
        include_audio.set_sensitive(not relay and not self.recording)

        def audio_changed(button):
            self.include_hdmi_audio = button.get_active()
            self.sync_preferences()
            self.save_preferences()

        include_audio.connect("toggled", audio_changed)
        content.append(include_audio)
        details = Gtk.Label(
            label=("The network HDR source sets the recording quality and supplies HEVC video and AAC audio."
                   if relay else "Automatic can fall back to CPU. HDR10 uses 10-bit HEVC and SDR uses H.264."),
            wrap=True, xalign=0,
        )
        content.append(details)
        folder = Gtk.Label(label=str(self.folder), wrap=True, selectable=True, xalign=0)
        folder.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        content.append(folder)
        choose = Gtk.Button(label="Choose output folder…", halign=Gtk.Align.START)
        choose.connect("clicked", lambda _button: self.choose_folder(dialog, folder))
        content.append(choose)
        dialog.present()

    def choose_folder(self, parent, folder_label):
        dialog = Gtk.FileDialog(title="Choose recording folder")
        dialog.set_initial_folder(Gio.File.new_for_path(str(self.folder)))

        def selected(file_dialog, result):
            try:
                path = file_dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            if path:
                self.folder = Path(path)
                folder_label.set_label(path)
                self.sync_preferences()
                self.save_preferences()

        dialog.select_folder(parent, None, selected)

    def diagnostics_summary(self):
        frame_rate = f"{self.received_fps:.1f} fps" if self.received_fps else "Waiting for frames"
        input_rate = (
            f"{self.input_buffers_per_sec:.1f} buffers/s" if self.input_buffers_per_sec is not None
            else "Waiting for a sample"
        )
        preview_rate = f"{self.preview_fps:.1f} fps" if self.preview_fps is not None else "Waiting for a sample"
        bridge = self.using_bridge()
        selected = self.video_devices.get(self.capture_input_key)
        node = self.selected_video_node()
        audio = self.audio or "Unavailable"
        if self.audio and not bridge:
            audio = next((device.label for device in self.audio_devices if device.name == self.audio), "Available")
        info = [
            f"Capture input: {self.capture_input_name}",
            f"Preview device: {node or 'Unavailable'}",
            f"Bridge service: {self.bridge_state.get('ActiveState', 'Unknown')}",
            f"Service substate: {self.bridge_state.get('SubState') or 'Unknown'}",
            f"Service result: {self.bridge_state.get('Result', 'Unknown')}",
            f"Bridge status: {self.bridge_state.get('StatusText') or 'Unavailable'}",
            f"Configured capture preset: {configured_capture_preset(self.bridge_state)}",
            f"Video mode: {self.mode or 'Waiting for frames'}",
            f"V4L2 input rate: {input_rate}",
            f"Decoded video rate: {frame_rate}",
            f"Preview sink rate: {preview_rate}",
            f"Preview frame rate limit: {self.preview_rate} fps",
            f"Dynamic range: {'HDR10 capture' if self.hdr_input else 'SDR capture'}"
            if self.mode else "Dynamic range: Waiting for frames",
            f"HDMI audio: {audio}",
            f"Recording folder: {self.folder}",
            f"Recording encoder preference: {ENCODERS[self.encoder]}",
        ]
        if not bridge:
            requested = self.selected_capture_mode()
            info.append(f"Requested capture mode: {requested.label if requested else 'Automatic'}")
            if self.capture_mode_probe_error:
                info.append(f"Capture mode discovery: {self.capture_mode_probe_error}")
            if self.image_controls_readback is not None:
                values = ", ".join(f"{control.label} {control.value}" for control in self.image_controls_readback)
                info.append(f"Image settings: {values or 'No adjustable controls reported'}")
        if self.record_backend:
            info.append(f"Recording encoder: {self.record_backend}")
        if self.record_backend == "VA-API" and self.record_hardware and self.record_hardware[2].is_set():
            encoder = self.recording.get_by_name("video_encoder")
            if encoder is not None:
                factory = encoder.get_factory()
                if factory is not None:
                    info.append(f"Active VA-API factory: {factory.get_name()}")
                if encoder.find_property("rate-control"):
                    rate_control = encoder.get_property("rate-control")
                    info.append(f"Active VA-API rate control: {rate_control.value_nick}")
        if self.recording_fps is not None:
            info.append(f"Video sent to mux: {self.recording_fps:.1f} fps")
        if self.preview:
            recording_caps = self.preview.get_by_name("frames").get_static_pad("sink").get_current_caps()
            if recording_caps and recording_caps.is_fixed():
                encoders = recording_hardware_encoders(recording_caps, self.container)
                matches = ", ".join(encoders) if encoders else "None reported"
                info.append(f"Hardware encoder matches for {FORMATS[self.container]}: {matches}")
            caps = self.preview.get_by_name("input").get_static_pad("src").get_current_caps()
            if caps and caps.is_fixed():
                structure = caps.get_structure(0)
                media = [structure.get_name()]
                media.extend(structure.get_string(field) for field in ("format", "colorimetry")
                             if structure.get_string(field))
                info.append(f"Negotiated input: {' · '.join(media)}")
        usb = usb_card() if bridge else None
        if selected and selected.usb_parent:
            usb = Path(selected.usb_parent)
        if usb:
            try:
                info.append(f"USB link: {(usb / 'speed').read_text().strip()} Mbps")
            except OSError:
                info.append("USB link: Speed unavailable")
        elif bridge:
            info.append("USB card: Not detected")
        if self._preview_error:
            info.append(f"Preview error: {self._preview_error}")
        if self.audio_error:
            info.append(f"HDMI audio error: {self.audio_error}")
        counts = self.recording_video_counts() if self.recording else self.last_recording_video_counts
        if counts is not None:
            queue = counts.input_queue_drops if counts.input_queue_drops is not None else "Unavailable"
            heading = "Current recording" if self.recording else "Last recording"
            info.extend((
                f"{heading} frames sent to mux: {counts.frames_to_mux}",
                f"{heading} feed overruns: {counts.feed_overruns}",
                f"{heading} input queue drops: {queue}",
                f"{heading} timing drops: {counts.timing_drops}",
                f"{heading} repeated frames: {counts.repeated_frames}",
            ))
        return "\n".join(info)

    def show_diagnostics(self, _button):
        dialog = Gtk.Window(title="Capture diagnostics", modal=True, transient_for=self, destroy_with_parent=True)
        dialog.set_default_size(650, 420)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(18)
        dialog.set_child(content)
        pages = Gtk.Stack(vexpand=True)
        switcher = Gtk.StackSwitcher(stack=pages, halign=Gtk.Align.START)
        content.append(switcher)
        content.append(pages)

        def add_page(name, title):
            scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            label = Gtk.Label(xalign=0, yalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True)
            scroll.set_child(label)
            pages.add_titled(scroll, name, title)
            return label

        summary = add_page("capture", "Capture")
        obs = add_page("obs", "OBS and driver")
        modes = add_page("usb", "USB modes") if self.using_bridge() else None
        if modes is not None:
            modes.add_css_class("monospace")
        buttons = Gtk.Box(spacing=8)
        refresh = Gtk.Button(label="Refresh", hexpand=True, halign=Gtk.Align.START)
        copy = Gtk.Button(label="Copy diagnostics")
        buttons.append(refresh)
        buttons.append(copy)
        content.append(buttons)
        read_cancel = Gio.Cancellable()

        def closed(_dialog):
            read_cancel.cancel()
            return False

        dialog.connect("close-request", closed)

        def read_output(command, complete):
            try:
                child = Gio.Subprocess.new(
                    command, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
                )
            except GLib.Error as err:
                complete("", err.message)
                return

            def read_finished(process, result):
                if read_cancel.is_cancelled():
                    return
                try:
                    _ok, stdout, stderr = process.communicate_utf8_finish(result)
                except GLib.Error as err:
                    complete("", err.message)
                    return
                output = (stdout or "").strip() if process.get_successful() else ""
                complete(output, (stderr or "").strip())

            child.communicate_utf8_async(None, read_cancel, read_finished)

        def read_report(_button):
            refresh.set_sensitive(False)
            copy.set_sensitive(False)
            copy.set_label("Copy diagnostics")
            summary.set_text(self.diagnostics_summary())
            obs.set_text("Checking the OBS bridge and loopback driver…")
            kernel = os.uname().release
            reports = {}
            commands = [
                ("systemd", ["/usr/bin/systemctl", "show", BRIDGE_SERVICE, LEGACY_BRIDGE_SERVICE, HDR_OBS_SERVICE,
                             "--property=Id,LoadState,ActiveState,SubState,Result,UnitFileState"]),
                ("module", ["/usr/bin/modinfo", "-k", kernel, "-F", "filename", "v4l2loopback"]),
            ]
            if modes is not None:
                modes.set_text("Reading advertised USB modes…")
                commands.append(("usb", ["/usr/bin/opencapture-bridge", "--capture-modes"]))

            def report(name, output, error):
                reports[name] = output
                if name == "usb":
                    modes.set_text(output or f"USB mode report unavailable. {error}".rstrip())
                elif "systemd" in reports and "module" in reports:
                    obs.set_text(obs_diagnostics(kernel, reports["systemd"], reports["module"]))
                if len(reports) == len(commands):
                    refresh.set_sensitive(True)
                    copy.set_sensitive(True)

            for name, command in commands:
                read_output(command, lambda output, error, name=name: report(name, output, error))

        def copy_diagnostics(button):
            diagnostics = f"{summary.get_text()}\n\nOBS and driver\n{obs.get_text()}"
            if modes is not None:
                diagnostics += f"\n\nUSB modes\n{modes.get_text()}"
            dialog.get_clipboard().set(diagnostics)
            button.set_label("Copied")

        refresh.connect("clicked", read_report)
        copy.connect("clicked", copy_diagnostics)
        dialog.present()
        read_report(refresh)

    def new_capture_path(self, prefix, extension, folder=None):
        output = self.folder if folder is None else folder
        return output / f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.{extension}"

    def update_record_gate(self):
        gate = self.preview.get_by_name("record_gate") if self.preview else None
        if gate:
            with self.snapshot_lock:
                wanted = self.record_input is not None or self.snapshot_target is not None
            if gate.get_property("drop") == wanted:
                gate.set_property("drop", not wanted)

    def take_snapshot(self, _button):
        if not self.preview or not self.snapshot.get_sensitive() or self.snapshot_busy:
            return
        target = self.new_capture_path("Snapshot", "png")
        self.snapshot_busy = True
        with self.snapshot_lock:
            self.snapshot_target = target
        self.update_record_gate()
        self.snapshot.set_sensitive(False)
        self.note.set_label("Taking a snapshot…")
        GLib.timeout_add_seconds(4, self.snapshot_timeout, target)

    def snapshot_timeout(self, target):
        with self.snapshot_lock:
            if self.snapshot_target != target:
                return GLib.SOURCE_REMOVE
            self.snapshot_target = None
        self.snapshot_finished(target, "No video frame arrived.")
        return GLib.SOURCE_REMOVE

    def encode_snapshot(self, sample, target):
        error = copy = None
        try:
            _path, copy = save_snapshot(sample, target, hdr_copy=self.hdr_snapshots and AVIF_ENCODER is not None)
        except (RuntimeError, ValueError, OSError) as err:
            error = str(err)
            if target.exists():
                error = f"Saved {target.name}, but the HDR copy failed. {error}"
        GLib.idle_add(self.snapshot_finished, target, error, copy)

    def snapshot_finished(self, target, error, copy=None):
        self.snapshot_busy = False
        if not self.closed:
            if error:
                self.note.set_label(error if target.exists() else f"Snapshot failed. {error}")
            elif copy:
                self.note.set_label(f"Snapshot saved: {target.name} and HDR copy {copy.name}")
            else:
                self.note.set_label(f"Snapshot saved: {target.name}")
        return GLib.SOURCE_REMOVE

    def toggle_monitor(self, toggle):
        if toggle.get_active():
            self.start_monitor()
        else:
            self.stop_monitor()

    def start_monitor(self):
        try:
            pipeline = Gst.parse_launch(
                "appsrc name=monitor_input is-live=true format=time do-timestamp=true"
                " max-buffers=8 max-bytes=0 leaky-type=downstream"
                " ! audioconvert ! audioresample ! volume name=monitor_gain"
                ' ! pulsesink client-name="OpenCapture" sync=false async=false'
            )
            source = pipeline.get_by_name("monitor_input")
            source.set_property("caps", Gst.Caps.from_string(HDMI_AUDIO_FORMAT))
            pipeline.get_by_name("monitor_gain").set_property("volume", self.listen_level / 100)
            self.watch(pipeline)
            self.monitor_pipeline = pipeline
            self.monitor_input = source
        except (GLib.Error, RuntimeError) as err:
            self.listen.set_active(False)
            self.note.set_label(f"Audio monitor unavailable. {err}")

    def adjust_monitor(self, slider):
        self.listen_level = round(slider.get_value())
        if self.monitor_pipeline:
            self.monitor_pipeline.get_by_name("monitor_gain").set_property("volume", self.listen_level / 100)
        if self.monitor_save_source:
            GLib.source_remove(self.monitor_save_source)
        self.monitor_save_source = GLib.timeout_add(350, self.save_monitor_volume)

    def save_monitor_volume(self):
        self.monitor_save_source = 0
        self.save_preferences()
        return GLib.SOURCE_REMOVE

    def stop_monitor(self):
        self.monitor_input = None
        if self.monitor_pipeline:
            self.dispose_pipeline(self.monitor_pipeline)
            self.monitor_pipeline = None

    def update_audio_meters(self, values=()):
        # One overall level: the louder channel, so a single-sided source still shows activity.
        db = max(values, default=-60)
        self.audio_meter.set_value(max(0.0, min(1.0, (db + 60) / 60)))

    def refresh_bridge_state(self, now):
        if self.bridge_check_pending or now < self.bridge_check_after:
            return
        self.bridge_check_after = now + 4
        try:
            process = Gio.Subprocess.new(
                ["/usr/bin/systemctl", "show", BRIDGE_SERVICE, LEGACY_BRIDGE_SERVICE,
                 "--property=Id,LoadState,ActiveState,SubState,Result,StatusText,FragmentPath,DropInPaths"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except GLib.Error:
            return
        self.bridge_check_pending = True

        def finished(child, outcome):
            self.bridge_check_pending = False
            try:
                _success, stdout, _stderr = child.communicate_utf8_finish(outcome)
                services = service_report(stdout or "")
                self.bridge_state = services.get(managed_bridge_name(services), {})
            except GLib.Error:
                self.bridge_state = {}
            self.update_device_preset_label()

        process.communicate_utf8_async(None, None, finished)

    def waiting_for_video(self, device, readable):
        if not self.using_bridge():
            if not device:
                return "Capture device disconnected", "Reconnect it or select another capture input."
            if self._preview_error:
                if self.selected_capture_mode():
                    return "Could not open the selected mode", "Try Automatic under Capture mode or check Diagnostics."
                return "Could not open the capture input", "Close any app using this device and check Diagnostics."
            if self.waiting_for_capture_modes(time.monotonic()):
                return "Checking capture modes", "Waiting for the device to report its options."
            hint = "Check that the HDMI source is sending a picture."
            if self.selected_capture_mode():
                hint += " You can also try Automatic under Capture mode."
            return "Waiting for video", hint
        if self.control_pending:
            return "Updating capture settings", "Wait for the bridge to reconnect."
        if self.bridge_state.get("LoadState") == "not-found":
            return "Bridge service missing", "Install the OpenCapture system package."
        state = self.bridge_state.get("ActiveState")
        substate = self.bridge_state.get("SubState", "")
        phase, _, detail = self.bridge_state.get("StatusText", "").partition(":")
        if phase == "config-error" and state in {"activating", "failed"}:
            return BRIDGE_MESSAGES[phase]
        if state == "activating" or substate.startswith("auto-restart"):
            return "Bridge is starting", "Wait for the capture bridge to reconnect."
        if state in {"failed", "inactive"} or self.bridge_state.get("Result") not in {None, "success"}:
            return "Bridge service stopped", "Open Device settings to restart the bridge."
        if phase == "video":
            if not device:
                return "Preview device unavailable", "The bridge has delivered frames. Check Diagnostics for the preview device."
            if self._preview_error:
                return "Preview unavailable", "The bridge has delivered frames. Open Diagnostics for the preview error."
            return "Opening preview", "The bridge has delivered frames. Waiting for the preview to receive them."
        if phase in {"opening", "mode-error"} and detail.strip():
            return BRIDGE_MESSAGES[phase][0], detail.strip()
        if phase in BRIDGE_MESSAGES:
            return BRIDGE_MESSAGES[phase]
        if not self.bridge_state and self.bridge_check_pending:
            return "Checking the capture bridge…", ""
        if not device:
            return "Preview device unavailable", "Check the kernel headers and restart Linux after installing the package."
        if not usb_card():
            return "4K X not detected", "Connect the capture card to a SuperSpeed USB port."
        if readable and self._preview_error:
            return "Preview unavailable", "Open Diagnostics for the preview error."
        return "Waiting for video", "Check that the HDMI source is on and connected to the capture card."

    def update_device_preset_label(self):
        if self.device_preset_label is not None:
            preset = configured_capture_preset(self.bridge_state)
            self.device_preset_label.set_label(f"Configured capture preset\n{preset}")

    def show_device_settings(self, _button):
        if not self.using_bridge():
            if self.image_controls_window is None:
                self.image_controls_window = ImageControlsWindow(self)
            self.image_controls_window.present()
            return
        dialog = Gtk.Window(title="Device settings", modal=True, transient_for=self, destroy_with_parent=True)
        dialog.set_default_size(460, -1)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(18)
        dialog.set_child(content)
        self.device_preset_label = Gtk.Label(xalign=0, wrap=True)
        content.append(self.device_preset_label)
        self.update_device_preset_label()

        def closed(_dialog):
            self.device_preset_label = None
            return False

        dialog.connect("close-request", closed)
        form = Gtk.Grid(column_spacing=16, row_spacing=10)
        content.append(form)
        settings = Gtk.DropDown.new_from_strings([label for label, _flag, _choices, _help in DEVICE_SETTINGS])
        options = Gtk.DropDown(hexpand=True)
        for row, (title, dropdown) in enumerate((("_Setting", settings), ("_New value", options))):
            label = Gtk.Label(label=title, use_underline=True, xalign=0)
            label.set_mnemonic_widget(dropdown)
            form.attach(label, 0, row, 1, 1)
            form.attach(dropdown, 1, row, 1, 1)
        guidance = Gtk.Label(xalign=0, wrap=True)
        guidance.add_css_class("dim-label")
        content.append(guidance)
        read_status = Gtk.Button(label="Read current settings", halign=Gtk.Align.START)
        read_status.set_tooltip_text("Read the 4K X firmware, USB mode, HDMI range and tone mapping")
        content.append(read_status)
        device_status = Gtk.Label(xalign=0, wrap=True, selectable=True, visible=False)
        device_status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        content.append(device_status)
        content.append(Gtk.Separator())
        content.append(Gtk.Label(
            label="Reading settings or applying changes can briefly interrupt the bridge. "
                  "End any OpenCapture or OBS recording first.",
            xalign=0, wrap=True,
        ))

        footer = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        restart = Gtk.Button(label="Restart bridge")
        button = Gtk.Button(label="Apply setting")
        button.add_css_class("suggested-action")
        footer.append(restart)
        footer.append(button)
        content.append(footer)
        result = Gtk.Label(xalign=0, wrap=True, selectable=True)
        content.append(result)
        if self.recording:
            result.set_label("Stop the recording to change device settings.")

        def selected_value():
            _label, flag, choices, description = DEVICE_SETTINGS[settings.get_selected()]
            position = options.get_selected()
            value = tuple(choices)[position - 1] if 0 < position <= len(choices) else None
            return flag, value, description

        def update_controls(*_args):
            flag, value, description = selected_value()
            issue = preset_link_issue(value, self.bridge_state) if flag == "capture-mode" else ""
            available = not self.control_pending and not self.recording
            settings.set_sensitive(available)
            options.set_sensitive(available)
            restart.set_sensitive(available)
            read_status.set_sensitive(available and usb_card() is not None)
            button.set_sensitive(bool(available and value and not issue))
            guidance.set_label(issue or description)

        def refresh_controls():
            if not dialog.get_visible():
                return GLib.SOURCE_REMOVE
            update_controls()
            return GLib.SOURCE_CONTINUE

        def update_options(*_args):
            _label, _flag, choices, _description = DEVICE_SETTINGS[settings.get_selected()]
            options.set_model(Gtk.StringList.new(["Select a value", *choices.values()]))
            options.set_selected(0)
            result.set_label("Stop the recording to change device settings." if self.recording else "")
            update_controls()

        def finished(process, outcome, action):
            self.control_pending = False
            try:
                _ok, stdout, stderr = process.communicate_utf8_finish(outcome)
                if process.get_successful():
                    if action == "read-status":
                        device_status.set_text((stdout or "").strip() or "No device settings were returned.")
                        device_status.set_visible(True)
                        result.set_label("")
                    else:
                        options.set_selected(0)
                        result.set_label("The bridge is reconnecting.")
                else:
                    result.set_label((stderr or "").strip() or "The request was cancelled or failed.")
            except GLib.Error as err:
                result.set_label(err.message)
            update_controls()
            self.update_device_preset_label()

        def request_control(args):
            if self.control_pending or self.recording:
                return
            if args[0] == "read-status" and usb_card() is None:
                result.set_label("Connect the Elgato 4K X before reading its settings.")
                return
            device_status.set_visible(False)
            try:
                process = Gio.Subprocess.new(
                    ["/usr/bin/pkexec", "--disable-internal-agent",
                     "/usr/lib/opencapture/opencapture-control", *args],
                    Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
                )
            except GLib.Error as err:
                result.set_label(err.message)
                return
            self.control_pending = True
            update_controls()
            result.set_label("Waiting for administrator approval…")
            process.communicate_utf8_async(None, None, lambda child, outcome: finished(child, outcome, args[0]))

        def apply(_button):
            update_controls()
            if button.get_sensitive():
                flag, value, _description = selected_value()
                request_control((flag, value))

        settings.connect("notify::selected", update_options)
        options.connect("notify::selected", update_controls)
        restart.connect("clicked", lambda _button: request_control(("restart",)))
        read_status.connect("clicked", lambda _button: request_control(("read-status",)))
        button.connect("clicked", apply)
        update_options()
        dialog.present()
        GLib.timeout_add_seconds(2, refresh_controls)

    def watch(self, pipeline):
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.message, pipeline)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.dispose_pipeline(pipeline)
            raise RuntimeError("The media pipeline could not start.")

    @staticmethod
    def dispose_pipeline(pipeline):
        pipeline.set_state(Gst.State.NULL)
        pipeline.get_bus().remove_signal_watch()
        descriptor = loopback_fds.pop(pipeline.get_name(), None)
        if descriptor is not None:
            os.close(descriptor)

    def record_feed_overrun(self, _queue):
        if self.record_input is not None:
            self.record_feed_overruns += 1

    def forward_frame(self, sink, target, audio_source=None):
        sample = sink.emit("pull-sample")
        if not sample:
            return Gst.FlowReturn.OK
        incoming = sample.get_buffer()
        if incoming is None:
            return Gst.FlowReturn.OK
        if target == "record_audio":
            # The audio server may move a live stream when its device disappears.
            device = self.audio
            if not device or audio_source.get_property("current-device") != device:
                return Gst.FlowReturn.OK
            self.last_audio = time.monotonic()
            output = self.monitor_input
            if output:
                buffer = retimestamped_buffer(incoming, Gst.CLOCK_TIME_NONE)
                if buffer is not None:
                    output.emit("push-buffer", buffer)
        else:
            with self.snapshot_lock:
                destination = self.snapshot_target
                self.snapshot_target = None
            if destination:
                Thread(target=self.encode_snapshot, args=(sample, destination)).start()
        source = getattr(self, target)
        if source:
            if target == "record_audio" and self.record_audio_device not in (None, device):
                return Gst.FlowReturn.OK
            if not sample.get_caps().is_equal(source.get_property("caps")):
                return Gst.FlowReturn.OK
            segment = sample.get_segment()
            pts = Gst.CLOCK_TIME_NONE
            if segment and incoming.pts != Gst.CLOCK_TIME_NONE:
                pts = segment.to_running_time(Gst.Format.TIME, incoming.pts)
            if pts == Gst.CLOCK_TIME_NONE:
                pts = sink.get_current_running_time()
            if pts == Gst.CLOCK_TIME_NONE or pts < self.record_origin:
                return Gst.FlowReturn.OK
            buffer = retimestamped_buffer(incoming, pts - self.record_origin)
            if buffer is None:
                return Gst.FlowReturn.OK
            pushed = source.emit("push-buffer", buffer)
            if (target == "record_audio" and pushed == Gst.FlowReturn.OK
                    and source is self.record_audio and self.record_audio_device is None):
                self.record_audio_device = device
        return Gst.FlowReturn.OK

    def start_preview(self, device):
        bridge = self.using_bridge()
        source = LOOPBACK_SOURCE if bridge else VIDEO_SOURCE + " ! capsfilter name=capture_caps"
        description = (
            source + " ! identity name=input_counter signal-handoffs=false"
            " ! queue ! decodebin ! video/x-raw"
            " ! identity name=decoded_counter signal-handoffs=false ! tee name=video"
            " video. ! valve name=raw_screen drop-mode=forward-sticky-events"
            # Keep the source color space and bit depth for GTK's display color management.
            + DISPLAY_CHAIN.format(rate=self.preview_rate, format="")
            # Frames reach Python only while a recording or snapshot needs them.
            + " video. ! valve name=record_gate drop=true drop-mode=forward-sticky-events"
            " ! queue name=record_feed leaky=downstream"
            " max-size-buffers=2 max-size-bytes=0 max-size-time=0"
            " ! appsink name=frames emit-signals=true sync=false async=false max-buffers=2 drop=true"
        )
        pipeline = Gst.parse_launch(description)
        mode = None
        if bridge:
            mode = loopback_mode(device)
            open_loopback(pipeline, device, mode)
        else:
            pipeline.get_by_name("input").set_property("device", device)
        if not bridge:
            requested = self.selected_capture_mode()
            caps = Gst.Caps.from_string(requested.caps) if requested else automatic_video_caps()
            pipeline.get_by_name("capture_caps").set_property("caps", caps)
        screen = pipeline.get_by_name("screen")
        pipeline.get_by_name("frames").connect("new-sample", self.forward_frame, "record_input")
        pipeline.get_by_name("record_feed").connect("overrun", self.record_feed_overrun)
        started = time.monotonic()
        self.watch(pipeline)
        self.picture.set_paintable(screen.get_property("paintable"))
        self.preview = pipeline
        self.capture_rate_sample = (started, 0, 0)
        self.device = device
        self.preview_mode = mode
        self.last_video = time.monotonic()
        self.audio_check_after = 0.0

    def refresh_audio(self, now):
        bridge = self.using_bridge()
        if self.audio_capture:
            if now - max(self.audio_started, self.last_audio) > 3:
                self.stop_audio_capture("No audio samples arrived from the capture input.")
            if bridge:
                return
        if not self.preview or self.audio_check_pending or now < self.audio_check_after:
            return
        preview = self.preview
        key = self.capture_input_key
        selected = self.video_devices.get(key)
        override = self.audio_input_overrides.get(key)
        recording_device = self.record_audio_device
        self.audio_check_pending = True
        self.audio_check_after = now + (1 if self.record_audio else 3)

        def find_device():
            choices = ()
            try:
                if bridge:
                    device = hdmi_audio(recording_device) if recording_device else hdmi_audio()
                else:
                    choices = audio_inputs()
                    wanted = recording_device or override
                    if wanted:
                        device = next((source.name for source in choices if source.name == wanted), None)
                    else:
                        matches = [source.name for source in choices
                                   if selected and selected.usb_parent and source.usb_parent == selected.usb_parent]
                        device = matches[0] if len(matches) == 1 else None
            except (GLib.Error, RuntimeError) as err:
                GLib.idle_add(complete, None, choices, str(err))
            else:
                GLib.idle_add(complete, device, choices, None)

        def complete(device, choices, error):
            self.audio_check_pending = False
            if (self.closed or self.preview != preview or self.capture_input_key != key
                    or self.audio_input_overrides.get(key) != override):
                return GLib.SOURCE_REMOVE
            if not bridge and not error and self.audio_devices != choices:
                self.audio_devices = choices
                self.sync_audio_inputs()
            if self.record_audio_device and device and device != self.record_audio_device:
                return GLib.SOURCE_REMOVE
            if error:
                self.audio_error = error
            if device and not self.audio_capture:
                try:
                    self.start_audio_capture(device)
                except (GLib.Error, RuntimeError) as err:
                    self.audio_error = str(err)
            return GLib.SOURCE_REMOVE

        Thread(target=find_device, daemon=True).start()

    def start_audio_capture(self, device):
        capture = Gst.parse_bin_from_description(AUDIO_CHAIN, False)
        source = capture.get_by_name("audio")
        source.set_property("device", device)
        capture.get_by_name("audio_frames").connect("new-sample", self.forward_frame, "record_audio", source)
        if self.preview.add(capture) is False:
            raise RuntimeError("The HDMI audio pipeline could not be attached.")
        self.audio_capture, self.audio = capture, device
        self.audio_started = time.monotonic()
        # Attaching to the running preview keeps audio and video on the same timeline.
        if not capture.sync_state_with_parent():
            self.stop_audio_capture()
            raise RuntimeError("The HDMI audio pipeline could not start.")

    def stop_audio_capture(self, error=None):
        capture, self.audio_capture = self.audio_capture, None
        self.audio = None
        self.last_audio = 0.0
        self.audio_error = error
        if capture and self.record_audio:
            self.note.set_label("HDMI audio interrupted. Waiting for the source to reconnect.")
        if capture:
            capture.set_state(Gst.State.NULL)
            self.preview.remove(capture)
        self.stop_monitor()
        self.update_audio_meters()

    def stop_preview(self):
        self.stop_audio_capture()
        self.stop_tonemapped_preview()
        if self.preview:
            self.dispose_pipeline(self.preview)
            self.preview = None
        self.device = None
        self.preview_mode = None
        self.mode = ""
        self.capture_rate_sample = self.preview_rate_sample = None
        self.input_buffers_per_sec = self.preview_fps = None
        self.received_fps = 0.0
        self.image_controls_readback = None
        self.hdr_input = False
        self.hdr_relay = False
        self.sync_preferences()
        self.picture.set_paintable(None)

    def renders_hdr_on_gpu(self):
        # GTK maps BT.2100 PQ frames to the display's color state while it renders them.
        # Only the software renderer needs the service's pre-converted SDR preview.
        renderer = self.get_renderer()
        return renderer is not None and not isinstance(renderer, Gsk.CairoRenderer)

    def update_tonemapped_preview(self, now):
        if (not self.using_bridge() or not self.hdr_input or not HDR_PREVIEW_READY.is_file()
                or self.renders_hdr_on_gpu()):
            self.stop_tonemapped_preview()
            return
        if self.tonemapped_preview or now < self.tonemapped_retry_after:
            return
        device = loopback_device(SDR_PREVIEW_LABEL)
        if not preview_can_read(device):
            return
        self.tonemapped_retry_after = now + 5
        try:
            pipeline = Gst.parse_launch(
                LOOPBACK_SOURCE + DISPLAY_CHAIN.format(rate=self.preview_rate, format="")
            )
            mode = loopback_mode(device)
            if not (mode or "").startswith("YU12:"):
                raise RuntimeError("The tone-mapped preview is not ready.")
            open_loopback(pipeline, device, mode)
            self.watch(pipeline)
        except (GLib.Error, OSError, RuntimeError) as err:
            self.note.set_label(f"SDR preview unavailable. {err}")
            return
        self.tonemapped_preview = pipeline
        self.preview.get_by_name("raw_screen").set_property("drop", True)
        self.picture.set_paintable(pipeline.get_by_name("screen").get_property("paintable"))

    def stop_tonemapped_preview(self):
        if self.tonemapped_preview:
            self.dispose_pipeline(self.tonemapped_preview)
            self.tonemapped_preview = None
            if self.preview:
                self.preview.get_by_name("raw_screen").set_property("drop", False)
                self.picture.set_paintable(self.preview.get_by_name("screen").get_property("paintable"))

    def waiting_for_capture_modes(self, now):
        return (self.capture_mode_target is not None and self.capture_modes is None
                and self.capture_mode_probe_error is None and now < self.capture_mode_wait_until)

    def sample_capture_rate(self, now):
        if not self.preview or self.capture_rate_sample is None:
            return 0.0
        incoming, decoded = (
            self.preview.get_by_name(name).get_property("stats").get_value("num-buffers")
            for name in ("input_counter", "decoded_counter")
        )
        then, previous_input, previous_decoded = self.capture_rate_sample
        elapsed = now - then
        self.capture_rate_sample = (now, incoming, decoded)
        if elapsed <= 0 or incoming < previous_input or decoded < previous_decoded:
            self.input_buffers_per_sec = None
            return 0.0
        self.input_buffers_per_sec = (incoming - previous_input) / elapsed
        return (decoded - previous_decoded) / elapsed

    def sample_preview_rate(self):
        pipeline = self.tonemapped_preview or self.preview
        self.preview_fps = None
        if pipeline is None:
            self.preview_rate_sample = None
            return
        sink = pipeline.get_by_name("screen")
        rendered = sink.get_property("stats").get_value("rendered")
        now = time.monotonic()
        previous = self.preview_rate_sample
        self.preview_rate_sample = (sink, now, rendered)
        if previous is not None:
            prior_sink, then, count = previous
            if prior_sink == sink and now > then and rendered >= count:
                self.preview_fps = (rendered - count) / (now - then)

    def tick(self):
        bridge = self.using_bridge()
        device = self.selected_video_node()
        readable = preview_can_read(device)
        if not readable:
            self._preview_error = None
        now = time.monotonic()
        self.probe_capture_modes(now)
        relay_ready = bridge and HDR_RELAY_READY.is_file()
        if self.record_relay and not relay_ready:
            self.stop_recording()
        self.refresh_bridge_state(now)
        fps = self.sample_capture_rate(now)
        if fps > 0:
            self.last_video = now
        mode_changed = bool(self.preview and bridge and loopback_mode(device) != self.preview_mode)
        if self.preview and (not readable or device != self.device or mode_changed
                             or now - self.last_video > 5):
            if self.recording and not self.record_relay:
                self.stop_recording()
            self.stop_preview()
            self.retry_after = now + (0.5 if mode_changed else 2)
        if (not self.preview and readable and now >= self.retry_after and not self.stop_pending
                and not self.waiting_for_capture_modes(now)):
            if not bridge:
                self.refresh_capture_inputs()
                device = self.selected_video_node()
            try:
                if device and not self.waiting_for_capture_modes(now):
                    self.start_preview(device)
            except (GLib.Error, OSError, RuntimeError) as err:
                self._preview_error = str(err)
                self.retry_after = now + 5
        receiving = bool(self.preview and fps > 0)
        self.received_fps = fps if receiving else 0.0
        self.empty_preview.set_visible(not receiving)
        if not receiving:
            self.update_signal_badge(None)
        if receiving:
            self._preview_error = None
            caps = self.preview.get_by_name("frames").get_static_pad("sink").get_current_caps()
            if caps:
                mode = caps.get_structure(0)
                self.mode = f"{mode.get_value('width')} × {mode.get_value('height')}"
                hdr = is_hdr10(caps)
                relay = hdr and relay_ready
                if (hdr, relay) != (self.hdr_input, self.hdr_relay):
                    self.hdr_input, self.hdr_relay = hdr, relay
                    self.sync_preferences()
                if self.record_input and not caps.is_equal(self.record_input.get_property("caps")):
                    self.stop_recording()
                self.update_signal_badge(caps)
            negotiated = None
            if not bridge:
                source_caps = self.preview.get_by_name("input").get_static_pad("src").get_current_caps()
                negotiated = video_mode_from_caps(source_caps)
            self.status.set_label(negotiated.label if negotiated else self.mode)
            self.update_tonemapped_preview(now)
            dynamic_range = "HDR10" if self.hdr_input else "SDR"
            preview_info = "\nTone-mapped SDR preview" if self.tonemapped_preview else ""
            status_text = self.bridge_state.get("StatusText", "")
            if bridge and status_text.startswith("video:"):
                fallback = re.search(r" · (USB fallback at [0-9]+ Mbps)(?: ·|$)", status_text)
                if fallback:
                    preview_info += f"\n{fallback[1]}"
            self.signal_detail.set_label(f"{fps:.0f} fps decoded · {dynamic_range}{preview_info}")
        else:
            status, hint = self.waiting_for_video(device, readable)
            self.status.set_label(status)
            self.signal_detail.set_label("")
            self.empty_title.set_label(status)
            self.hint.set_label(hint)
        self.sample_preview_rate()
        self.refresh_audio(now)
        live_audio = bool(self.audio_capture and now - self.last_audio <= 1.5)
        if live_audio and self.audio_error:
            self.audio_error = None
            if self.record_audio:
                self.note.set_label("HDMI audio reconnected. Recording continues.")
        audio_status = "Reconnecting HDMI audio" if self.audio_error else "Waiting for audio"
        monitoring = self.listen.get_active()
        if live_audio:
            if monitoring and not self.monitor_pipeline:
                self.start_monitor()
            audio_status = "Monitoring HDMI audio" if self.monitor_pipeline else "Audio available"
        else:
            self.stop_monitor()
            self.update_audio_meters()
        self.audio_status.set_label(audio_status)
        self.sync_input_sensitivity()
        self.listen.set_sensitive(live_audio or monitoring)
        self.snapshot.set_sensitive(receiving and not self.snapshot_busy and not self.control_pending)
        self.update_record_stats(now)
        self.recording_badge.set_visible(self.recording is not None)
        self.update_record_gate()
        self.apply_hdmi_signal(receiving)
        self.update_storage()
        sync_simple_panel(self)
        self.record.set_sensitive(
            not self.stop_pending and not self.control_pending and (receiving or self.recording is not None)
        )
        return GLib.SOURCE_CONTINUE

    def toggle_record(self, _button):
        if self.recording:
            self.stop_recording()
            return
        if not self.preview or self.control_pending:
            return
        try:
            caps = self.preview.get_by_name("frames").get_static_pad("sink").get_current_caps()
            if not caps:
                raise RuntimeError("Wait until the preview receives video.")
            destination = self.new_capture_path("Capture", self.container)
            quantizer = QUALITY[self.quality][1]
            if self.using_bridge() and is_hdr10(caps) and HDR_RELAY_READY.is_file():
                self.begin_recording(caps, destination, quantizer, relay=True)
            else:
                self.start_raw_recording(caps, destination, quantizer, self.recording_encoders(caps))
        except (GLib.Error, RuntimeError) as err:
            self.note.set_label(f"Recording could not start. {err}")

    def recording_encoders(self, caps):
        if self.encoder == "cpu":
            return (None,)
        detected = recording_hardware_encoders(caps, self.container)
        if self.encoder == "auto":
            return (*detected, None)
        compatible = tuple(name for name in detected if name.startswith(self.encoder))
        if compatible:
            return compatible
        if self.container == "mp4" and caps.is_fixed() and has_hdr_metadata(caps.get_structure(0)):
            raise RuntimeError("Choose MKV for hardware encoding with this HDR metadata, or Automatic or CPU for MP4.")
        raise RuntimeError(f"{ENCODERS[self.encoder]} is unavailable for this source. Choose Automatic or CPU.")

    def start_raw_recording(self, caps, destination, quantizer, encoders):
        for index, encoder in enumerate(encoders):
            remaining = encoders[index + 1:]
            try:
                self.begin_recording(caps, destination, quantizer, hardware=encoder, remaining=remaining)
                return
            except (GLib.Error, RuntimeError) as err:
                if not remaining:
                    if encoder:
                        family = "nv" if encoder.startswith("nv") else "va"
                        raise RuntimeError(f"{ENCODERS[family]} could not start. {err}") from err
                    raise
                GLib.log_default_handler(
                    "OpenCapture", GLib.LogLevelFlags.LEVEL_WARNING, f"Could not start {encoder}. {err}", None
                )
                destination = self.new_capture_path("Capture", destination.suffix[1:], destination.parent)

    def begin_recording(self, caps, destination, quantizer, *, relay=False, hardware=None, remaining=()):
        container = destination.suffix[1:]
        partial = destination.with_suffix(f".{container}.partial")
        muxer = (
            "mp4mux fragment-duration=2000 fragment-mode=first-moov-then-finalise"
            if container == "mp4" else "matroskamux"
        )
        relay_keyframe_time = None
        backend = None
        hardware_state = None
        if relay:
            pipeline, relay_keyframe_time = hdr_relay_pipeline(muxer)
            source, audio, origin = None, None, 0
        else:
            pipeline, source, audio, origin = self.raw_recording_pipeline(caps, muxer, container, quantizer, hardware)
            if hardware:
                backend = "NVIDIA NVENC" if hardware.startswith("nv") else "VA-API"
                output_started = Event()
                hardware_state = (remaining, quantizer, output_started)

                def first_video(_pad, _info):
                    output_started.set()
                    return Gst.PadProbeReturn.REMOVE

                pipeline.get_by_name("record_video").get_static_pad("src").add_probe(
                    Gst.PadProbeType.BUFFER, first_video
                )
            else:
                backend = "CPU x265" if is_hdr10(caps) else "CPU x264"
        pipeline.get_by_name("file").set_property("location", str(partial))
        try:
            self.watch(pipeline)
        except RuntimeError:
            try:
                if partial.stat().st_size == 0:
                    partial.unlink()
            except OSError:
                pass
            raise
        self.destination, self.recording = destination, pipeline
        self.sync_input_sensitivity()
        self.record_partial = partial
        now = time.monotonic()
        self.record_started = None if relay or hardware else now
        self.record_origin = origin
        self.record_feed_overruns = 0
        self.recording_rate_sample = (0, now)
        self.recording_fps = None
        self.record_input = source
        self.update_record_gate()
        self.record_audio_device = None
        if audio:
            # Start the live mixer with one silent S16LE stereo sample at time zero.
            silence = Gst.Buffer.new_wrapped(bytes(4))
            silence.pts = 0
            silence.duration = Gst.SECOND // 48000
            audio.emit("push-buffer", silence)
            if not self.audio:
                self.audio_check_after = 0.0
        self.record_audio = audio
        self.record_relay = relay_keyframe_time
        self.record_backend = backend
        self.record_hardware = hardware_state
        if hardware_state:
            GLib.timeout_add_seconds(HARDWARE_START_TIMEOUT_SECONDS, self.check_hardware_start, pipeline)
        self.last_recording_video_counts = None
        suffix = " · Source quality" if relay else ""
        if not relay and not audio:
            suffix = " (video only)"
        if backend:
            suffix += f" · {backend}"
        self.note.set_label(f"Recording {destination.name}{suffix}")
        self.set_record_button("Stop recording", "active")
        self.sync_input_sensitivity()
        self.sync_preferences()
        self.update_record_stats(time.monotonic())

    def raw_recording_pipeline(self, caps, muxer, container, quantizer, hardware):
        audio_encoder = (
            "avenc_aac perfect-timestamp=true ! aacparse"
            if container == "mp4" else "opusenc perfect-timestamp=true"
        )
        hdr = is_hdr10(caps)
        rate_options = "skip-to-first=true max-duplication-time=250000000"
        converter = "videoconvert"
        if hardware:
            codec, raw_format, profile = hardware_video_format(hdr)
            input_caps = f"video/x-raw,format={raw_format}"
            if hdr:
                color = hdr_colorimetry(caps)
                input_caps += f",colorimetry=(string){color}"
            nvenc = hardware.startswith("nv")
            options = (
                "preset=p4 rc-mode=constqp bframes=0 zerolatency=true"
                f" qp-const-i={quantizer} qp-const-p={quantizer}" if nvenc else
                "name=video_encoder"
            )
            video_encoder = (
                f"{input_caps} ! {hardware} {options}"
                f" ! video/x-{codec},profile=(string){profile},alignment=au ! {codec}parse"
            )
            if hdr and (not nvenc or container == "mkv"):
                video_encoder += " ! capssetter name=video_color"
        elif hdr:
            has_width, width = caps.get_structure(0).get_int("width")
            if has_width and width >= 3840:
                # Preserve source timing without spending encoder time filling gaps.
                rate_options = "skip-to-first=true drop-only=true"
                cpu_count = getattr(os, "process_cpu_count", os.cpu_count)() or 1
                if cpu_count >= 8:
                    converter += " n-threads=4"
            video_encoder = (
                "video/x-raw,format=I420_10LE ! x265enc name=video_encoder speed-preset=ultrafast"
                " tune=zerolatency ! video/x-h265,profile=main-10 ! h265parse"
            )
            if container == "mkv":
                # x265 writes HDR10 SEI itself. Correct the Matroska copy of those values.
                video_encoder += " ! capssetter name=video_color"
        else:
            video_encoder = (
                "video/x-raw,format=I420 ! x264enc speed-preset=ultrafast tune=zerolatency"
                f" pass=qual quantizer={quantizer} ! h264parse"
            )
        video_caps = " ! video/x-h265,stream-format=hvc1" if hdr and container == "mp4" else ""
        pipeline = Gst.parse_launch(
            "appsrc name=input is-live=true format=time max-buffers=8"
            " max-bytes=0 leaky-type=downstream"
            f" ! videorate name=record_rate {rate_options} ! {converter}"
            f" ! {video_encoder}{video_caps} ! queue name=record_video"
            " ! identity name=mux_video_counter signal-handoffs=false ! mux.video_0"
            f" {muxer} name=mux ! filesink name=file"
            + (" appsrc name=audio is-live=true format=time max-buffers=32"
               # The live mixer fills missing input with silence and finalizes when audio appsrc ends.
               " max-bytes=0 leaky-type=downstream ! audiomixer latency=200000000"
               # Keep both input channels while allowing each encoder its preferred sample format.
               f" ! {HDMI_STEREO} ! audioconvert ! {HDMI_STEREO} ! {audio_encoder} ! queue ! mux.audio_0"
               if self.include_hdmi_audio else "")
        )
        source = pipeline.get_by_name("input")
        source.set_property("caps", caps)
        color_filter = pipeline.get_by_name("video_color")
        if color_filter is not None:
            color_filter.set_property("caps", encoded_color_caps(caps, "h265", container))
        if hardware and not hardware.startswith("nv"):
            va_encoder = pipeline.get_by_name("video_encoder")
            configure_va_encoder(va_encoder, quantizer)
            if hdr:
                keep_main10_profile(va_encoder.get_static_pad("src"))
        elif hdr and not hardware:
            pipeline.get_by_name("video_encoder").set_property("option-string", encoder_options(caps, quantizer))
        audio = pipeline.get_by_name("audio")
        if audio:
            audio.set_property("caps", Gst.Caps.from_string(HDMI_AUDIO_FORMAT))
        origin = self.preview.get_current_running_time()
        if origin == Gst.CLOCK_TIME_NONE:
            raise RuntimeError("Wait until the preview clock is running.")
        return pipeline, source, audio, origin

    def check_hardware_start(self, pipeline):
        if pipeline == self.recording and self.record_hardware and not self.stop_pending:
            _, _, output_started = self.record_hardware
            if not output_started.is_set():
                if not self.received_fps:
                    return GLib.SOURCE_CONTINUE
                error = "No encoded video arrived."
                if not self.retry_hardware_start(error):
                    self.finish_recording(f"{self.record_backend} could not start. {error}")
        return GLib.SOURCE_REMOVE

    def retry_hardware_start(self, error):
        if (not self.record_hardware or not self.record_input or not self.preview
                or self.stop_pending or self.close_pending or self.control_pending):
            return False
        remaining, quantizer, output_started = self.record_hardware
        if output_started.is_set() or not remaining:
            return False
        caps = self.record_input.get_property("caps")
        live_caps = self.preview.get_by_name("frames").get_static_pad("sink").get_current_caps()
        if not live_caps or not caps.is_equal(live_caps):
            return False
        destination = self.new_capture_path("Capture", self.destination.suffix[1:], self.destination.parent)
        partial = self.record_partial
        previous_backend = self.record_backend
        self.finish_recording(error)
        recovery = " Open Library to recover a copy of the partial recording." if partial.exists() else ""
        try:
            self.start_raw_recording(caps, destination, quantizer, remaining)
        except (GLib.Error, RuntimeError) as err:
            self.note.set_label(f"Recording could not start. {err}{recovery}")
        else:
            self.note.set_label(f"{self.note.get_label()}. {previous_backend} could not start.{recovery}")
        return True

    def recording_video_counts(self):
        if not self.recording:
            return None
        rate = self.recording.get_by_name("record_rate")
        if not rate:
            return None
        source = self.recording.get_by_name("input")
        queue_drops = source.get_property("dropped") if source.find_property("dropped") else None
        counter = self.recording.get_by_name("mux_video_counter")
        frames = counter.get_property("stats").get_value("num-buffers")
        return RecordingVideoCounts(
            frames, self.record_feed_overruns, queue_drops,
            rate.get_property("drop"), rate.get_property("duplicate"),
        )

    def set_record_button(self, label, state=None):
        self.record.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self.record.set_tooltip_text(f"{label} (Ctrl+Shift+R)")
        for css_class in ("active", "saving"):
            if css_class == state:
                self.record.add_css_class(css_class)
            else:
                self.record.remove_css_class(css_class)

    def bridge_preset_key(self):
        label = configured_capture_preset(self.bridge_state) if self.bridge_state else None
        return next((key for key, value in CAPTURE_PRESETS.items() if value == label), None)

    def set_bridge_preset(self, key):
        """Apply a bridge capture preset after administrator approval."""
        if self.control_pending or self.recording:
            return
        try:
            process = Gio.Subprocess.new(
                ["/usr/bin/pkexec", "--disable-internal-agent",
                 "/usr/lib/opencapture/opencapture-control", "capture-mode", key],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
            )
        except GLib.Error as err:
            self.note.set_label(err.message)
            return
        self.control_pending = True
        self.note.set_label("Waiting for administrator approval…")

        def finished(child, outcome):
            self.control_pending = False
            try:
                _ok, _stdout, stderr = child.communicate_utf8_finish(outcome)
                ok = child.get_successful()
            except GLib.Error as err:
                ok, stderr = False, err.message
            self.bridge_check_after = 0
            self.note.set_label("The bridge is switching modes." if ok
                                else (stderr or "").strip() or "The change was cancelled.")
            sync_simple_panel(self)

        process.communicate_utf8_async(None, None, finished)

    def apply_hdmi_signal(self, receiving):
        """Describe the HDMI source from the bridge's own reading when available."""
        if not self.using_bridge():
            return
        signal = read_hdmi_signal()
        if signal is None:
            return
        if signal["signal"] != "locked":
            self.source_name = None
            if not receiving:
                sync_source(self)
            return
        self.source_name = friendly_source_name(signal.get("source"))
        try:
            height = int(signal["height"])
        except (KeyError, ValueError):
            return
        sync_source(self, height, signal.get("refresh"), signal.get("range", "SDR") != "SDR")

    def update_storage(self):
        recording = self.recording is not None
        if recording:
            self.record_timer.add_css_class("running")
        else:
            self.record_timer.remove_css_class("running")
            self.record_timer.set_label("00:00")
            self.recording_size = None
        try:
            stats = os.statvfs(self.folder)
            free = f"{GLib.format_size(stats.f_bavail * stats.f_frsize)} free"
        except OSError:
            free = ""
        size = getattr(self, "recording_size", None)
        self.storage_label.set_label(f"{size} · {free}" if size and free else free)

    def update_signal_badge(self, caps):
        if caps is None:
            self.signal_badge.set_label("No signal")
            self.signal_dot.remove_css_class("live")
            self.dynamic_range_badge.set_visible(False)
            sync_source(self)
            return
        fields = caps.get_structure(0)
        height = fields.get_value("height")
        has_rate, numerator, denominator = fields.get_fraction("framerate")
        rate = f"{numerator / denominator:.2f}".rstrip("0").rstrip(".") if has_rate and denominator else ""
        self.signal_badge.set_label(f"{height}p{rate}" if rate else f"{height}p")
        self.signal_dot.add_css_class("live")
        self.dynamic_range_badge.set_label("HDR10" if self.hdr_input else "SDR")
        self.dynamic_range_badge.set_visible(True)
        if self.hdr_input:
            self.dynamic_range_badge.add_css_class("hdr")
        else:
            self.dynamic_range_badge.remove_css_class("hdr")
        sync_source(self, height, rate, self.hdr_input)

    def update_record_stats(self, now):
        if self.record_hardware and self.record_started is None:
            _, _, output_started = self.record_hardware
            if not output_started.is_set():
                self.record_stats.set_label("Waiting for encoder…")
                return
            self.record_started = now
        if self.record_relay and self.record_started is None:
            self.record_started = self.record_relay()
            if self.record_started is None:
                self.record_stats.set_label("Waiting for a keyframe…")
                return
        if self.record_started is None:
            self.record_stats.set_label("")
            return
        hours, remainder = divmod(max(0, int(now - self.record_started)), 3600)
        minutes, seconds = divmod(remainder, 60)
        try:
            size = self.record_partial.stat().st_size
        except OSError:
            size = 0
        elapsed_text = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        self.record_stats.set_label(elapsed_text)
        self.record_timer.set_label(elapsed_text)
        self.recording_size = GLib.format_size(size)
        label = f"{elapsed_text}   {GLib.format_size(size)}"
        counts = self.recording_video_counts()
        if counts is not None:
            last_frames, sampled_at = self.recording_rate_sample
            elapsed = now - sampled_at
            if elapsed >= 0.5:
                self.recording_fps = (counts.frames_to_mux - last_frames) / elapsed
                self.recording_rate_sample = (counts.frames_to_mux, now)
            if self.recording_fps is not None:
                label += f"   ·   {self.recording_fps:.1f} fps to mux"
            adjustments = (
                (counts.feed_overruns, "feed overruns"),
                (counts.input_queue_drops, "input drops"),
                (counts.timing_drops, "timing drops"),
                (counts.repeated_frames, "repeated"),
            )
            for count, description in adjustments:
                if count:
                    label += f"   ·   {count} {description}"
        self.recording_badge.set_tooltip_text(label)

    def stop_recording(self):
        if not self.stop_pending:
            self.stop_pending = True
            self.set_record_button("Saving…", "saving")
            audio = self.record_audio
            self.record_input = self.record_audio = None
            if self.record_relay:
                self.recording.send_event(Gst.Event.new_eos())
            else:
                self.recording.get_by_name("input").emit("end-of-stream")
                if audio:
                    audio.emit("end-of-stream")
            GLib.timeout_add_seconds(8, self.save_timeout, self.recording)

    def save_timeout(self, pipeline):
        if pipeline == self.recording and self.stop_pending:
            self.finish_recording("The file could not be finalized.")
        return GLib.SOURCE_REMOVE

    def finish_recording(self, error=None):
        self.record_input = self.record_audio = None
        recorded_hdmi_audio = self.record_audio_device is not None
        self.record_audio_device = None
        self.last_recording_video_counts = self.recording_video_counts()
        pipeline = self.recording
        self.dispose_pipeline(pipeline)
        no_encoded_video = self.record_hardware is not None and not self.record_hardware[2].is_set()
        empty_hardware_recording = no_encoded_video and not recorded_hdmi_audio
        if no_encoded_video:
            error = error or "The encoder stopped before producing video."
        self.recording = None
        self.sync_input_sensitivity()
        no_keyframe = self.record_relay is not None and self.record_relay() is None
        self.record_relay = None
        self.record_hardware = self.record_backend = None
        self.recording_fps = None
        self.stop_pending = False
        self.record_started = None
        self.set_record_button("Record")
        self.sync_input_sensitivity()
        self.sync_preferences()
        self.update_record_stats(time.monotonic())
        temporary = self.record_partial
        try:
            if no_keyframe or empty_hardware_recording:
                temporary.unlink(missing_ok=True)
                error = error or "No HDR video keyframe arrived."
            elif not error and temporary.stat().st_size:
                temporary.rename(self.destination)
            elif temporary.exists() and temporary.stat().st_size == 0:
                temporary.unlink()
                error = error or "No media reached the file."
        except OSError as err:
            error = str(err)
        if error:
            recovery = " Open Library to recover a copy of the partial recording." if temporary.exists() else ""
            self.note.set_label(f"Recording interrupted. {error}{recovery}")
        else:
            self.note.set_label(f"Saved {self.destination}")
        if self.close_pending:
            self.close()

    def message(self, _bus, message, pipeline):
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            GLib.log_default_handler("OpenCapture", GLib.LogLevelFlags.LEVEL_WARNING, debug or error.message, None)
            if pipeline == self.recording:
                if not self.retry_hardware_start(error.message):
                    self.finish_recording(error.message)
            elif pipeline == self.monitor_pipeline:
                self.listen.set_active(False)
                self.note.set_label(f"Audio monitor stopped. {error.message}")
            elif pipeline == self.tonemapped_preview:
                self.stop_tonemapped_preview()
                self.note.set_label(f"SDR preview interrupted. {error.message}")
                self.tonemapped_retry_after = time.monotonic() + 5
            elif pipeline == self.preview:
                if self.audio_capture and message.src.has_as_ancestor(self.audio_capture):
                    self.stop_audio_capture(error.message)
                elif message.src == pipeline or message.src.has_as_ancestor(pipeline):
                    if self.recording and not self.record_relay:
                        self.stop_recording()
                    self.stop_preview()
                    self._preview_error = error.message
                    self.retry_after = time.monotonic() + 5
        elif message.type == Gst.MessageType.EOS and pipeline == self.recording:
            self.finish_recording()
        elif message.type == Gst.MessageType.ELEMENT and pipeline == self.recording and self.record_relay:
            data = message.get_structure()
            if data and data.has_name("GstUDPSrcTimeout"):
                self.stop_recording()
        elif (message.type == Gst.MessageType.ELEMENT and pipeline == self.preview and self.audio_capture
              and message.src.has_as_ancestor(self.audio_capture)):
            data = message.get_structure()
            if data and data.has_name("level"):
                if self.audio_capture.get_by_name("audio").get_property("current-device") == self.audio:
                    self.update_audio_meters(data.get_value("rms") or ())

    def close_request(self, _window):
        if self.recording:
            self.close_pending = True
            self.stop_recording()
            return True
        self.stop_preview()
        self.closed = True
        self.capture_devices.close()
        if self.monitor_save_source:
            GLib.source_remove(self.monitor_save_source)
            self.save_monitor_volume()
        with self.snapshot_lock:
            self.snapshot_target = None
        GLib.source_remove(self.tick_source)
        return False


APP_ID = "io.github.scaptiq.OpenCapture"


def register_app_icon():
    # A bundled copy (AppImage) sits next to the code; the distribution
    # package installs the icon into the hicolor theme instead.
    display = Gdk.Display.get_default()
    if display is None:
        return
    theme = Gtk.IconTheme.get_for_display(display)
    bundled = Path(__file__).resolve().parent / "icons"
    if bundled.is_dir():
        theme.add_search_path(str(bundled))
    Gtk.Window.set_default_icon_name(APP_ID)


def main():
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("OpenCapture")
    app = Gtk.Application(application_id=APP_ID)
    app.connect("startup", lambda _app: register_app_icon())
    app.connect("activate", lambda instance: (instance.get_active_window() or CaptureWindow(instance)).present())
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
