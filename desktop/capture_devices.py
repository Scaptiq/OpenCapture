"""Discover Linux capture inputs from udev and the PulseAudio device provider."""

from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import re

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GUdev", "1.0")
from gi.repository import Gst, GUdev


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
