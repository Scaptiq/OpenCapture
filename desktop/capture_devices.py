"""Discover Linux capture inputs, their modes, and writable image controls."""

from collections import Counter
from dataclasses import dataclass, replace
import errno
import fcntl
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from struct import Struct

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("GUdev", "1.0")
from gi.repository import Gst, GstVideo, GUdev


BRIDGE_INPUT = "bridge"
_BRIDGE_NODES = {
    "Elgato 4K X (Bridge)",
    "OpenCapture Preview",
    "OpenCapture HDR Conversion",
    "OpenCapture SDR Preview",
    "OpenCapture OBS HDR",
}
_VIDEO_NODE = re.compile(r"/dev/video[0-9]+")
_DEVICE_INDEX = re.compile(r"[0-9]+")
_VIRTUAL_VIDEO = "/sys/devices/virtual/video4linux/"
_ELGATO_4K_X_PRODUCTS = {"009b", "009c", "009d"}
_MODE_KEY = re.compile(
    r"([a-zA-Z0-9_]{1,32}):([1-9][0-9]{0,9})x([1-9][0-9]{0,9})@([1-9][0-9]{0,9})/([1-9][0-9]{0,9})"
)
_GST_MAX_INT = (1 << 31) - 1
# These compressed formats carry a single video stream that decodebin can decode.
_COMPRESSED_MODES = {
    "MJPEG": ("image/jpeg", "MJPEG"),
    "H264": ("video/x-h264", "H.264"),
    "H265": ("video/x-h265", "HEVC"),
    "VP8": ("video/x-vp8", "VP8"),
    "VP9": ("video/x-vp9", "VP9"),
    "AV1": ("video/x-av1", "AV1"),
}
_COMPRESSED_NAMES = {media: name for name, (media, _) in _COMPRESSED_MODES.items()}
_V4L2_USER_CONTROL_BASE = 0x00980900
_IMAGE_CONTROL_NAMES = {
    _V4L2_USER_CONTROL_BASE + 0: "Brightness",
    _V4L2_USER_CONTROL_BASE + 1: "Contrast",
    _V4L2_USER_CONTROL_BASE + 2: "Saturation",
    _V4L2_USER_CONTROL_BASE + 3: "Hue",
    _V4L2_USER_CONTROL_BASE + 27: "Sharpness",
    _V4L2_USER_CONTROL_BASE + 16: "Gamma",
    _V4L2_USER_CONTROL_BASE + 28: "Backlight compensation",
}
# The following layouts are v4l2_queryctrl and v4l2_control in linux/videodev2.h.
_V4L2_QUERY_CONTROL = Struct("=II32siiiiIII")
_V4L2_CONTROL = Struct("=Ii")
_V4L2_CONTROL_INTEGER = 1
_V4L2_UNEDITABLE_FLAGS = (
    0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0040  # disabled, grabbed, read-only, inactive, write-only
    | 0x0100 | 0x0200 | 0x0400  # payload, execute-on-write, or buffer layout changes
)


def _v4l2_read_write_request(number, argument):
    # Linux x86_64 _IOWR: direction, structure size, device type, and command number.
    return (3 << 30) | (argument.size << 16) | (ord("V") << 8) | number


_VIDIOC_QUERYCTRL = _v4l2_read_write_request(36, _V4L2_QUERY_CONTROL)
_VIDIOC_G_CTRL = _v4l2_read_write_request(27, _V4L2_CONTROL)
_VIDIOC_S_CTRL = _v4l2_read_write_request(28, _V4L2_CONTROL)


@dataclass(frozen=True)
class VideoInput:
    key: str
    label: str
    node: str
    usb_parent: str | None


@dataclass(frozen=True)
class AudioInput:
    name: str
    label: str
    usb_parent: str | None


@dataclass(frozen=True)
class ImageControl:
    id: int
    label: str
    minimum: int
    maximum: int
    step: int
    default: int
    value: int


class ImageControlError(RuntimeError):
    """The live V4L2 device could not report or change an image control."""


def duplicate_capture_fd(source: Gst.Element) -> int:
    """Pin the live capture handle for an image-control operation. The caller closes it."""
    descriptor = source.get_property("device-fd")
    node = source.get_property("device")
    if descriptor < 0 or not _VIDEO_NODE.fullmatch(node or ""):
        raise ImageControlError("The video input is no longer open.")
    owned = None
    try:
        owned = os.dup(descriptor)
        opened = os.fstat(owned)
        if not stat.S_ISCHR(opened.st_mode) or opened.st_rdev != os.stat(node).st_rdev:
            raise ImageControlError("The capture device changed.")
        return owned
    except (OSError, ImageControlError) as problem:
        if owned is not None:
            os.close(owned)
        raise ImageControlError(f"Could not use the open capture device. {problem}") from problem


def _image_value(fd, control_id):
    request = bytearray(_V4L2_CONTROL.pack(control_id, 0))
    fcntl.ioctl(fd, _VIDIOC_G_CTRL, request)
    return _V4L2_CONTROL.unpack(request)[1]


def _valid_image_value(value, minimum, maximum, step):
    return type(value) is int and minimum <= value <= maximum and (value - minimum) % step == 0


def _image_control(fd, control_id):
    request = bytearray(_V4L2_QUERY_CONTROL.size)
    _V4L2_CONTROL.pack_into(request, 0, control_id, 0)
    try:
        fcntl.ioctl(fd, _VIDIOC_QUERYCTRL, request)
    except OSError as problem:
        if problem.errno in (errno.EINVAL, errno.ENOTTY):
            return None
        raise
    reported, datatype, _name, minimum, maximum, step, default, flags, *_reserved = _V4L2_QUERY_CONTROL.unpack(request)
    if (reported != control_id or datatype != _V4L2_CONTROL_INTEGER
            or flags & _V4L2_UNEDITABLE_FLAGS or minimum >= maximum
            or step <= 0 or not _valid_image_value(default, minimum, maximum, step)):
        return None
    try:
        value = _image_value(fd, control_id)
    except OSError as problem:
        if problem.errno in (errno.EINVAL, errno.EBUSY, errno.EACCES):
            return None
        raise
    if not _valid_image_value(value, minimum, maximum, step):
        return None
    return ImageControl(control_id, _IMAGE_CONTROL_NAMES[control_id], minimum, maximum, step, default, value)


def image_controls(fd: int) -> tuple[ImageControl, ...]:
    """Read the available image controls through an already open V4L2 capture handle."""
    try:
        return tuple(
            control for control_id in _IMAGE_CONTROL_NAMES if (control := _image_control(fd, control_id)) is not None
        )
    except OSError as problem:
        raise ImageControlError(f"Could not read the capture device controls. {problem.strerror}") from problem


def set_image_control(fd: int, control_id: int, value: int | None = None) -> ImageControl:
    """Write a valid value and read back the result. None restores the driver's default."""
    label = _IMAGE_CONTROL_NAMES.get(control_id)
    if label is None:
        raise ImageControlError("The image control is not supported.")
    try:
        control = _image_control(fd, control_id)
        if control is None:
            raise ImageControlError(f"{label} is no longer adjustable.")
        if value is None:
            value = control.default
        if not _valid_image_value(value, control.minimum, control.maximum, control.step):
            raise ImageControlError(f"The capture device does not accept that {label.lower()} value.")
        if value == control.value:
            return control
        request = bytearray(_V4L2_CONTROL.pack(control_id, value))
        fcntl.ioctl(fd, _VIDIOC_S_CTRL, request)
    except OSError as problem:
        raise ImageControlError(f"Could not set {label.lower()}. {problem.strerror}") from problem
    try:
        current = _image_value(fd, control_id)
    except OSError as problem:
        raise ImageControlError(f"Could not read {label.lower()} after setting it. {problem.strerror}") from problem
    return replace(control, value=current)


@dataclass(frozen=True)
class VideoMode:
    format: str
    width: int
    height: int
    fps_numerator: int
    fps_denominator: int

    @property
    def key(self) -> str:
        return f"{self.format}:{self.width}x{self.height}@{self.fps_numerator}/{self.fps_denominator}"

    @classmethod
    def from_key(cls, key: str) -> "VideoMode | None":
        """Read a saved mode key without accepting arbitrary GStreamer caps text."""
        match = _MODE_KEY.fullmatch(key) if isinstance(key, str) else None
        if not match:
            return None
        format_name, *values = match.groups()
        width, height, numerator, denominator = map(int, values)
        if max(width, height, numerator, denominator) > _GST_MAX_INT:
            return None
        if format_name not in _COMPRESSED_MODES and not _is_raw_video_format(format_name):
            return None
        rate = Fraction(numerator, denominator)
        return cls(format_name, width, height, rate.numerator, rate.denominator)

    @property
    def label(self) -> str:
        fps = f"{self.fps_numerator / self.fps_denominator:.3f}".rstrip("0").rstrip(".")
        format_label = _COMPRESSED_MODES.get(self.format, (None, self.format))[1]
        return f"{self.width} × {self.height} · {fps} fps · {format_label}"

    @property
    def caps(self) -> str:
        if self.format in _COMPRESSED_MODES:
            media = _COMPRESSED_MODES[self.format][0]
        else:
            media = f"video/x-raw,format=(string){self.format}"
        return (
            f"{media},width=(int){self.width},height=(int){self.height},"
            f"framerate=(fraction){self.fps_numerator}/{self.fps_denominator}"
        )


class VideoModeProbeError(RuntimeError):
    """The V4L2 source could not be opened to enumerate modes."""


def _is_raw_video_format(format_name):
    if not format_name or format_name == "DMA_DRM":
        return False
    format_type = GstVideo.VideoFormat.from_string(format_name)
    return format_type not in (GstVideo.VideoFormat.UNKNOWN, GstVideo.VideoFormat.ENCODED)


def _video_mode_from_structure(structure):
    format_name = _COMPRESSED_NAMES.get(structure.get_name())
    if structure.get_name() == "video/x-raw":
        format_name = structure.get_string("format")
        if not _is_raw_video_format(format_name):
            return None
    if format_name is None:
        return None
    has_width, width = structure.get_int("width")
    has_height, height = structure.get_int("height")
    has_rate, rate_n, rate_d = structure.get_fraction("framerate")
    if not (has_width and has_height and has_rate and min(width, height, rate_n, rate_d) > 0):
        return None
    rate = Fraction(rate_n, rate_d)
    return VideoMode(format_name, width, height, rate.numerator, rate.denominator)


def video_mode_from_caps(caps: Gst.Caps | None) -> VideoMode | None:
    """Read the fixed input format actually negotiated on the V4L2 source pad."""
    if caps is None or not caps.is_fixed():
        return None
    return _video_mode_from_structure(caps.get_structure(0))


def _video_modes_from_caps(caps):
    modes = set()
    decoders = None
    system_memory = Gst.CapsFeatures.from_string(Gst.CAPS_FEATURE_MEMORY_SYSTEM_MEMORY)
    # Normalize driver-provided lists while leaving unconstrained ranges automatic.
    caps = caps.normalize()
    for index in range(caps.get_size()):
        features = caps.get_features(index)
        if features.is_any() or not features.is_equal(system_memory):
            continue
        mode = _video_mode_from_structure(caps.get_structure(index))
        if mode is None or mode in modes:
            continue
        if mode.format in _COMPRESSED_MODES:
            if decoders is None:
                decoders = Gst.ElementFactory.list_get_elements(Gst.ELEMENT_FACTORY_TYPE_DECODER, Gst.Rank.MARGINAL)
            if not Gst.ElementFactory.list_filter(
                decoders, Gst.Caps.from_string(mode.caps), Gst.PadDirection.SINK, False,
            ):
                continue
        modes.add(mode)
    return tuple(sorted(modes, key=lambda mode: (
        -mode.width * mode.height, -mode.width,
        -Fraction(mode.fps_numerator, mode.fps_denominator), mode.format,
    )))


def video_modes(node: str) -> tuple[VideoMode, ...]:
    """Probe the reported modes without putting the source into streaming state."""
    if not isinstance(node, str) or not _VIDEO_NODE.fullmatch(node):
        raise VideoModeProbeError("Invalid V4L2 video device")
    source = Gst.ElementFactory.make("v4l2src")
    if source is None:
        raise VideoModeProbeError("GStreamer V4L2 source is unavailable")
    source.set_property("device", node)
    Gst.util_set_object_arg(source, "io-mode", "mmap")
    try:
        # READY opens the source. PAUSED would allocate buffers and begin streaming.
        if source.set_state(Gst.State.READY) != Gst.StateChangeReturn.SUCCESS:
            raise VideoModeProbeError(f"Could not open {node} to read video modes")
        caps = source.get_static_pad("src").query_caps(None)
    finally:
        source.set_state(Gst.State.NULL)
    return _video_modes_from_caps(caps) if caps else ()


def automatic_video_caps() -> Gst.Caps:
    """Keep automatic V4L2 inputs that decodebin can open with installed plugins."""
    allowed = Gst.Caps.from_string("video/x-raw")
    v4l2 = Gst.ElementFactory.find("v4l2src")
    if v4l2 is None:
        return allowed
    available = Gst.Caps.new_empty()
    for template in v4l2.get_static_pad_templates():
        if template.direction != Gst.PadDirection.SRC:
            continue
        caps = template.get_caps().copy()
        for index in reversed(range(caps.get_size())):
            if caps.get_structure(index).get_name() == "video/x-raw":
                caps.remove_structure(index)
        available.append(caps)
    factory_types = Gst.ELEMENT_FACTORY_TYPE_DECODER | Gst.ELEMENT_FACTORY_TYPE_DEMUXER
    factories = Gst.ElementFactory.list_get_elements(factory_types, Gst.Rank.MARGINAL)
    for factory in Gst.ElementFactory.list_filter(factories, available, Gst.PadDirection.SINK, False):
        for template in factory.get_static_pad_templates():
            if template.direction == Gst.PadDirection.SINK:
                sink_caps = template.get_caps()
                if not sink_caps.is_any():
                    allowed.append(available.intersect(sink_caps))
    return allowed.simplify()


def _label(value, fallback):
    plain = "".join(character for character in " ".join((value or "").split()) if character.isprintable())
    return plain or fallback


def _usb_device(device):
    if device is None:
        return None
    if device.get_subsystem() != "usb" or device.get_devtype() != "usb_device":
        return device.get_parent_with_subsystem("usb", "usb_device")
    return device


def _video_key(device, index, loopback, name):
    port = device.get_property("ID_PATH")
    if loopback and name:
        identity = ("virtual", name, index)
    else:
        parent = device.get_parent()
        if not port and parent:
            path = parent.get_sysfs_path()
            if path and not path.startswith("/sys/devices/virtual/"):
                port = path
        if not port:
            return None
        # A USB port may be reused by an entirely different capture card.
        identity = (
            "path", port, device.get_property("ID_VENDOR_ID"), device.get_property("ID_MODEL_ID"),
            device.get_property("ID_SERIAL_SHORT"), name, index,
        )
    return sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def _video_input(device):
    node = device.get_device_file()
    if not node or not _VIDEO_NODE.fullmatch(node):
        return None
    capabilities = (device.get_property("ID_V4L_CAPABILITIES") or "").split(":")
    if "capture" not in capabilities or "video_m2m" in capabilities:
        return None
    sysfs_path = device.get_sysfs_path() or ""
    virtual = sysfs_path.startswith(_VIRTUAL_VIDEO)
    name = _label(device.get_sysfs_attr("name") or device.get_property("ID_V4L_PRODUCT"), "")
    if virtual and name in _BRIDGE_NODES:
        return None
    usb = _usb_device(device)
    if usb and (usb.get_sysfs_attr("idVendor") or "").strip().lower() == "0fd9":
        if (usb.get_sysfs_attr("idProduct") or "").strip().lower() in _ELGATO_4K_X_PRODUCTS:
            # The dedicated bridge owns this device's USB video interface.
            return None
    loopback = virtual and device.has_sysfs_attr("max_openers") and device.has_sysfs_attr("format")
    index = device.get_sysfs_attr("index") or ("0" if loopback else "")
    if not _DEVICE_INDEX.fullmatch(index):
        return None
    key = _video_key(device, index, loopback, name)
    if key is None:
        return None
    return VideoInput(key, name or "V4L2 capture device", node, usb.get_sysfs_path() if usb else None)


class CaptureDevices:
    def __init__(self, callback):
        self._client = GUdev.Client.new(["video4linux"])
        self._signal = self._client.connect("uevent", self._changed, callback)

    @staticmethod
    def _changed(_client, action, _device, callback):
        if action in {"add", "remove", "change", "bind", "unbind", "move"}:
            callback()

    def video_inputs(self):
        devices = self._client.query_by_subsystem("video4linux") or ()
        inputs = [item for device in devices if (item := _video_input(device)) is not None]
        keys = Counter(item.key for item in inputs)
        # Without a unique identity, a choice could attach to another device later.
        inputs = [item for item in inputs if keys[item.key] == 1]
        labels = Counter(item.label for item in inputs)
        return tuple(
            replace(item, label=f"{item.label} ({item.node})") if labels[item.label] > 1 else item
            for item in sorted(inputs, key=lambda item: (item.label.casefold(), item.key))
        )

    def close(self):
        if self._signal is not None:
            self._client.disconnect(self._signal)
            self._signal = None


def _audio_sysfs_path(path):
    if not path:
        return None
    if path.startswith("/devices/"):
        path = f"/sys{path}"
    if not path.startswith("/sys/"):
        return None
    try:
        resolved = str(Path(path).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved.startswith("/sys/devices/") else None


def _audio_usb_parent(client, properties):
    if properties is None:
        return None
    paths = [properties.get_string(key) for key in ("sysfs.path", "device.sysfs.path")]
    for key in ("alsa.card", "api.alsa.card", "api.alsa.pcm.card"):
        if properties.has_field(key):
            index = str(properties.get_value(key))
            if _DEVICE_INDEX.fullmatch(index):
                paths.append(f"/sys/class/sound/card{index}")
    parents = set()
    for path in paths:
        resolved = _audio_sysfs_path(path)
        if resolved:
            usb = _usb_device(client.query_by_sysfs_path(resolved))
            parent = usb.get_sysfs_path() if usb else None
            if parent:
                parents.add(parent)
    return next(iter(parents)) if len(parents) == 1 else None


def audio_inputs():
    """List recording sources without selecting the current system default."""
    provider = Gst.DeviceProviderFactory.get_by_name("pulsedeviceprovider")
    if provider is None:
        return ()
    client = GUdev.Client.new(None)
    inputs = []
    for device in provider.get_devices() or ():
        if not device.has_classes("Audio/Source"):
            continue
        props = device.get_properties()
        if props is not None and props.get_string("device.class") == "monitor":
            continue
        # Creating the element in NULL state exposes its Pulse address without recording.
        element = device.create_element(None)
        name = element.get_property("device") if element else None
        if not name or name.startswith("@") or name.endswith(".monitor"):
            continue
        label = _label(device.get_display_name(), "Audio input")
        inputs.append(AudioInput(name, label, _audio_usb_parent(client, props)))
    inputs.sort(key=lambda item: (item.label.casefold(), item.name))
    labels = Counter(item.label for item in inputs)
    duplicates = Counter()
    for index, item in enumerate(inputs):
        if labels[item.label] > 1:
            duplicates[item.label] += 1
            inputs[index] = replace(item, label=f"{item.label} ({duplicates[item.label]})")
    return tuple(inputs)
