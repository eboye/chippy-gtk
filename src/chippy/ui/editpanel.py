"""The sidebar in edit mode: the staged map edit (zones, room names and settings, cleaning
order, the "Use room settings" switch) with Cancel / Save to robot."""

from dataclasses import replace

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk  # noqa: E402

from ..core.mapedit import EditSession, MapZones, RoomSetting  # noqa: E402
from .sidebar import SUCTION, WATER  # noqa: E402

SETTINGS_UNKNOWN = (
    "Room settings from the robot couldn't be read, so they're locked and saving won't change them."
)
NOT_SUPPORTED = "Not supported on this model"
ZONES_UNKNOWN = "Zones on this map couldn't be read; editing them is off to protect them."
ZONE_TITLES = {
    "no_go": "No-go zone",
    "no_mop": "No-mop zone",
    "wall": "Wall",
    "hide": "Hidden area",
}
HIDDEN_AREA_INFO = "Kept on this computer only. The robot's map doesn't change."
ALREADY_NO_GO = "Already a no-go zone"
_ZONE_FIELD = {"no_go": "no_go", "no_mop": "no_mop", "wall": "walls", "hide": "hidden"}


def confirm(
    parent: Gtk.Widget,
    heading: str,
    body: str,
    accept: tuple[str, str],
    on_accept,
    cancel: tuple[str, str] = ("cancel", "Cancel"),
    destructive: bool = True,
    on_close=None,
    accept_on_return: bool = True,
) -> Adw.AlertDialog:
    """Ask before doing something. Return picks `accept` unless `accept_on_return` is False
    (then it picks `cancel`, like Escape)."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response(*cancel)
    dialog.add_response(*accept)
    dialog.chippy_responses = (cancel[0], accept[0])  # for alert_buttons()
    dialog.set_response_appearance(
        accept[0],
        Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED,
    )
    dialog.set_default_response(accept[0] if accept_on_return else cancel[0])
    dialog.set_close_response(cancel[0])

    def responded(_dialog, response):
        if on_close is not None:
            on_close()
        if response == accept[0]:
            on_accept()

    dialog.connect("response", responded)
    dialog.present(parent)
    return dialog


def alert_buttons(dialog: Adw.AlertDialog) -> dict[str, Gtk.Widget]:
    """Response id -> its button, for a dialog made by `confirm` (the test hook clicks them)."""
    labels = {dialog.get_response_label(r): r for r in getattr(dialog, "chippy_responses", ())}
    found: dict[str, Gtk.Widget] = {}

    def walk(widget):
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Button) and child.get_label() in labels:
                found[labels[child.get_label()]] = child
            walk(child)
            child = child.get_next_sibling()

    walk(dialog)
    return found


def mark_unsupported(
    widget: Gtk.Widget, unsupported: bool, why: str = NOT_SUPPORTED, default: str | None = None
) -> None:
    """Insensitive with `why` as its tooltip, or sensitive with its `default` tooltip."""
    widget.set_sensitive(not unsupported)
    widget.set_tooltip_text(why if unsupported else default)


class EditPanel(Gtk.Box):
    """Edits mutate `edited` (never `original`) and emit `changed`; the window redraws the
    map from `edited`. `leave` means the user is done (nothing to keep, or discarded)."""

    __gtype_name__ = "ChippyEditPanel"
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "leave": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "save": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.original: EditSession | None = None
        self.edited: EditSession | None = None
        self.profile = None
        self.room = 0  # the room shown in the room panel
        self.zone: tuple[str, int] | None = None
        self.tool: str | None = None
        self.alert: Adw.AlertDialog | None = None
        self._picks: list[int] = []  # rooms clicked so far in this Order pass
        self.shown: set[int] | None = None  # rooms on the map (None: all); the rest are hidden
        self._saving = False
        self._allowed = True
        self._updating = False

        self.content_stack = Gtk.Stack(
            vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE
        )
        loading = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, vexpand=True)
        loading.append(Adw.Spinner(width_request=32, height_request=32))
        self.content_stack.add_named(loading, "loading")
        body = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            margin_top=6,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.content_stack.add_named(body, "session")
        self.append(self.content_stack)

        self.info_label = Gtk.Label(
            label=SETTINGS_UNKNOWN, wrap=True, xalign=0, css_classes=["dim-label"], visible=False
        )
        body.append(self.info_label)
        self.zones_label = Gtk.Label(
            label=ZONES_UNKNOWN, wrap=True, xalign=0, css_classes=["dim-label"], visible=False
        )
        body.append(self.zones_label)

        general = Adw.PreferencesGroup()
        self.room_settings_row = Adw.SwitchRow(title="Use room settings")
        self.room_settings_row.connect("notify::active", self._on_room_settings)
        general.add(self.room_settings_row)
        body.append(general)

        self.zone_group = Adw.PreferencesGroup(visible=False)
        self.zone_row = Adw.ActionRow()
        self.zone_delete = Gtk.Button(
            icon_name="user-trash-symbolic",
            tooltip_text="Delete",
            valign=Gtk.Align.CENTER,
            css_classes=["flat"],
        )
        self.zone_delete.update_property([Gtk.AccessibleProperty.LABEL], ["Delete"])
        self.zone_delete.connect("clicked", lambda *_a: self.delete_zone())
        self.zone_row.add_suffix(self.zone_delete)
        self.zone_group.add(self.zone_row)
        # a hidden area only changes this computer: this also keeps the robot out of it
        self.zone_no_go = Adw.ButtonRow(
            title="Send to robot as no-go", start_icon_name="action-unavailable-symbolic"
        )
        self.zone_no_go.connect("activated", lambda *_a: self.hidden_to_no_go())
        self.zone_group.add(self.zone_no_go)
        body.append(self.zone_group)

        self.room_hint = Gtk.Label(
            label="Click a room on the map to change its name and settings.",
            wrap=True,
            xalign=0,
            css_classes=["dim-label"],
        )
        body.append(self.room_hint)
        self.room_group = Adw.PreferencesGroup(visible=False)
        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.connect("changed", self._on_name)
        self.suction_row = Adw.ComboRow(
            title="Suction", model=Gtk.StringList.new([s.title() for s in SUCTION])
        )
        self.suction_row.connect("notify::selected", self._on_setting)
        self.water_row = Adw.ComboRow(
            title="Mopping", model=Gtk.StringList.new([w.title() for w in WATER])
        )
        self.water_row.connect("notify::selected", self._on_setting)
        self.passes_row = Adw.SpinRow.new_with_range(1, 3, 1)
        self.passes_row.set_title("Passes")
        self.passes_row.set_digits(0)
        self.passes_row.connect("notify::value", self._on_setting)
        self.order_row = Adw.ActionRow(title="Cleaning order")
        for row in (
            self.name_row,
            self.suction_row,
            self.water_row,
            self.passes_row,
            self.order_row,
        ):
            self.room_group.add(row)
        body.append(self.room_group)

        self.reset_order_button = Gtk.Button(
            label="Reset order", halign=Gtk.Align.START, css_classes=["pill"], visible=False
        )
        self.reset_order_button.connect("clicked", lambda *_a: self.reset_order())
        body.append(self.reset_order_button)

    def build_actions(self) -> Gtk.Box:
        """Bottom bar (placed by the window in the sidebar's ToolbarView)."""
        bar = Gtk.Box(
            spacing=10,
            homogeneous=True,
            margin_top=10,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.cancel_button = Gtk.Button(label="Cancel", css_classes=["pill"])
        self.cancel_button.connect("clicked", lambda *_a: self.cancel())
        self.save_button = Gtk.Button(css_classes=["pill", "suggested-action"], sensitive=False)
        content = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        self.save_spinner = Adw.Spinner(visible=False)
        content.append(self.save_spinner)
        self.save_label = Gtk.Label(label="Save to robot")
        content.append(self.save_label)
        self.save_button.set_child(content)
        self.save_button.update_property([Gtk.AccessibleProperty.LABEL], ["Save to robot"])
        self.save_button.connect("clicked", lambda *_a: self.emit("save"))
        bar.append(self.cancel_button)
        bar.append(self.save_button)
        return bar

    # state -------------------------------------------------------------------
    @property
    def dirty(self) -> bool:
        if self.edited is None or self.original is None:
            return False
        return bool(self.edited.changes(self.original, self.profile))

    @property
    def saving(self) -> bool:
        return self._saving

    def begin(self) -> None:
        """Waiting for a session (entering edit mode, or after a merge or split)."""
        self.original = self.edited = None
        self.room, self.zone, self._picks = 0, None, []
        self.content_stack.set_visible_child_name("loading")
        self._update_actions()

    def set_session(
        self, original: EditSession, edited: EditSession, profile, shown: set[int] | None = None
    ) -> None:
        """Show a session (after a merge or split, `edited` comes from `carry_edits`).
        `shown`: the rooms on the map; the order position counts only those."""
        self.original, self.edited, self.profile = original, edited, profile
        self.shown = None if shown is None else set(shown)
        if self.room not in edited.names:
            self.room = 0
        self.zone, self._picks = None, []
        self.content_stack.set_visible_child_name("session")
        self.info_label.set_visible(not original.settings_known)
        self.zones_label.set_visible(not edited.zones_known)
        self.apply_unsupported()

    def set_tool(self, tool: str | None) -> None:
        self.tool = tool
        self._picks = []
        self.reset_order_button.set_visible(tool == "order")

    def set_saving(self, saving: bool) -> None:
        self._saving = saving
        self.save_spinner.set_visible(saving)
        self.content_stack.set_sensitive(not saving)
        self._update_actions()

    def set_allowed(self, allowed: bool) -> None:
        """Whether the robot accepts edits now (not while cleaning, offline, ...)."""
        self._allowed = allowed
        self._update_actions()

    def apply_unsupported(self) -> None:
        """Disable the controls of kinds the model lacks (their staged edits stay, but are not
        sent: `changes()` leaves those kinds out), of unreadable zones, and the per-room
        settings while the robot's settings are unknown (saving defaults would overwrite them)."""
        edited, original = self.edited, self.original
        if edited is None:
            return
        off = edited.unsupported
        mark_unsupported(self.name_row, "names" in off)
        for row in (self.suction_row, self.water_row, self.passes_row):
            if "settings" in off:
                mark_unsupported(row, True)
            else:  # unknown settings (the info label says so too)
                mark_unsupported(row, not original.settings_known, SETTINGS_UNKNOWN)
        mark_unsupported(self.room_settings_row, "room_settings" in off)
        mark_unsupported(self.reset_order_button, "order" in off)
        self._mark_zone_delete()
        self._sync()

    def _mark_zone_delete(self) -> None:
        """Delete for a robot zone: off when the robot refused zones or they weren't read."""
        edited = self.edited
        if "zones" in edited.unsupported:
            mark_unsupported(self.zone_delete, True)
        else:
            mark_unsupported(self.zone_delete, not edited.zones_known, ZONES_UNKNOWN, "Delete")

    def mark_saved(self, kinds) -> None:
        """`kinds` reached the robot (the rest of the save failed): they are the original now."""
        if self.original is None or self.edited is None or not kinds:
            return
        self.original = self.original.saved(self.edited, kinds)
        self._sync()

    # edits -------------------------------------------------------------------
    def pick_room(self, seg: int) -> None:
        """A room clicked with Select (show it) or Order (also place it next)."""
        edited = self.edited
        if edited is None or seg not in edited.names:
            return
        self.room = seg
        if self.tool == "order" and seg not in self._picks and "order" not in edited.unsupported:
            self._picks.append(seg)
            edited.order = self._picks + [s for s in edited.order if s not in self._picks]
            self._changed()
            return
        self._sync()

    def reset_order(self) -> None:
        if self.edited is None:
            return
        self.edited.order = list(self.original.order)
        self._picks = []
        self._changed()

    def set_zone(self, zone: tuple[str, int] | None) -> None:
        self.zone = zone
        self._sync()

    def set_zones(self, zones: MapZones) -> None:
        if self.edited is None:
            return
        if not self.edited.zones_locked:
            self.edited.zones = zones
        else:  # read-only robot zones: the map redraws the staged ones; hidden areas are ours
            self.edited.zones = replace(self.edited.zones, hidden=zones.hidden)
        self._changed()

    def delete_zone(self) -> None:
        if self.edited is None or self.zone is None:
            return
        kind, index = self.zone
        if self.edited.zones_locked and kind != "hide":
            return
        field = _ZONE_FIELD[kind]
        items = list(getattr(self.edited.zones, field))
        if 0 <= index < len(items):
            del items[index]
            self.edited.zones = replace(self.edited.zones, **{field: tuple(items)})
        self.zone = None
        self._changed()

    def hidden_to_no_go(self) -> None:
        """Stage a no-go zone over the selected hidden area (which stays hidden); Save sends
        it with the rest of the robot's zones."""
        if self.edited is None or self.zone is None or self.zone[0] != "hide":
            return
        zones, index = self.edited.zones, self.zone[1]
        if self.edited.zones_locked or not 0 <= index < len(zones.hidden):
            return
        area = zones.hidden[index]
        if area in zones.no_go:
            return
        self.edited.zones = replace(zones, no_go=(*zones.no_go, area))
        self._changed()

    def _mark_zone_no_go(self) -> None:
        edited = self.edited
        if "zones" in edited.unsupported:
            mark_unsupported(self.zone_no_go, True)
        elif not edited.zones_known:
            mark_unsupported(self.zone_no_go, True, ZONES_UNKNOWN)
        else:
            area = edited.zones.hidden[self.zone[1]]
            mark_unsupported(self.zone_no_go, area in edited.zones.no_go, ALREADY_NO_GO)

    def cancel(self) -> None:
        """Cancel (or the Edit toggle switched off): ask first when there are changes."""
        if self._saving or self.alert is not None:
            return
        if not self.dirty:
            self.emit("leave")
            return

        def closed():
            self.alert = None

        self.alert = confirm(
            self,
            "Discard changes?",
            "Your edits haven't been saved to the robot.",
            ("discard", "Discard"),
            self.discard,
            cancel=("keep", "Keep editing"),
            on_close=closed,
            accept_on_return=False,  # Return never discards: that takes a click on Discard
        )

    def discard(self) -> None:
        if self.original is not None:
            self.edited = self.original.copy()
            self._sync()
        self.emit("leave")

    def _on_room_settings(self, row, _pspec) -> None:
        if self._updating or self.edited is None:
            return
        self.edited.use_room_settings = row.get_active()
        self._changed()

    def _on_name(self, row) -> None:
        if self._updating or self.edited is None or not self.room:
            return
        self.edited.names[self.room] = row.get_text()
        self._changed()

    def _on_setting(self, *_args) -> None:
        if self._updating or self.edited is None or not self.room:
            return
        if not self.original.settings_known or "settings" in self.edited.unsupported:
            return
        suction, water = self.suction_row.get_selected(), self.water_row.get_selected()
        if suction >= len(SUCTION) or water >= len(WATER):
            return
        self.edited.settings[self.room] = RoomSetting(
            SUCTION[suction], WATER[water], int(self.passes_row.get_value())
        )
        self._changed()

    def _changed(self) -> None:
        self._sync()
        self.emit("changed")

    # widgets -----------------------------------------------------------------
    def _sync(self) -> None:
        """Show `edited` in the widgets (without feeding the changes back)."""
        self._updating = True
        try:
            self._sync_widgets()
        finally:
            self._updating = False
        self._update_actions()

    def _sync_widgets(self) -> None:
        edited = self.edited
        if edited is None:
            return
        self.room_settings_row.set_active(edited.use_room_settings)
        items = getattr(edited.zones, _ZONE_FIELD[self.zone[0]]) if self.zone else ()
        if self.zone is not None and self.zone[1] < len(items):
            hide = self.zone[0] == "hide"
            self.zone_row.set_title(ZONE_TITLES[self.zone[0]])
            self.zone_row.set_subtitle(HIDDEN_AREA_INFO if hide else "")
            if hide:  # Chippy's own: deletable even while the robot's zones are read-only
                mark_unsupported(self.zone_delete, False, default="Delete")
                self._mark_zone_no_go()
            else:
                self._mark_zone_delete()
            self.zone_no_go.set_visible(hide)
            self.zone_group.set_visible(True)
        else:
            self.zone = None
            self.zone_group.set_visible(False)
        seg = self.room
        self.room_group.set_visible(bool(seg))
        self.room_hint.set_visible(not seg)
        if not seg:
            return
        name = edited.names.get(seg, "")
        self.room_group.set_title(name.strip() or self.original.names.get(seg, ""))
        if self.name_row.get_text() != name:
            self.name_row.set_text(name)
        setting = edited.settings.get(seg)
        if setting is not None:
            if setting.suction in SUCTION:
                self.suction_row.set_selected(SUCTION.index(setting.suction))
            if setting.water in WATER:
                self.water_row.set_selected(WATER.index(setting.water))
            self.passes_row.set_value(setting.passes)
        order = [s for s in edited.order if self.shown is None or s in self.shown]
        if seg in order:
            self.order_row.set_subtitle(f"{order.index(seg) + 1} of {len(order)}")
        else:
            self.order_row.set_subtitle("")

    def _update_actions(self) -> None:
        if not hasattr(self, "save_button"):
            return
        self.save_button.set_sensitive(self.dirty and not self._saving and self._allowed)
        # only hidden areas changed: nothing goes to the robot
        kinds = (
            [e.kind for e in self.edited.changes(self.original, self.profile)]
            if self.edited is not None and self.original is not None
            else []
        )
        label = "Save" if kinds == ["hidden_areas"] else "Save to robot"
        self.save_label.set_label(label)
        self.save_button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        # not while a save runs, nor while a session loads (also during a merge or split)
        self.cancel_button.set_sensitive(not self._saving and self.edited is not None)
