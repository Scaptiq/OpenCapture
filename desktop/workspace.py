"""GTK capture workspace and visual hierarchy."""

from gi.repository import Gtk, Pango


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


def build_workspace(window):
    header = Gtk.HeaderBar()
    header.add_css_class("capture-header")
    header.set_title_widget(text("OpenCapture", "brand"))
    header.pack_start(button("Library", "folder-videos-symbolic", window.show_library))
    window.panel_toggle = button("Settings", "emblem-system-symbolic", window.sync_panel, toggle=True)
    header.pack_end(window.panel_toggle)
    window.set_titlebar(header)

    root = Gtk.Box()
    root.add_css_class("workspace")
    window.set_child(root)

    stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
    root.append(stage)

    # The live picture fills the stage. Status and controls float above it.
    window.picture = Gtk.Picture(hexpand=True, vexpand=True, can_shrink=True)
    window.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
    preview = Gtk.Overlay(child=window.picture, vexpand=True)
    preview.add_css_class("preview")

    empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                    halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    empty.add_css_class("monitor-empty")
    icon = Gtk.Image.new_from_icon_name("video-display-symbolic")
    icon.set_pixel_size(48)
    empty.append(icon)
    window.empty_title = text("Checking the capture bridge…", "empty-title", wrap=True)
    window.hint = text("", "secondary", wrap=True)
    for label in (window.empty_title, window.hint):
        label.set_halign(Gtk.Align.CENTER)
        label.set_justify(Gtk.Justification.CENTER)
        empty.append(label)
    window.empty_preview = empty
    preview.add_overlay(empty)

    badge = inset(overlay_box("signal-badge", Gtk.Align.START, Gtk.Align.START), 14)
    window.signal_dot = Gtk.Box(valign=Gtk.Align.CENTER)
    window.signal_dot.add_css_class("signal-dot")
    badge.append(window.signal_dot)
    window.signal_badge = text("No signal", "signal-text")
    badge.append(window.signal_badge)
    window.dynamic_range_badge = text("", "range-chip")
    window.dynamic_range_badge.set_visible(False)
    badge.append(window.dynamic_range_badge)
    preview.add_overlay(badge)

    recording = inset(overlay_box("recording-badge", Gtk.Align.END, Gtk.Align.START), 14)
    recording_dot = Gtk.Box(valign=Gtk.Align.CENTER)
    recording_dot.add_css_class("recording-dot")
    recording.append(recording_dot)
    window.record_stats = text("", "record-stats")
    recording.append(window.record_stats)
    window.recording_badge = recording
    recording.set_visible(False)
    preview.add_overlay(recording)
    stage.append(preview)

    transport = Gtk.CenterBox()
    transport.add_css_class("transport")
    left = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
    window.listen = button("Monitor HDMI audio", "audio-volume-high-symbolic", window.toggle_monitor,
                           toggle=True, icon_only=True)
    window.listen.set_tooltip_text("Listen to HDMI audio without changing recorded volume")
    window.listen.set_sensitive(False)
    window.listen.set_valign(Gtk.Align.CENTER)
    left.append(window.listen)
    window.monitor_volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
    window.monitor_volume.set_size_request(120, -1)
    window.monitor_volume.set_draw_value(False)
    window.monitor_volume.set_value(window.listen_level)
    window.monitor_volume.update_property([Gtk.AccessibleProperty.LABEL], ["Monitoring volume"])
    window.monitor_volume.set_tooltip_text("Adjust HDMI playback volume")
    window.monitor_volume.connect("value-changed", window.adjust_monitor)
    left.append(window.monitor_volume)
    levels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, valign=Gtk.Align.CENTER)
    meters = []
    for description in ("Left HDMI audio level", "Right HDMI audio level"):
        meter = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER)
        meter.set_size_request(90, -1)
        meter.update_property([Gtk.AccessibleProperty.LABEL], [description])
        levels.append(meter)
        meters.append(meter)
    window.audio_meters = tuple(meters)
    left.append(levels)
    transport.set_start_widget(left)

    center = Gtk.Box(spacing=14, valign=Gtk.Align.CENTER)

    def round_shape(widget):
        widget.set_halign(Gtk.Align.CENTER)
        widget.set_valign(Gtk.Align.CENTER)
        return widget

    window.snapshot = button("Snapshot (Ctrl+Shift+S)", "camera-photo-symbolic", window.take_snapshot,
                             icon_only=True)
    window.snapshot.add_css_class("round")
    window.snapshot.set_sensitive(False)
    center.append(round_shape(window.snapshot))
    window.record = Gtk.Button(sensitive=False)
    window.record.add_css_class("record")
    window.record.set_child(Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, css_classes=["record-core"]))
    window.record.update_property([Gtk.AccessibleProperty.LABEL], ["Record"])
    window.record.set_tooltip_text("Start or stop recording (Ctrl+Shift+R)")
    window.record.connect("clicked", window.toggle_record)
    center.append(round_shape(window.record))
    window.fullscreen_button = button("Toggle fullscreen (F11)", "view-fullscreen-symbolic",
                                      window.toggle_fullscreen, icon_only=True)
    window.fullscreen_button.add_css_class("round")
    center.append(round_shape(window.fullscreen_button))
    transport.set_center_widget(center)

    window.note = text("", "note", wrap=True)
    window.note.set_max_width_chars(48)
    window.note.set_selectable(True)
    window.note.set_valign(Gtk.Align.CENTER)
    transport.set_end_widget(window.note)
    stage.append(transport)

    sidebar = build_controls(window)
    window.controls_panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT)
    window.controls_panel.set_child(sidebar)
    root.append(window.controls_panel)
    window.panel_toggle.set_active(True)


def section(parent, title):
    block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    block.append(text(title.upper(), "section-title"))
    parent.append(block)
    return block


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


def build_controls(window):
    panel = inset(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20), 16)
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_width=232)
    scroll.add_css_class("controls-panel")
    scroll.set_child(panel)

    signal = section(panel, "Input")
    selector, window.capture_input = input_selector("_Capture input")
    signal.append(selector)
    window.capture_mode_control, window.capture_mode = input_selector("Capture _mode", wrap=True)
    window.capture_mode.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
    window.capture_mode.set_tooltip_text("Resolution, frame rate, and video format requested from the capture device")
    signal.append(window.capture_mode_control)
    window.status = text("Looking for the bridge", wrap=True)
    window.signal_detail = text("", "secondary", wrap=True)
    signal.append(window.status)
    signal.append(window.signal_detail)

    preview_control = Gtk.Box(spacing=8)
    preview_label = Gtk.Label(label="_Preview rate", use_underline=True, xalign=0, hexpand=True)
    preview_rate = Gtk.DropDown.new_from_strings([f"{rate} fps" for rate in PREVIEW_RATES])
    preview_rate.set_selected(PREVIEW_RATES.index(window.preview_rate))
    preview_rate.update_property([Gtk.AccessibleProperty.LABEL], ["Preview rate"])
    preview_rate.set_tooltip_text("Maximum frame rate for the live preview")
    preview_label.set_mnemonic_widget(preview_rate)

    def preview_changed(widget, _property):
        index = widget.get_selected()
        if index < len(PREVIEW_RATES):
            window.set_preview_rate(PREVIEW_RATES[index])

    preview_rate.connect("notify::selected", preview_changed)
    preview_control.append(preview_label)
    preview_control.append(preview_rate)
    signal.append(preview_control)
    status_actions = Gtk.Box(spacing=6)
    status_actions.append(button("Diagnostics", "dialog-information-symbolic", window.show_diagnostics))
    signal.append(status_actions)
    window.device_settings = button("Device settings", "preferences-system-symbolic", window.show_device_settings)
    signal.append(window.device_settings)

    audio = section(panel, "HDMI audio")
    window.audio_input_control, window.audio_input = input_selector("_Audio input")
    audio.append(window.audio_input_control)
    window.audio_status = text("Waiting for audio", "secondary", wrap=True)
    audio.append(window.audio_status)
    recording = section(panel, "Recording")
    window.record_profile = text("", "secondary", wrap=True)
    recording.append(window.record_profile)
    window.destination_label = text("", "secondary", wrap=True)
    recording.append(window.destination_label)
    recording.append(button("Recording settings", "document-properties-symbolic", window.show_recording_settings))
    return scroll


CSS = """
.workspace, .capture-header { background: #0b0d10; color: #eef1f5; }
.capture-header { border-bottom: 1px solid #1d2128; box-shadow: none; }
.brand { font-weight: 750; letter-spacing: 0.04em; }
.preview { background: #000000; min-height: 180px; }
.monitor-empty { color: #9aa4b2; padding: 24px; }
.empty-title { color: #eef1f5; font-size: 20px; font-weight: 700; }
.secondary { color: #9aa4b2; }

.signal-badge, .recording-badge {
    background: alpha(#0b0d10, 0.72); border-radius: 8px; padding: 6px 12px;
}
.signal-text { font-weight: 700; font-variant-numeric: tabular-nums; }
.signal-dot, .recording-dot { min-width: 9px; min-height: 9px; border-radius: 99px; }
.signal-dot { background: #5b6472; }
.signal-dot.live { background: #3ccf7a; }
.range-chip {
    font-size: 11px; font-weight: 800; letter-spacing: 0.06em; padding: 1px 7px;
    border-radius: 4px; background: #262b33; color: #c9d1dc;
}
.range-chip.hdr { background: #f5c451; color: #1a1406; }
.recording-dot { background: #e5484d; }
.record-stats { color: #eef1f5; font-weight: 700; font-variant-numeric: tabular-nums; }

.transport { background: #12151a; border-top: 1px solid #1d2128; padding: 10px 16px; }
.transport button.round, .transport button.toggle {
    border-radius: 99px; min-width: 40px; min-height: 40px; padding: 0;
    background: #1d2128; color: #eef1f5;
}
.transport button.round:hover, .transport button.toggle:hover { background: #2a303a; }
.transport button.toggle:checked { background: #3d8bfd; color: #ffffff; }
.record {
    border-radius: 99px; min-width: 58px; min-height: 58px; padding: 0;
    background: #eef1f5; border: 3px solid #eef1f5;
}
.record:hover { background: #ffffff; }
.record-core { min-width: 24px; min-height: 24px; border-radius: 99px; background: #e5484d; }
.record.active .record-core { min-width: 20px; min-height: 20px; border-radius: 4px; }
.record.saving .record-core { background: #9aa4b2; border-radius: 4px; }
.record:disabled { background: #2a303a; border-color: #2a303a; }
.record:disabled .record-core { background: #5b6472; }
.note { color: #9aa4b2; font-size: 12px; }
.transport levelbar block.filled { background: #3ccf7a; }
.transport levelbar block.filled.full { background: #f5c451; }
.transport scale highlight { background: #3d8bfd; }

.controls-panel { background: #12151a; color: #eef1f5; border-left: 1px solid #1d2128; }
.section-title {
    font-size: 11px; font-weight: 800; letter-spacing: 0.08em; color: #9aa4b2;
}
.controls-panel button { background: #1d2128; color: #eef1f5; }
.controls-panel button:hover { background: #2a303a; }
.workspace button:focus-visible, .capture-header button:focus-visible {
    outline: 2px solid #3d8bfd; outline-offset: -2px;
}
"""
