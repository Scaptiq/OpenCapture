"""GTK capture workspace and visual hierarchy."""

from gi.repository import GLib, GObject, Gtk, Pango

from hdr import AVIF_ENCODER


PREVIEW_RATES = (30, 60)


def text(label="", style=None, wrap=False):
    widget = Gtk.Label(label=label, xalign=0, wrap=wrap)
    if style:
        widget.add_css_class(style)
    if wrap:
        widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        widget.set_max_width_chars(32)
    return widget


def button(label, icon, callback, *, toggle=False, icon_only=False):
    widget = Gtk.ToggleButton() if toggle else Gtk.Button()
    image = Gtk.Image.new_from_icon_name(icon)
    if icon_only:
        widget.set_child(image)
        widget.update_property([Gtk.AccessibleProperty.LABEL], [label])
    else:
        row = Gtk.Box(spacing=7, halign=Gtk.Align.CENTER)
        row.append(image)
        row.append(Gtk.Label(label=label))
        widget.set_child(row)
    widget.set_tooltip_text(label)
    widget.connect("toggled" if toggle else "clicked", callback)
    return widget


def inset(widget, margin):
    for side in ("top", "bottom", "start", "end"):
        getattr(widget, f"set_margin_{side}")(margin)
    return widget


def overlay_box(css_class, halign, valign, spacing=8):
    box = Gtk.Box(spacing=spacing, halign=halign, valign=valign)
    box.add_css_class(css_class)
    return box


HDR_CHOICES = (("auto", "Keep HDR"), ("auto-sdr", "Convert to SDR"))
HDR_HINTS = {
    "auto": "Records true HDR10. 4K is limited to 30 fps.",
    "auto-sdr": "The card converts to SDR. 4K at 60 fps.",
}
SIMPLE_QUALITY = (("compact", "Smaller"), ("balanced", "Balanced"), ("high", "Best"))
NOTE_SECONDS = 6


def build_workspace(window):
    header = Gtk.HeaderBar()
    header.add_css_class("capture-header")
    title = Gtk.Box(spacing=12)
    title.append(text("OpenCapture", "brand"))
    divider = Gtk.Box()
    divider.add_css_class("divider")
    title.append(divider)
    window.device_label = text("", "dim")
    title.append(window.device_label)
    header.set_title_widget(Gtk.Box())
    header.pack_start(title)
    window.panel_toggle = button("Show side panel", "view-right-pane-symbolic", window.sync_panel,
                                 toggle=True, icon_only=True)
    window.panel_toggle.add_css_class("flat")
    header.pack_end(window.panel_toggle)
    header.pack_end(button("Library", "folder-videos-symbolic", window.show_library))
    window.header = header
    window.set_titlebar(header)

    root = Gtk.Box()
    root.add_css_class("workspace")
    window.set_child(root)

    stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
    root.append(stage)

    # The live picture fills the stage. Status floats above it and disappears in fullscreen.
    window.picture = Gtk.Picture(hexpand=True, vexpand=True, can_shrink=True)
    window.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
    preview = Gtk.Overlay(child=window.picture, vexpand=True)
    preview.add_css_class("preview")
    double_click = Gtk.GestureClick()

    def clicked(_gesture, presses, _x, _y):
        if presses == 2:
            window.toggle_fullscreen(None)

    double_click.connect("pressed", clicked)
    preview.add_controller(double_click)

    empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                    halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    empty.add_css_class("monitor-empty")
    icon = Gtk.Image.new_from_icon_name("video-display-symbolic")
    icon.set_pixel_size(40)
    empty.append(icon)
    window.empty_title = text("Checking the capture bridge…", "empty-title", wrap=True)
    window.hint = text("", "dim", wrap=True)
    for label in (window.empty_title, window.hint):
        label.set_halign(Gtk.Align.CENTER)
        label.set_justify(Gtk.Justification.CENTER)
        empty.append(label)
    window.empty_preview = empty
    preview.add_overlay(empty)

    badge = inset(overlay_box("hud", Gtk.Align.START, Gtk.Align.START, spacing=10), 16)
    window.signal_dot = Gtk.Box(valign=Gtk.Align.CENTER)
    window.signal_dot.add_css_class("dot")
    badge.append(window.signal_dot)
    window.signal_badge = text("No signal", "mono")
    badge.append(window.signal_badge)
    window.dynamic_range_badge = text("", "mono")
    window.dynamic_range_badge.set_visible(False)
    badge.append(window.dynamic_range_badge)
    preview.add_overlay(badge)

    recording = inset(overlay_box("hud", Gtk.Align.END, Gtk.Align.START), 16)
    recording_dot = Gtk.Box(valign=Gtk.Align.CENTER)
    recording_dot.add_css_class("dot")
    recording_dot.add_css_class("rec")
    recording.append(recording_dot)
    recording.append(text("REC", "mono rec-text"))
    window.record_stats = text("", "mono")
    recording.append(window.record_stats)
    window.recording_badge = recording
    recording.set_visible(False)
    preview.add_overlay(recording)

    # Messages appear briefly over the picture instead of taking a permanent slot.
    toast = overlay_box("toast", Gtk.Align.CENTER, Gtk.Align.END)
    toast.set_margin_bottom(20)
    window.note = text("", wrap=True)
    window.note.set_max_width_chars(70)
    window.note.set_selectable(True)
    toast.append(window.note)
    toast.set_visible(False)
    preview.add_overlay(toast)
    hide_after = [0]

    def hide_toast():
        hide_after[0] = 0
        toast.set_visible(False)
        return GLib.SOURCE_REMOVE

    def note_changed(label, _property):
        if hide_after[0]:
            GLib.source_remove(hide_after[0])
            hide_after[0] = 0
        toast.set_visible(bool(label.get_label()))
        if label.get_label():
            hide_after[0] = GLib.timeout_add_seconds(NOTE_SECONDS, hide_toast)

    window.note.connect("notify::label", note_changed)
    window.hud = (badge, recording, toast)
    stage.append(preview)

    transport = Gtk.CenterBox()
    transport.add_css_class("transport")
    left = Gtk.Box(spacing=12, valign=Gtk.Align.CENTER)
    window.listen = button("Hear game sound", "audio-volume-high-symbolic", window.toggle_monitor,
                           toggle=True, icon_only=True)
    window.listen.add_css_class("flat")
    window.listen.set_sensitive(False)
    window.listen.set_valign(Gtk.Align.CENTER)
    left.append(window.listen)
    levels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
    window.monitor_volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
    window.monitor_volume.set_size_request(150, -1)
    window.monitor_volume.set_draw_value(False)
    window.monitor_volume.set_value(window.listen_level)
    window.monitor_volume.update_property([Gtk.AccessibleProperty.LABEL], ["Volume"])
    window.monitor_volume.set_tooltip_text("Volume on this computer. Recordings are not affected.")
    window.monitor_volume.connect("value-changed", window.adjust_monitor)
    levels.append(window.monitor_volume)
    window.audio_meter = Gtk.LevelBar(min_value=0, max_value=1)
    window.audio_meter.add_css_class("meter")
    window.audio_meter.set_size_request(130, -1)
    window.audio_meter.set_margin_start(10)
    window.audio_meter.set_margin_end(10)
    window.audio_meter.update_property([Gtk.AccessibleProperty.LABEL], ["Sound level"])
    levels.append(window.audio_meter)
    left.append(levels)
    volume_text = text(f"{round(window.listen_level)}%", "mono dim")
    volume_text.set_width_chars(4)
    window.monitor_volume.connect(
        "value-changed", lambda scale: volume_text.set_label(f"{round(scale.get_value())}%"))
    left.append(volume_text)
    transport.set_start_widget(left)

    center = Gtk.Box(spacing=20, valign=Gtk.Align.CENTER)
    window.snapshot = button("Snapshot (Ctrl+Shift+S)", "camera-photo-symbolic", window.take_snapshot,
                             icon_only=True)
    window.snapshot.add_css_class("ring")
    window.snapshot.set_valign(Gtk.Align.CENTER)
    window.snapshot.set_sensitive(False)
    center.append(window.snapshot)
    window.record = Gtk.Button(sensitive=False, valign=Gtk.Align.CENTER)
    window.record.add_css_class("record")
    window.record.set_child(Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, css_classes=["record-core"]))
    window.record.update_property([Gtk.AccessibleProperty.LABEL], ["Record"])
    window.record.set_tooltip_text("Record (Ctrl+Shift+R)")
    window.record.connect("clicked", window.toggle_record)
    center.append(window.record)
    window.record_timer = text("00:00", "mono timer")
    window.record_timer.set_width_chars(8)
    center.append(window.record_timer)
    transport.set_center_widget(center)

    right = Gtk.Box(spacing=16, valign=Gtk.Align.CENTER)
    window.storage_label = text("", "mono dim")
    right.append(window.storage_label)
    window.fullscreen_button = button("Fullscreen (F11)", "view-fullscreen-symbolic",
                                      window.toggle_fullscreen, icon_only=True)
    window.fullscreen_button.add_css_class("flat")
    right.append(window.fullscreen_button)
    transport.set_end_widget(right)
    window.transport = transport
    stage.append(transport)

    window.controls_panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT)
    window.controls_panel.set_child(build_controls(window))
    root.append(window.controls_panel)
    window.panel_toggle.set_active(True)


def show_chrome(window, visible):
    """Fullscreen shows only the HDMI picture."""
    window.header.set_visible(visible)
    window.transport.set_visible(visible)
    for widget in window.hud:
        widget.set_opacity(1 if visible else 0)
    window.picture.set_cursor_from_name(None if visible else "none")


def panel_row(title_text, widget):
    row = Gtk.Box(spacing=12)
    label = Gtk.Label(label=title_text, xalign=0, hexpand=True, wrap=True)
    row.append(label)
    widget.set_valign(Gtk.Align.CENTER)
    widget.update_property([Gtk.AccessibleProperty.LABEL], [title_text])
    row.append(widget)
    return row


def panel_section(parent, title_text, *, last=False):
    block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
    block.add_css_class("panel-section")
    if not last:
        block.add_css_class("separated")
    if title_text:
        block.append(text(title_text, "panel-title"))
    parent.append(block)
    return block


def build_controls(window):
    panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    panel.add_css_class("controls-panel")
    panel.set_size_request(300, -1)
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    scroll.set_child(content)
    panel.append(scroll)

    # What is plugged in, in plain words.
    source = panel_section(content, None)
    source.add_css_class("source")
    card = Gtk.Box(spacing=12)
    tile = Gtk.Box(valign=Gtk.Align.CENTER)
    tile.add_css_class("source-tile")
    tile_icon = Gtk.Image.new_from_icon_name("input-gaming-symbolic")
    tile_icon.set_pixel_size(20)
    tile_icon.set_hexpand(True)
    tile_icon.set_halign(Gtk.Align.CENTER)
    tile.set_hexpand(False)
    tile.append(tile_icon)
    card.append(tile)
    names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER, hexpand=True)
    window.source_title = text("Nothing connected", "source-title")
    window.source_detail = text("Waiting for HDMI", "dim")
    names.append(window.source_title)
    names.append(window.source_detail)
    card.append(names)
    source.append(card)
    window.source_hint = text("", "dim", wrap=True)
    source.append(window.source_hint)

    # How HDR sources are captured. Only shown while the bridge follows the source.
    window.hdr_choice = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    window.hdr_choice.append(text("HDR games", "dim"))
    hdr_segments = Gtk.Box(homogeneous=True)
    hdr_segments.add_css_class("segmented")
    window.hdr_buttons = {}
    group = None
    for key, label in HDR_CHOICES:
        choice = Gtk.ToggleButton(label=label, group=group)
        group = group or choice

        def hdr_changed(toggle, key=key):
            if toggle.get_active() and not window.syncing_panel and key != window.bridge_preset_key():
                window.set_bridge_preset(key)

        choice.connect("toggled", hdr_changed)
        window.hdr_buttons[key] = choice
        hdr_segments.append(choice)
    window.hdr_choice.append(hdr_segments)
    window.hdr_choice_hint = text("", "muted", wrap=True)
    window.hdr_choice.append(window.hdr_choice_hint)
    window.hdr_choice.set_visible(False)
    source.append(window.hdr_choice)

    sound = panel_section(content, "Sound")
    window.hear_switch = Gtk.Switch()
    window.hear_switch.bind_property(
        "active", window.listen, "active",
        GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
    window.listen.bind_property("sensitive", window.hear_switch, "sensitive", GObject.BindingFlags.SYNC_CREATE)
    sound.append(panel_row("Hear game sound", window.hear_switch))
    window.record_sound_switch = Gtk.Switch(active=window.include_hdmi_audio)

    def record_sound_changed(switch, _property):
        if switch.get_active() != window.include_hdmi_audio:
            window.include_hdmi_audio = switch.get_active()
            window.sync_preferences()
            window.save_preferences()

    window.record_sound_switch.connect("notify::active", record_sound_changed)
    sound.append(panel_row("Include sound in recordings", window.record_sound_switch))

    recordings = panel_section(content, "Recordings")
    quality = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    quality.append(text("Quality", "dim"))
    segments = Gtk.Box(homogeneous=True)
    segments.add_css_class("segmented")
    window.quality_buttons = {}
    group = None
    for key, label in SIMPLE_QUALITY:
        choice = Gtk.ToggleButton(label=label, group=group)
        group = group or choice

        def quality_changed(toggle, key=key):
            if toggle.get_active() and key != window.quality:
                window.quality = key
                window.sync_preferences()
                window.save_preferences()

        choice.connect("toggled", quality_changed)
        window.quality_buttons[key] = choice
        segments.append(choice)
    quality.append(segments)
    recordings.append(quality)
    folder_row = Gtk.Box(spacing=12)
    folder_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
    folder_text.append(text("Saved to", "dim"))
    window.folder_name = text("")
    window.folder_name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    folder_text.append(window.folder_name)
    folder_row.append(folder_text)
    window.change_folder = Gtk.Button(label="Change", valign=Gtk.Align.CENTER)
    window.change_folder.add_css_class("outline")
    window.change_folder.connect("clicked", lambda _b: window.choose_folder(window, window.folder_name))
    folder_row.append(window.change_folder)
    recordings.append(folder_row)
    window.hdr_snapshot_switch = Gtk.Switch(active=window.hdr_snapshots)

    def hdr_snapshots_changed(switch, _property):
        if switch.get_active() != window.hdr_snapshots:
            window.hdr_snapshots = switch.get_active()
            window.save_preferences()

    window.hdr_snapshot_switch.connect("notify::active", hdr_snapshots_changed)
    hdr_row = panel_row("Keep HDR in screenshots", window.hdr_snapshot_switch)
    hdr_row.set_tooltip_text(
        "Screenshots of an HDR source are saved as a PNG that looks right everywhere. "
        "This adds an AVIF copy with the full HDR picture next to it.")
    if not AVIF_ENCODER:
        window.hdr_snapshot_switch.set_sensitive(False)
        hdr_row.set_tooltip_text("Install libavif (avifenc) to keep HDR in screenshots.")
    recordings.append(hdr_row)
    window.recording_lock = text("Locked while recording.", "muted")
    window.recording_lock.set_visible(False)
    recordings.append(window.recording_lock)

    advanced = Gtk.Expander(label="Advanced")
    advanced.add_css_class("advanced")
    advanced.set_child(build_advanced(window))
    content.append(advanced)
    return panel


def build_advanced(window):
    panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    panel.set_margin_top(12)
    selector, window.capture_input = input_selector("_Capture input")
    panel.append(selector)
    window.capture_mode_control, window.capture_mode = input_selector("Capture _mode", wrap=True)
    window.capture_mode.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
    panel.append(window.capture_mode_control)
    window.status = text("Looking for the bridge", "dim", wrap=True)
    window.signal_detail = text("", "dim", wrap=True)
    panel.append(window.status)
    panel.append(window.signal_detail)

    preview_control = Gtk.Box(spacing=8)
    preview_label = Gtk.Label(label="_Preview rate", use_underline=True, xalign=0, hexpand=True)
    preview_rate = Gtk.DropDown.new_from_strings([f"{rate} fps" for rate in PREVIEW_RATES])
    preview_rate.set_selected(PREVIEW_RATES.index(window.preview_rate))
    preview_rate.update_property([Gtk.AccessibleProperty.LABEL], ["Preview rate"])
    preview_label.set_mnemonic_widget(preview_rate)

    def preview_changed(widget, _property):
        index = widget.get_selected()
        if index < len(PREVIEW_RATES):
            window.set_preview_rate(PREVIEW_RATES[index])

    preview_rate.connect("notify::selected", preview_changed)
    preview_control.append(preview_label)
    preview_control.append(preview_rate)
    panel.append(preview_control)

    window.audio_input_control, window.audio_input = input_selector("_Audio input")
    panel.append(window.audio_input_control)
    window.audio_status = text("Waiting for audio", "dim", wrap=True)
    panel.append(window.audio_status)
    window.record_profile = text("", "dim", wrap=True)
    panel.append(window.record_profile)
    window.destination_label = text("", "dim", wrap=True)
    window.destination_label.set_visible(False)
    panel.append(window.destination_label)
    for label, callback in (("Recording format and encoder", window.show_recording_settings),
                            ("Device settings", window.show_device_settings),
                            ("Diagnostics", window.show_diagnostics)):
        action = Gtk.Button(label=label)
        action.add_css_class("outline")
        action.connect("clicked", callback)
        panel.append(action)
    window.device_settings = panel.get_last_child().get_prev_sibling()
    return panel


def resolution_name(height):
    return {2160: "4K", 1440: "1440p", 1080: "1080p", 720: "720p"}.get(height, f"{height}p")


def sync_source(window, height=None, rate=None, hdr=False):
    """Describe the HDMI source without technical vocabulary."""
    if height is None:
        window.source_title.set_label("Nothing connected")
        window.source_detail.set_label("Waiting for HDMI")
        window.source_hint.set_label("Turn on your console. The picture appears here automatically.")
        return
    window.source_title.set_label(getattr(window, "source_name", None) or "HDMI source")
    parts = [resolution_name(height)]
    if rate:
        parts.append(f"{rate} fps")
    parts.append("HDR" if hdr else "SDR")
    window.source_detail.set_label(" · ".join(parts))
    window.source_hint.set_label("The picture follows your console automatically. Nothing to set up.")


def sync_simple_panel(window):
    preset = window.bridge_preset_key()
    following = window.using_bridge() and preset in window.hdr_buttons
    window.hdr_choice.set_visible(following)
    if following:
        window.syncing_panel = True
        window.hdr_buttons[preset].set_active(True)
        window.syncing_panel = False
        window.hdr_choice_hint.set_label(HDR_HINTS[preset])
    for widget in window.hdr_buttons.values():
        widget.set_sensitive(not window.control_pending and window.recording is None)
    relay = window.hdr_relay or window.record_relay
    recording = window.recording is not None
    choice = window.quality_buttons.get(window.quality)
    if choice and not choice.get_active():
        choice.set_active(True)
    for widget in window.quality_buttons.values():
        widget.set_sensitive(not relay and not recording)
    if window.record_sound_switch.get_active() != bool(window.include_hdmi_audio):
        window.record_sound_switch.set_active(bool(window.include_hdmi_audio))
    window.record_sound_switch.set_sensitive(not relay and not recording)
    window.change_folder.set_sensitive(not recording)
    window.recording_lock.set_visible(recording)
    window.folder_name.set_label(window.folder.name or str(window.folder))
    window.folder_name.set_tooltip_text(str(window.folder))
    device = window.capture_input_name
    window.device_label.set_label("Elgato 4K X" if device.endswith(" bridge") else device)


def input_selector(title, *, wrap=False):
    group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    caption = Gtk.Label(label=title, use_underline=True, xalign=0)
    dropdown = Gtk.DropDown.new_from_strings([])
    dropdown.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
    dropdown.set_hexpand(True)
    dropdown.set_enable_search(True)
    caption.set_mnemonic_widget(dropdown)
    dropdown.update_property([Gtk.AccessibleProperty.LABEL], [caption.get_text()])

    def setup(_factory, item):
        label = Gtk.Label(xalign=0, wrap=wrap)
        if wrap:
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        else:
            label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(24)
        item.set_child(label)

    def bind(_factory, item):
        label = item.get_child()
        name = item.get_item().get_string()
        label.set_text(name)
        label.set_tooltip_text(name)

    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", setup)
    factory.connect("bind", bind)
    dropdown.set_factory(factory)
    dropdown.set_list_factory(factory)
    group.append(caption)
    group.append(dropdown)
    return group, dropdown


CSS = """
.workspace, .capture-header {
    background: #0f1012; color: #e7e8ea; font-family: Inter, "Noto Sans", sans-serif; font-size: 13px;
}
.capture-header { border-bottom: 1px solid #1f2125; box-shadow: none; min-height: 44px; }
.capture-header button { color: #c9ccd1; }
.brand { font-weight: 600; }
.divider { min-width: 1px; min-height: 16px; background: #2a2d32; }
.dim { color: #9a9ea6; }
.muted { color: #5d626a; font-size: 12px; }
.mono { font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace; font-size: 12px; }

.preview { background: #000000; min-height: 180px; }
.monitor-empty { color: #5d626a; padding: 24px; }
.empty-title { color: #e7e8ea; font-size: 17px; font-weight: 600; }

.hud { background: alpha(#0f1012, 0.78); border-radius: 6px; padding: 6px 10px; }
.dot { min-width: 8px; min-height: 8px; border-radius: 99px; background: #5d626a; }
.dot.live { background: #4ade80; }
.dot.rec { background: #e5484d; }
.hdr { color: #f2c94c; }
.rec-text { color: #e5484d; font-weight: 600; }
.toast { background: alpha(#1b1d21, 0.94); border-radius: 8px; padding: 8px 14px; }

.transport { background: #131417; border-top: 1px solid #1f2125; min-height: 76px; padding: 0 20px; }
.transport button.flat { color: #e7e8ea; }
.transport button.ring {
    border-radius: 99px; min-width: 44px; min-height: 44px; padding: 0;
    border: 1px solid #2a2d32; background: transparent; color: #e7e8ea;
}
.transport button.ring:hover { background: #1b1d21; }
.transport button.ring:disabled { color: #5d626a; }
.record {
    border-radius: 99px; min-width: 52px; min-height: 52px; padding: 0;
    border: 2px solid #e7e8ea; background: transparent;
}
.record:hover { background: #1b1d21; }
.record-core { min-width: 40px; min-height: 40px; border-radius: 99px; background: #e5484d; }
.record.active { border-color: #e5484d; }
.record.active .record-core { min-width: 22px; min-height: 22px; border-radius: 4px; }
.record.saving .record-core { min-width: 22px; min-height: 22px; border-radius: 4px; background: #9a9ea6; }
.record:disabled { border-color: #3a3d43; }
.record:disabled .record-core { background: #3a3d43; }
.timer { color: #5d626a; }
.timer.running { color: #e7e8ea; }
.transport scale trough { background: #2a2d32; min-height: 4px; }
.transport scale highlight { background: #c9ccd1; }
.transport scale slider { min-width: 12px; min-height: 12px; background: #e7e8ea; box-shadow: none; }
levelbar.meter trough { background: #1f2125; min-height: 4px; border-radius: 2px; }
levelbar.meter block.filled { background: #4ade80; border-radius: 2px; }
levelbar.meter block.filled.full { background: #f2c94c; }
levelbar.meter block.empty { background: transparent; }

.controls-panel { background: #131417; color: #e7e8ea; border-left: 1px solid #1f2125; }
.panel-section { padding: 20px; }
.panel-section.source { padding-top: 24px; padding-bottom: 24px; }
.panel-section.separated { border-bottom: 1px solid #1f2125; }
.panel-title { font-weight: 600; }
.source-tile { min-width: 40px; min-height: 40px; border-radius: 10px; background: #1b1d21; color: #c9ccd1; }
.source-title { font-size: 15px; font-weight: 600; }
.controls-panel switch { background: #2a2d32; border: none; }
.controls-panel switch:checked { background: #3d8bfd; }
.controls-panel switch slider { background: #ffffff; box-shadow: none; }
.segmented { background: #0f1012; border-radius: 8px; padding: 3px; }
.segmented button {
    background: transparent; color: #9a9ea6; border: none; box-shadow: none;
    border-radius: 6px; min-height: 30px;
}
.segmented button:checked { background: #26292e; color: #e7e8ea; }
.segmented button:disabled { color: #5d626a; }
.segmented button:disabled:checked { background: #1b1d21; }
.controls-panel button.outline {
    background: transparent; border: 1px solid #2a2d32; color: #e7e8ea; border-radius: 6px; box-shadow: none;
}
.controls-panel button.outline:hover { background: #1b1d21; }
.controls-panel button.outline:disabled { border-color: #1f2125; color: #5d626a; }
.advanced { padding: 16px 20px; color: #9a9ea6; font-size: 12px; }
.advanced > title { color: #9a9ea6; }
.workspace button:focus-visible, .capture-header button:focus-visible {
    outline: 2px solid #3d8bfd; outline-offset: -2px;
}
"""
