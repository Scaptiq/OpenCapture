//! HDMI input signal detection for the 4K X.
//!
//! Elgato's own software polls four read-only AT commands about once per
//! second to learn what the HDMI source is sending. This module sends only
//! those reads. Never add a command here without confirming it has no side
//! effects: many neighbouring AT command IDs switch modes, write EDID data or
//! reboot the device.

use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread;
use std::time::Duration;

use rusb::Context;

use crate::device::ElgatoDevice;
use crate::error::ElgatoError;

/// `AT_HdmiRX_GetRawTimingInfo`: resolution, refresh, interlace and HDCP.
const AT_RAW_TIMING: u8 = 0x37;
/// `AT_HdmiRX_Get_VideoStable`: 1 while the receiver is locked to a signal.
const AT_VIDEO_STABLE: u8 = 0x38;
/// `AT_HdmiRX_Get_SPD`: the source product description InfoFrame.
const AT_SOURCE_PRODUCT: u8 = 0x4b;
/// `AT_System_Get_HDRmetadata_cmd`: the Dynamic Range and Mastering InfoFrame.
const AT_HDR_METADATA: u8 = 0x65;

/// The only commands this module may send.
pub(crate) const SIGNAL_READ_COMMANDS: [u8; 4] =
    [AT_RAW_TIMING, AT_VIDEO_STABLE, AT_SOURCE_PRODUCT, AT_HDR_METADATA];

/// Responses start with a 4-byte `a1 80 len 00` header.
const RESPONSE_HEADER: usize = 4;

/// Transfer function announced by the source.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Eotf {
    Sdr,
    Pq,
    Hlg,
    Other(u8),
}

impl fmt::Display for Eotf {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Sdr => write!(f, "SDR"),
            Self::Pq => write!(f, "HDR10"),
            Self::Hlg => write!(f, "HLG"),
            Self::Other(value) => write!(f, "EOTF {value}"),
        }
    }
}

/// What the HDMI source is currently sending.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct HdmiSignal {
    /// The receiver is locked to a stable signal.
    pub locked: bool,
    pub width: u16,
    pub height: u16,
    /// Vertical refresh in hundredths of a hertz, as reported by the receiver.
    pub refresh_centihertz: u16,
    pub interlaced: bool,
    pub hdcp: bool,
    /// `None` when the source sends no HDR InfoFrame.
    pub hdr: Option<Eotf>,
    /// Vendor and product from the source product description, if sent.
    pub source_name: Option<String>,
}

impl HdmiSignal {
    pub fn is_hdr(&self) -> bool {
        matches!(self.hdr, Some(Eotf::Pq | Eotf::Hlg))
    }

    /// The refresh rate rounded the way Elgato's software presents it.
    pub fn refresh_label(&self) -> String {
        let value = self.refresh_centihertz;
        const FRACTIONAL: [(u16, &str); 4] =
            [(11988, "119.88"), (5994, "59.94"), (2997, "29.97"), (2398, "23.976")];
        for (rate, label) in FRACTIONAL {
            if value.abs_diff(rate) <= 3 {
                return label.to_string();
            }
        }
        format!("{}", (u32::from(value) + 50) / 100)
    }

    /// Whole frames per second suitable for choosing a capture mode.
    pub fn whole_fps(&self) -> u32 {
        (u32::from(self.refresh_centihertz) + 50) / 100
    }

    /// One-line `key=value` record for the desktop application.
    pub fn to_record(&self) -> String {
        if !self.locked {
            return "signal=none".to_string();
        }
        let mut record = format!(
            "signal=locked width={} height={} refresh={} interlaced={} hdcp={} range={}",
            self.width,
            self.height,
            self.refresh_label(),
            u8::from(self.interlaced),
            u8::from(self.hdcp),
            self.hdr.unwrap_or(Eotf::Sdr),
        );
        if let Some(name) = &self.source_name {
            record.push_str(" source=");
            record.push_str(&name.replace(char::is_whitespace, "_"));
        }
        record
    }
}

impl fmt::Display for HdmiSignal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if !self.locked {
            return write!(f, "No HDMI signal");
        }
        write!(
            f,
            "{}x{}{}@{} Hz {}",
            self.width,
            self.height,
            if self.interlaced { "i" } else { "p" },
            self.refresh_label(),
            self.hdr.unwrap_or(Eotf::Sdr),
        )?;
        if self.hdcp {
            write!(f, " HDCP")?;
        }
        if let Some(name) = &self.source_name {
            write!(f, " from {name}")?;
        }
        Ok(())
    }
}

fn payload(response: &[u8]) -> &[u8] {
    response.get(RESPONSE_HEADER..).unwrap_or(&[])
}

fn u16_le(data: &[u8], offset: usize) -> Option<u16> {
    Some(u16::from_le_bytes([*data.get(offset)?, *data.get(offset + 1)?]))
}

pub(crate) fn decode_stable(response: &[u8]) -> bool {
    payload(response).first() == Some(&1)
}

/// Decode `AT_HdmiRX_GetRawTimingInfo` into `(width, height, refresh, interlaced, hdcp)`.
pub(crate) fn decode_timing(response: &[u8]) -> Option<(u16, u16, u16, bool, bool)> {
    let data = payload(response);
    let height = u16_le(data, 6)?;
    let width = u16_le(data, 8)?;
    let refresh = u16_le(data, 14)?;
    if width == 0 || height == 0 {
        return None;
    }
    let interlaced = data[0] & 1 == 1;
    let hdcp = matches!(data.get(29), Some(1 | 2));
    Some((width, height, refresh, interlaced, hdcp))
}

/// Decode the Dynamic Range and Mastering InfoFrame. The device returns the
/// three header bytes followed by the data bytes without the checksum, so the
/// EOTF is byte 3. Elgato reports HDR when the type nibble is 7 and the EOTF is
/// not SDR gamma.
pub(crate) fn decode_hdr(response: &[u8]) -> Option<Eotf> {
    let data = payload(response);
    if data.len() < 4 || data[0] & 0x0f != 7 {
        return None;
    }
    Some(match data[3] & 0x07 {
        0 => Eotf::Sdr,
        2 => Eotf::Pq,
        3 => Eotf::Hlg,
        other => Eotf::Other(other),
    })
}

/// Decode the source product description InfoFrame: after the three header
/// bytes come an 8-byte vendor name and a 16-byte product description.
pub(crate) fn decode_source_name(response: &[u8]) -> Option<String> {
    let data = payload(response);
    let text = |bytes: &[u8]| {
        let value: String = bytes
            .iter()
            .take_while(|&&byte| byte != 0)
            .filter(|byte| byte.is_ascii_graphic() || **byte == b' ')
            .map(|&byte| byte as char)
            .collect();
        let value = value.trim().to_string();
        (!value.is_empty()).then_some(value)
    };
    if data.first().is_none_or(|kind| kind & 0x7f != 0x03) {
        return None;
    }
    let vendor = data.get(3..11).and_then(text);
    let product = data.get(11..27).and_then(text);
    match (vendor, product) {
        (Some(vendor), Some(product)) => Some(format!("{vendor} {product}")),
        (vendor, product) => vendor.or(product),
    }
}

impl ElgatoDevice {
    /// Read what the HDMI source is sending. Read-only; safe while streaming.
    pub fn read_hdmi_signal(&self) -> Result<HdmiSignal, ElgatoError> {
        if !decode_stable(&self.read_at_command(AT_VIDEO_STABLE)?) {
            return Ok(HdmiSignal::default());
        }
        let Some((width, height, refresh_centihertz, interlaced, hdcp)) =
            decode_timing(&self.read_at_command(AT_RAW_TIMING)?)
        else {
            return Ok(HdmiSignal::default());
        };
        let hdr = decode_hdr(&self.read_at_command(AT_HDR_METADATA)?);
        let source_name = self
            .read_at_command(AT_SOURCE_PRODUCT)
            .ok()
            .and_then(|response| decode_source_name(&response));
        Ok(HdmiSignal {
            locked: true,
            width,
            height,
            refresh_centihertz,
            interlaced,
            hdcp,
            hdr,
            source_name,
        })
    }

    /// Raw responses of every signal read, for verifying the decoding.
    pub fn read_hdmi_signal_raw(&self) -> Vec<(u8, Result<Vec<u8>, ElgatoError>)> {
        SIGNAL_READ_COMMANDS
            .iter()
            .map(|&command| (command, self.read_at_command(command)))
            .collect()
    }
}

/// Polls the HDMI receiver in the background, like Elgato's software does.
pub(crate) struct SignalMonitor {
    current: Mutex<Option<HdmiSignal>>,
    /// Held while anything else sends control requests to the 4K X.
    control: Mutex<()>,
}

/// Where the bridge publishes the current signal for the desktop application.
pub(crate) const SIGNAL_RECORD_PATH: &str = "/run/opencapture/signal";
const POLL_INTERVAL: Duration = Duration::from_secs(1);
/// Consecutive failed reads before the signal is reported as unknown.
const FAILURES_BEFORE_UNKNOWN: u32 = 3;

impl SignalMonitor {
    pub(crate) fn spawn(record: PathBuf, stop_requested: fn() -> bool) -> Arc<Self> {
        let monitor = Arc::new(Self { current: Mutex::new(None), control: Mutex::new(()) });
        let worker = Arc::clone(&monitor);
        let spawned = thread::Builder::new()
            .name("hdmi-signal".into())
            .spawn(move || worker.run(&record, stop_requested));
        if let Err(err) = spawned {
            eprintln!("HDMI signal detection unavailable: {err}");
        }
        monitor
    }

    /// The last signal read twice in a row, or `None` while unknown.
    pub(crate) fn current(&self) -> Option<HdmiSignal> {
        self.current.lock().unwrap_or_else(PoisonError::into_inner).clone()
    }

    pub(crate) fn lock_control(&self) -> MutexGuard<'_, ()> {
        self.control.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn run(&self, record: &Path, stop_requested: fn() -> bool) {
        let mut candidate = None;
        let mut failures = 0;
        write_record(record, "signal=unknown");
        while !stop_requested() {
            thread::sleep(POLL_INTERVAL);
            let reading = {
                let _control = self.lock_control();
                Context::new()
                    .map_err(ElgatoError::from)
                    .and_then(|context| ElgatoDevice::open_4kx_for_polling(&context))
                    .and_then(|device| device.read_hdmi_signal())
            };
            match reading {
                Ok(signal) => {
                    failures = 0;
                    // Act only on a reading that repeats, so a mode change in progress
                    // does not cause two capture restarts.
                    if candidate.as_ref() == Some(&signal) && self.current().as_ref() != Some(&signal) {
                        eprintln!("HDMI signal: {signal}");
                        write_record(record, &signal.to_record());
                        *self.current.lock().unwrap_or_else(PoisonError::into_inner) = Some(signal.clone());
                    }
                    candidate = Some(signal);
                }
                Err(err) => {
                    failures += 1;
                    if failures == FAILURES_BEFORE_UNKNOWN {
                        eprintln!("HDMI signal detection paused: {err}");
                        write_record(record, "signal=unknown");
                        *self.current.lock().unwrap_or_else(PoisonError::into_inner) = None;
                        candidate = None;
                    }
                }
            }
        }
    }
}

fn write_record(path: &Path, record: &str) {
    let result = (|| {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let temporary = path.with_extension("tmp");
        fs::write(&temporary, format!("{record}\n"))?;
        fs::rename(&temporary, path)
    })();
    if let Err(err) = result {
        eprintln!("Could not publish the HDMI signal to {}: {err}", path.display());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn response(payload: &[u8]) -> Vec<u8> {
        let mut data = vec![0xa1, 0x80, payload.len() as u8, 0x00];
        data.extend_from_slice(payload);
        data
    }

    #[test]
    fn timing_decodes_a_captured_4k60_signal() {
        let payload = [
            0x30, 0x00, 0xca, 0x08, 0x30, 0x11, 0x70, 0x08, 0x00, 0x0f, 0x52, 0x00, 0x80, 0x01, 0x69, 0x17,
            0xac, 0x34, 0x10, 0x0a, 0x00, 0x58, 0x00, 0x01, 0x02, 0x00, 0x02, 0x09, 0x06, 0x03, 0x40, 0x1f,
            0x78, 0x25, 0x5d, 0x23, 0x89, 0x31, 0x0d, 0x05,
        ];
        assert_eq!(decode_timing(&response(&payload)), Some((3840, 2160, 5993, false, false)));
    }

    #[test]
    fn timing_reads_elgato_offsets() {
        let mut payload = [0u8; 40];
        payload[6..8].copy_from_slice(&2160u16.to_le_bytes());
        payload[8..10].copy_from_slice(&3840u16.to_le_bytes());
        payload[14..16].copy_from_slice(&5994u16.to_le_bytes());
        payload[29] = 2;
        assert_eq!(decode_timing(&response(&payload)), Some((3840, 2160, 5994, false, true)));
        assert_eq!(decode_timing(&response(&[0u8; 40])), None);
        assert_eq!(decode_timing(&response(&[0u8; 8])), None);
    }

    #[test]
    fn hdr_requires_the_infoframe() {
        assert_eq!(decode_hdr(&response(&[0u8; 30])), None);
        // Captured from a PlayStation 5 sending HDR10 without mastering metadata.
        let mut payload = [0u8; 30];
        payload[..4].copy_from_slice(&[0x87, 0x01, 0x1a, 0x02]);
        assert_eq!(decode_hdr(&response(&payload)), Some(Eotf::Pq));
        payload[3] = 3;
        assert_eq!(decode_hdr(&response(&payload)), Some(Eotf::Hlg));
        payload[3] = 0;
        assert_eq!(decode_hdr(&response(&payload)), Some(Eotf::Sdr));
    }

    #[test]
    fn stable_and_names() {
        assert!(decode_stable(&response(&[1, 0, 0, 0])));
        assert!(!decode_stable(&response(&[0, 0, 0, 0])));
        // Captured from a PlayStation 5.
        let mut payload = [0u8; 28];
        payload[..7].copy_from_slice(&[0x83, 0x01, 0x19, b'S', b'C', b'E', b'I']);
        payload[11..14].copy_from_slice(b"PS5");
        payload[27] = 0x08;
        assert_eq!(decode_source_name(&response(&payload)).as_deref(), Some("SCEI PS5"));
        assert_eq!(decode_source_name(&response(&[0u8; 28])), None);
    }

    #[test]
    fn refresh_labels_follow_elgato() {
        let signal = |refresh| HdmiSignal { locked: true, refresh_centihertz: refresh, ..Default::default() };
        assert_eq!(signal(5994).refresh_label(), "59.94");
        assert_eq!(signal(5999).refresh_label(), "60");
        assert_eq!(signal(2999).whole_fps(), 30);
        assert_eq!(signal(11988).refresh_label(), "119.88");
    }
}
