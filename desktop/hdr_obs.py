"""Publish a tone-mapped SDR copy of the HDR loopback for OBS and local preview."""

from dataclasses import dataclass
from fractions import Fraction
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from hdr import HDR_TO_LINEAR


V4L2 = Path("/sys/class/video4linux")
HDR_LABEL = "OpenCapture HDR Conversion"
OBS_LABEL = "Elgato 4K X (Bridge)"
PREVIEW_LABEL = "OpenCapture SDR Preview"
MODE_PATTERN = re.compile(r"P010:(\d+)x(\d+)@(\d+(?:/\d+)?)")
FILTER = (
    f"{HDR_TO_LINEAR},tonemap=hable:desat=2:peak=40,"
    "zscale=primaries=bt709:transfer=bt709:matrix=bt709:range=limited,format=yuv420p"
)


@dataclass(frozen=True)
class Feed:
    source: Path
    obs: Path
    preview: Path
    source_caps: str
    width: int
    height: int
    fps: Fraction


def active_feed():
    try:
        devices = {}
        for node in V4L2.glob("video*"):
            label = (node / "name").read_text().strip()
            if label in {HDR_LABEL, OBS_LABEL, PREVIEW_LABEL}:
                devices[label] = node
        source, obs, preview = devices[HDR_LABEL], devices[OBS_LABEL], devices[PREVIEW_LABEL]
        if (source / "state").read_text().strip() != "capture":
            return None
        mode = (source / "format").read_text().strip()
    except (OSError, KeyError):
        return None

    match = MODE_PATTERN.fullmatch(mode)
    if not match:
        return None
    width, height = map(int, match.groups()[:2])
    fps = Fraction(match[3])
    if width < 8 or height < 2 or not fps:
        return None
    source_caps = (
        f"video/x-raw,format=P010_10LE,width={width},height={height},"
        f"framerate={fps.numerator}/{fps.denominator}"
    )
    scale = min(1, 1920 / width, 1080 / height)
    # Match the default tightly packed strides of P010 and I420 in both pipes.
    width, height = int(width * scale) & ~7, int(height * scale) & ~1
    return Feed(source, obs, preview, source_caps, width, height, min(fps, Fraction(60)))


def start(pipeline):
    if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        raise RuntimeError("The SDR bridge pipeline could not start.")


def check_bus(pipeline):
    message = pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
    if message and message.type == Gst.MessageType.ERROR:
        error, debug = message.parse_error()
        raise RuntimeError(debug or error.message)
    if message:
        raise RuntimeError("The video stream ended.")


def publish(feed, ready):
    fps = f"{feed.fps.numerator}/{feed.fps.denominator}"
    command = [
        "/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-filter_threads", "2",
        "-f", "rawvideo", "-pixel_format", "p010le",
        "-video_size", f"{feed.width}x{feed.height}", "-framerate", fps,
        "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
        "-color_trc", "smpte2084", "-color_range", "tv", "-i", "pipe:0",
        "-vf", FILTER, "-pix_fmt", "yuv420p", "-threads:v", "1", "-f", "rawvideo", "pipe:1",
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as conversion:
        input_pipeline = output_pipeline = None
        try:
            output_pipeline = Gst.parse_launch(
                f"fdsrc fd={conversion.stdout.fileno()} blocksize=262144"
                f" ! rawvideoparse format=i420 width={feed.width} height={feed.height}"
                f" framerate={fps} colorimetry=bt709"
                " ! tee name=sdr"
                " sdr. ! queue leaky=downstream max-size-buffers=2 ! v4l2sink name=obs sync=false async=false"
                " sdr. ! queue leaky=downstream max-size-buffers=2 ! v4l2sink name=preview sync=false async=false"
            )
            input_pipeline = Gst.parse_launch(
                f"v4l2src name=input io-mode=mmap ! {feed.source_caps}"
                " ! videorate drop-only=true max-rate=60 ! videoscale"
                f" ! video/x-raw,format=P010_10LE,width={feed.width},height={feed.height},framerate={fps}"
                " ! queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0"
                f" ! fdsink fd={conversion.stdin.fileno()} sync=false async=false"
            )
            obs = output_pipeline.get_by_name("obs")
            obs.set_property("device", f"/dev/{feed.obs.name}")
            preview = output_pipeline.get_by_name("preview")
            preview.set_property("device", f"/dev/{feed.preview.name}")
            input_pipeline.get_by_name("input").set_property("device", f"/dev/{feed.source.name}")
            start(output_pipeline)
            start(input_pipeline)

            last_count = 0
            last_progress = time.monotonic()
            while active_feed() == feed:
                check_bus(input_pipeline)
                check_bus(output_pipeline)
                if conversion.poll() is not None:
                    raise RuntimeError(f"Tone mapping exited with status {conversion.returncode}.")
                rendered = min(
                    sink.get_property("stats").get_value("rendered") for sink in (obs, preview)
                )
                if rendered > last_count:
                    if not last_count:
                        ready.touch()
                        print(f"Publishing tone-mapped SDR to /dev/{feed.obs.name} and /dev/{feed.preview.name}: "
                              f"{feed.width}x{feed.height} at {float(feed.fps):.2f} fps")
                    last_count = rendered
                    last_progress = time.monotonic()
                elif time.monotonic() - last_progress >= 5:
                    raise RuntimeError("No converted video arrived for five seconds.")
                time.sleep(0.25)
        finally:
            ready.unlink(missing_ok=True)
            if conversion.poll() is None:
                conversion.kill()
            for pipeline in (input_pipeline, output_pipeline):
                if pipeline:
                    pipeline.set_state(Gst.State.NULL)


def main():
    Gst.init(None)
    ready = Path(os.environ["RUNTIME_DIRECTORY"]) / "preview-ready"
    ready.unlink(missing_ok=True)

    def stop(_signal, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    while True:
        feed = active_feed()
        if feed:
            try:
                publish(feed, ready)
            except (GLib.Error, OSError, RuntimeError) as error:
                print(f"HDR to SDR bridge interrupted: {error}")
                time.sleep(2)
        else:
            time.sleep(1)


if __name__ == "__main__":
    main()
