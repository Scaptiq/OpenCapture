//! Plug-and-play background capture daemon and Linux system installer.
//!
//! `--daemon` monitors USB for an Elgato 4K X, selects an appropriate video
//! mode based on negotiated USB speed and hypervisor environment, and streams
//! continuously into a `v4l2loopback` device ("Elgato 4K X (Bridge)"),
//! automatically recovering across USB disconnects and reconnects.
//!
//! `--install` configures `udev`, `modprobe.d` (`uvcvideo nodrop=0` and
//! `v4l2loopback`), `modules-load.d`, `/etc/opencapture/capture.conf`, and a
//! `systemd` service so capture is ready automatically on boot and hotplug.

use std::fmt::Display;
use std::fs;
use std::io::{self, Write};
#[cfg(target_os = "linux")]
use std::os::linux::net::SocketAddrExt;
#[cfg(target_os = "linux")]
use std::os::unix::ffi::OsStrExt;
#[cfg(target_os = "linux")]
use std::os::unix::net::{SocketAddr, UnixDatagram};
use std::path::Path;
use std::process::Command;
use std::thread;
use std::time::Duration;

use rusb::Context;

use crate::capture::{
    CaptureFormat, CaptureMirror, CaptureOptions, CaptureOutput, CaptureProgress, DEFAULT_URB_COUNT,
    DEFAULT_URB_SIZE, UvcVideoMode, find_4kx_video_stream, platform, run_capture_with_outputs,
    select_mode,
};
use crate::device::ElgatoDevice;
use crate::diagnostics::{detect_hypervisor, read_4kx_link_speed_mbps};
use crate::error::ElgatoError;
use crate::settings::{DeviceModel, HdrToneMapping};
use crate::signal::{HdmiSignal, SIGNAL_RECORD_PATH, SignalMonitor};

/// Default configuration file read by `--daemon`.
pub const DEFAULT_CONFIG_PATH: &str = "/etc/opencapture/capture.conf";
const LEGACY_CONFIG_PATH: &str = "/etc/elgato4k/capture.conf";
/// Default fallback `v4l2loopback` node if sysfs discovery finds no labeled virtual node.
pub const DEFAULT_V4L2_NODE: &str = "/dev/video10";
/// Human-readable label configured for `v4l2loopback` so OBS clearly distinguishes it.
pub const BRIDGE_CARD_LABEL: &str = "Elgato 4K X (Bridge)";
const PREVIEW_CARD_LABEL: &str = "OpenCapture Preview";
const HDR_CONVERSION_CARD_LABEL: &str = "OpenCapture HDR Conversion";
const OBS_HDR_CARD_LABEL: &str = "OpenCapture OBS HDR";

const INSTALL_BIN_PATH: &str = "/usr/local/bin/opencapture-bridge";
const SYSTEM_BIN_PATH: &str = "/usr/bin/opencapture-bridge";
const SERVICE_NAME: &str = "opencapture-bridge.service";
const SERVICE_PATH: &str = "/etc/systemd/system/opencapture-bridge.service";
const PACKAGED_SERVICE_PATH: &str = "/usr/lib/systemd/system/opencapture-bridge.service";
const LEGACY_SERVICE_NAME: &str = "elgato4k-capture.service";
// Use a separate basename from the package's loopback configuration.
const MODPROBE_PATH: &str = "/etc/modprobe.d/opencapture-standalone.conf";
const UDEV_RULES_PATH: &str = "/etc/udev/rules.d/99-opencapture-bridge.rules";
const MODULES_LOAD_PATH: &str = "/etc/modules-load.d/opencapture-bridge.conf";

type CaptureMode = (CaptureFormat, u16, u16, u32);

// P010 modes in Elgato's 4K X capture format matrix, ordered by detail.
const HDR_MODES: [(u16, u16, u32, u32); 7] = [
    (3840, 2160, 30, 10000),
    (2560, 1440, 60, 10000),
    (2560, 1440, 30, 5000),
    (1920, 1080, 120, 10000),
    (1920, 1080, 60, 5000),
    (1280, 720, 120, 5000),
    (1280, 720, 60, 5000),
];

/// Configuration for [`run_daemon`] and `auto` capture resolution.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DaemonConfig {
    pub format: Option<CaptureFormat>,
    pub size: Option<(u16, u16)>,
    pub fps: Option<u32>,
    pub v4l2_out: Option<String>,
    pub urb_count: usize,
    pub urb_size: usize,
    /// While following the source, capture HDR sources as SDR using the
    /// card's own tone mapping. This allows 4K60 from an HDR source.
    pub hdr_as_sdr: bool,
}

impl Default for DaemonConfig {
    fn default() -> Self {
        Self {
            format: None,
            size: None,
            fps: None,
            v4l2_out: None,
            urb_count: DEFAULT_URB_COUNT,
            urb_size: DEFAULT_URB_SIZE,
            hdr_as_sdr: false,
        }
    }
}

impl DaemonConfig {
    /// Parse `KEY=VALUE` lines from a capture configuration file.
    pub fn parse(text: &str) -> Result<Self, String> {
        let mut cfg = Self::default();
        for (idx, raw_line) in text.lines().enumerate() {
            let line_no = idx + 1;
            let trimmed = raw_line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with(';') {
                continue;
            }
            let Some((raw_key, raw_val)) = trimmed.split_once('=') else {
                return Err(format!("line {line_no}: expected KEY=VALUE, got '{trimmed}'"));
            };
            let key = raw_key.trim().to_ascii_uppercase();
            let val = raw_val
                .trim()
                .trim_matches('"')
                .trim_matches('\'')
                .trim();

            match key.as_str() {
                "FORMAT" => {
                    cfg.format = if val.eq_ignore_ascii_case("auto") {
                        None
                    } else {
                        Some(val.parse().map_err(|_| {
                            format!(
                                "line {line_no}: invalid FORMAT '{val}' (expected auto or {})",
                                CaptureFormat::VALID_VALUES
                            )
                        })?)
                    };
                }
                "SIZE" => {
                    cfg.size = if val.eq_ignore_ascii_case("auto") {
                        None
                    } else {
                        Some(parse_size_pair(val).map_err(|e| format!("line {line_no}: {e}"))?)
                    };
                }
                "FPS" => {
                    cfg.fps = if val.eq_ignore_ascii_case("auto") {
                        None
                    } else {
                        let fps: u32 = val
                            .parse()
                            .map_err(|_| format!("line {line_no}: invalid FPS '{val}'"))?;
                        if fps == 0 {
                            return Err(format!("line {line_no}: FPS must be > 0"));
                        }
                        Some(fps)
                    };
                }
                "V4L2_OUT" => {
                    cfg.v4l2_out = if val.eq_ignore_ascii_case("auto") || val.is_empty() {
                        None
                    } else {
                        Some(val.to_string())
                    };
                }
                "URB_COUNT" => {
                    let count: usize = val
                        .parse()
                        .map_err(|_| format!("line {line_no}: invalid URB_COUNT '{val}'"))?;
                    if count == 0 {
                        return Err(format!("line {line_no}: URB_COUNT must be >= 1"));
                    }
                    cfg.urb_count = count;
                }
                "URB_SIZE_KB" => {
                    let kb: usize = val
                        .parse()
                        .map_err(|_| format!("line {line_no}: invalid URB_SIZE_KB '{val}'"))?;
                    if kb < 16 {
                        return Err(format!("line {line_no}: URB_SIZE_KB must be >= 16"));
                    }
                    cfg.urb_size = kb * 1024;
                }
                "URB_SIZE" => {
                    let bytes: usize = val
                        .parse()
                        .map_err(|_| format!("line {line_no}: invalid URB_SIZE '{val}'"))?;
                    if bytes < 16 * 1024 {
                        return Err(format!("line {line_no}: URB_SIZE must be >= 16384"));
                    }
                    cfg.urb_size = bytes;
                }
                _ => {
                    return Err(format!("line {line_no}: unknown configuration key '{key}'"));
                }
            }
        }
        Ok(cfg)
    }

    /// Merge explicit CLI overrides on top of file-loaded settings.
    pub fn apply_overrides(&mut self, overrides: &DaemonConfig) {
        if overrides.format.is_some() {
            self.format = overrides.format;
        }
        if overrides.size.is_some() {
            self.size = overrides.size;
        }
        if overrides.fps.is_some() {
            self.fps = overrides.fps;
        }
        if overrides.v4l2_out.is_some() {
            self.v4l2_out = overrides.v4l2_out.clone();
        }
        if overrides.urb_count != DEFAULT_URB_COUNT {
            self.urb_count = overrides.urb_count;
        }
        if overrides.urb_size != DEFAULT_URB_SIZE {
            self.urb_size = overrides.urb_size;
        }
        self.hdr_as_sdr |= overrides.hdr_as_sdr;
    }
}

/// Parse `<WIDTH>x<HEIGHT>`.
pub fn parse_size_pair(value: &str) -> Result<(u16, u16), String> {
    let (w, h) = value
        .split_once('x')
        .or_else(|| value.split_once('X'))
        .ok_or_else(|| format!("invalid size '{value}' (expected <WIDTH>x<HEIGHT>)"))?;
    let width: u16 = w
        .parse()
        .map_err(|_| format!("invalid width in size '{value}'"))?;
    let height: u16 = h
        .parse()
        .map_err(|_| format!("invalid height in size '{value}'"))?;
    if width == 0 || height == 0 {
        return Err(format!("size '{value}' must have positive dimensions"));
    }
    Ok((width, height))
}

/// Locate a virtual `v4l2loopback` device node under `dev_root` matching our bridge label,
/// avoiding physical USB `uvcvideo` nodes.
pub fn find_loopback_device(sys_root: &Path, dev_root: &Path) -> Option<String> {
    find_labeled_loopback(sys_root, dev_root, BRIDGE_CARD_LABEL, Some("video10"))
}

fn uses_packaged_obs_output(
    sys_root: &Path,
    dev_root: &Path,
    configured_output: Option<&str>,
) -> bool {
    let Some(output) = configured_output else {
        return true;
    };
    // Legacy configurations can name the same output the package normally discovers.
    // Use the label to distinguish it from a custom output at the fallback node number.
    find_labeled_loopback(sys_root, dev_root, BRIDGE_CARD_LABEL, None)
        .and_then(|bridge| fs::canonicalize(bridge).ok())
        .zip(fs::canonicalize(output).ok())
        .is_some_and(|(bridge, output)| bridge == output)
}

fn find_labeled_loopback(
    sys_root: &Path,
    dev_root: &Path,
    expected_label: &str,
    fallback: Option<&str>,
) -> Option<String> {
    let class_dir = sys_root.join("class/video4linux");
    let mut entries: Vec<_> = fs::read_dir(&class_dir).ok()?.flatten().collect();
    entries.sort_by_key(|e| e.file_name());

    let mut fallback_virtual: Option<String> = None;

    for entry in entries {
        let node_name = entry.file_name().to_string_lossy().into_owned();
        if !node_name
            .strip_prefix("video")
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        {
            continue;
        }

        let path = entry.path();
        let dev_link = path.join("device");
        let is_virtual = if dev_link.exists() {
            fs::canonicalize(&dev_link)
                .map(|p| p.to_string_lossy().contains("virtual"))
                .unwrap_or(false)
        } else {
            true
        };
        if !is_virtual {
            continue;
        }

        let dev_path = dev_root.join(&node_name);
        let label = fs::read_to_string(path.join("name"))
            .unwrap_or_default()
            .trim()
            .to_string();

        if label == expected_label {
            return Some(dev_path.to_string_lossy().into_owned());
        }
        if fallback_virtual.is_none()
            && fallback == Some(node_name.as_str())
            && dev_path.exists()
            && label != PREVIEW_CARD_LABEL
        {
            fallback_virtual = Some(dev_path.to_string_lossy().into_owned());
        }
    }

    fallback_virtual
}

/// Choose the highest reliable capture `(format, width, height, fps)` supported
/// by `modes`, given optional user constraints, USB link speed, and hypervisor detection.
pub fn choose_best_mode(
    modes: &[UvcVideoMode],
    req_format: Option<CaptureFormat>,
    req_size: Option<(u16, u16)>,
    req_fps: Option<u32>,
    speed_mbps: Option<u32>,
    is_vm: bool,
) -> Result<(CaptureFormat, u16, u16, u32), ElgatoError> {
    if req_format == Some(CaptureFormat::P010) {
        return choose_hdr_mode(modes, req_size, req_fps, speed_mbps, is_vm);
    }
    let is_10g = speed_mbps.unwrap_or(10000) >= 10000;
    let candidates: &[(CaptureFormat, u16, u16, u32)] = if is_10g && !is_vm {
        &[
            (CaptureFormat::Yu12, 3840, 2160, 60),
            (CaptureFormat::Nv12, 3840, 2160, 60),
            (CaptureFormat::Yu12, 2560, 1440, 60),
            (CaptureFormat::Nv12, 2560, 1440, 60),
            (CaptureFormat::Mjpg, 3840, 2160, 60),
            (CaptureFormat::Yu12, 1920, 1080, 60),
            (CaptureFormat::Nv12, 1920, 1080, 60),
        ]
    } else if is_10g && is_vm {
        &[
            (CaptureFormat::Yu12, 2560, 1440, 60),
            (CaptureFormat::Nv12, 2560, 1440, 60),
            (CaptureFormat::Mjpg, 3840, 2160, 60),
            (CaptureFormat::Yu12, 1920, 1080, 60),
            (CaptureFormat::Nv12, 1920, 1080, 60),
        ]
    } else {
        &[
            (CaptureFormat::Yu12, 1920, 1080, 60),
            (CaptureFormat::Nv12, 1920, 1080, 60),
            (CaptureFormat::Mjpg, 3840, 2160, 60),
            (CaptureFormat::Mjpg, 1920, 1080, 60),
        ]
    };

    for &(cand_fmt, cand_w, cand_h, cand_fps) in candidates {
        let fmt = req_format.unwrap_or(cand_fmt);
        let (w, h) = req_size.unwrap_or((cand_w, cand_h));
        let fps = req_fps.unwrap_or(cand_fps);
        if let Ok((mode, interval)) = select_mode(modes, fmt, w, h, fps) {
            let resolved_fps = (10_000_000.0 / interval as f64).round() as u32;
            return Ok((mode.format, mode.width, mode.height, resolved_fps.max(1)));
        }
    }

    // If partial constraints matched nothing in the preset table, fall back across
    // all advertised modes matching the user's constraints, preferring highest resolution.
    let mut matching: Vec<&UvcVideoMode> = modes
        .iter()
        .filter(|m| m.format != CaptureFormat::P010)
        .filter(|m| req_format.is_none_or(|f| m.format == f))
        .filter(|m| req_size.is_none_or(|(w, h)| m.width == w && m.height == h))
        .collect();
    matching.sort_by_key(|m| {
        let fmt_rank = match m.format {
            CaptureFormat::Yu12 => 4u8,
            CaptureFormat::Nv12 => 3,
            CaptureFormat::Mjpg => 2,
            CaptureFormat::Yuyv => 1,
            _ => 0,
        };
        (
            (m.width as u64) * (m.height as u64),
            fmt_rank,
            m.intervals_100ns.iter().copied().min().unwrap_or(u32::MAX),
        )
    });

    for m in matching.into_iter().rev() {
        let fps = req_fps.unwrap_or_else(|| {
            m.intervals_100ns
                .iter()
                .copied()
                .min()
                .map(|iv| (10_000_000.0 / iv as f64).round() as u32)
                .unwrap_or(60)
                .clamp(1, 60)
        });
        if let Ok((mode, interval)) = select_mode(modes, m.format, m.width, m.height, fps) {
            let resolved_fps = (10_000_000.0 / interval as f64).round() as u32;
            return Ok((mode.format, mode.width, mode.height, resolved_fps.max(1)));
        }
    }

    Err(ElgatoError::UvcTransfer(
        "No matching UVC video mode advertised by the 4K X".into(),
    ))
}

fn choose_hdr_mode(
    modes: &[UvcVideoMode],
    req_size: Option<(u16, u16)>,
    req_fps: Option<u32>,
    speed_mbps: Option<u32>,
    is_vm: bool,
) -> Result<(CaptureFormat, u16, u16, u32), ElgatoError> {
    let link_mbps = speed_mbps.unwrap_or(5000);
    let auto_in_vm = is_vm && req_size.is_none() && req_fps.is_none();
    for (width, height, fps, min_link) in HDR_MODES {
        if link_mbps < min_link
            || (auto_in_vm && height == 2160)
            || req_size.is_some_and(|size| size != (width, height))
            || req_fps.is_some_and(|rate| rate != fps)
        {
            continue;
        }
        if select_mode(modes, CaptureFormat::P010, width, height, fps).is_ok() {
            return Ok((CaptureFormat::P010, width, height, fps));
        }
    }
    Err(ElgatoError::UvcTransfer(format!(
        "No compatible HDR10 (P010) mode advertised by the 4K X at {link_mbps} Mbps. Check the USB link or choose a lower HDR preset."
    )))
}

/// Pick the capture mode that matches what the HDMI source sends, as
/// Elgato's "match source" does. HDR sources use P010 at the closest mode the
/// USB link carries; SDR sources use the source resolution and rate.
fn choose_source_mode(
    modes: &[UvcVideoMode],
    signal: &HdmiSignal,
    speed_mbps: Option<u32>,
    is_vm: bool,
    hdr_as_sdr: bool,
) -> Option<CaptureMode> {
    if !signal.locked {
        return None;
    }
    let size = Some((signal.width, signal.height));
    let fps = Some(signal.whole_fps().clamp(1, 240));
    if signal.is_hdr() && !hdr_as_sdr {
        return choose_hdr_mode(modes, size, fps, speed_mbps, is_vm)
            .or_else(|_| choose_hdr_mode(modes, size, None, speed_mbps, is_vm))
            .or_else(|_| choose_hdr_mode(modes, None, None, speed_mbps, is_vm))
            .ok();
    }
    choose_best_mode(modes, None, size, fps, speed_mbps, is_vm)
        .or_else(|_| choose_best_mode(modes, None, None, None, speed_mbps, is_vm))
        .ok()
}

fn choose_bridge_mode(
    modes: &[UvcVideoMode],
    config: &DaemonConfig,
    speed: Option<u32>,
    is_vm: bool,
    allow_fallback: bool,
) -> Result<(CaptureMode, Option<u32>), ElgatoError> {
    if allow_fallback
        && let Some(link @ 5000..=9999) = speed
        && let (Some(format), Some((width, height)), Some(fps)) =
            (config.format, config.size, config.fps)
    {
        let hdr = format == CaptureFormat::P010;
        let needs_10g = if hdr {
            HDR_MODES.contains(&(width, height, fps, 10000))
        } else {
            format == CaptureFormat::Yu12 && (width, height, fps) == (3840, 2160, 60)
        };
        if needs_10g {
            let supported = |&(format, width, height, fps): &CaptureMode| {
                select_mode(modes, format, width, height, fps).is_ok()
            };
            let alternative = if hdr {
                HDR_MODES.into_iter()
                    .filter(|&(w, h, _, min_link)| w <= width && h <= height && min_link <= link)
                    .map(|(w, h, fps, _)| (CaptureFormat::P010, w, h, fps))
                    .find(supported)
            } else {
                // Preserving the loopback format and dimensions first makes it easier
                // for an existing OBS source to keep reading after the reconnect.
                [
                    (CaptureFormat::Yu12, 3840, 2160, 30),
                    (CaptureFormat::Mjpg, 3840, 2160, 60),
                    (CaptureFormat::Yu12, 1920, 1080, 60),
                    (CaptureFormat::Nv12, 1920, 1080, 60),
                    (CaptureFormat::Mjpg, 1920, 1080, 60),
                ]
                .into_iter()
                .find(supported)
            };
            return alternative.map(|mode| (mode, Some(link))).ok_or_else(|| {
                ElgatoError::UvcTransfer(format!(
                    "The {format} {width}x{height} at {fps} fps preset needs 10 Gbps. No compatible fallback is advertised at {link} Mbps."
                ))
            });
        }
    }
    choose_best_mode(modes, config.format, config.size, config.fps, speed, is_vm)
        .map(|mode| (mode, None))
}

fn sleep_interruptible(total: Duration) {
    let step = Duration::from_millis(200);
    let mut elapsed = Duration::ZERO;
    while elapsed < total && !platform::stop_requested() {
        let chunk = step.min(total - elapsed);
        thread::sleep(chunk);
        elapsed += chunk;
    }
}

fn load_config_with_overrides(
    config_path: Option<&Path>,
    overrides: &DaemonConfig,
) -> Result<DaemonConfig, Box<dyn std::error::Error>> {
    let path = match config_path {
        Some(path) => Some(path),
        None => implicit_config_path(Path::new(DEFAULT_CONFIG_PATH), Path::new(LEGACY_CONFIG_PATH))?,
    };
    let mut cfg = path.map(read_config).transpose()?.unwrap_or_default();
    cfg.apply_overrides(overrides);
    Ok(cfg)
}

fn path_present(path: &Path) -> io::Result<bool> {
    // Unlike exists(), this preserves broken links as explicit administrator choices.
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn implicit_config_path<'a>(
    native: &'a Path,
    legacy: &'a Path,
) -> Result<Option<&'a Path>, Box<dyn std::error::Error>> {
    for path in [native, legacy] {
        if path_present(path)
            .map_err(|e| format!("Failed to inspect config {}: {e}", path.display()))?
        {
            return Ok(Some(path));
        }
    }
    Ok(None)
}

fn read_config(path: &Path) -> Result<DaemonConfig, Box<dyn std::error::Error>> {
    let content = fs::read_to_string(path)
        .map_err(|e| format!("Failed to read config {}: {e}", path.display()))?;
    DaemonConfig::parse(&content)
        .map_err(|e| format!("Invalid config {}: {e}", path.display()).into())
}

struct BridgeStatus {
    #[cfg(target_os = "linux")]
    socket: Option<UnixDatagram>,
    #[cfg(target_os = "linux")]
    previous: String,
}

impl BridgeStatus {
    fn new() -> Self {
        Self {
            #[cfg(target_os = "linux")]
            socket: Self::open_notification_socket(),
            #[cfg(target_os = "linux")]
            previous: String::new(),
        }
    }

    #[cfg(target_os = "linux")]
    fn open_notification_socket() -> Option<UnixDatagram> {
        let address = std::env::var_os("NOTIFY_SOCKET")?;
        let destination = match address.as_bytes() {
            [b'@', name @ ..] => SocketAddr::from_abstract_name(name),
            [b'/', ..] => SocketAddr::from_pathname(Path::new(&address)),
            _ => return None,
        }
        .ok()?;
        let socket = UnixDatagram::unbound().ok()?;
        socket.set_nonblocking(true).ok()?;
        socket.connect_addr(&destination).ok()?;
        Some(socket)
    }

    fn publish(&mut self, phase: &str, detail: impl Display) {
        #[cfg(target_os = "linux")]
        if let Some(socket) = &self.socket {
            let detail = detail.to_string().replace(['\r', '\n'], " ");
            let status = format!("STATUS={phase}: {detail}");
            // Diagnostics must never delay the capture loop.
            if status != self.previous && socket.send(status.as_bytes()).is_ok() {
                self.previous = status;
            }
        }
        #[cfg(not(target_os = "linux"))]
        let _ = (phase, detail);
    }

    fn report_capture(&mut self, mode: &str, progress: CaptureProgress) {
        let (phase, detail) = if progress.output_fps > 0.0 {
            ("video", "")
        } else if progress.assembled_fps > 0.0 {
            (
                "output-wait",
                " · No frames written to the loopback",
            )
        } else {
            (
                "input-wait",
                " · No complete video frames from the 4K X",
            )
        };
        self.publish(
            phase,
            format_args!(
                "{mode}{detail} · {:.1} complete frames/s assembled · \
                 {:.1} frames/s written to primary loopback · {} primary loopback writes · \
                 {} assembly drops · {} UVC errors · {} USB errors · {:.1} MiB/s received over USB · \
                 {} USB chunk queue full events ({:.1} ms blocked)",
                progress.assembled_fps,
                progress.output_fps,
                progress.output_frames,
                progress.assembly_drops,
                progress.uvc_errors,
                progress.usb_errors,
                progress.usb_receive_mib_per_second,
                progress.usb_queue_full,
                progress.usb_queue_wait.as_secs_f64() * 1000.0,
            ),
        );
    }
}

/// Run the continuous plug-and-play USB-to-v4l2loopback capture loop.
pub fn run_daemon(
    config_path: Option<&Path>,
    overrides: &DaemonConfig,
) -> Result<(), Box<dyn std::error::Error>> {
    if !cfg!(target_os = "linux") {
        return Err("--daemon is only supported on Linux".into());
    }

    let mut status = BridgeStatus::new();
    let cfg = load_config_with_overrides(config_path, overrides)
        .inspect_err(|err| status.publish("config-error", err))?;
    let publish_hdr_obs = std::env::var("OPENCAPTURE_HDR_OBS").as_deref() == Ok("1")
        && overrides.v4l2_out.is_none();
    let managed_preset = std::env::var("OPENCAPTURE_PRESET_FALLBACK").as_deref() == Ok("1")
        && overrides.format.is_some()
        && overrides.size.is_some()
        && overrides.fps.is_some()
        && overrides.v4l2_out.is_none();
    platform::install_signal_handlers();
    // Without an explicit format, size or rate the bridge follows the source.
    let match_source = cfg.format.is_none() && cfg.size.is_none() && cfg.fps.is_none();
    let signal = SignalMonitor::spawn(SIGNAL_RECORD_PATH.into(), platform::stop_requested);

    let mut announced_usb_wait = false;
    let mut announced_v4l2_wait = false;

    while !platform::stop_requested() {
        let usb_ctx = Context::new().inspect_err(|err| status.publish("usb-error", err))?;
        let info = match find_4kx_video_stream(&usb_ctx) {
            Ok(info) => {
                announced_usb_wait = false;
                info
            }
            Err(ElgatoError::DeviceNotFound) => {
                status.publish("usb-wait", "Connect the Elgato 4K X over SuperSpeed USB.");
                if !announced_usb_wait {
                    eprintln!("Waiting for Elgato 4K X USB device...");
                    announced_usb_wait = true;
                }
                sleep_interruptible(Duration::from_secs(1));
                continue;
            }
            Err(err) => {
                status.publish("usb-error", &err);
                eprintln!("USB discovery error: {err}; retrying in 2s...");
                sleep_interruptible(Duration::from_secs(2));
                continue;
            }
        };

        let out_node = match &cfg.v4l2_out {
            Some(path) => {
                if Path::new(path).exists() {
                    Some(path.clone())
                } else {
                    None
                }
            }
            None => find_loopback_device(Path::new("/sys"), Path::new("/dev")),
        };

        let Some(v4l2_dev) = out_node else {
            let expected = cfg.v4l2_out.as_deref().unwrap_or(DEFAULT_V4L2_NODE);
            status.publish(
                "loopback-wait",
                format_args!("Video loopback {expected} is unavailable."),
            );
            if !announced_v4l2_wait {
                eprintln!("Waiting for v4l2loopback device ({expected})...");
                let _ = Command::new("modprobe").arg("v4l2loopback").status();
                announced_v4l2_wait = true;
            }
            sleep_interruptible(Duration::from_secs(1));
            continue;
        };
        announced_v4l2_wait = false;

        let sys_root = Path::new("/sys");
        let speed_mbps = read_4kx_link_speed_mbps(
            sys_root,
            info.device.bus_number(),
            info.device.address(),
            info.pid,
        );
        let is_vm = detect_hypervisor(sys_root).is_some();
        let packaged_output =
            uses_packaged_obs_output(sys_root, Path::new("/dev"), cfg.v4l2_out.as_deref());

        if match_source && signal.current().is_none() {
            // The first reading takes about two seconds. Waiting for it avoids
            // opening in a default mode and switching right after.
            for _ in 0..30 {
                if signal.current().is_some() || platform::stop_requested() {
                    break;
                }
                thread::sleep(Duration::from_millis(100));
            }
        }
        let source_mode = match_source
            .then(|| signal.current())
            .flatten()
            .and_then(|current| {
                choose_source_mode(&info.modes, &current, speed_mbps, is_vm, cfg.hdr_as_sdr)
            });
        let chosen = match source_mode {
            Some(mode) => Ok((mode, None)),
            None => choose_bridge_mode(
                &info.modes,
                &cfg,
                speed_mbps,
                is_vm,
                managed_preset && packaged_output,
            ),
        };
        let ((format, width, height, fps), fallback_link) = match chosen {
            Ok(m) => m,
            Err(err) => {
                status.publish("mode-error", &err);
                eprintln!("Mode selection error: {err}; retrying in 2s...");
                sleep_interruptible(Duration::from_secs(2));
                continue;
            }
        };

        let preview = find_labeled_loopback(sys_root, Path::new("/dev"), PREVIEW_CARD_LABEL, None)
            .filter(|device| device != &v4l2_dev);
        let convert_hdr = format == CaptureFormat::P010 && publish_hdr_obs && packaged_output;
        let conversion_input = convert_hdr
            .then(|| find_labeled_loopback(sys_root, Path::new("/dev"), HDR_CONVERSION_CARD_LABEL, None))
            .flatten();
        let (output, secondary) = if convert_hdr {
            // The desktop consumes the original recording signal. The separately
            // supervised conversion service consumes its own copy of the signal.
            let (Some(preview), Some(conversion)) = (preview.as_deref(), conversion_input.as_deref()) else {
                status.publish("hdr-loopback-error", "The OpenCapture HDR loopback devices are missing.");
                eprintln!("Waiting for the OpenCapture HDR loopback devices...");
                sleep_interruptible(Duration::from_secs(2));
                continue;
            };
            (preview, Some(conversion))
        } else {
            (v4l2_dev.as_str(), preview.as_deref())
        };
        let mut mirrors = Vec::with_capacity(2);
        if let Some(device) = secondary {
            mirrors.push(CaptureMirror {
                device: device.to_owned(),
                name: if convert_hdr { "HDR conversion output" } else { "Desktop video output" },
                required: convert_hdr,
            });
        }
        if convert_hdr
            && let Some(device) = find_labeled_loopback(sys_root, Path::new("/dev"), OBS_HDR_CARD_LABEL, None)
        {
            mirrors.push(CaptureMirror {
                device,
                name: "OBS HDR10 output",
                required: false,
            });
        }

        if format == CaptureFormat::P010 {
            let probe = platform::probe_hdr_output(output, width, height).and_then(|()| {
                if let Some(conversion) = conversion_input.as_deref() {
                    platform::probe_hdr_output(conversion, width, height)
                } else {
                    Ok(())
                }
            });
            if let Err(err) = probe {
                status.publish("hdr-loopback-error", &err);
                eprintln!("HDR10 loopback unavailable: {err}; retrying in 2s...");
                sleep_interruptible(Duration::from_secs(2));
                continue;
            }
            let result = {
                let _control = signal.lock_control();
                ElgatoDevice::open_device(&info.device, DeviceModel::Elgato4KX, info.pid)
                    .and_then(|device| device.set_hdr_mapping(HdrToneMapping::Off))
            };
            if let Err(err) = result {
                status.publish("hdr-control-error", &err);
                eprintln!("Could not disable 4K X tone mapping for HDR10 capture: {err}; retrying in 2s...");
                sleep_interruptible(Duration::from_secs(2));
                continue;
            }
        }
        if match_source && cfg.hdr_as_sdr && format != CaptureFormat::P010 {
            // The card converts HDR to SDR itself. SDR sources pass unchanged.
            let result = {
                let _control = signal.lock_control();
                ElgatoDevice::open_device(&info.device, DeviceModel::Elgato4KX, info.pid)
                    .and_then(|device| device.set_hdr_mapping(HdrToneMapping::On))
            };
            if let Err(err) = result {
                eprintln!("Could not enable 4K X tone mapping: {err}");
            }
        }
        drop(usb_ctx);

        eprintln!(
            "Plug-and-play bridge starting -> {output} ({format} {width}x{height} @ {fps} fps, link={} Mbps, vm={is_vm})",
            speed_mbps
                .map(|s| s.to_string())
                .unwrap_or_else(|| "unknown".into())
        );

        let opts = CaptureOptions {
            format,
            width,
            height,
            fps,
            output: CaptureOutput::V4l2Loopback(output.to_string()),
            duration: None,
            max_frames: None,
            urb_count: cfg.urb_count,
            urb_size: cfg.urb_size,
            quiet: true,
        };

        let mut mode = format!("{format} {width}×{height} at {fps} fps selected");
        if let Some(link) = fallback_link {
            mode.push_str(&format!(" · USB fallback at {link} Mbps"));
            eprintln!("{mode}");
        }
        status.publish("opening", &mode);
        let modes = info.modes.clone();
        let running = (format, width, height, fps);
        let mut source_changed = None;
        let mut report = |progress| {
            status.report_capture(&mode, progress);
            if !match_source {
                return true;
            }
            let Some(current) = signal.current() else { return true };
            match choose_source_mode(&modes, &current, speed_mbps, is_vm, cfg.hdr_as_sdr) {
                Some(wanted) if wanted != running => {
                    source_changed = Some(current);
                    false
                }
                _ => true,
            }
        };
        let result = run_capture_with_outputs(&opts, mirrors, Some(info), Some(&mut report));
        if let Some(current) = source_changed
            && !platform::stop_requested()
        {
            // Reopen at once in the mode that matches the new signal.
            status.publish("switching", format_args!("The source changed to {current}."));
            eprintln!("Source changed to {current}; switching capture mode...");
            continue;
        }
        match result {
            Ok(()) => {
                if platform::stop_requested() {
                    break;
                }
                status.publish("retrying", "The capture stream ended. The bridge will reconnect.");
                eprintln!("Capture stream ended; waiting before restart...");
            }
            Err(err) => {
                if platform::stop_requested() {
                    break;
                }
                status.publish("retrying", &err);
                eprintln!("Capture bridge interrupted ({err}); retrying in 2s...");
            }
        }
        sleep_interruptible(Duration::from_secs(2));
    }

    eprintln!("Elgato 4K X capture bridge stopped.");
    Ok(())
}

// ---------------------------------------------------------------------------
// System installer (--install / --uninstall)
// ---------------------------------------------------------------------------

fn default_capture_conf_contents() -> String {
    format!(
        "# OpenCapture bridge configuration for the Elgato 4K X\n\
         # Values of 'auto' automatically pick the best mode for the USB link:\n\
         #   - 10Gbps bare-metal Linux : 3840x2160 @ 60 YU12\n\
         #   - 10Gbps hypervisor VM    : 2560x1440 @ 60 YU12\n\
         #   - 5Gbps link              : 1920x1080 @ 60 YU12\n\
         # Override explicitly if needed (then run: sudo systemctl restart {SERVICE_NAME}):\n\
         #   FORMAT=mjpg\n\
         #   SIZE=3840x2160\n\
         #   FPS=120\n\
         FORMAT=auto\n\
         SIZE=auto\n\
         FPS=auto\n\
         V4L2_OUT=auto\n\
         URB_COUNT={DEFAULT_URB_COUNT}\n\
         URB_SIZE_KB={}\n",
        DEFAULT_URB_SIZE / 1024
    )
}

fn udev_rules_contents() -> String {
    format!(
        "# Allow non-root access to Elgato 4K X / 4K S USB devices\n\
         SUBSYSTEM==\"usb\", ATTR{{idVendor}}==\"0fd9\", ATTR{{idProduct}}==\"009b|009c|009d|00ae|00af\", MODE=\"0660\", GROUP=\"video\", TAG+=\"uaccess\"\n\
         # Auto-start the capture bridge whenever a SuperSpeed 4K X connects\n\
         ACTION==\"add\", SUBSYSTEM==\"usb\", ATTR{{idVendor}}==\"0fd9\", ATTR{{idProduct}}==\"009b|009c\", ENV{{DEVTYPE}}==\"usb_device\", TAG+=\"systemd\", ENV{{SYSTEMD_WANTS}}=\"{SERVICE_NAME}\"\n"
    )
}

fn modprobe_contents() -> String {
    format!(
        "options uvcvideo nodrop=0\n\
         options v4l2loopback video_nr=10 card_label=\"{BRIDGE_CARD_LABEL}\" exclusive_caps=1\n"
    )
}

fn systemd_service_contents(bin_path: &str) -> String {
    format!(
        "[Unit]\n\
         Description=OpenCapture 4K X capture bridge\n\
         After=systemd-modules-load.service systemd-udevd.service\n\
         \n\
         [Service]\n\
         Type=simple\n\
         ExecStartPre=-/usr/bin/env modprobe v4l2loopback\n\
         ExecStart={bin_path} --daemon\n\
         Restart=always\n\
         RestartSec=2\n\
         \n\
         [Install]\n\
         WantedBy=multi-user.target\n"
    )
}

fn require_root(action: &str) -> Result<(), Box<dyn std::error::Error>> {
    let out = Command::new("id").arg("-u").output()?;
    let uid = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if uid != "0" {
        return Err(format!("{action} must be run as root (try: sudo opencapture-bridge {action})").into());
    }
    Ok(())
}

fn run_cmd_checked(program: &str, args: &[&str]) -> Result<(), Box<dyn std::error::Error>> {
    let output = Command::new(program).args(args).output()?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "`{program} {}` failed ({}): {}",
            args.join(" "),
            output.status,
            stderr.trim()
        )
        .into());
    }
    Ok(())
}

fn check_standalone_units() -> Result<(), Box<dyn std::error::Error>> {
    if path_present(Path::new(PACKAGED_SERVICE_PATH))? {
        return Err(
            "The OpenCapture package owns this bridge. Manage it through your package manager."
                .into(),
        );
    }
    // A unit recently placed on disk may not yet be visible in the manager.
    for directory in [
        "/etc/systemd/system",
        "/run/systemd/system",
        "/usr/local/lib/systemd/system",
        "/usr/lib/systemd/system",
    ] {
        let legacy = Path::new(directory).join(LEGACY_SERVICE_NAME);
        if path_present(&legacy)? {
            return Err(format!("An existing bridge at {} must be migrated before using the standalone installer. The OpenCapture system package can migrate the stock service.", legacy.display()).into());
        }
    }

    for unit in [LEGACY_SERVICE_NAME, SERVICE_NAME] {
        let output = Command::new("systemctl")
            .args(["show", "--property=LoadState,ActiveState,FragmentPath", unit])
            .output()?;
        let text = String::from_utf8_lossy(&output.stdout);
        let property = |name| {
            text.lines()
                .filter_map(|line| line.split_once('='))
                .find_map(|(key, value)| (key == name).then_some(value))
        };
        let available = property("LoadState") == Some("not-found")
            && matches!(property("ActiveState"), Some("inactive" | "failed"));
        let standalone = unit == SERVICE_NAME
            && output.status.success()
            && property("LoadState") == Some("loaded")
            && property("FragmentPath") == Some(SERVICE_PATH)
            && path_present(Path::new(SERVICE_PATH))?;
        if !(available || standalone) {
            return Err(format!("Cannot manage {unit} with the standalone installer. It is already managed elsewhere or systemd could not report its state.").into());
        }
    }
    Ok(())
}

fn generated_files(bin_path: &Path) -> [(&'static str, String); 4] {
    [
        (
            SERVICE_PATH,
            systemd_service_contents(&bin_path.to_string_lossy()),
        ),
        (MODULES_LOAD_PATH, "v4l2loopback\n".to_owned()),
        (MODPROBE_PATH, modprobe_contents()),
        (UDEV_RULES_PATH, udev_rules_contents()),
    ]
}

fn generated_file_matches(path: &Path, contents: &str) -> io::Result<Option<bool>> {
    match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.is_file() => Ok(Some(fs::read(path)? == contents.as_bytes())),
        Ok(_) => Ok(Some(false)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

fn write_new_file(path: &Path, contents: &str) -> io::Result<()> {
    let mut file = fs::OpenOptions::new().write(true).create_new(true).open(path)?;
    if let Err(error) = file.write_all(contents.as_bytes()) {
        drop(file);
        let _ = fs::remove_file(path);
        return Err(error);
    }
    Ok(())
}

fn install_standalone_binary(current: &Path, destination: &Path, updating: bool) -> io::Result<()> {
    if current == destination {
        return Ok(());
    }
    match fs::symlink_metadata(destination) {
        Ok(metadata) if updating && metadata.is_file() => {}
        Ok(_) => {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("Keeping existing binary {}", destination.display()),
            ));
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    if let Some(parent) = destination.parent() {
        fs::create_dir_all(parent)?;
    }

    let staging = destination.with_extension(format!("{}.tmp", std::process::id()));
    let mut temporary = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&staging)?;
    let result = (|| {
        io::copy(&mut fs::File::open(current)?, &mut temporary)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            temporary.set_permissions(fs::Permissions::from_mode(0o755))?;
        }
        drop(temporary);
        if updating {
            fs::rename(&staging, destination)
        } else {
            fs::hard_link(&staging, destination)?;
            fs::remove_file(&staging)
        }
    })();
    if result.is_err() {
        let _ = fs::remove_file(&staging);
    }
    result
}

fn ensure_v4l2loopback_loaded() -> Result<(), Box<dyn std::error::Error>> {
    if !Command::new("modprobe")
        .args(["-n", "v4l2loopback"])
        .status()
        .is_ok_and(|s| s.success())
    {
        return Err(
            "Kernel module 'v4l2loopback' is not installed.\n\
             Install it first with your package manager:\n\
               Arch/CachyOS : sudo pacman -S v4l2loopback-dkms linux-headers\n\
               Ubuntu/Debian: sudo apt install v4l2loopback-dkms\n\
               Fedora       : sudo dnf install v4l2loopback"
                .into(),
        );
    }

    let sys_root = Path::new("/sys");
    let dev_root = Path::new("/dev");
    let has_labeled = find_loopback_device(sys_root, dev_root)
        .and_then(|dev| {
            let name = Path::new(&dev).file_name()?.to_string_lossy().into_owned();
            fs::read_to_string(sys_root.join("class/video4linux").join(name).join("name")).ok()
        })
        .is_some_and(|label| label.trim() == BRIDGE_CARD_LABEL);

    if !has_labeled {
        // Reload best-effort if previously loaded with different parameters.
        let _ = Command::new("modprobe").args(["-r", "v4l2loopback"]).status();
        run_cmd_checked(
            "modprobe",
            &[
                "v4l2loopback",
                "video_nr=10",
                &format!("card_label={BRIDGE_CARD_LABEL}"),
                "exclusive_caps=1",
            ],
        )?;
    }
    Ok(())
}

/// Install persistent plug-and-play system integration (`udev`, `modprobe.d`, `v4l2loopback`,
/// `/etc/opencapture/capture.conf`, and `opencapture-bridge.service`).
pub fn install_plug_and_play() -> Result<(), Box<dyn std::error::Error>> {
    if !cfg!(target_os = "linux") {
        return Err("--install is only supported on Linux".into());
    }
    require_root("--install")?;
    check_standalone_units()?;

    let current = std::env::current_exe()?;
    let bin_path = if current == Path::new(SYSTEM_BIN_PATH) {
        Path::new(SYSTEM_BIN_PATH)
    } else {
        Path::new(INSTALL_BIN_PATH)
    };
    let files = generated_files(bin_path);
    let mut missing = Vec::new();
    for (name, contents) in &files {
        match generated_file_matches(Path::new(name), contents)? {
            Some(false) => return Err(format!("Keeping administrator-managed file {name}. The standalone bridge was not changed.").into()),
            Some(true) => {}
            None => missing.push((*name, contents)),
        }
    }
    let existing_config =
        implicit_config_path(Path::new(DEFAULT_CONFIG_PATH), Path::new(LEGACY_CONFIG_PATH))?;
    if let Some(path) = existing_config {
        read_config(path)?;
    }
    let updating = !missing.iter().any(|(name, _)| *name == SERVICE_PATH);
    install_standalone_binary(&current, bin_path, updating)?;
    ensure_v4l2loopback_loaded()?;

    // Apply uvcvideo nodrop=0 right away if uvcvideo is loaded.
    let nodrop_param = Path::new("/sys/module/uvcvideo/parameters/nodrop");
    if nodrop_param.exists() {
        let _ = fs::write(nodrop_param, b"0\n");
    }

    for (name, contents) in missing {
        let path = Path::new(name);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        write_new_file(path, contents)?;
    }
    let conf_path = existing_config.unwrap_or_else(|| Path::new(DEFAULT_CONFIG_PATH));
    if existing_config.is_none() {
        if let Some(parent) = conf_path.parent() {
            fs::create_dir_all(parent)?;
        }
        write_new_file(conf_path, &default_capture_conf_contents())?;
    }

    run_cmd_checked("systemctl", &["daemon-reload"])?;
    run_cmd_checked("udevadm", &["control", "--reload-rules"])?;
    run_cmd_checked("systemctl", &["enable", SERVICE_NAME])?;
    run_cmd_checked("systemctl", &["restart", SERVICE_NAME])?;

    let active_node = find_loopback_device(Path::new("/sys"), Path::new("/dev"))
        .unwrap_or_else(|| DEFAULT_V4L2_NODE.to_string());

    println!("\nOpenCapture bridge installed and enabled:");
    println!("  Binary  : {}", bin_path.display());
    println!("  Config  : {}", conf_path.display());
    println!("  Service : {SERVICE_NAME}");
    println!("  V4L2    : {active_node} (\"{BRIDGE_CARD_LABEL}\")");
    println!("\nIn OBS Studio, select Video Capture Device (V4L2) -> \"{BRIDGE_CARD_LABEL}\" ({active_node}).");
    println!("Check service logs anytime with: journalctl -u {SERVICE_NAME} -f");
    Ok(())
}

/// Remove plug-and-play `systemd`, `udev`, `modprobe.d`, and `modules-load.d` integration.
pub fn uninstall_plug_and_play() -> Result<(), Box<dyn std::error::Error>> {
    if !cfg!(target_os = "linux") {
        return Err("--uninstall is only supported on Linux".into());
    }
    require_root("--uninstall")?;
    check_standalone_units()?;

    let unit = Path::new(SERVICE_PATH);
    let unit_contents = systemd_service_contents(SYSTEM_BIN_PATH);
    let bin_path = match generated_file_matches(unit, &unit_contents)? {
        Some(true) => Path::new(SYSTEM_BIN_PATH),
        Some(false)
            if generated_file_matches(unit, &systemd_service_contents(INSTALL_BIN_PATH))?
                != Some(true) =>
        {
            return Err(
                format!("Keeping administrator-managed service {SERVICE_PATH}.").into(),
            );
        }
        _ => Path::new(INSTALL_BIN_PATH),
    };
    if path_present(unit)? {
        run_cmd_checked("systemctl", &["disable", "--now", SERVICE_NAME])?;
    }
    for (name, contents) in generated_files(bin_path) {
        let path = Path::new(name);
        match generated_file_matches(path, &contents)? {
            Some(true) => {
                fs::remove_file(path)?;
                println!("Removed {name}");
            }
            Some(false) => println!("Keeping administrator-managed file {name}"),
            None => {}
        }
    }

    run_cmd_checked("systemctl", &["daemon-reload"])?;
    run_cmd_checked("udevadm", &["control", "--reload-rules"])?;
    println!("OpenCapture standalone service and rules uninstalled. Capture settings were kept.");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    #[test]
    fn bridge_status_distinguishes_usb_frames_from_loopback_delivery() {
        let (sender, receiver) = UnixDatagram::pair().unwrap();
        receiver.set_read_timeout(Some(Duration::from_secs(1))).unwrap();
        let mut status = BridgeStatus {
            socket: Some(sender),
            previous: String::new(),
        };
        let mode = "YU12 1920×1080 at 60 fps selected · USB fallback at 5000 Mbps";
        for (assembled_fps, output_fps, received_mibs, expected) in [
            (0.0, 0.0, 0.0, "input-wait"),
            (0.0, 0.0, 115.0, "input-wait"),
            (60.0, 0.0, 188.0, "output-wait"),
            (60.0, 58.0, 188.0, "video"),
        ] {
            status.report_capture(
                mode,
                CaptureProgress {
                    assembled_fps,
                    output_fps,
                    output_frames: if output_fps > 0.0 { 58 } else { 0 },
                    assembly_drops: 2,
                    uvc_errors: 1,
                    usb_errors: 0,
                    usb_receive_mib_per_second: received_mibs,
                    usb_queue_full: 3,
                    usb_queue_wait: Duration::from_millis(12),
                },
            );
            let mut message = [0; 512];
            let size = receiver.recv(&mut message).unwrap();
            let message = std::str::from_utf8(&message[..size]).unwrap();
            assert!(message.starts_with(&format!("STATUS={expected}: {mode}")));
            assert!(message.contains(&format!("{assembled_fps:.1} complete frames/s assembled")));
            assert!(message.contains(&format!(
                "{output_fps:.1} frames/s written to primary loopback"
            )));
            assert!(message.contains(&format!("{received_mibs:.1} MiB/s received over USB")));
            assert!(message.contains("2 assembly drops"));
            assert!(message.contains("3 USB chunk queue full events (12.0 ms blocked)"));
        }
    }

    fn mode(fmt: CaptureFormat, w: u16, h: u16, fps: &[u32]) -> UvcVideoMode {
        UvcVideoMode {
            format: fmt,
            format_index: 1,
            frame_index: 1,
            width: w,
            height: h,
            max_frame_bytes: (w as u32) * (h as u32) * 3 / 2,
            intervals_100ns: fps.iter().map(|&f| 10_000_000 / f).collect(),
        }
    }

    #[test]
    fn daemon_config_parses_auto_and_explicit_values() {
        let cfg = DaemonConfig::parse(
            "
            # comment
            FORMAT=mjpg
            SIZE=3840x2160
            FPS=120
            V4L2_OUT=/dev/video12
            URB_COUNT=24
            URB_SIZE_KB=512
            ",
        )
        .unwrap();
        assert_eq!(cfg.format, Some(CaptureFormat::Mjpg));
        assert_eq!(cfg.size, Some((3840, 2160)));
        assert_eq!(cfg.fps, Some(120));
        assert_eq!(cfg.v4l2_out.as_deref(), Some("/dev/video12"));
        assert_eq!(cfg.urb_count, 24);
        assert_eq!(cfg.urb_size, 512 * 1024);

        let default_parsed = DaemonConfig::parse(&default_capture_conf_contents()).unwrap();
        assert_eq!(default_parsed, DaemonConfig::default());
    }

    #[test]
    fn implicit_config_prefers_native_and_does_not_skip_an_invalid_config() {
        let root = std::env::temp_dir().join(format!("opencapture-config-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let native = root.join("capture.conf");
        let legacy = root.join("legacy.conf");
        assert_eq!(implicit_config_path(&native, &legacy).unwrap(), None);

        fs::write(&legacy, "FPS=120\n").unwrap();
        assert_eq!(
            implicit_config_path(&native, &legacy).unwrap(),
            Some(legacy.as_path())
        );
        assert!(
            load_config_with_overrides(Some(&native), &DaemonConfig::default())
                .unwrap_err()
                .to_string()
                .contains("Failed to read config")
        );
        fs::write(&native, "FPS=30\n").unwrap();
        let path = implicit_config_path(&native, &legacy).unwrap().unwrap();
        assert_eq!(path, native.as_path());
        assert_eq!(read_config(path).unwrap().fps, Some(30));

        fs::write(&native, "FPS=broken\n").unwrap();
        let path = implicit_config_path(&native, &legacy).unwrap().unwrap();
        assert!(
            read_config(path)
                .unwrap_err()
                .to_string()
                .contains("Invalid config")
        );
        let explicit = load_config_with_overrides(Some(&legacy), &DaemonConfig::default()).unwrap();
        assert_eq!(explicit.fps, Some(120));

        fs::remove_file(&native).unwrap();
        fs::remove_file(&legacy).unwrap();
        fs::remove_dir(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn implicit_config_keeps_a_dangling_native_link_as_an_error() {
        let root =
            std::env::temp_dir().join(format!("opencapture-config-link-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let native = root.join("capture.conf");
        let legacy = root.join("legacy.conf");
        std::os::unix::fs::symlink(root.join("absent.conf"), &native).unwrap();
        fs::write(&legacy, "FPS=120\n").unwrap();

        let path = implicit_config_path(&native, &legacy).unwrap().unwrap();
        assert_eq!(path, native.as_path());
        assert!(
            read_config(path)
                .unwrap_err()
                .to_string()
                .contains("Failed to read config")
        );

        fs::remove_file(&native).unwrap();
        fs::remove_file(&legacy).unwrap();
        fs::remove_dir(root).unwrap();
    }

    #[test]
    fn choose_best_mode_adapts_to_bare_metal_vm_and_5g() {
        let modes = vec![
            mode(CaptureFormat::Nv12, 3840, 2160, &[60, 30]),
            mode(CaptureFormat::Nv12, 2560, 1440, &[60, 30]),
            mode(CaptureFormat::Nv12, 1920, 1080, &[120, 60]),
            mode(CaptureFormat::Mjpg, 3840, 2160, &[120, 60]),
        ];

        assert_eq!(
            choose_best_mode(&modes, None, None, None, Some(10000), false).unwrap(),
            (CaptureFormat::Nv12, 3840, 2160, 60)
        );
        assert_eq!(
            choose_best_mode(&modes, None, None, None, Some(10000), true).unwrap(),
            (CaptureFormat::Nv12, 2560, 1440, 60)
        );
        assert_eq!(
            choose_best_mode(&modes, None, None, None, Some(5000), false).unwrap(),
            (CaptureFormat::Nv12, 1920, 1080, 60)
        );
        assert_eq!(
            choose_best_mode(&modes, Some(CaptureFormat::Mjpg), None, Some(120), Some(10000), true)
                .unwrap(),
            (CaptureFormat::Mjpg, 3840, 2160, 120)
        );
    }

    #[test]
    fn match_source_follows_the_hdmi_signal() {
        use crate::signal::Eotf;
        let modes = [
            mode(CaptureFormat::Yu12, 3840, 2160, &[60, 30]),
            mode(CaptureFormat::Yu12, 1920, 1080, &[120, 60]),
            mode(CaptureFormat::P010, 3840, 2160, &[30]),
            mode(CaptureFormat::P010, 1920, 1080, &[120, 60]),
        ];
        let signal = |width, height, refresh_centihertz, hdr| HdmiSignal {
            locked: true,
            width,
            height,
            refresh_centihertz,
            hdr,
            ..Default::default()
        };
        let pick = |signal: &HdmiSignal| choose_source_mode(&modes, signal, Some(10000), false, false);
        assert_eq!(pick(&signal(3840, 2160, 5994, Some(Eotf::Pq))), Some((CaptureFormat::P010, 3840, 2160, 30)));
        assert_eq!(pick(&signal(3840, 2160, 5994, Some(Eotf::Sdr))), Some((CaptureFormat::Yu12, 3840, 2160, 60)));
        assert_eq!(pick(&signal(1920, 1080, 11988, None)), Some((CaptureFormat::Yu12, 1920, 1080, 120)));
        assert_eq!(pick(&signal(1920, 1080, 6000, Some(Eotf::Pq))), Some((CaptureFormat::P010, 1920, 1080, 60)));
        assert_eq!(pick(&HdmiSignal::default()), None);
        let hdr = signal(3840, 2160, 5994, Some(Eotf::Pq));
        assert_eq!(
            choose_source_mode(&modes, &hdr, Some(10000), false, true),
            Some((CaptureFormat::Yu12, 3840, 2160, 60))
        );
    }

    #[test]
    fn hdr_capture_requires_opt_in_and_respects_the_usb_link() {
        let modes = [
            mode(CaptureFormat::P010, 3840, 2160, &[30]),
            mode(CaptureFormat::P010, 2560, 1440, &[60, 30]),
            mode(CaptureFormat::P010, 1920, 1080, &[120, 60]),
        ];
        let p010 = Some(CaptureFormat::P010);
        assert!(choose_best_mode(&modes, None, None, None, Some(10000), false).is_err());
        assert_eq!(
            choose_best_mode(&modes, p010, None, None, Some(10000), false).unwrap(),
            (CaptureFormat::P010, 3840, 2160, 30)
        );
        assert_eq!(
            choose_best_mode(&modes, p010, None, None, Some(10000), true).unwrap(),
            (CaptureFormat::P010, 2560, 1440, 60)
        );
        assert_eq!(
            choose_best_mode(&modes, p010, None, None, Some(5000), false).unwrap(),
            (CaptureFormat::P010, 2560, 1440, 30)
        );
        assert!(
            choose_best_mode(&modes, p010, Some((3840, 2160)), Some(30), Some(5000), false)
                .is_err()
        );
        assert!(
            choose_best_mode(&modes, p010, Some((3840, 2160)), Some(60), Some(10000), false)
                .is_err()
        );
    }

    #[test]
    fn saved_sdr_preset_uses_an_advertised_fallback_until_the_link_recovers() {
        use CaptureFormat::{Mjpg, Yu12};
        let config = DaemonConfig::parse("FORMAT=yu12\nSIZE=3840x2160\nFPS=60").unwrap();
        let mut modes = [
            mode(Yu12, 3840, 2160, &[60, 30]),
            mode(Mjpg, 3840, 2160, &[60]),
            mode(Yu12, 1920, 1080, &[60]),
        ];
        modes[1].intervals_100ns = vec![166_833]; // 59.94 fps
        let requested = ((Yu12, 3840, 2160, 60), None);
        for rate in [Some(10000), None] {
            assert_eq!(
                choose_bridge_mode(&modes, &config, rate, false, true).unwrap(),
                requested
            );
        }
        assert_eq!(
            choose_bridge_mode(&modes, &config, Some(5000), false, true).unwrap(),
            ((Yu12, 3840, 2160, 30), Some(5000))
        );
        assert_eq!(
            choose_bridge_mode(&modes[1..], &config, Some(5000), false, true).unwrap(),
            ((Mjpg, 3840, 2160, 60), Some(5000))
        );
        assert_eq!(
            choose_bridge_mode(&modes[2..], &config, Some(5000), false, true).unwrap(),
            ((Yu12, 1920, 1080, 60), Some(5000))
        );
        assert_eq!(
            choose_bridge_mode(&modes, &config, Some(5000), false, false).unwrap(),
            requested
        );
        assert_eq!(
            choose_bridge_mode(&modes, &config, Some(10000), false, true).unwrap(),
            requested
        );
        let unsupported = [mode(Yu12, 3840, 2160, &[60])];
        assert!(
            choose_bridge_mode(&unsupported, &config, Some(5000), false, true)
                .unwrap_err()
                .to_string()
                .contains("No compatible fallback")
        );
    }

    #[test]
    fn saved_hdr_presets_fall_back_to_p010_and_resume_the_requested_mode() {
        use CaptureFormat::{Mjpg, P010};
        let modes = [
            mode(P010, 3840, 2160, &[30]),
            mode(P010, 2560, 1440, &[60, 30]),
            mode(P010, 1920, 1080, &[120, 60]),
            mode(Mjpg, 3840, 2160, &[60]),
        ];
        for (requested, fallback) in [
            ((3840, 2160, 30), (P010, 2560, 1440, 30)),
            ((2560, 1440, 60), (P010, 2560, 1440, 30)),
            ((1920, 1080, 120), (P010, 1920, 1080, 60)),
        ] {
            let (width, height, fps) = requested;
            let config = DaemonConfig {
                format: Some(P010),
                size: Some((width, height)),
                fps: Some(fps),
                ..DaemonConfig::default()
            };
            assert_eq!(
                choose_bridge_mode(&modes, &config, Some(5000), true, true).unwrap(),
                (fallback, Some(5000))
            );
            assert_eq!(
                choose_bridge_mode(&modes, &config, Some(10000), true, true).unwrap(),
                ((P010, width, height, fps), None)
            );
            assert!(choose_bridge_mode(&modes[..1], &config, Some(5000), true, true).is_err());
            assert!(choose_bridge_mode(&modes[3..], &config, Some(5000), true, true).is_err());
            assert!(choose_bridge_mode(&modes, &config, Some(5000), true, false).is_err());
            assert!(choose_bridge_mode(&modes, &config, None, true, true).is_err());
            assert!(choose_bridge_mode(&modes, &config, Some(480), true, true).is_err());
        }
    }

    #[test]
    fn bridge_prefers_obs_compatible_planar_yuv_at_the_same_resolution() {
        let modes = [
            mode(CaptureFormat::Nv12, 2560, 1440, &[60]),
            mode(CaptureFormat::Yu12, 2560, 1440, &[60]),
        ];
        assert_eq!(
            choose_best_mode(&modes, None, None, None, Some(10000), true).unwrap(),
            (CaptureFormat::Yu12, 2560, 1440, 60)
        );
        assert_eq!(
            choose_best_mode(&modes, Some(CaptureFormat::Nv12), None, None, Some(10000), true)
                .unwrap(),
            (CaptureFormat::Nv12, 2560, 1440, 60)
        );
    }

    #[test]
    fn find_loopback_device_ignores_usb_and_matches_virtual_label() {
        let root = std::env::temp_dir().join(format!("elgato-loopback-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);

        let sys_v4l = root.join("sys/class/video4linux");
        let usb_dev = root.join("sys/bus/usb/devices/3-1");
        let virt_dev = root.join("sys/devices/virtual/video4linux/video10");
        let dev_dir = root.join("dev");

        fs::create_dir_all(sys_v4l.join("video0")).unwrap();
        fs::create_dir_all(sys_v4l.join("video10")).unwrap();
        fs::create_dir_all(&usb_dev).unwrap();
        fs::create_dir_all(&virt_dev).unwrap();
        fs::create_dir_all(&dev_dir).unwrap();

        fs::write(sys_v4l.join("video0/name"), "Elgato 4K X: Elgato 4K X\n").unwrap();
        fs::write(sys_v4l.join("video10/name"), format!("{BRIDGE_CARD_LABEL}\n")).unwrap();
        fs::write(dev_dir.join("video0"), "").unwrap();
        fs::write(dev_dir.join("video10"), "").unwrap();

        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(&usb_dev, sys_v4l.join("video0/device")).unwrap();
            std::os::unix::fs::symlink(&virt_dev, sys_v4l.join("video10/device")).unwrap();
            assert_eq!(
                find_loopback_device(&root.join("sys"), &dev_dir).as_deref(),
                Some(dev_dir.join("video10").to_string_lossy().as_ref())
            );
        }

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn legacy_hdr_route_follows_the_labeled_obs_loopback() {
        let root = std::env::temp_dir().join(format!("opencapture-hdr-route-{}", std::process::id()));
        let sys_root = root.join("sys");
        let sys_v4l = sys_root.join("class/video4linux");
        let dev_root = root.join("dev");
        // The conventional video10 may belong to a different virtual device.
        fs::create_dir_all(sys_v4l.join("video10")).unwrap();
        fs::create_dir_all(sys_v4l.join("video13")).unwrap();
        fs::create_dir_all(&dev_root).unwrap();
        fs::write(sys_v4l.join("video10/name"), "Custom output\n").unwrap();
        fs::write(sys_v4l.join("video13/name"), BRIDGE_CARD_LABEL).unwrap();
        let bridge = dev_root.join("video13");
        let custom = dev_root.join("video10");
        fs::write(&bridge, "").unwrap();
        fs::write(&custom, "").unwrap();

        assert!(uses_packaged_obs_output(&sys_root, &dev_root, None));
        let cfg = DaemonConfig::parse(&format!("V4L2_OUT={}\n", bridge.display())).unwrap();
        assert!(uses_packaged_obs_output(&sys_root, &dev_root, cfg.v4l2_out.as_deref()));
        assert!(!uses_packaged_obs_output(&sys_root, &dev_root, custom.to_str()));
        #[cfg(unix)]
        {
            let alias = dev_root.join("obs-output");
            std::os::unix::fs::symlink(&bridge, &alias).unwrap();
            assert!(uses_packaged_obs_output(&sys_root, &dev_root, alias.to_str()));
            fs::remove_file(&bridge).unwrap();
            assert!(!uses_packaged_obs_output(&sys_root, &dev_root, alias.to_str()));
        }

        fs::remove_dir_all(root).unwrap();
    }
}
