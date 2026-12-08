"""Video recording parameters and HDR10 snapshot conversion."""

import os
import subprocess

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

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


def has_hdr_metadata(fields):
    return fields.has_field("mastering-display-info") or fields.has_field("content-light-level")


def recording_hardware_encoders(caps):
    if not caps or not caps.is_fixed():
        return ()
    fields = caps.get_structure(0)
    if fields.get_name() != "video/x-raw":
        return ()
    if has_hdr_metadata(fields):
        # Leave static HDR metadata to the software recording path.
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
