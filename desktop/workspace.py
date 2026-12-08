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


def build_workspace(window):
    header = Gtk.HeaderBar()
    header.add_css_class("capture-header")
    title = text("OpenCapture", "brand")
    header.set_title_widget(title)
    header.pack_start(button("Library", "folder-videos-symbolic", window.show_library))
    window.panel_toggle = button("Controls", "sidebar-show-symbolic", window.sync_panel, toggle=True)
    header.pack_end(window.panel_toggle)
    window.set_titlebar(header)

    root = Gtk.Box(spacing=1)
    root.add_css_class("workspace")
    window.set_child(root)

    main = inset(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True), 16)
    root.append(main)
    window.picture = Gtk.Picture(hexpand=True, vexpand=True, can_shrink=True)
    window.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
    empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                    halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    empty.add_css_class("monitor-empty")
    icon = Gtk.Image.new_from_icon_name("video-display-symbolic")
    icon.set_pixel_size(32)
    empty.append(icon)
    window.empty_title = text("Checking the capture bridge…", "empty-title", wrap=True)
    window.hint = text("", "secondary", wrap=True)
    for label in (window.empty_title, window.hint):
        label.set_halign(Gtk.Align.CENTER)
        label.set_justify(Gtk.Justification.CENTER)
        empty.append(label)
    window.empty_preview = empty
    preview = Gtk.Overlay(child=window.picture, vexpand=True)
    preview.add_css_class("preview")
    preview.add_overlay(empty)
    main.append(preview)

    transport = Gtk.Box(spacing=8)
    transport.add_css_class("transport")
    window.record = Gtk.Button(label="Record", sensitive=False)
    window.record.add_css_class("record")
    window.record.set_tooltip_text("Start or stop recording (Ctrl+Shift+R)")
    window.record.connect("clicked", window.toggle_record)
    transport.append(window.record)
    window.snapshot = button("Snapshot", "camera-photo-symbolic", window.take_snapshot)
    window.snapshot.set_tooltip_text("Save a PNG snapshot (Ctrl+Shift+S)")
    window.snapshot.set_sensitive(False)
    transport.append(window.snapshot)
    window.record_stats = text("", "record-stats")
    transport.append(window.record_stats)
    transport.append(Gtk.Box(hexpand=True))
    window.fullscreen_button = button("Toggle fullscreen (F11)", "view-fullscreen-symbolic",
                                      window.toggle_fullscreen, icon_only=True)
    transport.append(window.fullscreen_button)
    main.append(transport)

    window.note = text("", "secondary", wrap=True)
    window.note.set_max_width_chars(65)
    window.note.set_selectable(True)
    main.append(window.note)

    sidebar = build_controls(window)
    window.controls_panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT)
    window.controls_panel.set_child(sidebar)
    root.append(window.controls_panel)
    window.panel_toggle.set_active(True)


def section(parent, title):
    block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    block.append(text(title, "section-title"))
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

    signal = section(panel, "Signal")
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
    levels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    meters = []
    for channel, description in (("L", "Left HDMI audio level"), ("R", "Right HDMI audio level")):
        row = Gtk.Box(spacing=8)
        row.append(Gtk.Label(label=channel, width_chars=2, xalign=0))
        meter = Gtk.LevelBar(min_value=0, max_value=1, hexpand=True, valign=Gtk.Align.CENTER)
        meter.update_property([Gtk.AccessibleProperty.LABEL], [description])
        row.append(meter)
        levels.append(row)
        meters.append(meter)
    window.audio_meters = tuple(meters)
    audio.append(levels)
    audio_row = Gtk.Box(spacing=8)
    window.listen = button("Monitor", "audio-volume-high-symbolic", window.toggle_monitor, toggle=True)
    window.listen.set_tooltip_text("Listen to HDMI audio without changing recorded volume")
    window.listen.set_sensitive(False)
    audio_row.append(window.listen)
    window.monitor_volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
    window.monitor_volume.set_hexpand(True)
    window.monitor_volume.set_draw_value(False)
    window.monitor_volume.set_value(window.listen_level)
    window.monitor_volume.update_property([Gtk.AccessibleProperty.LABEL], ["Monitoring volume"])
    window.monitor_volume.set_tooltip_text("Adjust HDMI playback volume")
    window.monitor_volume.connect("value-changed", window.adjust_monitor)
    audio_row.append(window.monitor_volume)
    audio.append(audio_row)

    recording = section(panel, "Recording")
    window.record_profile = text("", "secondary", wrap=True)
    recording.append(window.record_profile)
    window.destination_label = text("", "secondary", wrap=True)
    recording.append(window.destination_label)
    recording.append(button("Recording settings", "document-properties-symbolic", window.show_recording_settings))
    return scroll


CSS = """
.workspace { background: #202630; color: #f4f0e8; }
.capture-header { background: #252e3a; color: #f4f0e8; }
.brand { font-weight: 750; letter-spacing: 0.02em; }
.preview { background: #121720; border: 1px solid #49566a; border-radius: 6px; min-height: 180px; }
.monitor-empty { color: #b7c9d5; padding: 18px; }
.empty-title { color: #f4f0e8; font-size: 19px; font-weight: 700; }
.controls-panel { background: #2a3442; color: #f4f0e8; border-left: 1px solid #49566a; }
.section-title { font-weight: 750; font-size: 15px; }
.secondary { color: #b7c9d5; }
.transport { background: #2a3442; padding: 8px; border-radius: 6px; }
.record { background: #fc8d6a; color: #221410; font-weight: 750; min-width: 90px; padding: 6px 12px; }
.record:hover { background: #ffa78a; }
.record.active { background: #f4d0bd; }
.record:disabled { background: #465364; color: #e5e9ef; }
.record-stats { color: #f4d0bd; font-variant-numeric: tabular-nums; }
.controls-panel levelbar block.filled { background: #80dbc2; }
.workspace button:focus-visible, .capture-header button:focus-visible {
    outline: 2px solid #80dbc2; outline-offset: -2px;
}
"""
