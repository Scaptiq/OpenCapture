//! High-throughput USB Bulk UVC capture engine for the Elgato 4K X.
//!
//! Linux's `uvcvideo` kernel driver allocates only 5 URB buffers of
//! `dwMaxPayloadTransferSize` (16 KiB = 80 KiB in flight) for Bulk endpoints.
//! Under host/controller or VM passthrough latency, 80 KiB in flight starves
//! high-bandwidth modes (e.g. 1440p60, 4K30/4K60 NV12), overflowing the 4K X's
//! internal FIFO and wedging the streaming endpoint.
//!
//! This module streams directly from the 4K X Bulk IN endpoint (`0x82`) using
//! large async `libusb` Bulk transfers (default 16 x 256 KiB = 4 MiB in flight),
//! strips 12-byte UVC payload headers, drops error-flagged/incomplete frames,
//! and writes clean frames to a `v4l2loopback` device, raw output/stdout, or a
//! benchmark sink.

use std::cell::RefCell;
use std::fmt;
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::os::raw::{c_int, c_uchar, c_void};
use std::path::Path;
use std::str::FromStr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender, TrySendError};
use std::thread;
use std::time::{Duration, Instant};

use rusb::ffi;
use rusb::{Context, Device, DeviceHandle, Direction, TransferType, UsbContext};

use crate::diagnostics::detect_hypervisor;
use crate::error::ElgatoError;
use crate::protocol::{PIDS_4KX, USB_TIMEOUT, VENDOR_ID};

/// Default number of concurrent async bulk URBs in flight.
pub const DEFAULT_URB_COUNT: usize = 16;
/// Default size of each async bulk URB in bytes (256 KiB).
pub const DEFAULT_URB_SIZE: usize = 256 * 1024;
/// UVC VideoStreaming class-specific requests.
const UVC_SET_CUR: u8 = 0x01;
const UVC_GET_CUR: u8 = 0x81;
const UVC_REQUEST_OUT: u8 = 0x21;
const UVC_REQUEST_IN: u8 = 0xA1;
const VS_PROBE_CONTROL: u16 = 0x0100;
const VS_COMMIT_CONTROL: u16 = 0x0200;
/// Timeout per async bulk URB in milliseconds (high enough for >1s mode locks).
const BULK_URB_TIMEOUT_MS: u32 = 3000;
/// Maximum allowed frame buffer size (64 MiB safety cap against malformed headers).
const MAX_FRAME_BYTES: usize = 64 * 1024 * 1024;

// ---------------------------------------------------------------------------
// Pixel format & UVC descriptor model
// ---------------------------------------------------------------------------

/// Capture pixel formats supported by the Elgato 4K X.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureFormat {
    Nv12,
    Mjpg,
    Yuyv,
    Yu12,
    Bgr3,
    P010,
}

impl CaptureFormat {
    pub const VALID_VALUES: &str = "nv12, mjpg, yuyv, yu12, bgr3, p010";

    /// FourCC code used by V4L2 (`VIDIOC_S_FMT`).
    pub fn fourcc(self) -> u32 {
        match self {
            Self::Nv12 => u32::from_le_bytes(*b"NV12"),
            Self::Mjpg => u32::from_le_bytes(*b"MJPG"),
            Self::Yuyv => u32::from_le_bytes(*b"YUYV"),
            Self::Yu12 => u32::from_le_bytes(*b"YU12"),
            Self::Bgr3 => u32::from_le_bytes(*b"BGR3"),
            Self::P010 => u32::from_le_bytes(*b"P010"),
        }
    }

    /// Expected uncompressed byte size for a single frame, or `None` for MJPEG.
    pub fn expected_frame_bytes(self, width: u16, height: u16) -> Option<usize> {
        let pixels = (width as usize) * (height as usize);
        match self {
            Self::Nv12 | Self::Yu12 => Some(pixels * 3 / 2),
            Self::Yuyv => Some(pixels * 2),
            Self::Bgr3 | Self::P010 => Some(pixels * 3),
            Self::Mjpg => None,
        }
    }

    /// V4L2 `bytesperline` value for `VIDIOC_S_FMT`.
    pub fn bytes_per_line(self, width: u16) -> u32 {
        let w = width as u32;
        match self {
            Self::Nv12 | Self::Yu12 => w,
            Self::Yuyv | Self::P010 => w * 2,
            Self::Bgr3 => w * 3,
            Self::Mjpg => 0,
        }
    }

    /// Match a 16-byte UVC `guidFormat` field to a known uncompressed format.
    fn from_uvc_guid(guid: &[u8]) -> Option<Self> {
        if guid.len() != 16 {
            return None;
        }
        // Standard USB Video Class suffix: -0000-0010-8000-00aa00389b71
        const UVC_SUFFIX: [u8; 12] = [
            0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71,
        ];
        // DirectShow BGR24 GUID: {e436eb7d-524f-11ce-9f53-0020af0ba770}
        const BGR3_GUID: [u8; 16] = [
            0x7d, 0xeb, 0x36, 0xe4, 0x4f, 0x52, 0xce, 0x11, 0x9f, 0x53, 0x00, 0x20, 0xaf, 0x0b,
            0xa7, 0x70,
        ];
        if guid == BGR3_GUID {
            return Some(Self::Bgr3);
        }
        if guid[4..] == UVC_SUFFIX {
            return match &guid[..4] {
                b"NV12" => Some(Self::Nv12),
                b"YUY2" => Some(Self::Yuyv),
                b"I420" => Some(Self::Yu12),
                b"P010" => Some(Self::P010),
                _ => None,
            };
        }
        None
    }
}

impl fmt::Display for CaptureFormat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Nv12 => write!(f, "NV12"),
            Self::Mjpg => write!(f, "MJPG"),
            Self::Yuyv => write!(f, "YUYV"),
            Self::Yu12 => write!(f, "YU12"),
            Self::Bgr3 => write!(f, "BGR3"),
            Self::P010 => write!(f, "P010"),
        }
    }
}

impl FromStr for CaptureFormat {
    type Err = ();
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.to_ascii_lowercase().as_str() {
            "nv12" => Ok(Self::Nv12),
            "mjpg" | "mjpeg" => Ok(Self::Mjpg),
            "yuyv" | "yuy2" => Ok(Self::Yuyv),
            "yu12" | "i420" => Ok(Self::Yu12),
            "bgr3" | "bgr24" => Ok(Self::Bgr3),
            "p010" => Ok(Self::P010),
            _ => Err(()),
        }
    }
}

/// A single `(format, resolution, frame_intervals)` entry parsed from UVC descriptors.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UvcVideoMode {
    pub format: CaptureFormat,
    pub format_index: u8,
    pub frame_index: u8,
    pub width: u16,
    pub height: u16,
    pub max_frame_bytes: u32,
    pub intervals_100ns: Vec<u32>,
}

/// Parse UVC VideoStreaming class-specific descriptors (`CS_INTERFACE = 0x24`).
pub fn parse_vs_descriptors(extra: &[u8]) -> Vec<UvcVideoMode> {
    let mut modes = Vec::new();
    let mut current_format: Option<(CaptureFormat, u8)> = None;
    let mut offset = 0;

    while offset + 2 <= extra.len() {
        let len = extra[offset] as usize;
        if len < 3 || offset + len > extra.len() {
            break;
        }
        let desc = &extra[offset..offset + len];
        offset += len;

        // CS_INTERFACE = 0x24
        if desc[1] != 0x24 {
            continue;
        }

        match desc[2] {
            // VS_FORMAT_UNCOMPRESSED
            0x04 if len >= 21 => {
                let fmt_idx = desc[3];
                current_format = CaptureFormat::from_uvc_guid(&desc[5..21]).map(|f| (f, fmt_idx));
            }
            // VS_FORMAT_MJPEG
            0x06 if len >= 5 => {
                current_format = Some((CaptureFormat::Mjpg, desc[3]));
            }
            // VS_FRAME_UNCOMPRESSED (0x05) or VS_FRAME_MJPEG (0x07)
            0x05 | 0x07 if len >= 26 => {
                let Some((format, format_index)) = current_format else {
                    continue;
                };
                let frame_index = desc[3];
                let width = u16::from_le_bytes([desc[5], desc[6]]);
                let height = u16::from_le_bytes([desc[7], desc[8]]);
                let max_frame_bytes =
                    u32::from_le_bytes([desc[17], desc[18], desc[19], desc[20]]);
                let interval_type = desc[25] as usize;
                let mut intervals_100ns = Vec::new();
                if interval_type > 0 {
                    let count = interval_type.min((len - 26) / 4);
                    for i in 0..count {
                        let base = 26 + i * 4;
                        intervals_100ns.push(u32::from_le_bytes([
                            desc[base],
                            desc[base + 1],
                            desc[base + 2],
                            desc[base + 3],
                        ]));
                    }
                }
                modes.push(UvcVideoMode {
                    format,
                    format_index,
                    frame_index,
                    width,
                    height,
                    max_frame_bytes,
                    intervals_100ns,
                });
            }
            _ => {}
        }
    }

    modes
}

/// Select the UVC mode matching `format`, `width x height`, and closest FPS.
pub fn select_mode(
    modes: &[UvcVideoMode],
    format: CaptureFormat,
    width: u16,
    height: u16,
    target_fps: u32,
) -> Result<(&UvcVideoMode, u32), ElgatoError> {
    let mode = modes
        .iter()
        .find(|m| m.format == format && m.width == width && m.height == height)
        .ok_or_else(|| {
            let available: Vec<String> = modes
                .iter()
                .filter(|m| m.format == format)
                .map(|m| format!("{}x{}", m.width, m.height))
                .collect();
            ElgatoError::UvcTransfer(format!(
                "Mode {} {}x{} is not advertised by the 4K X. Available {} sizes: {}",
                format,
                width,
                height,
                format,
                if available.is_empty() {
                    "none".to_string()
                } else {
                    available.join(", ")
                }
            ))
        })?;

    if target_fps == 0 || mode.intervals_100ns.is_empty() {
        return Err(ElgatoError::UvcTransfer(format!(
            "No discrete frame intervals advertised for {} {}x{}",
            format, width, height
        )));
    }

    let target_interval = 10_000_000u64 / (target_fps as u64);
    let best = *mode
        .intervals_100ns
        .iter()
        .min_by_key(|&&iv| (iv as i64 - target_interval as i64).abs())
        .unwrap();

    let best_fps = 10_000_000.0 / (best as f64);
    if (best_fps - target_fps as f64).abs() > 1.0 {
        let rates: Vec<String> = mode
            .intervals_100ns
            .iter()
            .map(|&iv| format!("{:.2}", 10_000_000.0 / iv as f64))
            .collect();
        return Err(ElgatoError::UvcTransfer(format!(
            "{} {}x{} does not advertise {} fps. Advertised rates: {}",
            format,
            width,
            height,
            target_fps,
            rates.join(", ")
        )));
    }

    Ok((mode, best))
}

// ---------------------------------------------------------------------------
// UVC bulk payload header stripper & frame reassembler
// ---------------------------------------------------------------------------

/// Reassembles complete video frames from bulk USB transfers containing
/// `payload_size`-spaced UVC payload headers.
pub struct UvcFrameAssembler {
    payload_size: usize,
    expected_frame_bytes: Option<usize>,
    require_jpeg_soi: bool,
    buf: Vec<u8>,
    cur_fid: Option<u8>,
    frame_bad: bool,
    pub frames_emitted: u64,
    pub frames_dropped: u64,
    pub uvc_errors: u64,
}

impl UvcFrameAssembler {
    pub fn new(
        payload_size: usize,
        expected_frame_bytes: Option<usize>,
        require_jpeg_soi: bool,
    ) -> Self {
        let cap = expected_frame_bytes.unwrap_or(1024 * 1024).min(MAX_FRAME_BYTES);
        Self {
            payload_size: payload_size.max(16),
            expected_frame_bytes,
            require_jpeg_soi,
            buf: Vec::with_capacity(cap),
            cur_fid: None,
            frame_bad: false,
            frames_emitted: 0,
            frames_dropped: 0,
            uvc_errors: 0,
        }
    }

    /// Process one completed bulk transfer buffer and invoke `on_frame` for
    /// every valid, complete video frame.
    pub fn push_transfer<F>(&mut self, data: &[u8], mut on_frame: F)
    where
        F: FnMut(&[u8]),
    {
        let mut off = 0;
        while off < data.len() {
            let chunk_len = (data.len() - off).min(self.payload_size);
            let chunk = &data[off..off + chunk_len];
            off += chunk_len;

            if chunk.len() < 2 {
                self.frame_bad = true;
                break;
            }
            let hlen = chunk[0] as usize;
            let flags = chunk[1];
            // Valid 4K X UVC headers have EOH (0x80) set and hlen == 12 (or 2).
            if hlen < 2 || hlen > chunk.len() || (hlen != 12 && hlen != 2) || (flags & 0x80) == 0 {
                self.frame_bad = true;
                break;
            }

            let fid = flags & 0x01;
            if let Some(prev) = self.cur_fid
                && prev != fid
            {
                self.flush_frame(&mut on_frame);
            }
            self.cur_fid = Some(fid);

            if (flags & 0x40) != 0 {
                self.uvc_errors += 1;
                self.frame_bad = true;
            }

            let payload = &chunk[hlen..];
            if !self.frame_bad {
                if self.buf.len() + payload.len() <= MAX_FRAME_BYTES {
                    self.buf.extend_from_slice(payload);
                } else {
                    self.frame_bad = true;
                }
            }

            if (flags & 0x02) != 0 {
                self.flush_frame(&mut on_frame);
                self.cur_fid = None;
            }
        }
    }

    fn flush_frame<F>(&mut self, on_frame: &mut F)
    where
        F: FnMut(&[u8]),
    {
        if self.buf.is_empty() && !self.frame_bad {
            return;
        }
        let valid_size = self
            .expected_frame_bytes
            .is_none_or(|expected| self.buf.len() == expected);
        let valid_soi = !self.require_jpeg_soi
            || (self.buf.len() >= 4 && self.buf[0] == 0xff && self.buf[1] == 0xd8);

        if !self.frame_bad && !self.buf.is_empty() && valid_size && valid_soi {
            self.frames_emitted += 1;
            on_frame(&self.buf);
        } else {
            self.frames_dropped += 1;
        }
        self.buf.clear();
        self.frame_bad = false;
    }
}

// ---------------------------------------------------------------------------
// Capture CLI options and outputs
// ---------------------------------------------------------------------------

/// Output destination for `--capture`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaptureOutput {
    /// Measure sustained USB throughput and frame rate without writing video data.
    Benchmark,
    /// Write complete frames to a `v4l2loopback` device (e.g. `/dev/video10`).
    V4l2Loopback(String),
    /// Write raw complete frames to stdout (`-`) or a file path.
    RawFile(String),
}

/// Configuration for [`run_capture`].
#[derive(Debug, Clone)]
pub struct CaptureOptions {
    pub format: CaptureFormat,
    pub width: u16,
    pub height: u16,
    pub fps: u32,
    pub output: CaptureOutput,
    pub duration: Option<Duration>,
    pub max_frames: Option<u64>,
    pub urb_count: usize,
    pub urb_size: usize,
    pub quiet: bool,
}

impl Default for CaptureOptions {
    fn default() -> Self {
        Self {
            format: CaptureFormat::Nv12,
            width: 1920,
            height: 1080,
            fps: 60,
            output: CaptureOutput::Benchmark,
            duration: Some(Duration::from_secs(5)),
            max_frames: None,
            urb_count: DEFAULT_URB_COUNT,
            urb_size: DEFAULT_URB_SIZE,
            quiet: false,
        }
    }
}

#[cfg(all(any(target_os = "linux", test), target_pointer_width = "64"))]
const V4L2_PIX_OFFSET: usize = 8;
#[cfg(all(any(target_os = "linux", test), not(target_pointer_width = "64")))]
const V4L2_PIX_OFFSET: usize = 4;

/// Build the 208-byte (64-bit) or 204-byte (32-bit) Linux `struct v4l2_format`
/// buffer for `V4L2_BUF_TYPE_VIDEO_OUTPUT`.
#[cfg(any(target_os = "linux", test))]
fn build_v4l2_output_format(
    width: u16,
    height: u16,
    format: CaptureFormat,
    sizeimage: u32,
) -> Vec<u8> {
    let pix_offset = V4L2_PIX_OFFSET;
    let mut buf = vec![0u8; pix_offset + 200];
    // type = V4L2_BUF_TYPE_VIDEO_OUTPUT (2)
    buf[0..4].copy_from_slice(&2u32.to_ne_bytes());
    // fmt.pix.width, height
    buf[pix_offset..pix_offset + 4].copy_from_slice(&(width as u32).to_ne_bytes());
    buf[pix_offset + 4..pix_offset + 8].copy_from_slice(&(height as u32).to_ne_bytes());
    // fmt.pix.pixelformat
    buf[pix_offset + 8..pix_offset + 12].copy_from_slice(&format.fourcc().to_ne_bytes());
    // fmt.pix.field = V4L2_FIELD_NONE (1)
    buf[pix_offset + 12..pix_offset + 16].copy_from_slice(&1u32.to_ne_bytes());
    // fmt.pix.bytesperline
    buf[pix_offset + 16..pix_offset + 20]
        .copy_from_slice(&format.bytes_per_line(width).to_ne_bytes());
    // fmt.pix.sizeimage
    buf[pix_offset + 20..pix_offset + 24].copy_from_slice(&sizeimage.to_ne_bytes());
    // V4L2_COLORSPACE_REC709 (3), JPEG (7), or BT2020 (10).
    let colorspace: u32 = match format {
        CaptureFormat::Mjpg => 7,
        CaptureFormat::P010 => 10,
        _ => 3,
    };
    buf[pix_offset + 24..pix_offset + 28].copy_from_slice(&colorspace.to_ne_bytes());
    if format == CaptureFormat::P010 {
        // The native HDR mode expects a PQ HDR10 HDMI source at limited range.
        // Set priv to V4L2_PIX_FMT_PRIV_MAGIC and specify the extended fields.
        let fields = [0xfeedcafeu32, 0, 6, 2, 7]; // priv, flags, BT.2020 matrix, limited range, PQ
        for (index, value) in fields.iter().enumerate() {
            let offset = pix_offset + 28 + index * 4;
            buf[offset..offset + 4].copy_from_slice(&value.to_ne_bytes());
        }
    }
    buf
}

#[cfg(target_os = "linux")]
pub(crate) mod platform {
    use super::*;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::OpenOptionsExt;

    unsafe extern "C" {
        fn ioctl(fd: c_int, request: std::os::raw::c_ulong, ...) -> c_int;
        fn signal(sig: c_int, handler: usize) -> usize;
    }

    #[cfg(target_pointer_width = "64")]
    const VIDIOC_S_FMT: std::os::raw::c_ulong = 0xc0d0_5605;
    #[cfg(not(target_pointer_width = "64"))]
    const VIDIOC_S_FMT: std::os::raw::c_ulong = 0xc0cc_5605;
    #[cfg(target_pointer_width = "64")]
    const VIDIOC_TRY_FMT: std::os::raw::c_ulong = 0xc0d0_5640;
    #[cfg(not(target_pointer_width = "64"))]
    const VIDIOC_TRY_FMT: std::os::raw::c_ulong = 0xc0cc_5640;

    const VIDIOC_S_PARM: std::os::raw::c_ulong = 0xc0cc_5616;

    static STOP_REQUESTED: AtomicBool = AtomicBool::new(false);
    static HANDLERS_INSTALLED: std::sync::Once = std::sync::Once::new();

    extern "C" fn handle_sig(_sig: c_int) {
        STOP_REQUESTED.store(true, Ordering::Relaxed);
    }

    pub fn install_signal_handlers() {
        HANDLERS_INSTALLED.call_once(|| unsafe {
            signal(2, handle_sig as *const () as usize); // SIGINT
            signal(15, handle_sig as *const () as usize); // SIGTERM
        });
    }

    pub fn stop_requested() -> bool {
        STOP_REQUESTED.load(Ordering::Relaxed)
    }

    pub(super) fn check_sdr_format(
        path: &str,
        format: CaptureFormat,
        requested: &[u8],
        actual: &[u8],
    ) -> io::Result<()> {
        let value = |buffer: &[u8], field: usize| {
            let start = V4L2_PIX_OFFSET + field;
            u32::from_ne_bytes(buffer[start..start + 4].try_into().unwrap())
        };
        let width = value(requested, 0);
        let height = value(requested, 4);
        let actual_width = value(actual, 0);
        let actual_height = value(actual, 4);
        let actual_fourcc = value(actual, 8).to_le_bytes();
        let raw_layout_mismatch = format != CaptureFormat::Mjpg
            && (value(actual, 16) != value(requested, 16)
                || value(actual, 20) < value(requested, 20));
        if (actual_width, actual_height, value(actual, 8)) != (width, height, format.fourcc())
            || raw_layout_mismatch
        {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!(
                    "{path} returned {actual_width}x{actual_height} {} with a {}-byte row and {}-byte buffer for {width}x{height} {format}. Close OBS or any other app using that video device to release the previous format.",
                    String::from_utf8_lossy(&actual_fourcc), value(actual, 16), value(actual, 20),
                ),
            ));
        }
        Ok(())
    }

    fn check_hdr_format(path: &str, requested: &[u8], actual: &[u8]) -> io::Result<()> {
        let offset = V4L2_PIX_OFFSET;
        if actual[offset..offset + 12] != requested[offset..offset + 12]
            || actual[offset + 16..offset + 24] != requested[offset + 16..offset + 24]
        {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("{path} did not accept the requested P010 frame layout. HDR10 requires a P010-capable loopback driver and an available video device."),
            ));
        }
        if actual[offset + 24..offset + 32] != requested[offset + 24..offset + 32]
            || actual[offset + 36..offset + 48] != requested[offset + 36..offset + 48]
        {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("{path} did not preserve the BT.2020/PQ HDR10 colorimetry."),
            ));
        }
        Ok(())
    }

    pub fn probe_hdr_output(path: &str, width: u16, height: u16) -> io::Result<()> {
        let file = OpenOptions::new().read(true).write(true).open(path)?;
        let sizeimage = u32::from(width) * u32::from(height) * 3;
        let requested = build_v4l2_output_format(width, height, CaptureFormat::P010, sizeimage);
        let mut actual = requested.clone();
        let rc = unsafe { ioctl(file.as_raw_fd(), VIDIOC_TRY_FMT, actual.as_mut_ptr()) };
        if rc < 0 {
            return Err(io::Error::last_os_error());
        }
        check_hdr_format(path, &requested, &actual)
    }

    pub fn open_v4l2_output(
        path: &str,
        width: u16,
        height: u16,
        format: CaptureFormat,
        sizeimage: u32,
        interval_100ns: u32,
        nonblocking: bool,
    ) -> io::Result<std::fs::File> {
        let flags = if nonblocking { libc::O_NONBLOCK } else { 0 };
        let output_error = |error: io::Error| {
            let hint = if error.raw_os_error() == Some(libc::EBUSY) {
                " Close OBS or any other app using that video device to release the previous format."
            } else {
                ""
            };
            io::Error::new(
                error.kind(),
                format!("Could not prepare {path} for {width}x{height} {format}: {error}.{hint}"),
            )
        };
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .custom_flags(flags)
            .open(path)
            .map_err(output_error)?;
        let requested = build_v4l2_output_format(width, height, format, sizeimage);
        let mut fmt_buf = requested.clone();
        let rc = unsafe { ioctl(file.as_raw_fd(), VIDIOC_S_FMT, fmt_buf.as_mut_ptr()) };
        if rc < 0 {
            return Err(output_error(io::Error::last_os_error()));
        }
        if format == CaptureFormat::P010 {
            check_hdr_format(path, &requested, &fmt_buf)?;
        } else {
            check_sdr_format(path, format, &requested, &fmt_buf)?;
        }

        // Best-effort VIDIOC_S_PARM for output framerate
        let mut parm = [0u8; 204];
        parm[0..4].copy_from_slice(&2u32.to_ne_bytes()); // V4L2_BUF_TYPE_VIDEO_OUTPUT
        parm[12..16].copy_from_slice(&interval_100ns.to_ne_bytes());
        parm[16..20].copy_from_slice(&10_000_000u32.to_ne_bytes());
        let _ = unsafe { ioctl(file.as_raw_fd(), VIDIOC_S_PARM, parm.as_mut_ptr()) };

        Ok(file)
    }
}

#[cfg(not(target_os = "linux"))]
pub(crate) mod platform {
    use super::*;

    pub fn install_signal_handlers() {}
    pub fn stop_requested() -> bool {
        false
    }
    pub fn probe_hdr_output(_path: &str, _width: u16, _height: u16) -> io::Result<()> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "--v4l2-out is only supported on Linux",
        ))
    }
    pub fn open_v4l2_output(
        _path: &str,
        _width: u16,
        _height: u16,
        _format: CaptureFormat,
        _sizeimage: u32,
        _interval_100ns: u32,
        _nonblocking: bool,
    ) -> io::Result<std::fs::File> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "--v4l2-out is only supported on Linux",
        ))
    }
}

// ---------------------------------------------------------------------------
// USB device discovery, VS negotiation, and async bulk transfer pool
// ---------------------------------------------------------------------------

pub(crate) struct VideoStreamInfo {
    pub(crate) device: Device<Context>,
    pub(crate) pid: u16,
    configuration: u8,
    interfaces: Vec<u8>,
    pub(crate) vs_interface: u8,
    pub(crate) bulk_endpoint: u8,
    pub(crate) modes: Vec<UvcVideoMode>,
}

pub(crate) fn find_4kx_video_stream(context: &Context) -> Result<VideoStreamInfo, ElgatoError> {
    for device in context.devices()?.iter() {
        let Ok(desc) = device.device_descriptor() else {
            continue;
        };
        if desc.vendor_id() != VENDOR_ID {
            continue;
        }
        let pid = desc.product_id();
        if !PIDS_4KX.iter().any(|&(known, _)| known == pid) {
            continue;
        }

        let cfg = device.active_config_descriptor()?;
        for iface in cfg.interfaces() {
            for idesc in iface.descriptors() {
                // Video Class (14), VideoStreaming Subclass (2)
                if idesc.class_code() == 14 && idesc.sub_class_code() == 2 {
                    if let Some(ep) = idesc.endpoint_descriptors().find(|ep| {
                        ep.direction() == Direction::In && ep.transfer_type() == TransferType::Bulk
                    }) {
                        let modes = parse_vs_descriptors(idesc.extra());
                        return Ok(VideoStreamInfo {
                            device,
                            pid,
                            configuration: cfg.number(),
                            interfaces: cfg.interfaces().map(|interface| interface.number()).collect(),
                            vs_interface: idesc.interface_number(),
                            bulk_endpoint: ep.address(),
                            modes,
                        });
                    }
                }
            }
        }
    }
    Err(ElgatoError::DeviceNotFound)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum UsbRecovery {
    VideoEndpoint,
    DeviceConfiguration,
}

fn usb_recovery(sys_root: &Path) -> UsbRecovery {
    if detect_hypervisor(sys_root).is_some() {
        UsbRecovery::VideoEndpoint
    } else {
        UsbRecovery::DeviceConfiguration
    }
}

/// Owns the video streaming interface and restores its kernel driver on exit.
struct StreamHandle {
    handle: DeviceHandle<Context>,
    configuration: u8,
    interfaces: Vec<u8>,
    vs_interface: u8,
    bulk_endpoint: u8,
    recovery: UsbRecovery,
    restore_interfaces: Vec<u8>,
    claimed: bool,
    committed: bool,
}

impl StreamHandle {
    fn open(info: &VideoStreamInfo, recovery: UsbRecovery) -> Result<Self, ElgatoError> {
        let handle = info.device.open()?;
        let detached = matches!(handle.kernel_driver_active(info.vs_interface), Ok(true));
        if detached {
            handle.detach_kernel_driver(info.vs_interface)?;
        }

        if let Err(err) = handle.claim_interface(info.vs_interface) {
            if detached {
                let _ = handle.attach_kernel_driver(info.vs_interface);
            }
            if err == rusb::Error::Busy {
                return Err(ElgatoError::UvcTransfer(
                    "4K X streaming interface is busy (stop OBS, other capture apps, or `sudo systemctl stop opencapture-bridge`)".into(),
                ));
            }
            return Err(err.into());
        }

        Ok(Self {
            handle,
            configuration: info.configuration,
            interfaces: info.interfaces.clone(),
            vs_interface: info.vs_interface,
            bulk_endpoint: info.bulk_endpoint,
            recovery,
            restore_interfaces: if detached { vec![info.vs_interface] } else { Vec::new() },
            claimed: true,
            committed: false,
        })
    }

    fn reset_configuration(&mut self, reclaim: bool) -> Result<(), rusb::Error> {
        self.handle.release_interface(self.vs_interface)?;
        self.claimed = false;
        self.committed = false;
        let mut detached = Vec::new();
        let result = (|| {
            for &interface in &self.interfaces {
                if interface != self.vs_interface
                    && matches!(self.handle.kernel_driver_active(interface), Ok(true))
                {
                    self.handle.detach_kernel_driver(interface)?;
                    detached.push(interface);
                }
            }
            self.handle.set_active_configuration(self.configuration)?;
            if reclaim {
                self.handle.claim_interface(self.vs_interface)?;
                self.claimed = true;
            }
            Ok(())
        })();
        // Audio and other interfaces can resume during the recovered video stream.
        for interface in detached {
            if self.handle.attach_kernel_driver(interface).is_err()
                && !self.restore_interfaces.contains(&interface)
            {
                // A video control driver may need the streaming interface to
                // become free before it can bind again.
                self.restore_interfaces.push(interface);
            }
        }
        result
    }

    fn negotiate_vs(
        &mut self,
        mode: &UvcVideoMode,
        interval_100ns: u32,
    ) -> Result<(u32, u32), ElgatoError> {
        let mut ctrl = [0u8; 26];
        ctrl[0] = 0x01; // bmHint: dwFrameInterval
        ctrl[2] = mode.format_index;
        ctrl[3] = mode.frame_index;
        ctrl[4..8].copy_from_slice(&interval_100ns.to_le_bytes());

        let w_index = self.vs_interface as u16;
        self.handle
            .write_control(
                UVC_REQUEST_OUT,
                UVC_SET_CUR,
                VS_PROBE_CONTROL,
                w_index,
                &ctrl,
                USB_TIMEOUT,
            )
            .map_err(|e| ElgatoError::UvcTransfer(format!("VS_PROBE SET_CUR failed: {e}")))?;

        let n = self
            .handle
            .read_control(
                UVC_REQUEST_IN,
                UVC_GET_CUR,
                VS_PROBE_CONTROL,
                w_index,
                &mut ctrl,
                USB_TIMEOUT,
            )
            .map_err(|e| ElgatoError::UvcTransfer(format!("VS_PROBE GET_CUR failed: {e}")))?;
        if n < 26 {
            return Err(ElgatoError::UvcTransfer(format!(
                "VS_PROBE GET_CUR short response: {n} bytes"
            )));
        }
        if mode.format == CaptureFormat::P010
            && (ctrl[2] != mode.format_index || ctrl[3] != mode.frame_index)
        {
            return Err(ElgatoError::UvcTransfer(
                "The 4K X did not negotiate the requested HDR10 (P010) mode".into(),
            ));
        }

        self.handle
            .write_control(
                UVC_REQUEST_OUT,
                UVC_SET_CUR,
                VS_COMMIT_CONTROL,
                w_index,
                &ctrl,
                USB_TIMEOUT,
            )
            .map_err(|e| ElgatoError::UvcTransfer(format!("VS_COMMIT SET_CUR failed: {e}")))?;
        self.committed = true;

        let accepted_interval = u32::from_le_bytes([ctrl[4], ctrl[5], ctrl[6], ctrl[7]]);
        if accepted_interval == 0 {
            eprintln!("UVC frame interval: requested {interval_100ns} × 100 ns; probe returned no interval");
        } else {
            eprintln!(
                "UVC frame interval (100 ns): requested {interval_100ns}, accepted {accepted_interval}"
            );
        }
        let frame_bytes = u32::from_le_bytes([ctrl[18], ctrl[19], ctrl[20], ctrl[21]]);
        let raw_payload = u32::from_le_bytes([ctrl[22], ctrl[23], ctrl[24], ctrl[25]]);
        // The 4K X sometimes reports dwMaxPayloadTransferSize=0 on subsequent
        // probes; its hardware UVC bulk payload stride is 16 KiB.
        let payload_bytes = if raw_payload < 1024 { 16384 } else { raw_payload };
        Ok((frame_bytes, payload_bytes))
    }
}

impl Drop for StreamHandle {
    fn drop(&mut self) {
        if self.committed {
            match self.recovery {
                UsbRecovery::VideoEndpoint => {
                    // Like uvcvideo, notify bulk UVC devices of a stream stop
                    // using only the video endpoint after all transfers have drained.
                    let _ = self.handle.clear_halt(self.bulk_endpoint);
                }
                UsbRecovery::DeviceConfiguration => {
                    let _ = self.reset_configuration(false);
                }
            }
        }
        if self.claimed {
            let _ = self.handle.release_interface(self.vs_interface);
        }
        for &interface in &self.restore_interfaces {
            let _ = self.handle.attach_kernel_driver(interface);
        }
    }
}

enum PacketMsg {
    Chunk(Vec<u8>),
    Flush,
}

struct TransferContext {
    tx: SyncSender<PacketMsg>,
    free_rx: Receiver<Vec<u8>>,
    raw_bytes: u64,
    usb_errors: u64,
    timeouts: u64,
    queue_full: u64,
    queue_wait: Duration,
    first_data_at: Option<Instant>,
    active: usize,
    stop: bool,
}

extern "system" fn bulk_callback(xfer: *mut ffi::libusb_transfer) {
    unsafe {
        // The private libusb context runs callbacks only on the capture thread.
        let context = &*(*xfer).user_data.cast::<RefCell<TransferContext>>();
        let mut ctx = context.borrow_mut();
        if ctx.stop {
            ctx.active = ctx.active.saturating_sub(1);
            return;
        }
        let status = (*xfer).status;
        if status == ffi::constants::LIBUSB_TRANSFER_COMPLETED {
            let actual = (*xfer).actual_length.max(0) as usize;
            if actual > 0 {
                if ctx.first_data_at.is_none() {
                    ctx.first_data_at = Some(Instant::now());
                }
                ctx.raw_bytes += actual as u64;
                let data = std::slice::from_raw_parts((*xfer).buffer, actual);
                let mut buf = ctx.free_rx.try_recv().unwrap_or_else(|_| Vec::with_capacity(actual));
                buf.clear();
                buf.extend_from_slice(data);
                match ctx.tx.try_send(PacketMsg::Chunk(buf)) {
                    Ok(()) => {}
                    Err(TrySendError::Full(msg)) => {
                        ctx.queue_full += 1;
                        let wait_started = Instant::now();
                        let disconnected = ctx.tx.send(msg).is_err();
                        ctx.queue_wait += wait_started.elapsed();
                        if disconnected {
                            ctx.stop = true;
                        }
                    }
                    Err(TrySendError::Disconnected(_)) => ctx.stop = true,
                }
            }
        } else if status == ffi::constants::LIBUSB_TRANSFER_TIMED_OUT {
            ctx.timeouts += 1;
        } else if status != ffi::constants::LIBUSB_TRANSFER_CANCELLED {
            ctx.usb_errors += 1;
        }

        let should_resubmit = !ctx.stop
            && (status == ffi::constants::LIBUSB_TRANSFER_COMPLETED
                || status == ffi::constants::LIBUSB_TRANSFER_TIMED_OUT);
        if should_resubmit && ffi::libusb_submit_transfer(xfer) == 0 {
            return;
        }
        ctx.active = ctx.active.saturating_sub(1);
    }
}

struct AsyncTransferPool<'a> {
    handle: &'a DeviceHandle<Context>,
    context: &'a RefCell<TransferContext>,
    transfers: Vec<*mut ffi::libusb_transfer>,
    buffers: Vec<Vec<u8>>,
}

impl<'a> AsyncTransferPool<'a> {
    fn new(
        handle: &'a DeviceHandle<Context>,
        endpoint: u8,
        urb_count: usize,
        urb_size: usize,
        context: &'a RefCell<TransferContext>,
    ) -> Result<Self, ElgatoError> {
        let mut pool = Self {
            handle,
            context,
            transfers: Vec::with_capacity(urb_count),
            buffers: Vec::with_capacity(urb_count),
        };
        let ctx_ptr = std::ptr::from_ref(context).cast_mut().cast::<c_void>();

        for _ in 0..urb_count {
            let mut buf = vec![0u8; urb_size];
            let xfer = unsafe { ffi::libusb_alloc_transfer(0) };
            if xfer.is_null() {
                return Err(ElgatoError::UvcTransfer(
                    "libusb_alloc_transfer returned null".into(),
                ));
            }
            unsafe {
                ffi::libusb_fill_bulk_transfer(
                    xfer,
                    handle.as_raw(),
                    endpoint,
                    buf.as_mut_ptr() as *mut c_uchar,
                    urb_size as c_int,
                    bulk_callback,
                    ctx_ptr,
                    BULK_URB_TIMEOUT_MS,
                );
            }
            pool.transfers.push(xfer);
            pool.buffers.push(buf);
        }

        for &xfer in &pool.transfers {
            let rc = unsafe { ffi::libusb_submit_transfer(xfer) };
            if rc != 0 {
                return Err(ElgatoError::UvcTransfer(format!(
                    "libusb_submit_transfer failed: {rc}"
                )));
            }
            context.borrow_mut().active += 1;
        }

        Ok(pool)
    }

    fn cancel_and_drain(&self) {
        let context = self.context;
        if context.borrow().active == 0 {
            return;
        }
        context.borrow_mut().stop = true;
        for &xfer in &self.transfers {
            unsafe {
                ffi::libusb_cancel_transfer(xfer);
            }
        }
        let started = Instant::now();
        let poll_interval = Duration::from_millis(10);
        let mut warned = false;
        // libusb still owns the transfers, buffers and callback data until
        // every submitted transfer has delivered its completion callback.
        while context.borrow().active > 0 {
            if self.handle.context().handle_events(Some(poll_interval)).is_err() {
                thread::sleep(poll_interval);
            }
            let active = context.borrow().active;
            if !warned && active > 0 && started.elapsed() >= Duration::from_millis(500) {
                eprintln!("Waiting for {active} USB transfers to finish cancelling...");
                warned = true;
            }
        }
    }
}

impl Drop for AsyncTransferPool<'_> {
    fn drop(&mut self) {
        self.cancel_and_drain();
        for xfer in self.transfers.drain(..) {
            unsafe {
                ffi::libusb_free_transfer(xfer);
            }
        }
        self.buffers.clear();
    }
}

struct WorkerStats {
    frames_emitted: u64,
    frames_dropped: u64,
    uvc_errors: u64,
    primary: OutputStats,
    secondary: OutputStats,
    error: Option<io::Error>,
}

#[derive(Default)]
struct OutputStats {
    written: u64,
    skipped: u64,
    write_time: Duration,
    longest_write: Duration,
}

impl OutputStats {
    fn record_write_time(&mut self, started: Instant) {
        let elapsed = started.elapsed();
        self.write_time += elapsed;
        self.longest_write = self.longest_write.max(elapsed);
    }
}

pub(crate) struct CaptureProgress {
    pub assembled_fps: f64,
    pub output_fps: f64,
    pub output_frames: u64,
    pub assembly_drops: u64,
    pub uvc_errors: u64,
    pub usb_errors: u64,
    pub usb_receive_mib_per_second: f64,
    pub usb_queue_full: u64,
    pub usb_queue_wait: Duration,
}

pub(crate) struct CaptureMirror {
    pub device: String,
    pub name: &'static str,
    pub required: bool,
}

/// Run high-throughput Bulk USB capture on the Elgato 4K X.
pub fn run_capture(opts: &CaptureOptions) -> Result<(), Box<dyn std::error::Error>> {
    run_capture_with_outputs(opts, Vec::new(), None, None)
}

pub(crate) fn run_capture_with_outputs(
    opts: &CaptureOptions,
    mirrors: Vec<CaptureMirror>,
    stream: Option<VideoStreamInfo>,
    mut progress: Option<&mut dyn FnMut(CaptureProgress) -> bool>,
) -> Result<(), Box<dyn std::error::Error>> {
    if opts.urb_count == 0 || opts.urb_size < 16 * 1024 {
        return Err("URB count must be >= 1 and URB size >= 16384 bytes".into());
    }

    let info = match stream {
        Some(info) => info,
        None => find_4kx_video_stream(&Context::new()?)?,
    };
    let usb_ctx = info.device.context();
    let (mode, interval) = select_mode(&info.modes, opts.format, opts.width, opts.height, opts.fps)?;

    let recovery = usb_recovery(Path::new("/sys"));
    let mut stream_handle = StreamHandle::open(&info, recovery)?;
    let (negotiated_frame_bytes, payload_bytes) =
        stream_handle.negotiate_vs(mode, interval)?;

    let expected_bytes = opts.format.expected_frame_bytes(opts.width, opts.height);
    let fallback_frame_bytes = if negotiated_frame_bytes > 0 {
        negotiated_frame_bytes
    } else {
        mode.max_frame_bytes.max(4 * 1024 * 1024)
    };
    let sizeimage = expected_bytes.unwrap_or(fallback_frame_bytes as usize) as u32;
    let (width, height, format) = (opts.width, opts.height, opts.format);
    let open_mirror = move |mirror: &CaptureMirror| {
        platform::open_v4l2_output(&mirror.device, width, height, format, sizeimage, interval, true)
    };
    let mirror_retry_delay = Duration::from_secs(2);
    let mut mirror_writers = Vec::with_capacity(mirrors.len());
    for mirror in mirrors {
        let writer = match open_mirror(&mirror) {
            Ok(file) => Some(file),
            Err(error) if mirror.required => {
                return Err(format!("{} unavailable on {}: {error}", mirror.name, mirror.device).into());
            }
            Err(error) => {
                eprintln!("{} unavailable on {}: {error}", mirror.name, mirror.device);
                None
            }
        };
        mirror_writers.push((mirror, writer, Instant::now() + mirror_retry_delay));
    }

    let mut raw_writer: Option<Box<dyn Write + Send>> = match &opts.output {
        CaptureOutput::Benchmark => None,
        CaptureOutput::V4l2Loopback(dev) => {
            let file = platform::open_v4l2_output(
                dev,
                opts.width,
                opts.height,
                opts.format,
                sizeimage,
                interval,
                false,
            )?;
            Some(Box::new(file))
        }
        CaptureOutput::RawFile(path) if path == "-" => Some(Box::new(io::stdout())),
        CaptureOutput::RawFile(path) => {
            let file = OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .open(Path::new(path))?;
            Some(Box::new(file))
        }
    };

    eprintln!(
        "4K X (0fd9:{:04x}) bulk capture: {} {}x{} @ {:.2} fps | payload={}B frame={}B | URBs={}x{} KiB",
        info.pid,
        opts.format,
        opts.width,
        opts.height,
        10_000_000.0 / interval as f64,
        payload_bytes,
        sizeimage,
        opts.urb_count,
        opts.urb_size / 1024,
    );

    platform::install_signal_handlers();

    let ring_depth = opts.urb_count * 4;
    let (tx, rx) = mpsc::sync_channel::<PacketMsg>(ring_depth);
    let (free_tx, free_rx) = mpsc::sync_channel::<Vec<u8>>(ring_depth);
    for _ in 0..ring_depth {
        let _ = free_tx.try_send(Vec::with_capacity(opts.urb_size));
    }

    let emitted_shared = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let dropped_shared = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let uvc_err_shared = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let written_shared = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let worker_stop = std::sync::Arc::new(AtomicBool::new(false));

    let emitted_w = emitted_shared.clone();
    let dropped_w = dropped_shared.clone();
    let uvc_err_w = uvc_err_shared.clone();
    let written_w = written_shared.clone();
    let stop_w = worker_stop.clone();
    let max_frames = opts.max_frames;
    let require_soi = opts.format == CaptureFormat::Mjpg;

    let worker = thread::spawn(move || {
        let mut assembler =
            UvcFrameAssembler::new(payload_bytes as usize, expected_bytes, require_soi);
        let mut io_err: Option<io::Error> = None;
        let mut primary = OutputStats::default();
        let mut secondary = OutputStats::default();

        while let Ok(msg) = rx.recv() {
            match msg {
                PacketMsg::Flush => {
                    assembler = UvcFrameAssembler::new(
                        payload_bytes as usize,
                        expected_bytes,
                        require_soi,
                    );
                }
                PacketMsg::Chunk(buf) => {
                    let mut assembled = assembler.frames_emitted;
                    assembler.push_transfer(&buf, |frame| {
                        // Publish assembly before writing, which can block on the primary output.
                        assembled += 1;
                        emitted_w.store(assembled, Ordering::Relaxed);
                        if io_err.is_none()
                            && let Some(writer) = raw_writer.as_mut()
                        {
                            let started = Instant::now();
                            let result = writer.write_all(frame);
                            primary.record_write_time(started);
                            match result {
                                Ok(()) => {
                                    primary.written += 1;
                                    written_w.store(primary.written, Ordering::Relaxed);
                                }
                                Err(err) => io_err = Some(err),
                            }
                        }
                        for (mirror, writer, retry_at) in &mut mirror_writers {
                            let started = Instant::now();
                            if writer.is_none() && started >= *retry_at {
                                *writer = open_mirror(mirror).ok();
                                *retry_at = started + mirror_retry_delay;
                                if writer.is_some() {
                                    eprintln!("{} resumed on {}", mirror.name, mirror.device);
                                }
                            }
                            let Some(output) = writer.as_mut() else { continue };
                            let result = output.write(frame);
                            secondary.record_write_time(started);
                            match result {
                                Ok(size) if size == frame.len() => secondary.written += 1,
                                Err(err) if matches!(err.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted) => {
                                    secondary.skipped += 1;
                                }
                                result if mirror.required => {
                                    if io_err.is_none() {
                                        io_err = Some(result.err().unwrap_or_else(|| {
                                            io::Error::new(io::ErrorKind::WriteZero, "Incomplete HDR conversion frame")
                                        }));
                                    }
                                }
                                result => {
                                    eprintln!("{} stopped: {result:?}", mirror.name);
                                    *writer = None;
                                    *retry_at = Instant::now() + mirror_retry_delay;
                                }
                            }
                        }
                    });
                    let _ = free_tx.try_send(buf);
                    emitted_w.store(assembler.frames_emitted, Ordering::Relaxed);
                    dropped_w.store(assembler.frames_dropped, Ordering::Relaxed);
                    uvc_err_w.store(assembler.uvc_errors, Ordering::Relaxed);
                    if io_err.is_some()
                        || max_frames.is_some_and(|m| assembler.frames_emitted >= m)
                    {
                        stop_w.store(true, Ordering::Relaxed);
                    }
                }
            }
        }

        WorkerStats {
            frames_emitted: assembler.frames_emitted,
            frames_dropped: assembler.frames_dropped,
            uvc_errors: assembler.uvc_errors,
            primary,
            secondary,
            error: io_err,
        }
    });

    let transfer_ctx = RefCell::new(TransferContext {
        tx: tx.clone(),
        free_rx,
        raw_bytes: 0,
        usb_errors: 0,
        timeouts: 0,
        queue_full: 0,
        queue_wait: Duration::ZERO,
        first_data_at: None,
        active: 0,
        stop: false,
    });

    let mut started = Instant::now();
    let mut pool = AsyncTransferPool::new(
        &stream_handle.handle,
        info.bulk_endpoint,
        opts.urb_count,
        opts.urb_size,
        &transfer_ctx,
    )?;

    let mut retried_config = false;
    let mut last_report = Instant::now();
    let mut last_frames = 0u64;
    let mut last_written = 0u64;
    let mut last_bytes = 0u64;
    let mut progress_frames = 0;
    let mut last_progress = Instant::now();
    let mut stalled = false;

    loop {
        if platform::stop_requested()
            || worker_stop.load(Ordering::Relaxed)
            || transfer_ctx.borrow().active == 0
        {
            break;
        }
        if let Some(dur) = opts.duration
            && started.elapsed() >= dur
        {
            break;
        }

        // Native hardware can need a configuration reset to recover the encoder.
        // A virtual USB controller retries by reopening the stream in the bridge.
        if recovery == UsbRecovery::DeviceConfiguration
            && !retried_config
            && started.elapsed() >= Duration::from_millis(1600)
            && emitted_shared.load(Ordering::Relaxed) == 0
            && transfer_ctx.borrow().raw_bytes <= (opts.urb_size as u64) * 8
        {
            retried_config = true;
            eprintln!("  No frames within 1.6s; resetting USB configuration and re-negotiating...");
            drop(pool);
            let _ = tx.send(PacketMsg::Flush);
            stream_handle.reset_configuration(true)?;
            if stream_handle.negotiate_vs(mode, interval)? != (negotiated_frame_bytes, payload_bytes) {
                return Err("USB recovery changed the video payload. Reopen the capture stream.".into());
            }
            {
                let mut ctx = transfer_ctx.borrow_mut();
                ctx.raw_bytes = 0;
                ctx.first_data_at = None;
                ctx.stop = false;
            }
            started = Instant::now();
            last_report = Instant::now();
            last_frames = 0;
            last_bytes = 0;
            last_progress = Instant::now();
            pool = AsyncTransferPool::new(
                &stream_handle.handle,
                info.bulk_endpoint,
                opts.urb_count,
                opts.urb_size,
                &transfer_ctx,
            )?;
            continue;
        }

        let _ = usb_ctx.handle_events(Some(Duration::from_millis(50)));

        let emitted = emitted_shared.load(Ordering::Relaxed);
        if emitted != progress_frames {
            progress_frames = emitted;
            last_progress = Instant::now();
        } else if last_progress.elapsed() >= Duration::from_secs(8) {
            stalled = true;
            break;
        }

        let report_dt = last_report.elapsed().as_secs_f64();
        if report_dt >= 1.0 {
            let ctx = transfer_ctx.borrow();
            let fps = emitted.saturating_sub(last_frames) as f64 / report_dt;
            let mibs = ctx.raw_bytes.saturating_sub(last_bytes) as f64 / (1024.0 * 1024.0) / report_dt;
            let dropped = dropped_shared.load(Ordering::Relaxed);
            let uvc_errors = uvc_err_shared.load(Ordering::Relaxed);
            let mut keep_running = true;
            if let Some(report) = progress.as_mut() {
                let written = written_shared.load(Ordering::Relaxed);
                keep_running = report(CaptureProgress {
                    assembled_fps: fps,
                    output_fps: written.saturating_sub(last_written) as f64 / report_dt,
                    output_frames: written,
                    assembly_drops: dropped,
                    uvc_errors,
                    usb_errors: ctx.usb_errors,
                    usb_receive_mib_per_second: mibs,
                    usb_queue_full: ctx.queue_full,
                    usb_queue_wait: ctx.queue_wait,
                });
                last_written = written;
            }
            if !opts.quiet {
                eprintln!(
                    "  {:.1} fps | {:.1} MiB/s | emitted={} dropped={} uvc_err={} usb_err={}",
                    fps,
                    mibs,
                    emitted,
                    dropped,
                    uvc_errors,
                    ctx.usb_errors,
                );
            }
            last_bytes = ctx.raw_bytes;
            last_frames = emitted;
            last_report = Instant::now();
            if !keep_running {
                break;
            }
        }
    }

    drop(pool);
    let transfer_ctx = transfer_ctx.into_inner();
    drop(transfer_ctx.tx);
    drop(tx);
    let stats = worker.join().map_err(|_| "capture worker panicked")?;

    let elapsed = started.elapsed().as_secs_f64().max(0.001);
    let lock_ms = transfer_ctx
        .first_data_at
        .map(|t| t.duration_since(started).as_millis() as i64)
        .unwrap_or(-1);
    let avg_mibs = (transfer_ctx.raw_bytes as f64 / (1024.0 * 1024.0)) / elapsed;
    let avg_fps = stats.frames_emitted as f64 / elapsed;

    eprintln!(
        "Capture finished in {:.2}s (first packet: {} ms): {:.1} MiB/s, {:.1} avg fps, {} frames emitted, {} dropped, {} UVC errors, {} USB errors, {} timeouts",
        elapsed,
        lock_ms,
        avg_mibs,
        avg_fps,
        stats.frames_emitted,
        stats.frames_dropped,
        stats.uvc_errors,
        transfer_ctx.usb_errors,
        transfer_ctx.timeouts,
    );
    eprintln!(
        "Capture output: USB queue full {} times ({:.1} ms blocked); primary wrote {} frames ({:.1} ms total, {:.1} ms longest write); additional outputs wrote {} frames, skipped {} ({:.1} ms total, {:.1} ms longest write)",
        transfer_ctx.queue_full,
        transfer_ctx.queue_wait.as_secs_f64() * 1000.0,
        stats.primary.written,
        stats.primary.write_time.as_secs_f64() * 1000.0,
        stats.primary.longest_write.as_secs_f64() * 1000.0,
        stats.secondary.written,
        stats.secondary.skipped,
        stats.secondary.write_time.as_secs_f64() * 1000.0,
        stats.secondary.longest_write.as_secs_f64() * 1000.0,
    );

    if let Some(err) = stats.error {
        return Err(err.into());
    }
    if stalled {
        return Err("No complete video frames for 8 seconds".into());
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    #[test]
    fn sdr_output_rejects_an_old_geometry_or_incompatible_raw_layout() {
        let format = CaptureFormat::Yu12;
        let requested = build_v4l2_output_format(1280, 720, format, 1_382_400);
        assert!(platform::check_sdr_format("video10", format, &requested, &requested).is_ok());
        let old = build_v4l2_output_format(640, 360, format, 345_600);
        let error = platform::check_sdr_format("video10", format, &requested, &old).unwrap_err();
        assert!(error.to_string().contains("640x360 YU12"));
        let old_codec = build_v4l2_output_format(1280, 720, CaptureFormat::Nv12, 1_382_400);
        assert!(platform::check_sdr_format("video10", format, &requested, &old_codec).is_err());
        let mut padded = requested.clone();
        padded[V4L2_PIX_OFFSET + 16..V4L2_PIX_OFFSET + 20].copy_from_slice(&1344u32.to_ne_bytes());
        assert!(platform::check_sdr_format("video10", format, &requested, &padded).is_err());
        let mut capacity = requested.clone();
        capacity[V4L2_PIX_OFFSET + 20..V4L2_PIX_OFFSET + 24]
            .copy_from_slice(&1_384_448u32.to_ne_bytes());
        assert!(platform::check_sdr_format("video10", format, &requested, &capacity).is_ok());
    }

    #[test]
    fn detected_vm_uses_video_endpoint_recovery() {
        let sys_root = std::env::temp_dir().join(format!(
            "opencapture-usb-policy-{}",
            std::process::id()
        ));
        let dmi = sys_root.join("class/dmi/id");
        std::fs::create_dir_all(&dmi).unwrap();
        let vendor = dmi.join("sys_vendor");
        std::fs::write(&vendor, "VMware, Inc.\n").unwrap();
        let virtual_recovery = usb_recovery(&sys_root);
        std::fs::write(&vendor, "ASUSTeK COMPUTER INC.\n").unwrap();
        let native_recovery = usb_recovery(&sys_root);
        std::fs::remove_dir_all(sys_root).unwrap();
        assert_eq!(virtual_recovery, UsbRecovery::VideoEndpoint);
        assert_eq!(native_recovery, UsbRecovery::DeviceConfiguration);
    }

    #[test]
    fn completed_transfer_is_retired_without_sending_video_during_shutdown() {
        let (tx, rx) = mpsc::sync_channel(1);
        let (_free_tx, free_rx) = mpsc::sync_channel(1);
        let context = RefCell::new(TransferContext {
            tx,
            free_rx,
            raw_bytes: 0,
            usb_errors: 0,
            timeouts: 0,
            queue_full: 0,
            queue_wait: Duration::ZERO,
            first_data_at: None,
            active: 1,
            stop: true,
        });
        let mut payload = [0u8; 16];
        unsafe {
            // Exercise a racing completion without submitting it to a USB device.
            let transfer = ffi::libusb_alloc_transfer(0);
            assert!(!transfer.is_null());
            (*transfer).user_data = std::ptr::from_ref(&context).cast_mut().cast();
            (*transfer).buffer = payload.as_mut_ptr();
            (*transfer).actual_length = payload.len() as c_int;
            (*transfer).status = ffi::constants::LIBUSB_TRANSFER_COMPLETED;
            bulk_callback(transfer);
            ffi::libusb_free_transfer(transfer);
        }
        assert_eq!(context.borrow().active, 0);
        assert_eq!(context.borrow().raw_bytes, 0);
        assert!(matches!(rx.try_recv(), Err(mpsc::TryRecvError::Empty)));
    }

    fn nv12_mode_bytes(w: u16, h: u16, idx: u8) -> Vec<u8> {
        let fsz = (w as u32) * (h as u32) * 3 / 2;
        let mut v = vec![
            30, 0x24, 0x05, idx, 0x00,
        ];
        v.extend_from_slice(&w.to_le_bytes());
        v.extend_from_slice(&h.to_le_bytes());
        v.extend_from_slice(&[0; 8]); // min/max bitrate
        v.extend_from_slice(&fsz.to_le_bytes());
        v.extend_from_slice(&166666u32.to_le_bytes()); // default interval
        v.push(1); // 1 discrete interval
        v.extend_from_slice(&166666u32.to_le_bytes());
        v
    }

    #[test]
    fn parse_descriptors_extracts_nv12_and_mjpg() {
        let mut desc = Vec::new();
        // VS_FORMAT_UNCOMPRESSED NV12, format_index=3
        desc.extend_from_slice(&[
            27, 0x24, 0x04, 3, 1, b'N', b'V', b'1', b'2', 0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00,
            0xaa, 0x00, 0x38, 0x9b, 0x71, 12, 1, 0, 0, 0, 0,
        ]);
        desc.extend_from_slice(&nv12_mode_bytes(3840, 2160, 9));
        // VS_FORMAT_MJPEG, format_index=2
        desc.extend_from_slice(&[11, 0x24, 0x06, 2, 1, 0, 0, 0, 0, 0, 0]);
        let mut mjpg_frame = nv12_mode_bytes(1920, 1080, 2);
        mjpg_frame[2] = 0x07; // VS_FRAME_MJPEG
        desc.extend_from_slice(&mjpg_frame);

        let modes = parse_vs_descriptors(&desc);
        assert_eq!(modes.len(), 2);
        assert_eq!(modes[0].format, CaptureFormat::Nv12);
        assert_eq!(modes[0].format_index, 3);
        assert_eq!(modes[0].frame_index, 9);
        assert_eq!((modes[0].width, modes[0].height), (3840, 2160));
        assert_eq!(modes[1].format, CaptureFormat::Mjpg);
        assert_eq!(modes[1].format_index, 2);
        assert_eq!((modes[1].width, modes[1].height), (1920, 1080));

        let (m, iv) = select_mode(&modes, CaptureFormat::Nv12, 3840, 2160, 60).unwrap();
        assert_eq!(m.frame_index, 9);
        assert_eq!(iv, 166666);
        assert!(select_mode(&modes, CaptureFormat::Nv12, 3840, 2160, 120).is_err());
    }

    #[test]
    fn assembler_strips_12b_headers_and_drops_error_frames() {
        let mut asm = UvcFrameAssembler::new(16, Some(8), false);
        let mut frames = Vec::new();

        // Bad startup chunk (ERR bit 0x40 set) + EOF
        let mut pkt_bad = vec![12, 0x80 | 0x40 | 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
        pkt_bad.extend_from_slice(&[1, 2, 3, 4]);
        // Good frame across two 16-byte UVC payloads: 4 bytes + 4 bytes = 8 bytes
        let mut pkt_good = vec![12, 0x80, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 10, 20, 30, 40];
        pkt_good.extend_from_slice(&[12, 0x80 | 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 50, 60, 70, 80]);

        asm.push_transfer(&pkt_bad, |f| frames.push(f.to_vec()));
        asm.push_transfer(&pkt_good, |f| frames.push(f.to_vec()));

        assert_eq!(asm.uvc_errors, 1);
        assert_eq!(asm.frames_dropped, 1);
        assert_eq!(asm.frames_emitted, 1);
        assert_eq!(frames, vec![vec![10, 20, 30, 40, 50, 60, 70, 80]]);
    }

    #[test]
    fn assembler_rejects_mjpeg_without_soi() {
        let mut asm = UvcFrameAssembler::new(32, None, true);
        let mut frames = Vec::new();
        let mut bad_jpg = vec![12, 0x80 | 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x11, 0x22, 0x33, 0x44];
        bad_jpg[1] |= 0x01;
        let good_jpg = vec![12, 0x80 | 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xff, 0xd8, 0xff, 0xd9];

        asm.push_transfer(&bad_jpg, |f| frames.push(f.to_vec()));
        asm.push_transfer(&good_jpg, |f| frames.push(f.to_vec()));

        assert_eq!(asm.frames_dropped, 1);
        assert_eq!(asm.frames_emitted, 1);
        assert_eq!(frames, vec![vec![0xff, 0xd8, 0xff, 0xd9]]);
    }

    #[test]
    fn v4l2_output_format_encodes_expected_offsets() {
        let buf = build_v4l2_output_format(3840, 2160, CaptureFormat::Nv12, 12_441_600);
        let pix_off = if buf.len() == 208 { 8 } else { 4 };
        assert_eq!(u32::from_ne_bytes(buf[0..4].try_into().unwrap()), 2);
        assert_eq!(u32::from_ne_bytes(buf[pix_off..pix_off + 4].try_into().unwrap()), 3840);
        assert_eq!(u32::from_ne_bytes(buf[pix_off + 4..pix_off + 8].try_into().unwrap()), 2160);
        assert_eq!(
            &buf[pix_off + 8..pix_off + 12],
            b"NV12"
        );
        assert_eq!(
            u32::from_ne_bytes(buf[pix_off + 20..pix_off + 24].try_into().unwrap()),
            12_441_600
        );
    }

    #[test]
    fn v4l2_p010_output_retains_10_bit_layout_and_hdr10_colorimetry() {
        let requested_size = 3840 * 2160 * 3;
        let buf = build_v4l2_output_format(3840, 2160, CaptureFormat::P010, requested_size);
        let pix = &buf[V4L2_PIX_OFFSET..];
        let field = |offset: usize| u32::from_ne_bytes(pix[offset..offset + 4].try_into().unwrap());
        assert_eq!(&pix[8..12], b"P010");
        assert_eq!(field(16), 7680);
        assert_eq!(field(20), requested_size);
        assert_eq!(field(24), 10); // V4L2_COLORSPACE_BT2020
        assert_eq!(field(28), 0xfeedcafe); // V4L2_PIX_FMT_PRIV_MAGIC
        assert_eq!(field(36), 6); // V4L2_YCBCR_ENC_BT2020
        assert_eq!(field(40), 2); // V4L2_QUANTIZATION_LIM_RANGE
        assert_eq!(field(44), 7); // V4L2_XFER_FUNC_SMPTE2084
    }
}
