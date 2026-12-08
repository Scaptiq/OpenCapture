"""Pass a host HEVC feed to the recorder and decode a separate preview."""

import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import signal
import struct
import subprocess
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

from hdr import FULL_RANGE, GstVideo, is_hdr10, _packed_hdr_frame


PORT = 24581
RECORD_PORT = 24582
AUDIO_SINK = "alsa_input.usb-Elgato_Elgato_4K_X_VMnet"


def video_node(label):
    for path in Path("/sys/class/video4linux").glob("video*"):
        try:
            if (path / "name").read_text().strip() == label:
                return Path("/dev") / path.name
        except OSError:
            continue
    raise RuntimeError(f"Missing video loopback: {label}. Install the HDR loopback package and restart Linux.")


def configure_p010(writer, info):
    fmt = bytearray(208)
    fourcc = int.from_bytes(b"P010", "little")
    fields = (info.width, info.height, fourcc, 1, info.width * 2,
              info.width * info.height * 3, 10, 0xfeedcafe, 0, 6, 2, 7)
    struct.pack_into("=I", fmt, 0, 2)
    struct.pack_into("=12I", fmt, 8, *fields)
    fcntl.ioctl(writer, 0xc0d05605, fmt, True)
    if struct.unpack_from("=12I", fmt, 8) != fields:
        raise RuntimeError("The kernel did not accept the PQ loopback format.")
    interval = bytearray(204)
    struct.pack_into("=I", interval, 0, 2)
    struct.pack_into("=2I", interval, 12, info.fps_d, info.fps_n)
    fcntl.ioctl(writer, 0xc0cc5616, interval, True)


def write_preview(sample, info, writers):
    buffer = sample.get_buffer()
    layout = GstVideo.buffer_get_video_meta(buffer) or info
    stride = info.width * 2
    size = stride * (info.height + info.height // 2)
    packed = (tuple(layout.stride[:2]) == (stride, stride)
              and tuple(layout.offset[:2]) == (0, stride * info.height)
              and buffer.get_size() == size)
    if packed:
        mapped, frame = buffer.map(Gst.MapFlags.READ)
        if not mapped:
            raise RuntimeError("Could not map the HDR preview frame.")
        try:
            payload = frame.data
            for writer in writers:
                if writer.write(payload) != size:
                    raise RuntimeError("Incomplete HDR preview frame.")
        finally:
            buffer.unmap(frame)
    else:
        payload = _packed_hdr_frame(sample, info)
        for writer in writers:
            if writer.write(payload) != len(payload):
                raise RuntimeError("Incomplete HDR preview frame.")


def run(address, ready, duration):
    input_node = video_node("OpenCapture Preview")
    tone_map_node = video_node("OpenCapture HDR Conversion")
    pipeline = Gst.parse_launch(
        f"udpsrc name=network port={PORT} buffer-size=4194304 timeout=5000000000"
        " caps=video/mpegts ! tee name=transport"
        " transport. ! queue leaky=downstream max-size-buffers=0 max-size-bytes=4194304 max-size-time=0"
        f" ! udpsink host=127.0.0.1 port={RECORD_PORT} sync=false async=false"
        " transport. ! queue leaky=downstream max-size-buffers=0 max-size-bytes=4194304 max-size-time=0"
        " ! tsdemux latency=120 name=demux"
        " demux. ! video/x-h265 ! queue ! h265parse ! avdec_h265 max-threads=4 ! videoconvert"
        " ! video/x-raw,format=P010_10LE"
        " ! appsink name=frames emit-signals=false max-buffers=2 drop=true sync=false"
        " demux. ! audio/mpeg,mpegversion=4 ! queue ! aacparse ! avdec_aac"
        f" ! audioconvert ! audioresample ! pulsesink device={AUDIO_SINK} sync=false"
    )
    pipeline.get_by_name("network").set_property("address", address)
    frames = pipeline.get_by_name("frames")
    bus = pipeline.get_bus()
    caps = None
    writers = []
    start = time.monotonic()
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("The VMnet receiver could not start.")
        with ExitStack() as stack:
            while duration is None or time.monotonic() - start < duration:
                message = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.ELEMENT)
                if message and message.type == Gst.MessageType.ERROR:
                    error, _debug = message.parse_error()
                    raise RuntimeError(error.message)
                if message and caps and message.get_structure().has_name("GstUDPSrcTimeout"):
                    return
                sample = frames.emit("try-pull-sample", Gst.SECOND // 2)
                if not sample:
                    continue
                if caps is None:
                    caps = sample.get_caps()
                    if not is_hdr10(caps):
                        raise RuntimeError(f"Expected HEVC with BT.2020/PQ: {caps.to_string()}")
                    info = GstVideo.VideoInfo.new_from_caps(caps)
                    if info.colorimetry.range == FULL_RANGE:
                        raise RuntimeError("Expected limited-range P010 from the host.")
                    for node in (input_node, tone_map_node):
                        writer = stack.enter_context(node.open("wb", buffering=0))
                        configure_p010(writer, info)
                        writers.append(writer)
                    ready.touch()
                    print(f"VMnet recording relay ready: {caps.to_string()}", flush=True)
                elif not sample.get_caps().is_equal(caps):
                    raise RuntimeError("The VMnet HDR format changed. Restart the receiver.")
                write_preview(sample, info, writers)
            if caps is None:
                raise RuntimeError("No VMnet HDR frames arrived.")
    finally:
        ready.unlink(missing_ok=True)
        pipeline.set_state(Gst.State.NULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, help="Local VMnet IPv4 address")
    parser.add_argument("--duration", type=int, help="Stop after this many seconds")
    options = parser.parse_args()
    runtime = Path(os.environ["XDG_RUNTIME_DIR"]) / "opencapture-vmnet"
    runtime.mkdir(mode=0o700, exist_ok=True)
    ready = runtime / "hdr-ready"
    with (runtime / "receiver.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ready.unlink(missing_ok=True)
        signal.signal(signal.SIGTERM, stop)
        Gst.init(None)
        module = subprocess.run(
            ["pactl", "load-module", "module-null-sink", f"sink_name={AUDIO_SINK}"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        try:
            run(options.listen, ready, options.duration)
        finally:
            subprocess.run(["pactl", "unload-module", module], check=False)


def stop(_signal, _frame):
    raise SystemExit(0)


if __name__ == "__main__":
    main()
