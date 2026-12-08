"""GTK device image settings for a standard V4L2 capture source."""

import os
from threading import Thread

from gi.repository import GLib, Gtk

from capture_devices import ImageControlError, duplicate_capture_fd, image_controls, set_image_control
from workspace import inset


class ImageControlsWindow(Gtk.Window):
    def __init__(self, capture):
        super().__init__(title="Device settings", modal=True, transient_for=capture, destroy_with_parent=True)
        self.capture = capture
        self.input_key = capture.capture_input_key
        self.pipeline = None
        self.closed = self.busy = False
        self.rows = {}
        self.set_default_size(420, -1)

        content = inset(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14), 18)
        self.set_child(content)
        content.append(Gtk.Label(label=capture.capture_input_name, xalign=0, wrap=True, css_classes=["heading"]))
        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["dim-label"])
        content.append(self.status)
        self.form = Gtk.Grid(column_spacing=16, row_spacing=6)
        content.append(self.form)
        self.recording_notice = Gtk.Label(label="Stop recording to change image settings.", xalign=0, wrap=True)
        content.append(self.recording_notice)

        footer = Gtk.Box(spacing=8)
        self.refresh = Gtk.Button(label="Refresh")
        self.refresh.connect("clicked", lambda _button: self.read())
        footer.append(self.refresh)
        footer.append(Gtk.Box(hexpand=True))
        self.defaults = Gtk.Button(label="Load defaults")
        self.defaults.set_tooltip_text("Fill in the device defaults before applying them")
        self.defaults.connect("clicked", self.load_defaults)
        footer.append(self.defaults)
        self.apply = Gtk.Button(label="Apply changes", css_classes=["suggested-action"])
        self.apply.connect("clicked", self.apply_changes)
        footer.append(self.apply)
        content.append(footer)

        self.connect("close-request", self.close_dialog)
        self.timer = GLib.timeout_add(250, self.update_connection)
        self.update_connection()

    def current_pipeline(self):
        capture = self.capture
        if (capture.closed or capture.capture_input_key != self.input_key
                or capture.device != capture.selected_video_node()):
            return None
        return capture.preview

    def update_connection(self):
        if self.closed or self.capture.closed:
            self.timer = None
            return GLib.SOURCE_REMOVE
        pipeline = self.current_pipeline()
        if pipeline is not self.pipeline and not self.busy:
            self.pipeline = pipeline
            self.show_controls(())
            if pipeline is not None:
                self.read()
        if pipeline is None and not self.busy:
            self.status.set_label("Waiting for the capture input to open.")
        self.update_actions()
        return GLib.SOURCE_CONTINUE

    def close_dialog(self, _dialog):
        self.closed = True
        if self.timer is not None:
            GLib.source_remove(self.timer)
        self.capture.image_controls_window = None
        return False

    @staticmethod
    def scale_value(control, scale):
        step_count = round((scale.get_value() - control.minimum) / control.step)
        return control.minimum + step_count * control.step

    def show_controls(self, controls):
        self.rows.clear()
        while (child := self.form.get_first_child()) is not None:
            self.form.remove(child)
        for index, control in enumerate(controls):
            last_step = (control.maximum - control.minimum) // control.step
            scale = Gtk.Scale.new_with_range(
                Gtk.Orientation.HORIZONTAL, control.minimum, control.minimum + last_step * control.step, control.step,
            )
            scale.set_hexpand(True)
            scale.set_digits(0)
            scale.set_draw_value(True)
            scale.set_value(control.value)
            scale.add_mark(control.default, Gtk.PositionType.BOTTOM, None)
            scale.update_property([Gtk.AccessibleProperty.LABEL], [control.label])
            label = Gtk.Label(label=control.label, xalign=0)
            label.set_mnemonic_widget(scale)
            self.form.attach(label, 0, index, 1, 1)
            self.form.attach(scale, 1, index, 1, 1)
            self.rows[control.id] = (control, scale)
            scale.connect("value-changed", self.on_scale_changed, control)

    def on_scale_changed(self, scale, control):
        value = self.scale_value(control, scale)
        if scale.get_value() != value:
            scale.set_value(value)
        else:
            self.update_actions()

    def update_actions(self):
        connected = self.pipeline is not None and self.pipeline is self.current_pipeline()
        recording = self.capture.recording is not None
        ready = connected and not self.busy and not self.capture.control_pending
        editable = ready and not recording and bool(self.rows)
        self.refresh.set_sensitive(ready)
        self.form.set_sensitive(editable)
        self.defaults.set_sensitive(editable and any(
            self.scale_value(control, scale) != control.default for control, scale in self.rows.values()
        ))
        self.apply.set_sensitive(editable and any(
            self.scale_value(control, scale) != control.value for control, scale in self.rows.values()
        ))
        self.recording_notice.set_visible(connected and recording)

    def load_defaults(self, _button):
        self.update_actions()
        if self.defaults.get_sensitive():
            for control, scale in self.rows.values():
                scale.set_value(control.default)

    def read(self):
        self.run_action(())

    def apply_changes(self, _button):
        self.update_actions()
        if not self.apply.get_sensitive():
            return
        changes = tuple(
            (control, value) for control, scale in self.rows.values()
            if (value := self.scale_value(control, scale)) != control.value
        )
        self.run_action(changes)

    def run_action(self, changes):
        pipeline = self.current_pipeline()
        if (pipeline is None or pipeline is not self.pipeline or self.busy or self.capture.control_pending
                or (changes and self.capture.recording)):
            return
        try:
            fd = duplicate_capture_fd(pipeline.get_by_name("input"))
        except ImageControlError as error:
            self.status.set_label(str(error))
            return
        self.busy = True
        if changes:
            self.capture.control_pending = True
            self.capture.sync_input_sensitivity()
        self.status.set_label("Applying image settings…" if changes else "Reading image settings…")
        self.update_actions()

        def finish(controls, message):
            self.busy = False
            if changes:
                self.capture.control_pending = False
                if not self.capture.closed:
                    self.capture.sync_input_sensitivity()
            if not self.closed and pipeline is self.current_pipeline():
                self.capture.image_controls_readback = controls
                self.show_controls(controls or ())
                self.status.set_label(message)
                self.status.announce(message, Gtk.AccessibleAnnouncementPriority.MEDIUM)
                self.update_actions()
            return GLib.SOURCE_REMOVE

        def worker():
            problems = []
            controls = None
            try:
                for control, value in changes:
                    try:
                        actual = set_image_control(fd, control.id, value)
                        if actual.value != value:
                            problems.append(f"{control.label} returned {actual.value} after requesting {value}.")
                    except ImageControlError as error:
                        problems.append(f"{control.label}: {error}")
                controls = image_controls(fd)
            except ImageControlError as error:
                problems.append(str(error))
            finally:
                os.close(fd)
            if problems:
                message = "\n".join(problems)
            elif not controls:
                message = "This device exposes no adjustable image settings."
            elif changes:
                message = "Image settings applied."
            else:
                message = "Image settings take effect on the live input after you apply changes."
            GLib.idle_add(finish, controls, message)

        Thread(target=worker, daemon=True).start()
