"""List completed captures in the selected recording folder."""

from datetime import datetime
from heapq import nlargest
import os
from pathlib import Path
import re
import stat
from threading import Thread

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk, Pango


_CAPTURE_NAME = re.compile(
    r"(?P<kind>Capture|Snapshot)-(?P<timestamp>\d{8}-\d{6})-[0-9a-f]{8}\.(?P<extension>mkv|mp4|png)"
)
_RECENT_LIMIT = 40


def _recent_captures(folder):
    with os.scandir(folder) as entries:
        def captures():
            for entry in entries:
                match = _CAPTURE_NAME.fullmatch(entry.name)
                if not match:
                    continue
                extension = match["extension"]
                if (match["kind"] == "Snapshot") != (extension == "png"):
                    continue
                try:
                    metadata = entry.stat(follow_symlinks=False)
                    created = datetime.strptime(match["timestamp"], "%Y%m%d-%H%M%S")
                except (FileNotFoundError, ValueError):
                    continue
                if stat.S_ISREG(metadata.st_mode) and metadata.st_size > 0:
                    yield created, metadata.st_mtime_ns, Path(entry.path), metadata.st_size

        return nlargest(_RECENT_LIMIT, captures(), key=lambda item: (item[0], item[1], item[2].name))


class _CaptureLibrary(Gtk.Window):
    def __init__(self, parent, folder):
        super().__init__(title="Capture library", transient_for=parent, destroy_with_parent=True)
        self.folder = Path(folder)
        self.closed = False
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
            items = _recent_captures(self.folder)
        except OSError as error:
            GLib.idle_add(self._loaded, [], error.strerror or str(error))
        else:
            GLib.idle_add(self._loaded, items, None)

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
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        line = Gtk.Box(spacing=12, margin_start=10, margin_end=10, margin_top=8, margin_bottom=8)
        row.set_child(line)

        icon = Gtk.Image.new_from_icon_name(
            "image-x-generic-symbolic" if path.suffix == ".png" else "video-x-generic-symbolic"
        )
        line.append(icon)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        name = Gtk.Label(label=path.name, xalign=0)
        name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        details.append(name)
        summary = Gtk.Label(label=f"{created.strftime('%x %X')}  |  {GLib.format_size(size)}", xalign=0)
        summary.set_ellipsize(Pango.EllipsizeMode.END)
        summary.add_css_class("dim-label")
        details.append(summary)
        line.append(details)

        button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
        button.set_tooltip_text(f"Open {path.name}")
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"Open {path.name}"])
        button.connect("clicked", lambda _button: self._open(path))
        line.append(button)
        return row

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
    """Present a library of completed recordings and snapshots in *folder*."""
    window = _CaptureLibrary(parent, folder)
    window.present()
    return window
