"""Video recording parameters and HDR10 snapshot conversion."""

import functools
import os
import shutil
import struct
import subprocess

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo

FULL_RANGE = getattr(GstVideo.VideoColorRange, "0_255")
HDR_TO_LINEAR = "zscale=transfer=linear:npl=100,format=gbrpf32le"
HDR_TO_SDR = (
    f"{HDR_TO_LINEAR},tonemap=hable:desat=2:peak=40,"
    "zscale=primaries=bt709:transfer=bt709:matrix=bt709:range=limited,format=yuv420p"
)

def is_hdr10(caps):
    if not caps or not caps.is_fixed():
        return False
    fields = caps.get_structure(0)
    if fields.get_string("format") not in {"P010_10LE", "I420_10LE"}:
        return False
    color = GstVideo.VideoColorimetry()
    return (
        color.from_string(fields.get_string("colorimetry") or "unknown")
        and color.transfer == GstVideo.VideoTransferFunction.SMPTE2084
        and color.primaries == GstVideo.VideoColorPrimaries.BT2020
        and color.matrix == GstVideo.VideoColorMatrix.BT2020
    )


def hardware_video_format(hdr):
    if hdr:
        return "h265", "P010_10LE", "main-10"
    return "h264", "NV12", "{high,main,constrained-baseline}"


def configure_va_encoder(encoder, quality):
    rate = encoder.find_property("rate-control")
    modes = (
        {value.value_nick: value for value in rate.enum_class.__enum_values__.values()}
        if rate else {}
    )
    encoder.set_property("b-frames", 0)
    encoder.set_property("qpi", quality)
    if "cqp" in modes:
        encoder.set_property("rate-control", modes["cqp"])
        encoder.set_property("qpp", quality)
    elif "icq" in modes:
        encoder.set_property("rate-control", modes["icq"])
    elif "qvbr" in modes:
        encoder.set_property("rate-control", modes["qvbr"])


def has_hdr_metadata(fields):
    return fields.has_field("mastering-display-info") or fields.has_field("content-light-level")


def recording_hardware_encoders(caps, container):
    if not caps or not caps.is_fixed():
        return ()
    fields = caps.get_structure(0)
    if fields.get_name() != "video/x-raw":
        return ()
    if has_hdr_metadata(fields) and container == "mp4":
        # Preserve these MP4 HDR fields in the software encoder's bitstream.
        return ()

    codec, raw_format, profile = hardware_video_format(is_hdr10(caps))
    registry = Gst.Registry.get()
    nv_encoders = sorted(
        feature.get_name() for feature in registry.get_feature_list_by_plugin("nvcodec")
        if isinstance(feature, Gst.ElementFactory)
        and feature.get_name().startswith(f"nv{codec}device")
        and feature.get_name().endswith("enc")
    )
    va_encoders = sorted(
        feature.get_name() for feature in registry.get_feature_list_by_plugin("va")
        if isinstance(feature, Gst.ElementFactory)
        and feature.get_name().endswith((f"{codec}enc", f"{codec}lpenc"))
    )
    raw = caps.copy()
    # The recording conversion feeds system-memory frames to the hardware encoder.
    raw.set_features(0, Gst.CapsFeatures.new_single(Gst.CAPS_FEATURE_MEMORY_SYSTEM_MEMORY))
    raw.set_value("format", raw_format)
    encoded_caps = f"video/x-{codec},profile=(string){profile},alignment=au"
    for field in ("width", "height"):
        has_size, size = fields.get_int(field)
        if has_size:
            encoded_caps += f",{field}=(int){size}"
    has_rate, rate_n, rate_d = fields.get_fraction("framerate")
    if has_rate:
        encoded_caps += f",framerate=(fraction){rate_n}/{rate_d}"
    encoded = Gst.Caps.from_string(encoded_caps)
    candidates = []
    for name in (f"nv{codec}enc", *nv_encoders, *va_encoders):
        factory = Gst.ElementFactory.find(name)
        if factory and factory.can_sink_any_caps(raw) and factory.can_src_any_caps(encoded):
            candidates.append(name)
    return tuple(candidates)


def encoded_color_caps(caps, codec, container):
    encoded = Gst.Caps.new_empty_simple(f"video/x-{codec}")
    colorimetry = caps.get_structure(0).get_string("colorimetry")
    if colorimetry:
        encoded.set_value("colorimetry", colorimetry)
    if codec == "h265" and container == "mkv":
        mastering = GstVideo.VideoMasteringDisplayInfo()
        if mastering.from_caps(caps):
            scale = matroska_luminance_scale()
            mastering.max_display_mastering_luminance = min(
                round(mastering.max_display_mastering_luminance * scale), 0xFFFFFFFF
            )
            mastering.min_display_mastering_luminance = min(
                round(mastering.min_display_mastering_luminance * scale), 0xFFFFFFFF
            )
            mastering.add_to_caps(encoded)
        light = GstVideo.VideoContentLightLevel()
        if light.from_caps(caps):
            light.add_to_caps(encoded)
    return encoded


MATROSKA_LUMINANCE_MAX = b"\x55\xd9\x88"
PROBE_LUMINANCE = 10_000_000  # 1000 cd/m² in GstVideoMasteringDisplayInfo units of 0.0001 cd/m²


@functools.cache
def matroska_luminance_scale():
    """Return the factor that makes matroskamux store mastering luminance in cd/m².

    GStreamer's matroskamux divides luminance by 50000 instead of 10000 (seen through 1.28),
    so files report a fifth of the source peak. Measure the muxer once instead of assuming a version.
    """
    try:
        pipeline = Gst.parse_launch(
            "videotestsrc num-buffers=1 ! video/x-raw,format=I420,width=16,height=16,framerate=1/1"
            " ! capssetter name=color ! matroskamux ! appsink name=out sync=false"
        )
    except GLib.Error:
        return 1.0
    parsed, mastering = GstVideo.VideoMasteringDisplayInfo.from_string(
        "35400:14600:8500:39850:6550:2300:15635:16450:10000000:50"
    )
    if not parsed:
        return 1.0
    probe_caps = Gst.Caps.from_string("video/x-raw,colorimetry=bt2100-pq")
    mastering.add_to_caps(probe_caps)
    pipeline.get_by_name("color").set_property("caps", probe_caps)
    sink = pipeline.get_by_name("out")
    data = bytearray()
    try:
        pipeline.set_state(Gst.State.PLAYING)
        while (sample := sink.emit("try-pull-sample", 2 * Gst.SECOND)) is not None:
            buffer = sample.get_buffer()
            ok, mapped = buffer.map(Gst.MapFlags.READ)
            if ok:
                data += mapped.data
                buffer.unmap(mapped)
    finally:
        pipeline.set_state(Gst.State.NULL)
    offset = data.find(MATROSKA_LUMINANCE_MAX)
    if offset < 0 or offset + 11 > len(data):
        return 1.0
    (written,) = struct.unpack_from(">d", data, offset + 3)
    if not 1 <= written <= 10_000:
        return 1.0
    return PROBE_LUMINANCE / 10_000 / written


VPS_NAL, SPS_NAL = 32, 33
HEVC_MAIN, HEVC_MAIN10 = 1, 2


def main10_parameter_sets(data, search=512):
    """Return HEVC data with VPS/SPS labeled Main 10, or None when no header says Main.

    GStreamer's vah265enc writes general_profile_idc 1 (Main) for VAProfileHEVCMain10 streams
    (seen through 1.28). Decoders that trust the profile then treat 10-bit video as 8-bit.
    """
    patched = None
    end = min(len(data) - 7, search)
    index = 0
    while index < end:
        if data[index] or data[index + 1] or data[index + 2] != 1:
            index += 1
            continue
        nal = (data[index + 3] >> 1) & 0x3F
        if nal in (VPS_NAL, SPS_NAL):
            # Skip the NAL header, then the VPS fields before profile_tier_level, or the SPS ID byte.
            ptl = index + 5 + (4 if nal == VPS_NAL else 1)
            if ptl + 1 < len(data) and data[ptl] & 0x1F == HEVC_MAIN:
                patched = patched or bytearray(data)
                patched[ptl] = (patched[ptl] & 0xE0) | HEVC_MAIN10
                # general_profile_compatibility_flag[1] off, [2] on.
                patched[ptl + 1] = (patched[ptl + 1] & 0x9F) | 0x20
        index += 3
    return bytes(patched) if patched else None


def keep_main10_profile(pad):
    """Relabel VA-API keyframe headers before parsing so files decode as Main 10."""

    def relabel(src, info):
        buffer = info.get_buffer()
        if buffer is None or buffer.has_flags(Gst.BufferFlags.DELTA_UNIT):
            return Gst.PadProbeReturn.OK
        ok, mapped = buffer.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.PadProbeReturn.OK
        try:
            fixed = main10_parameter_sets(mapped.data)
        finally:
            buffer.unmap(mapped)
        if fixed is None:
            return Gst.PadProbeReturn.OK
        # Encoder output is shared and read-only, so forward a corrected copy in its place.
        replacement = Gst.Buffer.new_wrapped(fixed)
        replacement.pts, replacement.dts, replacement.duration = buffer.pts, buffer.dts, buffer.duration
        replacement.offset, replacement.offset_end = buffer.offset, buffer.offset_end
        replacement.set_flags(buffer.get_flags())
        peer = src.get_peer()
        if peer is not None:
            peer.chain(replacement)
        return Gst.PadProbeReturn.DROP

    pad.add_probe(Gst.PadProbeType.BUFFER, relabel)


def hdr_colorimetry(caps):
    info = GstVideo.VideoInfo.new_from_caps(caps)
    return info.colorimetry.to_string()


def encoder_options(caps, quality):
    info = GstVideo.VideoInfo.new_from_caps(caps)
    color_range = "full" if info.colorimetry.range == FULL_RANGE else "limited"
    options = [
        f"crf={quality}", "hdr10=1", "hdr10-opt=1", "colorprim=bt2020",
        "transfer=smpte2084", "colormatrix=bt2020nc", f"range={color_range}",
    ]
    if info.width >= 2560:
        # File recording can encode multiple frames at once without reordering them.
        options.append(f"frame-threads={min(3, max(1, (os.cpu_count() or 2) // 2))}")
    mastering = GstVideo.VideoMasteringDisplayInfo()
    if mastering.from_caps(caps):
        red, green, blue = mastering.display_primaries
        white = mastering.white_point
        options.append(
            f"master-display=G({green.x},{green.y})B({blue.x},{blue.y})R({red.x},{red.y})"
            f"WP({white.x},{white.y})L({mastering.max_display_mastering_luminance},"
            f"{mastering.min_display_mastering_luminance})"
        )
    light = GstVideo.VideoContentLightLevel()
    if light.from_caps(caps):
        options.append(f"max-cll={light.max_content_light_level},{light.max_frame_average_light_level}")
    return ":".join(options)


def _packed_hdr_frame(sample, info):
    buffer = sample.get_buffer()
    layout = GstVideo.buffer_get_video_meta(buffer) or info
    width, height = info.width, info.height
    p010 = info.finfo.name == "P010_10LE"
    if width % 2 or height % 2:
        raise ValueError("HDR10 snapshots require an even frame size.")
    sizes = ((width * 2, height),)
    sizes += ((width * 2, height // 2),) if p010 else ((width, height // 2),) * 2
    frame = buffer.extract_dup(0, buffer.get_size())
    planes = []
    for plane, (row_size, rows) in enumerate(sizes):
        offset, stride = layout.offset[plane], layout.stride[plane]
        end = offset + (rows - 1) * stride + row_size
        if stride < row_size or end > len(frame):
            raise ValueError("Incomplete HDR10 frame.")
        if stride == row_size:
            planes.append(frame[offset:end])
        else:
            planes.extend(frame[row:row + row_size] for row in range(offset, end, stride))
    return b"".join(planes)


def tone_mapped_png(sample):
    info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
    pixel_format = "p010le" if info.finfo.name == "P010_10LE" else "yuv420p10le"
    color_range = "pc" if info.colorimetry.range == FULL_RANGE else "tv"
    light = GstVideo.VideoContentLightLevel()
    peak = 40
    if light.from_caps(sample.get_caps()) and light.max_content_light_level:
        peak = max(10, min(100, light.max_content_light_level / 50))
    try:
        result = subprocess.run(
            ["/usr/bin/ffmpeg", "-v", "error", "-f", "rawvideo", "-pixel_format", pixel_format,
             "-video_size", f"{info.width}x{info.height}", "-colorspace", "bt2020nc",
             "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-color_range", color_range,
             "-i", "pipe:0", "-vf",
             f"{HDR_TO_LINEAR},tonemap=hable:desat=2:peak={peak},"
             "zscale=primaries=bt709:transfer=iec61966-2-1:matrix=gbr:range=full,format=rgb24",
             "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"],
            input=_packed_hdr_frame(sample, info), capture_output=True, timeout=12, check=True,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("HDR10 snapshot tone mapping timed out.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError("HDR10 snapshot tone mapping failed.") from error
    if not result.stdout:
        raise RuntimeError("HDR10 snapshot encoder returned an empty image.")
    return result.stdout


AVIF_ENCODER = shutil.which("avifenc")


def hdr_avif(sample, destination):
    """Write an HDR10 frame as a 10-bit BT.2020 PQ AVIF without tone mapping."""
    if not AVIF_ENCODER:
        raise RuntimeError("Install libavif (avifenc) to save HDR snapshots.")
    info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
    pixel_format = "p010le" if info.finfo.name == "P010_10LE" else "yuv420p10le"
    color_range = "pc" if info.colorimetry.range == FULL_RANGE else "tv"
    try:
        y4m = subprocess.run(
            ["/usr/bin/ffmpeg", "-v", "error", "-f", "rawvideo", "-pixel_format", pixel_format,
             "-video_size", f"{info.width}x{info.height}", "-color_range", color_range,
             "-i", "pipe:0", "-frames:v", "1", "-pix_fmt", "yuv420p10le", "-strict", "-1",
             "-f", "yuv4mpegpipe", "pipe:1"],
            input=_packed_hdr_frame(sample, info), capture_output=True, timeout=12, check=True,
        ).stdout
        command = [AVIF_ENCODER, "--stdin", "--cicp", "9/16/9", "--speed", "7", "--qcolor", "90",
                   "--jobs", "all", "--ignore-exif", "--ignore-xmp"]
        light = GstVideo.VideoContentLightLevel()
        if light.from_caps(sample.get_caps()) and light.max_content_light_level:
            command += ["--clli", f"{light.max_content_light_level},{light.max_frame_average_light_level}"]
        subprocess.run(command + [str(destination)], input=y4m, capture_output=True,
                       timeout=30, check=True)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("HDR snapshot encoding timed out.") from error
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError("HDR snapshot encoding failed." + (f" {detail[-1]}" if detail else "")) from error
    return destination
