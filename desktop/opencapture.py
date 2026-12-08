#!/usr/bin/env python3
"""OpenCapture desktop client for the independent 4K X bridge."""

from pathlib import Path
import time
import uuid

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst, Gtk

Gst.init(None)

BRIDGE_LABEL = "OpenCapture Preview"
DEVICE_ACTIONS = (
    ("Restart capture bridge", ("restart",)),
    ("Capture preset · Automatic", ("capture-mode", "auto")),
    ("Capture preset · 1080p60 SDR", ("capture-mode", "1080p60")),
    ("Capture preset · 1440p60 SDR", ("capture-mode", "1440p60")),
    ("Capture preset · 4K60 SDR", ("capture-mode", "2160p60")),
    ("HDMI range · Automatic", ("hdmi-range", "auto")),
    ("HDMI range · Expand", ("hdmi-range", "expand")),
    ("HDMI range · Shrink", ("hdmi-range", "shrink")),
    ("EDID · Passthrough display", ("edid-source", "display")),
    ("EDID · Merged", ("edid-source", "merged")),
    ("EDID · Internal", ("edid-source", "internal")),
    ("HDR to SDR tone mapping · On", ("hdr-map", "on")),
    ("HDR to SDR tone mapping · Off", ("hdr-map", "off")),
    ("USB mode · 5 Gbps", ("usb-speed", "5g")),
    ("USB mode · 10 Gbps", ("usb-speed", "10g")),
)
VIDEO_PIPELINE = (
    "v4l2src name=input io-mode=mmap ! queue ! decodebin ! videoconvert"
)


def bridge_device():
    for entry in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if (entry / "name").read_text().strip() == BRIDGE_LABEL:
                candidate = Path("/dev") / entry.name
                if candidate.exists():
                    return str(candidate)
        except OSError:
            continue
    return None


def preview_can_read(device):
    if not device:
        return False
    try:
        state = Path("/sys/class/video4linux") / Path(device).name / "state"
        return state.read_text().strip() != "output"
    except OSError:
        # Older loopback modules may not expose this attribute.
        return True


def usb_card():
    for node in Path("/sys/bus/usb/devices").glob("*"):
        try:
            if ((node / "idVendor").read_text().strip() == "0fd9"
                and (node / "idProduct").read_text().strip() in {"009b", "009c", "009d"}):
                return node
        except OSError:
            continue
    return None


def hdmi_audio():
    monitor = Gst.DeviceMonitor.new()
    monitor.add_filter("Audio/Source", None)
    if not monitor.start():
        return None
    try:
        for device in monitor.get_devices():
            props = device.get_properties()
            if not props:
                continue
            for key in ("node.name", "device.name"):
                name = props.get_string(key) or ""
                if name.startswith("alsa_input.usb-Elgato_Elgato_4K_X"):
                    return name
    finally:
        monitor.stop()
    return None


class CaptureWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="OpenCapture")
        self.set_default_size(1120, 760)
        self.preview = self.recording = self.record_input = self.record_audio = None
        self.record_origin = 0
        self.device = self.audio = self.destination = None
        self.stop_pending = self.close_pending = False
        self.control_pending = False
        self.frame_count = self.last_count = 0
        self.last_sample = time.monotonic()
        self.last_video = self.last_audio = 0.0
        self.mode = ""
        self.retry_after = 0.0
        self.bridge_state = {}
        self.bridge_check_after = 0.0
        self.bridge_check_pending = False
        videos = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS)
        self.folder = Path(videos) if videos and Path(videos).is_dir() else Path.home()

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for side in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{side}")(22)
        self.set_child(root)

        toolbar = Gtk.Box(spacing=12)
        title = Gtk.Label(label="OpenCapture", xalign=0, hexpand=True)
        title.add_css_class("title")
        toolbar.append(title)
        for label, callback in (
            ("Diagnostics", self.show_diagnostics),
            ("Device settings", self.show_device_settings),
            ("Recording folder", self.choose_folder),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", callback)
            toolbar.append(button)
        root.append(toolbar)

        self.picture = Gtk.Picture(hexpand=True, vexpand=True, can_shrink=True)
        self.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.hint = Gtk.Label(label="Checking the capture bridge…", wrap=True, justify=Gtk.Justification.CENTER)
        self.hint.set_max_width_chars(46)
        preview = Gtk.Overlay(child=self.picture)
        preview.add_css_class("preview")
        preview.add_overlay(self.hint)
        root.append(preview)

        controls = Gtk.Box(spacing=16)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.status = Gtk.Label(label="Looking for the bridge", xalign=0, wrap=True)
        self.note = Gtk.Label(label=str(self.folder), xalign=0, wrap=True)
        self.note.add_css_class("secondary")
        text.append(self.status)
        text.append(self.note)
        controls.append(text)
        self.meter = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER)
        self.meter.set_size_request(112, -1)
        self.meter.set_tooltip_text("HDMI audio level")
        controls.append(self.meter)
        self.record = Gtk.Button(label="Record", sensitive=False)
        self.record.add_css_class("record")
        self.record.connect("clicked", self.toggle_record)
        controls.append(self.record)
        root.append(controls)

        css = Gtk.CssProvider()
        css.load_from_string("""
            window { background: #17191c; color: #edefef; }
            .preview { background: #0c0e10; color: #b7c1c4; border: 1px solid #30383c;
                       min-height: 260px; border-radius: 8px; }
            .title { font-weight: 750; font-size: 24px; }
            .secondary { color: #b7c1c4; }
            .record { background: #f78375; color: #221412; font-weight: 750;
                      padding: 8px 26px; }
            .record:disabled { background: #41474c; color: #e4e6e7; }
        """)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.connect("close-request", self.close_request)
        GLib.timeout_add_seconds(1, self.tick)

    def choose_folder(self, _button):
        dialog = Gtk.FileDialog(title="Choose recording folder")
        dialog.set_initial_folder(Gio.File.new_for_path(str(self.folder)))

        def selected(file_dialog, result):
            try:
                path = file_dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            if path:
                self.folder = Path(path)
                self.note.set_label(str(self.folder))

        dialog.select_folder(self, None, selected)

    def show_diagnostics(self, _button):
        dialog = Gtk.Window(title="Capture diagnostics", modal=True, transient_for=self)
        dialog.set_default_size(650, 310)
        area = Gtk.Label(xalign=0, yalign=0, wrap=True, selectable=True)
        for side in ("top", "bottom", "start", "end"):
            getattr(area, f"set_margin_{side}")(18)
        dialog.set_child(area)
        info = [
            f"Bridge service: {self.bridge_state.get('ActiveState', 'Unknown')}",
            f"Service result: {self.bridge_state.get('Result', 'Unknown')}",
            f"Preview device: {bridge_device() or 'Unavailable'}",
            f"Video mode: {self.mode or 'Waiting for frames'}",
            f"HDMI audio: {self.audio or 'Unavailable'}",
            f"Recording folder: {self.folder}",
        ]
        node = usb_card()
        if node:
            try:
                info.append(f"USB link: {(node / 'speed').read_text().strip()} Mbps")
            except OSError:
                info.append("USB link: Speed unavailable")
        else:
            info.append("USB card: Not detected")
        area.set_text("\n".join(info))
        dialog.present()

    def refresh_bridge_state(self, now):
        if self.bridge_check_pending or now < self.bridge_check_after:
            return
        self.bridge_check_after = now + 4
        try:
            process = Gio.Subprocess.new(
                ["/usr/bin/systemctl", "show", "elgato4k-capture.service",
                 "--property=LoadState,ActiveState,Result"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except GLib.Error:
            return
        self.bridge_check_pending = True

        def finished(child, outcome):
            self.bridge_check_pending = False
            try:
                _success, stdout, _stderr = child.communicate_utf8_finish(outcome)
                self.bridge_state = dict(line.split("=", 1) for line in (stdout or "").splitlines() if "=" in line)
            except GLib.Error:
                self.bridge_state = {}

        process.communicate_utf8_async(None, None, finished)

    def waiting_for_video(self, device):
        if self.control_pending:
            return "Updating capture settings", "Wait for the bridge to reconnect."
        if self.bridge_state.get("LoadState") == "not-found":
            return "Bridge service missing", "Install the OpenCapture system package."
        state = self.bridge_state.get("ActiveState")
        if state in {"failed", "inactive"} or self.bridge_state.get("Result") not in {None, "success"}:
            return "Bridge service stopped", "Open Device settings to restart the bridge."
        if not device:
            return "Preview device unavailable", "Check the kernel headers and restart Linux after installing the package."
        if not usb_card():
            return "4K X not detected", "Connect the capture card to a SuperSpeed USB port."
        return "Waiting for video", "Check that the HDMI source is on and connected to the capture card."

    def show_device_settings(self, _button):
        dialog = Gtk.Window(title="Device settings", modal=True, transient_for=self)
        dialog.set_default_size(440, -1)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(18)
        dialog.set_child(content)
        warning = Gtk.Label(
            label="Applying a change interrupts capture in OpenCapture and OBS. End any recording first.",
            xalign=0, wrap=True,
        )
        content.append(warning)
        options = Gtk.DropDown.new_from_strings([label for label, _ in DEVICE_ACTIONS])
        content.append(options)
        button = Gtk.Button(label="Apply and restart bridge", sensitive=not self.recording)
        button.add_css_class("suggested-action")
        content.append(button)
        result = Gtk.Label(xalign=0, wrap=True, selectable=True)
        content.append(result)
        if self.recording:
            result.set_label("Stop the recording to change device settings.")

        def finished(process, outcome):
            self.control_pending = False
            button.set_sensitive(True)
            options.set_sensitive(True)
            try:
                _ok, _stdout, stderr = process.communicate_utf8_finish(outcome)
                if process.get_successful():
                    result.set_label("Done. The bridge is reconnecting.")
                else:
                    result.set_label((stderr or "").strip() or "The change was cancelled or failed.")
            except GLib.Error as err:
                result.set_label(err.message)

        def apply(_button):
            if self.control_pending or self.recording:
                return
            _, args = DEVICE_ACTIONS[options.get_selected()]
            try:
                process = Gio.Subprocess.new(
                    ["/usr/bin/pkexec", "--disable-internal-agent",
                     "/usr/lib/opencapture/opencapture-control", *args],
                    Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
                )
            except GLib.Error as err:
                result.set_label(err.message)
                return
            self.control_pending = True
            button.set_sensitive(False)
            options.set_sensitive(False)
            result.set_label("Waiting for administrator approval…")
            process.communicate_utf8_async(None, None, finished)

        button.connect("clicked", apply)
        dialog.present()

    def watch(self, pipeline):
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.message, pipeline)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.dispose_pipeline(pipeline)
            raise RuntimeError("The media pipeline could not start.")

    @staticmethod
    def dispose_pipeline(pipeline):
        pipeline.set_state(Gst.State.NULL)
        pipeline.get_bus().remove_signal_watch()

    def preview_buffer(self, _pad, info):
        if info.get_buffer() is not None:
            self.frame_count += 1
        return Gst.PadProbeReturn.OK

    def forward_frame(self, sink, target):
        sample = sink.emit("pull-sample")
        if sample and target == "record_audio":
            self.last_audio = time.monotonic()
        source = getattr(self, target)
        if sample and source:
            incoming = sample.get_buffer()
            segment = sample.get_segment()
            pts = Gst.CLOCK_TIME_NONE
            if segment and incoming.pts != Gst.CLOCK_TIME_NONE:
                pts = segment.to_running_time(Gst.Format.TIME, incoming.pts)
            if pts == Gst.CLOCK_TIME_NONE:
                pts = sink.get_current_running_time()
            if pts == Gst.CLOCK_TIME_NONE or pts < self.record_origin:
                return Gst.FlowReturn.OK
            buffer = incoming.copy()
            buffer.pts = pts - self.record_origin
            buffer.dts = Gst.CLOCK_TIME_NONE
            source.emit("push-buffer", buffer)
        return Gst.FlowReturn.OK

    def start_preview(self, device):
        self.audio = hdmi_audio()
        description = (
            VIDEO_PIPELINE + " ! video/x-raw ! tee name=video"
            " video. ! queue leaky=downstream max-size-buffers=2 ! videorate drop-only=true max-rate=30"
            " ! videoscale ! video/x-raw,width=960,height=540,pixel-aspect-ratio=1/1"
            " ! gtk4paintablesink name=screen sync=false async=false"
            " video. ! queue leaky=downstream max-size-buffers=2"
            " ! appsink name=frames emit-signals=true sync=false async=false max-buffers=2 drop=true"
        )
        if self.audio:
            description += (
                " pulsesrc name=audio ! audioconvert ! audioresample"
                " ! audio/x-raw,rate=48000,channels=2 ! level interval=100000000"
                " ! appsink name=audio_frames emit-signals=true sync=false async=false max-buffers=8 drop=true"
            )
        pipeline = Gst.parse_launch(description)
        pipeline.get_by_name("input").set_property("device", device)
        if self.audio:
            pipeline.get_by_name("audio").set_property("device", self.audio)
            pipeline.get_by_name("audio_frames").connect("new-sample", self.forward_frame, "record_audio")
        screen = pipeline.get_by_name("screen")
        pipeline.get_by_name("frames").connect("new-sample", self.forward_frame, "record_input")
        pipeline.get_by_name("video").get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER, self.preview_buffer
        )
        self.watch(pipeline)
        self.picture.set_paintable(screen.get_property("paintable"))
        self.preview = pipeline
        self.device = device
        self.last_video = time.monotonic()

    def stop_preview(self):
        if self.preview:
            self.dispose_pipeline(self.preview)
            self.preview = None
        self.device = self.audio = None
        self.mode = ""
        self.picture.set_paintable(None)
        self.meter.set_value(0)

    def tick(self):
        device = bridge_device()
        readable = preview_can_read(device)
        now = time.monotonic()
        self.refresh_bridge_state(now)
        fps = (self.frame_count - self.last_count) / (now - self.last_sample)
        self.last_sample, self.last_count = now, self.frame_count
        if fps > 0:
            self.last_video = now
        if self.preview and (not readable or device != self.device or now - self.last_video > 5):
            if self.recording:
                self.stop_recording()
            self.stop_preview()
            self.retry_after = now + 2
        if not self.preview and readable and now >= self.retry_after:
            try:
                self.start_preview(device)
            except (GLib.Error, RuntimeError) as err:
                self.note.set_label(f"Preview unavailable. {err}")
                self.retry_after = now + 5
        receiving = bool(self.preview and fps > 0)
        self.hint.set_visible(not receiving)
        if receiving:
            caps = self.preview.get_by_name("input").get_static_pad("src").get_current_caps()
            if caps:
                mode = caps.get_structure(0)
                self.mode = f"{mode.get_value('width')} × {mode.get_value('height')}"
            self.status.set_label(f"{self.mode}   ·   {fps:.0f} fps received")
        else:
            status, hint = self.waiting_for_video(device)
            self.status.set_label(status)
            self.hint.set_label(hint)
        self.record.set_sensitive(
            not self.stop_pending and not self.control_pending and (receiving or self.recording is not None)
        )
        return GLib.SOURCE_CONTINUE

    def toggle_record(self, _button):
        if self.recording:
            self.stop_recording()
            return
        if not self.preview:
            return
        try:
            caps = self.preview.get_by_name("frames").get_static_pad("sink").get_current_caps()
            if not caps:
                raise RuntimeError("Wait until the preview receives video.")
            audio_frames = self.preview.get_by_name("audio_frames")
            audio_caps = None
            if audio_frames and time.monotonic() - self.last_audio < 1:
                audio_caps = audio_frames.get_static_pad("sink").get_current_caps()
            destination = self.folder / f"Capture-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.mkv"
            pipeline = Gst.parse_launch(
                "appsrc name=input is-live=true format=time max-buffers=8"
                " max-bytes=0 leaky-type=downstream ! videoconvert"
                " ! video/x-raw,format=I420 ! x264enc speed-preset=ultrafast tune=zerolatency"
                " ! h264parse ! queue ! mux.video_0"
                " matroskamux name=mux ! filesink name=file"
                + (" appsrc name=audio is-live=true format=time max-buffers=32"
                   " max-bytes=0 leaky-type=downstream ! audioconvert ! opusenc ! queue ! mux.audio_0"
                   if audio_caps else "")
            )
            source = pipeline.get_by_name("input")
            source.set_property("caps", caps)
            pipeline.get_by_name("file").set_property("location", str(destination.with_suffix(".mkv.partial")))
            audio = pipeline.get_by_name("audio")
            if audio:
                audio.set_property("caps", audio_caps)
            origin = self.preview.get_current_running_time()
            if origin == Gst.CLOCK_TIME_NONE:
                raise RuntimeError("Wait until the preview clock is running.")
            self.watch(pipeline)
        except (GLib.Error, RuntimeError) as err:
            self.note.set_label(f"Recording could not start. {err}")
            return
        self.destination, self.recording = destination, pipeline
        self.record_origin = origin
        self.record_input = source
        self.record_audio = audio
        self.note.set_label(f"Recording {destination.name}" + ("" if audio else " (video only)"))
        self.record.set_label("Stop recording")

    def stop_recording(self):
        if not self.stop_pending:
            self.stop_pending = True
            self.record.set_label("Saving…")
            self.record_input = self.record_audio = None
            self.recording.get_by_name("input").emit("end-of-stream")
            audio = self.recording.get_by_name("audio")
            if audio:
                audio.emit("end-of-stream")
            GLib.timeout_add_seconds(8, self.save_timeout, self.recording)

    def save_timeout(self, pipeline):
        if pipeline == self.recording and self.stop_pending:
            self.finish_recording("The file could not be finalized.")
        return GLib.SOURCE_REMOVE

    def finish_recording(self, error=None):
        self.record_input = self.record_audio = None
        self.dispose_pipeline(self.recording)
        self.recording = None
        self.stop_pending = False
        self.record.set_label("Record")
        temporary = self.destination.with_suffix(".mkv.partial")
        try:
            if not error and temporary.stat().st_size:
                temporary.rename(self.destination)
            elif temporary.exists() and temporary.stat().st_size == 0:
                temporary.unlink()
                error = error or "No media reached the file."
        except OSError as err:
            error = str(err)
        if error:
            recovery = f" Partial file: {temporary.name}" if temporary.exists() else ""
            self.note.set_label(f"Recording interrupted. {error}{recovery}")
        else:
            self.note.set_label(f"Saved {self.destination}")
        if self.close_pending:
            self.close()

    def message(self, _bus, message, pipeline):
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            GLib.log_default_handler("OpenCapture", GLib.LogLevelFlags.LEVEL_WARNING, debug or error.message, None)
            if pipeline == self.recording:
                self.finish_recording(error.message)
            elif pipeline == self.preview:
                self.stop_preview()
                self.note.set_label(f"Preview interrupted. {error.message}")
                self.retry_after = time.monotonic() + 5
        elif message.type == Gst.MessageType.EOS and pipeline == self.recording:
            self.finish_recording()
        elif message.type == Gst.MessageType.ELEMENT and pipeline == self.preview:
            data = message.get_structure()
            if data and data.has_name("level"):
                values = data.get_value("rms")
                if values:
                    self.meter.set_value(max(0.0, min(1.0, (max(values) + 60) / 60)))

    def close_request(self, _window):
        if self.recording:
            self.close_pending = True
            self.stop_recording()
            return True
        self.stop_preview()
        return False


def main():
    app = Gtk.Application(application_id="io.github.scaptiq.OpenCapture")
    app.connect("activate", lambda instance: (instance.get_active_window() or CaptureWindow(instance)).present())
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
