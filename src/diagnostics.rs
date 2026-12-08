//! Read-only Linux capture diagnostics. Never opens or claims a USB interface.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet},
    fmt::Write,
    fs, io,
    path::Path,
    process::Command,
};

use crate::capture::{UvcVideoMode, parse_vs_descriptors};
use crate::protocol::{PIDS_4KX, VENDOR_ID};

fn attribute(path: &Path, name: &str) -> Option<String> {
    fs::read_to_string(path.join(name))
        .ok()
        .map(|s| s.trim().to_owned())
}

fn link_advice(speed: Option<&str>) -> &'static str {
    match speed.and_then(|s| s.parse::<u32>().ok()) {
        Some(10000..) => {
            "10Gbps link established. Choose a format/frame rate advertised by V4L2; this does not verify capture throughput."
        }
        Some(5000..=9999) => {
            "Link is limited to 5Gbps. For full bandwidth use a 10Gbps USB port and cable, preferably without a hub. If the card is in 5g mode, close capture apps and run --usb-speed 10g."
        }
        Some(1..=4999) => {
            "USB link is below SuperSpeed. Check the cable, port and hubs before selecting high-bandwidth capture modes."
        }
        _ => "Negotiated speed is unknown; do not infer throughput from the product ID.",
    }
}

/// Print negotiated USB speeds and the V4L2 formats exposed for each 4K X.
/// Requires Linux sysfs; installing v4l-utils enables format enumeration.
pub fn diagnose_capture() -> io::Result<()> {
    if !cfg!(target_os = "linux") {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "--diagnose must run on the Linux capture host",
        ));
    }
    if let Ok(kernel) = fs::read_to_string("/proc/sys/kernel/osrelease") {
        println!("Kernel: {}", kernel.trim());
    }
    let report = inspect_sysfs(Path::new("/sys"))?;
    print!("{}", report.text);
    for node in report.video_nodes {
        println!("\nAdvertised formats for {node}:");
        match Command::new("v4l2-ctl")
            .args(["--device", &node, "--list-formats-ext"])
            .output()
        {
            Ok(output) => {
                print!("{}", String::from_utf8_lossy(&output.stdout));
                if !output.status.success() {
                    eprintln!(
                        "v4l2-ctl failed for {node}: {}",
                        String::from_utf8_lossy(&output.stderr)
                    );
                }
            }
            Err(error) => eprintln!(
                "Cannot enumerate {node}: {error}. Install v4l-utils and run v4l2-ctl --device {node} --list-formats-ext."
            ),
        }
    }
    Ok(())
}

/// Print the capture modes advertised by connected 4K X cards in cached Linux USB descriptors.
pub fn report_capture_modes() -> io::Result<()> {
    if !cfg!(target_os = "linux") {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "--capture-modes must run on the Linux capture host",
        ));
    }
    print!("{}", capture_modes_report(Path::new("/sys"))?);
    Ok(())
}

fn capture_modes_report(sys_root: &Path) -> io::Result<String> {
    let mut devices: Vec<_> =
        fs::read_dir(sys_root.join("bus/usb/devices"))?.collect::<Result<_, _>>()?;
    devices.sort_by_key(|entry| entry.file_name());

    let mut report = String::new();
    for entry in devices {
        let path = entry.path();
        let Some(pid) = read_4kx_pid(&path) else {
            continue;
        };
        if !report.is_empty() {
            report.push('\n');
        }
        writeln!(
            report,
            "4K X at {} ({VENDOR_ID:04x}:{pid:04x})",
            entry.file_name().to_string_lossy()
        )
        .unwrap();
        let speed = attribute(&path, "speed")
            .and_then(|value| value.parse::<u32>().ok())
            .filter(|&value| value > 0)
            .map_or_else(|| "Unknown".to_owned(), |value| format!("{value} Mbps"));
        writeln!(report, "Negotiated USB speed: {speed}").unwrap();

        let descriptors = match fs::read(path.join("descriptors")) {
            Ok(data) => data,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::PermissionDenied
                ) =>
            {
                Vec::new()
            }
            Err(error) => return Err(error),
        };
        if descriptors.is_empty() {
            writeln!(report, "Cached USB descriptors unavailable.").unwrap();
            continue;
        }
        let configuration = attribute(&path, "bConfigurationValue")
            .and_then(|value| value.parse::<u8>().ok())
            .filter(|&value| value != 0);
        let mut modes = BTreeMap::<_, BTreeSet<_>>::new();
        for mode in cached_usb_video_modes(&descriptors, configuration) {
            if mode.width == 0 || mode.height == 0 {
                continue;
            }
            modes
                .entry((
                    mode.format.to_string(),
                    Reverse(mode.width),
                    Reverse(mode.height),
                ))
                .or_default()
                .extend(mode.intervals_100ns.into_iter().filter(|&value| value > 0));
        }
        if modes.is_empty() {
            writeln!(report, "No recognized capture formats in cached USB descriptors.").unwrap();
            continue;
        }
        writeln!(report, "\nAdvertised USB capture modes").unwrap();
        for ((format, Reverse(width), Reverse(height)), intervals) in modes {
            let rates = if intervals.is_empty() {
                "No discrete frame rates advertised".to_owned()
            } else {
                let mut rates: Vec<_> = intervals.into_iter().map(frame_rate_label).collect();
                rates.dedup();
                format!("{} fps", rates.join(", "))
            };
            writeln!(report, "{format:<4}  {width}x{height}  {rates}").unwrap();
        }
    }
    if report.is_empty() {
        report.push_str("No 4K X detected.\n");
    }
    Ok(report)
}

fn read_4kx_pid(path: &Path) -> Option<u16> {
    let vendor = u16::from_str_radix(&attribute(path, "idVendor")?, 16).ok()?;
    if vendor != VENDOR_ID {
        return None;
    }
    let pid = u16::from_str_radix(&attribute(path, "idProduct")?, 16).ok()?;
    PIDS_4KX
        .iter()
        .any(|&(known, _)| known == pid)
        .then_some(pid)
}

fn cached_usb_video_modes(descriptors: &[u8], configuration: Option<u8>) -> Vec<UvcVideoMode> {
    const CONFIGURATION: u8 = 0x02;
    const INTERFACE: u8 = 0x04;
    const INTERFACE_ASSOCIATION: u8 = 0x0b;
    const VIDEO_CLASS: u8 = 0x0e;
    const VIDEO_STREAMING: u8 = 0x02;

    let mut modes = Vec::new();
    let mut streaming_start = None;
    let mut selected_configuration = configuration.is_none();
    let mut offset = 0;
    while let Some(header) = descriptors.get(offset..offset + 2) {
        let length = usize::from(header[0]);
        if length < 2 {
            break;
        }
        let Some(descriptor) = descriptors.get(offset..offset + length) else {
            break;
        };
        let descriptor_type = header[1];
        if matches!(
            descriptor_type,
            CONFIGURATION | INTERFACE | INTERFACE_ASSOCIATION
        ) {
            if let Some(start) = streaming_start.take() {
                modes.extend(parse_vs_descriptors(&descriptors[start..offset]));
            }
        }
        match descriptor_type {
            CONFIGURATION => {
                selected_configuration =
                    configuration.is_none_or(|value| descriptor.get(5) == Some(&value));
            }
            // UVC defines format and frame descriptors in alternate setting zero.
            INTERFACE
                if selected_configuration
                    && descriptor.len() >= 9
                    && descriptor[3] == 0
                    && descriptor[5] == VIDEO_CLASS
                    && descriptor[6] == VIDEO_STREAMING =>
            {
                streaming_start = Some(offset + length);
            }
            _ => {}
        }
        offset += length;
    }
    if let Some(start) = streaming_start {
        modes.extend(parse_vs_descriptors(&descriptors[start..offset]));
    }
    modes
}

fn frame_rate_label(interval: u32) -> String {
    let fps = 10_000_000.0 / f64::from(interval);
    let precision = if fps < 0.01 { 4 } else { 2 };
    format!("{fps:.precision$}")
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_owned()
}

struct Report {
    text: String,
    video_nodes: Vec<String>,
}

pub(crate) fn detect_hypervisor(sys_root: &Path) -> Option<String> {
    let vendor = attribute(&sys_root.join("class/dmi/id"), "sys_vendor")?;
    if vendor.contains("VMware") || vendor.contains("QEMU") || vendor.contains("VirtualBox") {
        Some(vendor)
    } else {
        None
    }
}

pub(crate) fn read_4kx_link_speed_mbps(sys_root: &Path, bus: u8, address: u8, pid: u16) -> Option<u32> {
    let devices = fs::read_dir(sys_root.join("bus/usb/devices")).ok()?;
    for entry in devices.flatten() {
        let path = entry.path();
        if read_4kx_pid(&path) != Some(pid)
            || attribute(&path, "busnum").and_then(|value| value.parse().ok()) != Some(bus)
            || attribute(&path, "devnum").and_then(|value| value.parse().ok()) != Some(address)
        {
            continue;
        }
        return attribute(&path, "speed")
            .and_then(|value| value.parse().ok())
            .filter(|&speed| speed > 0);
    }
    None
}

fn inspect_sysfs(root: &Path) -> io::Result<Report> {
    let mut report = Report {
        text: String::new(),
        video_nodes: Vec::new(),
    };
    let mut found = false;
    let mut devices: Vec<_> =
        fs::read_dir(root.join("bus/usb/devices"))?.collect::<Result<_, _>>()?;
    devices.sort_by_key(|entry| entry.file_name());
    for entry in devices {
        let path = entry.path();
        if attribute(&path, "idVendor").as_deref() != Some("0fd9") {
            continue;
        }
        let pid = attribute(&path, "idProduct").unwrap_or_default();
        let mode = match pid.as_str() {
            "009b" => "10g",
            "009c" => "5g",
            "009d" => "USB 2.0",
            _ => continue,
        };
        found = true;
        let speed = attribute(&path, "speed");
        writeln!(
            report.text,
            "\n4K X at {} (0fd9:{pid}, PID mode: {mode})",
            entry.file_name().to_string_lossy()
        )
        .unwrap();
        writeln!(
            report.text,
            "Negotiated USB speed: {} Mbps\n{}",
            speed.as_deref().unwrap_or("unknown"),
            link_advice(speed.as_deref())
        )
        .unwrap();
        let usb_path = fs::canonicalize(&path)?;
        let start_count = report.video_nodes.len();
        if let Ok(nodes) = fs::read_dir(root.join("class/video4linux")) {
            for node in nodes {
                let node = node?;
                // Component-aware ancestry avoids matching another card (e.g. 1-10 vs 1-1).
                if fs::canonicalize(node.path().join("device"))
                    .is_ok_and(|p| p.starts_with(&usb_path))
                {
                    let name = node.file_name().to_string_lossy().into_owned();
                    if name
                        .strip_prefix("video")
                        .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
                    {
                        writeln!(report.text, "Video node: /dev/{name}").unwrap();
                        report.video_nodes.push(format!("/dev/{name}"));
                    }
                }
            }
        }
        if report.video_nodes.len() == start_count {
            writeln!(report.text, "No V4L2 nodes found. Check uvcvideo binding and kernel USB logs (journalctl -k -b).").unwrap();
        }
    }
    if !found {
        writeln!(report.text, "No enumerated 4K X found. Check power/cable and journalctl -k -b for USB enumeration failures.").unwrap();
    }
    if let Some(nodrop) = attribute(&root.join("module/uvcvideo/parameters"), "nodrop") {
        if nodrop == "1" {
            writeln!(
                report.text,
                "\nWarning: uvcvideo nodrop=1 is active. Incomplete/error-flagged startup frames are forwarded to OBS/V4L2 and can break MJPEG decoding. Test with: echo 0 | sudo tee /sys/module/uvcvideo/parameters/nodrop"
            )
            .unwrap();
        } else {
            writeln!(report.text, "\nuvcvideo nodrop={nodrop}").unwrap();
        }
    }
    if let Some(vendor) = detect_hypervisor(root) {
        writeln!(
            report.text,
            "Hypervisor detected ({vendor}): USB passthrough proxies limit bulk throughput (e.g. VMware ~530 MiB/s < 712 MiB/s needed for 4K60 NV12) and may reorder concurrent URBs."
        )
        .unwrap();
    }
    writeln!(
        report.text,
        "\nNote: Linux uvcvideo allocates 5x16 KiB bulk URBs (80 KiB in flight) for 0fd9:009b, which bottlenecks high-bandwidth uncompressed modes. Use `sudo opencapture-bridge --capture --format nv12 --size 3840x2160 --fps 60` to benchmark or `--v4l2-out /dev/video10` with v4l2loopback.\nFor 10g enumeration hangs, use a kernel containing upstream commit 2740ac33c87b (USB_QUIRK_NO_BOS for 0fd9:009b). The boot flag usbcore.quirks=0fd9:009b:o is NOT this fix.\nSee docs/CAPTURE.md for format selection and capture verification."
    )
    .unwrap();
    report.video_nodes.sort();
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn interface(number: u8, alternate: u8, class: u8, subclass: u8) -> [u8; 9] {
        [9, 0x04, number, alternate, 0, class, subclass, 0, 0]
    }

    fn mjpeg_descriptors(width: u16, height: u16, intervals: &[u32]) -> Vec<u8> {
        let mut frame = vec![0; 26];
        frame[1..4].copy_from_slice(&[0x24, 0x07, 1]);
        frame[5..7].copy_from_slice(&width.to_le_bytes());
        frame[7..9].copy_from_slice(&height.to_le_bytes());
        frame[25] = intervals.len() as u8;
        if intervals.is_empty() {
            for value in [166_666u32, 333_333, 1] {
                frame.extend_from_slice(&value.to_le_bytes());
            }
        } else {
            for &value in intervals {
                frame.extend_from_slice(&value.to_le_bytes());
            }
        }
        frame[0] = frame.len() as u8;
        let mut descriptors = vec![11, 0x24, 0x06, 1, 1, 0, 0, 0, 0, 0, 0];
        descriptors.extend(frame);
        descriptors
    }

    fn configuration(value: u8, interfaces: Vec<u8>) -> Vec<u8> {
        let length = (9 + interfaces.len()) as u16;
        let [lo, hi] = length.to_le_bytes();
        let mut descriptors = vec![9, 0x02, lo, hi, 3, value, 0, 0x80, 50];
        descriptors.extend(interfaces);
        descriptors
    }

    #[test]
    fn capture_modes_report_uses_scoped_usb_descriptors_and_advertised_rates() {
        let root = std::env::temp_dir().join(format!("opencapture-modes-{}", std::process::id()));
        let devices = root.join("bus/usb/devices");
        let other_card = devices.join("1-1");
        fs::create_dir_all(&other_card).unwrap();
        fs::write(other_card.join("idVendor"), "0fd9\n").unwrap();
        fs::write(other_card.join("idProduct"), "00af\n").unwrap();
        assert_eq!(capture_modes_report(&root).unwrap(), "No 4K X detected.\n");

        let card = devices.join("2-1");
        fs::create_dir_all(&card).unwrap();
        fs::write(card.join("idVendor"), "0fd9\n").unwrap();
        fs::write(card.join("idProduct"), "009b\n").unwrap();
        fs::write(card.join("speed"), "5000\n").unwrap();
        fs::write(card.join("bConfigurationValue"), "1\n").unwrap();
        let report = capture_modes_report(&root).unwrap();
        assert!(report.contains("4K X at 2-1 (0fd9:009b)"));
        assert!(report.contains("Negotiated USB speed: 5000 Mbps"));
        assert!(report.contains("Cached USB descriptors unavailable."));

        let mut descriptors = vec![0; 18];
        descriptors[0..2].copy_from_slice(&[18, 0x01]);
        let mut active = Vec::new();
        active.extend(interface(0, 0, 0x01, 0x02));
        active.extend(mjpeg_descriptors(640, 480, &[166_666]));
        active.extend(interface(1, 0, 0x0e, 0x02));
        active.extend(mjpeg_descriptors(1920, 1080, &[83_333, 166_666, 0, 83_333]));
        active.extend(interface(1, 1, 0x0e, 0x02));
        active.extend(mjpeg_descriptors(2560, 1440, &[83_333]));
        active.extend(interface(2, 0, 0x0e, 0x02));
        let orphan = mjpeg_descriptors(800, 600, &[166_666]);
        active.extend_from_slice(&orphan[11..]); // Frame without a format in this interface.
        active.extend(mjpeg_descriptors(1280, 720, &[]));
        descriptors.extend(configuration(1, active));
        let mut inactive = Vec::from(interface(0, 0, 0x0e, 0x02));
        inactive.extend(mjpeg_descriptors(3840, 2160, &[83_333]));
        descriptors.extend(configuration(2, inactive));
        descriptors.extend([1, 0x24]); // Bad trailing descriptor.
        fs::write(card.join("descriptors"), descriptors).unwrap();

        let report = capture_modes_report(&root).unwrap();
        assert!(report.contains("Advertised USB capture modes"));
        assert!(report.contains("MJPG  1920x1080  120, 60 fps"));
        assert!(report.contains("MJPG  1280x720  No discrete frame rates advertised"));
        for excluded in ["640x480", "2560x1440", "800x600", "3840x2160", "inf", "00af"] {
            assert!(!report.contains(excluded), "{report}");
        }
        assert_eq!(frame_rate_label(u32::MAX), "0.0023");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn link_advice_uses_negotiated_speed_and_handles_unknown() {
        assert!(link_advice(Some("10000")).contains("10Gbps link established"));
        assert!(link_advice(Some("5000")).contains("limited to 5Gbps"));
        assert!(link_advice(Some("480")).contains("below SuperSpeed"));
        for value in [None, Some("garbage"), Some("0")] {
            assert!(link_advice(value).contains("unknown"));
        }
    }

    #[test]
    fn link_speed_belongs_to_the_selected_bus_address_and_product() {
        let root =
            std::env::temp_dir().join(format!("opencapture-selected-link-{}", std::process::id()));
        for (port, bus, address, pid, speed) in [
            ("1-2", "1", "11", "009b", "5000"),
            ("2-1", "2", "11", "009b", "10000"),
            ("2-2", "2", "22", "009c", "480"),
        ] {
            let device = root.join("bus/usb/devices").join(port);
            fs::create_dir_all(&device).unwrap();
            for (file, value) in [
                ("idVendor", "0fd9"),
                ("idProduct", pid),
                ("busnum", bus),
                ("devnum", address),
                ("speed", speed),
            ] {
                fs::write(device.join(file), value).unwrap();
            }
        }
        assert_eq!(read_4kx_link_speed_mbps(&root, 1, 11, 0x009b), Some(5000));
        assert_eq!(read_4kx_link_speed_mbps(&root, 2, 11, 0x009b), Some(10000));
        assert_eq!(read_4kx_link_speed_mbps(&root, 2, 22, 0x009c), Some(480));
        assert_eq!(read_4kx_link_speed_mbps(&root, 2, 22, 0x009b), None);
        assert_eq!(read_4kx_link_speed_mbps(&root, 2, 99, 0x009b), None);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn sysfs_reports_actual_speed_even_for_10g_pid() {
        let root = std::env::temp_dir().join(format!("elgato-diagnostics-{}", std::process::id()));
        let device = root.join("bus/usb/devices/1-1");
        fs::create_dir_all(&device).unwrap();
        fs::write(device.join("idVendor"), "0fd9\n").unwrap();
        fs::write(device.join("idProduct"), "009b\n").unwrap();
        fs::write(device.join("speed"), "5000\n").unwrap();
        let report = inspect_sysfs(&root).unwrap();
        assert!(report.text.contains("PID mode: 10g"));
        assert!(report.text.contains("limited to 5Gbps"));
        assert!(report.text.contains("No V4L2 nodes"));
        #[cfg(unix)]
        {
            let video0 = root.join("class/video4linux/video0");
            let video1 = root.join("class/video4linux/video1");
            let other_device = root.join("bus/usb/devices/1-10");
            fs::create_dir_all(&video0).unwrap();
            fs::create_dir_all(&video1).unwrap();
            fs::create_dir_all(device.join("1-1:1.0")).unwrap();
            fs::create_dir_all(&other_device).unwrap();
            std::os::unix::fs::symlink(device.join("1-1:1.0"), video0.join("device")).unwrap();
            std::os::unix::fs::symlink(&other_device, video1.join("device")).unwrap();
            assert_eq!(
                inspect_sysfs(&root).unwrap().video_nodes,
                vec!["/dev/video0"]
            );
        }
        fs::write(device.join("idProduct"), "00af\n").unwrap();
        assert!(
            inspect_sysfs(&root)
                .unwrap()
                .text
                .contains("No enumerated 4K X")
        );
        fs::create_dir_all(root.join("module/uvcvideo/parameters")).unwrap();
        fs::write(root.join("module/uvcvideo/parameters/nodrop"), "1\n").unwrap();
        fs::create_dir_all(root.join("class/dmi/id")).unwrap();
        fs::write(root.join("class/dmi/id/sys_vendor"), "VMware, Inc.\n").unwrap();
        let diag = inspect_sysfs(&root).unwrap().text;
        assert!(diag.contains("nodrop=1 is active"));
        assert!(diag.contains("Hypervisor detected (VMware, Inc.)"));
        fs::remove_dir_all(root).unwrap();
    }
}
