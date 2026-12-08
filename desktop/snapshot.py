"""PNG export of a single frame from the OpenCapture video pipeline."""

from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from hdr import is_hdr10, tone_mapped_png

def _encoding_error(pipeline, fallback):
    message = pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
    if message:
        error, _debug = message.parse_error()
        return RuntimeError(f"PNG encoding failed: {error.message}")
    return RuntimeError(fallback)


def _encode_frame(sample):
    caps = sample.get_caps()
    frame = sample.get_buffer()
    if (
        frame is None or not frame.get_size() or not caps or not caps.is_fixed()
        or caps.get_structure(0).get_name() != "video/x-raw"
    ):
        raise ValueError("A decoded video frame is required for a snapshot.")

    try:
        pipeline = Gst.parse_launch(
            "appsrc name=frame format=time ! videoconvert ! pngenc snapshot=true compression-level=3"
            " ! appsink name=encoded sync=false max-buffers=1"
        )
    except GLib.Error as err:
        raise RuntimeError(f"Could not load the PNG encoder: {err.message}") from err
    try:
        source = pipeline.get_by_name("frame")
        source.set_property("caps", caps)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise _encoding_error(pipeline, "Could not start the PNG encoder.")
        if source.emit("push-buffer", frame) != Gst.FlowReturn.OK:
            raise _encoding_error(pipeline, "The PNG encoder could not accept the frame.")
        source.emit("end-of-stream")
        result = pipeline.get_by_name("encoded").emit("try-pull-sample", 5 * Gst.SECOND)
        if not result:
            raise _encoding_error(pipeline, "The PNG encoder did not return an image.")
        encoded = result.get_buffer()
        if encoded is None or not encoded.get_size():
            raise RuntimeError("The PNG encoder returned an empty image.")
        return encoded.extract_dup(0, encoded.get_size())
    finally:
        pipeline.set_state(Gst.State.NULL)


def save_snapshot(sample, destination):
    """Save a decoded Gst.Sample at native resolution. Call on a worker thread."""
    data = tone_mapped_png(sample) if is_hdr10(sample.get_caps()) else _encode_frame(sample)
    path = Path(destination)
    output = path.open("xb")
    try:
        with output:
            output.write(data)
    except OSError:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path
