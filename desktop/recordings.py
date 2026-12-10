"""Open captures, recover partial recordings, and export HDR clips to SDR."""

from datetime import datetime
from heapq import nlargest
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock, Thread

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk, Pango

from hdr import HDR_TO_SDR


_CAPTURE_NAME = re.compile(
    r"(?P<kind>Capture|Snapshot)-(?P<timestamp>\d{8}-\d{6})-[0-9a-f]{8}"
    r"(?P<recovered>-recovered)?(?P<sdr>-sdr)?\.(?P<extension>mkv|mp4|png|avif)(?P<partial>\.partial)?"
)
_RECENT_LIMIT = 40
_EXPORT_LOCK = Lock()
_EXPORT_FILTER = (
    f"{HDR_TO_SDR},sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,"
    "sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
)


def _recovery_target(path):
    capture = path.with_suffix("")
    return capture.with_stem(f"{capture.stem}-recovered")


def _export_target(path):
    return path.with_suffix(".mp4").with_stem(path.stem + "-sdr")


def _active_partial(parent):
    return parent.record_partial if getattr(parent, "recording", None) else None


def _recent_captures(folder, active=None):
    with os.scandir(folder) as entries:
        def captures():
            for entry in entries:
                match = _CAPTURE_NAME.fullmatch(entry.name)
                if not match:
                    continue
                extension = match["extension"]
                if (match["kind"] == "Snapshot") != (extension in {"png", "avif"}):
                    continue
                if match["sdr"] and (extension != "mp4" or match["partial"]):
                    continue
                path = Path(entry.path)
                if match["partial"]:
                    if extension in {"png", "avif"} or match["recovered"] or path == active:
                        continue
                    if path.with_suffix("").exists() or _recovery_target(path).exists():
                        continue
                try:
                    metadata = entry.stat(follow_symlinks=False)
                    created = datetime.strptime(match["timestamp"], "%Y%m%d-%H%M%S")
                except (FileNotFoundError, ValueError):
                    continue
                if stat.S_ISREG(metadata.st_mode) and metadata.st_size > 0:
                    yield created, metadata.st_mtime_ns, path, metadata.st_size

        return nlargest(_RECENT_LIMIT, captures(), key=lambda item: (item[0], item[1], item[2].name))


def _open_recording(path):
    options = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    return os.fdopen(os.open(path, options), "rb")


def _recording_input(source, extension):
    demuxer = "mov" if extension == ".mp4" else "matroska"
    # Give FFmpeg the checked file, even if its directory entry is moved.
    return ["-f", demuxer, "-protocol_whitelist", "file", "-i", f"/proc/self/fd/{source.fileno()}"]


def _check_video(path):
    checked = subprocess.run(
        ["/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-abort_on", "empty_output",
         "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
        capture_output=True,
    )
    return checked.returncode == 0


def _recover_recording(path):
    destination = _recovery_target(path)
    with _open_recording(path) as source, TemporaryDirectory(
        dir=path.parent, prefix=".opencapture-recovery-"
    ) as working:
        initial = os.fstat(source.fileno())
        if not stat.S_ISREG(initial.st_mode) or not initial.st_size:
            raise RuntimeError("The partial recording is empty or unavailable.")
        candidate = Path(working) / destination.name
        remux = subprocess.run(
            ["/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-n",
             *_recording_input(source, destination.suffix),
             "-map", "0:v:0", "-map", "0:a?", "-c", "copy", str(candidate)],
            pass_fds=(source.fileno(),), capture_output=True, text=True, errors="replace",
        )
        if remux.returncode:
            if "moov atom not found" in remux.stderr:
                raise RuntimeError("This MP4 has no readable index. Its video cannot be recovered here.")
            raise RuntimeError("Could not read the partial recording or write a recovered copy.")
        final = os.fstat(source.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise RuntimeError("The file changed during recovery. Stop recording before trying again.")
        if not _check_video(candidate):
            raise RuntimeError("No playable video was found in the partial recording.")
        recovered_size = candidate.stat().st_size
        Gio.File.new_for_path(str(candidate)).move(
            Gio.File.new_for_path(str(destination)), Gio.FileCopyFlags.NONE, None, None,
        )
    return destination, recovered_size


def _recording_is_hdr10(source, extension):
    try:
        probe = subprocess.run(
            ["/usr/bin/ffprobe", "-v", "error", *_recording_input(source, extension),
             "-select_streams", "v:0", "-show_entries",
             "stream=color_primaries,color_transfer,color_space", "-of", "json"],
            pass_fds=(source.fileno(),), capture_output=True, check=True, timeout=5,
        )
        streams = json.loads(probe.stdout).get("streams", [])
    except (subprocess.SubprocessError, ValueError):
        return False
    if not streams:
        return False
    video = streams[0]
    return (
        video.get("color_transfer") == "smpte2084"
        and video.get("color_primaries") == "bt2020"
        and video.get("color_space") in {"bt2020nc", "bt2020c"}
    )


def _can_export(path):
    if (path.suffix not in {".mp4", ".mkv"} or path.stem.endswith("-sdr")
            or os.path.lexists(_export_target(path))):
        return False
    try:
        with _open_recording(path) as source:
            return (stat.S_ISREG(os.fstat(source.fileno()).st_mode)
                    and _recording_is_hdr10(source, path.suffix))
    except OSError:
        return False


def _export_sdr(path):
    destination = _export_target(path)
    if os.path.lexists(destination):
        raise RuntimeError("An SDR copy already exists beside this recording.")
    with _open_recording(path) as source, TemporaryDirectory(
        dir=path.parent, prefix=".opencapture-export-"
    ) as working:
        initial = os.fstat(source.fileno())
        if not stat.S_ISREG(initial.st_mode) or not _recording_is_hdr10(source, path.suffix):
            raise RuntimeError("This file is not a readable HDR10 recording.")
        candidate = Path(working) / destination.name
        encoded = subprocess.run(
            ["/usr/bin/nice", "-n", "10", "/usr/bin/ffmpeg",
             "-v", "error", "-nostdin", "-n", "-xerror", "-abort_on", "empty_output",
             "-copyts", "-start_at_zero", "-filter_threads", "2",
             *_recording_input(source, path.suffix),
             "-map", "0:v:0", "-map", "0:a?", "-vf", _EXPORT_FILTER,
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads:v", "4",
             "-fps_mode:v", "passthrough", "-enc_time_base:v", "demux",
             "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
             "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(candidate)],
            pass_fds=(source.fileno(),), capture_output=True,
        )
        if encoded.returncode or not _check_video(candidate):
            raise RuntimeError("Could not export a playable SDR copy. Check the recording and available disk space.")
        final = os.fstat(source.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise RuntimeError("The recording changed during export. Try again after it has finished saving.")
        size = candidate.stat().st_size
        moved = subprocess.run(
            ["/usr/bin/mv", "--update=none-fail", "--no-target-directory", "--no-copy",
             "--", str(candidate), str(destination)],
            capture_output=True,
        )
        if moved.returncode:
            if os.path.lexists(destination):
                raise RuntimeError("An SDR copy already exists beside this recording.")
            raise RuntimeError("Could not save an SDR copy in the capture folder.")
    return destination, size


class _CaptureLibrary(Gtk.Window):
    def __init__(self, parent, folder):
        super().__init__(title="Capture library", transient_for=parent, destroy_with_parent=True)
        self.folder = Path(folder)
        self.active_at_open = _active_partial(parent)
        self.closed = False
        self.rows = {}
        self.set_default_size(620, 420)
        self.connect("close-request", self._closing)

        header = Gtk.HeaderBar()
        self.set_titlebar(header)
        open_folder = Gtk.Button(label="Open folder")
        open_folder.set_tooltip_text("Open the capture folder in your file manager")
        open_folder.connect("clicked", lambda _button: self._open(self.folder))
        header.pack_start(open_folder)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(18)
        self.set_child(content)

        folder_label = Gtk.Label(label=str(self.folder), xalign=0, selectable=True)
        folder_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        folder_label.set_tooltip_text(str(self.folder))
        folder_label.add_css_class("dim-label")
        content.append(folder_label)

        self.listing = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.listing.add_css_class("boxed-list")
        empty = Gtk.Label(label="Looking for captures…", wrap=True, justify=Gtk.Justification.CENTER)
        empty.set_margin_top(32)
        empty.set_margin_bottom(32)
        self.listing.set_placeholder(empty)
        self.placeholder = empty
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(self.listing)
        content.append(scroller)

        self.error = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.error.add_css_class("error")
        self.error.set_visible(False)
        content.append(self.error)

        Thread(target=self._scan, name="opencapture-library", daemon=True).start()

    def _closing(self, _window):
        self.closed = True
        return False

    def _scan(self):
        try:
            items = _recent_captures(self.folder, self.active_at_open)
        except OSError as error:
            GLib.idle_add(self._loaded, [], error.strerror or str(error))
        else:
            GLib.idle_add(self._loaded, items, None)
            for created, _mtime, path, _size in items:
                if self.closed:
                    break
                self._discover_export(created, path)

    def _discover_export(self, created, path):
        if _can_export(path):
            GLib.idle_add(self._show_export, created, path)

    def _show_export(self, created, path):
        row = self.rows.get(path)
        if self.closed or row is None:
            return GLib.SOURCE_REMOVE
        button = Gtk.Button(label="Export SDR copy", valign=Gtk.Align.CENTER)
        button.set_tooltip_text(f"Export SDR copy · {path.name}")
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"Export SDR copy · {path.name}"])
        button.connect("clicked", lambda _button: self._save_copy(row, button, created, path, recover=False))
        line = row.get_child()
        line.insert_child_after(button, line.get_last_child().get_prev_sibling())
        return GLib.SOURCE_REMOVE

    def _loaded(self, items, error):
        if self.closed:
            return GLib.SOURCE_REMOVE
        if error:
            self.placeholder.set_label("Cannot read the capture folder.")
            self._show_error(error)
        elif not items:
            self.placeholder.set_label("Record a clip or take a snapshot to see it here.")
        for created, _mtime, path, size in items:
            self.listing.append(self._row(created, path, size))
        return GLib.SOURCE_REMOVE

    def _row(self, created, path, size):
        partial = path.suffix == ".partial"
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        line = Gtk.Box(spacing=12, margin_start=10, margin_end=10, margin_top=8, margin_bottom=8)
        row.set_child(line)

        icon = Gtk.Image.new_from_icon_name(
            "image-x-generic-symbolic" if path.suffix in {".png", ".avif"} else "video-x-generic-symbolic"
        )
        line.append(icon)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        name = Gtk.Label(label=path.name, xalign=0)
        name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        details.append(name)
        status = "Interrupted  |  " if partial else ""
        summary = Gtk.Label(label=f"{status}{created.strftime('%x %X')}  |  {GLib.format_size(size)}", xalign=0)
        summary.set_ellipsize(Pango.EllipsizeMode.END)
        summary.add_css_class("dim-label")
        details.append(summary)
        line.append(details)

        action = "Recover copy" if partial else "Open"
        button = Gtk.Button(label=action, valign=Gtk.Align.CENTER)
        button.set_tooltip_text(f"{action} · {path.name}")
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"{action} · {path.name}"])
        if partial:
            button.connect("clicked", lambda _button: self._save_copy(row, button, created, path, recover=True))
        else:
            button.connect("clicked", lambda _button: self._open(path))
        line.append(button)
        self.rows[path] = row
        return row

    def _save_copy(self, row, button, created, path, *, recover):
        if recover and path == _active_partial(self.get_transient_for()):
            self._show_error("Stop recording before recovering this file.")
            return
        if not recover and not _EXPORT_LOCK.acquire(blocking=False):
            self._show_error("Wait for the current SDR export to finish.")
            return
        action = button.get_label()
        self.error.set_visible(False)
        button.set_label("Recovering…" if recover else "Exporting…")
        button.set_sensitive(False)

        def finish(result, error):
            if self.closed:
                return GLib.SOURCE_REMOVE
            if error:
                self._show_error(error)
                button.set_label(action)
                button.set_sensitive(True)
            else:
                destination, size = result
                position = row.get_index()
                if recover:
                    self.listing.remove(row)
                    del self.rows[path]
                else:
                    row.get_child().remove(button)
                    position += 1
                self.listing.insert(self._row(created, destination, size), position)
            return GLib.SOURCE_REMOVE

        def save():
            try:
                result = _recover_recording(path) if recover else _export_sdr(path)
            except (OSError, RuntimeError, GLib.Error) as error:
                GLib.idle_add(finish, None, str(error))
            else:
                GLib.idle_add(finish, result, None)
                if recover:
                    self._discover_export(created, result[0])
            finally:
                if not recover:
                    _EXPORT_LOCK.release()

        Thread(target=save, name="opencapture-recovery" if recover else "opencapture-export").start()

    def _show_error(self, message):
        self.error.set_label(message)
        self.error.set_visible(True)

    def _open(self, path):
        self.error.set_visible(False)
        context = self.get_display().get_app_launch_context()

        def launched(_source, result, *_user_data):
            try:
                Gio.AppInfo.launch_default_for_uri_finish(result)
            except GLib.Error as error:
                if not self.closed:
                    self._show_error(f"Could not open {path.name or str(path)}. {error.message}")

        Gio.AppInfo.launch_default_for_uri_async(
            Gio.File.new_for_path(str(path)).get_uri(), context, None, launched
        )


def show_recordings(parent, folder):
    """Present the completed and interrupted captures in *folder*."""
    window = _CaptureLibrary(parent, folder)
    window.present()
    return window
