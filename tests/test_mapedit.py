import base64
import json
from dataclasses import replace

from chippy.core.mapedit import (
    DEFAULT_SETTING,
    EditSession,
    Line,
    MapEdit,
    MapZones,
    Rect,
    RoomSetting,
    are_neighbours,
    carry_edits,
    merge_payload,
    parse_cleanset,
    remap_after_merge,
    remap_after_split,
    save_failure_text,
    split_payload,
)
from chippy.core.profiles import R2209


def test_rect_normalises():
    assert Rect.of(500, 900, -100, 200) == Rect(-100, 200, 500, 900)


def test_zones_parse_r2209_empty_and_filled():
    assert MapZones.parse({"line": [], "rect": [], "mop": []}) == MapZones()
    vw = {"line": [[0, 0, 1000, 0]], "rect": [[300, 400, 100, 0]], "mop": [[1, 2, 3, 4]]}
    zones = MapZones.parse(vw)
    assert zones.walls == (Line(0, 0, 1000, 0),)
    assert zones.no_go == (Rect(100, 0, 300, 400),)
    assert zones.no_mop == (Rect(1, 2, 3, 4),)


def test_zones_parse_skips_junk():
    assert MapZones.parse(None) == MapZones()
    assert MapZones.parse({"rect": [[1, 2, 3]], "line": ["x"], "mop": 5}) == MapZones()


def test_zones_known_only_when_everything_was_read():
    assert MapZones.read({"line": [], "rect": [], "mop": []}) == (MapZones(), True)
    assert MapZones.read({"rect": [[0, 0, 500, 500]]})[1] is True  # absent lists are empty
    assert MapZones.read(None)[1] is False
    assert MapZones.read([])[1] is False
    zones, known = MapZones.read({"rect": [[0, 0, 500, 500], [1, 2, 3]], "line": []})
    assert zones.no_go == (Rect(0, 0, 500, 500),) and known is False
    assert MapZones.read({"line": [], "rect": [], "mop": 5})[1] is False


def test_zones_payload_is_the_complete_set():
    zones = MapZones(no_go=(Rect(0, 0, 500, 500),), walls=(Line(1, 2, 3, 4),))
    assert zones.payload() == {
        "vw": {"line": [[1, 2, 3, 4]], "rect": [[0, 0, 500, 500]], "mop": []}
    }


def test_parse_cleanset_from_a_live_frame():
    settings, order = parse_cleanset(
        {"1": [1, 4, 1, 2, -1], "2": [3, 2, 2, 1, -1], "x": [0]}, R2209
    )
    assert settings == {
        1: RoomSetting("standard", "high", 1),
        2: RoomSetting("turbo", "low", 2),
    }
    assert order == [2, 1]
    assert parse_cleanset("not a dict", R2209) is None
    # ids as decode_map takes them: decimal digits only, 0 < id < 2**32
    junk = {"0": [1, 1, 1], "²": [1, 1, 1], str(2**32): [1, 1, 1], "3": [1, 1, 1]}
    assert set(parse_cleanset(junk, R2209)[0]) == {3}
    assert parse_cleanset(json.dumps({"1": [0, 3, 1, 1]}), R2209)[0] == {
        1: RoomSetting("quiet", "medium", 1)
    }


def test_room_mopping_uses_the_per_room_scale():
    """Live-verified on the r2209: a room stored with mopping 2 shows as "Low water" in the
    Xiaomi Home app and 3 as "Medium water" (the water property's scale is one lower)."""
    settings, _ = parse_cleanset({"4": [2, 2, 1, 1, -1], "2": [1, 3, 2, 2, -1]}, R2209)
    assert settings[4] == RoomSetting("strong", "low", 1)
    assert settings[2] == RoomSetting("standard", "medium", 2)
    assert [R2209.room_water_value(n) for n in ("low", "medium", "high")] == [2, 3, 4]
    # the room-clean command takes the water property's scale
    params = R2209.room_clean_params([4], "standard", "high", settings)
    assert json.loads(params[1]["value"]) == {"selects": [[4, 1, 2, 1, 1]]}


def _session(**kw):
    base = dict(
        map_id=7,
        zones=MapZones(),
        names={1: "Kitchen", 2: "Bath"},
        settings={1: DEFAULT_SETTING, 2: DEFAULT_SETTING},
        order=[1, 2],
        use_room_settings=False,
        settings_known=True,
    )
    base.update(kw)
    return EditSession(**base)


def test_carry_edits_onto_a_fresh_session_after_a_merge_or_split():
    before = _session(
        names={1: "Kitchen", 2: "Bath", 3: "Hall"},
        settings={s: DEFAULT_SETTING for s in (1, 2, 3)},
        order=[1, 2, 3],
    )
    edited = before.copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    edited.names[1] = "Cook room"
    edited.names[3] = "Corridor"  # room 3 goes away
    edited.settings[2] = RoomSetting("turbo", "high", 3)
    edited.order = [3, 2, 1]
    edited.use_room_settings = True
    edited.unsupported.add("names")
    # the robot merged 3 into 2 and split 1 (new room 4)
    fresh = _session(
        names={1: "Kitchen", 2: "Bath", 4: "Kitchen 2"},
        settings={1: DEFAULT_SETTING, 2: DEFAULT_SETTING, 4: RoomSetting("quiet", "low", 1)},
        order=[1, 2, 4],
    )
    carried = carry_edits(before, edited, fresh)
    assert carried is not fresh and fresh.names[1] == "Kitchen"  # the original stays as is
    assert carried.zones == edited.zones
    assert carried.names == {1: "Cook room", 2: "Bath", 4: "Kitchen 2"}
    assert carried.settings[2] == RoomSetting("turbo", "high", 3)
    assert carried.settings[4] == RoomSetting("quiet", "low", 1)
    assert carried.order == [2, 1, 4]  # survivors in the edited order, new rooms after
    assert carried.use_room_settings is True
    assert carried.unsupported == {"names"}


def test_carry_edits_keeps_the_fresh_values_where_nothing_was_edited():
    before = _session()
    fresh = _session(names={1: "Kitchen", 2: "Bathroom"}, order=[2, 1])
    carried = carry_edits(before, before.copy(), fresh)
    assert carried == fresh


def test_no_changes_no_edits():
    s = _session()
    assert s.changes(s.copy(), R2209) == []


def test_changes_in_fixed_order_with_exact_payloads():
    before = _session()
    after = before.copy()
    after.zones = MapZones(no_mop=(Rect(0, 0, 400, 400),))
    after.names[2] = "Bathroom"
    after.settings[1] = RoomSetting("turbo", "low", 2)
    after.order = [2, 1]
    after.use_room_settings = True
    edits = after.changes(before, R2209)
    assert [e.kind for e in edits] == ["zones", "names", "settings", "order", "room_settings"]
    assert edits[0].payload == {"vw": {"line": [], "rect": [], "mop": [[0, 0, 400, 400]]}}
    name = base64.b64encode(b"Bathroom").decode()
    assert edits[1].payload == {
        "nsr": {"2": {"name": name, "type": 0, "index": 0}},
        "mapid": 7,
    }
    # mopping on the per-room scale: low = 2, medium = 3
    assert edits[2].payload == {"customeClean": [[1, 3, 2, 2], [2, 1, 3, 1]]}
    assert edits[3].payload == {"cleanOrder": [2, 1]}
    assert edits[4] == MapEdit("room_settings", None, True)


def test_unknown_settings_are_never_sent_unless_changed():
    """The robot's switch on, its cleanset unreadable: nothing to save at the start, and a
    zone-only edit sends only the zones (defaults would overwrite every room's settings)."""
    before = _session(settings_known=False, use_room_settings=True)
    assert before.copy().changes(before, R2209) == []
    after = before.copy()
    after.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    assert [e.kind for e in after.changes(before, R2209)] == ["zones"]
    after.use_room_settings = False
    assert [e.kind for e in after.changes(before, R2209)] == ["zones", "room_settings"]


def test_no_settings_step_from_empty_settings():
    before = _session(settings={}, order=[])
    after = before.copy()
    after.settings = {}
    assert after.changes(_session(), R2209) == []


def test_unsupported_and_unreadable_kinds_are_not_sent_but_kept():
    before = _session()
    after = before.copy()
    after.zones = MapZones(no_mop=(Rect(0, 0, 400, 400),))
    after.names[2] = "Bathroom"
    after.order = [2, 1]
    after.unsupported = {"names", "order"}
    assert [e.kind for e in after.changes(before, R2209)] == ["zones"]
    assert after.names[2] == "Bathroom" and after.order == [2, 1]
    after.zones_known = False
    assert after.zones_locked and after.changes(before, R2209) == []


def test_saved_advances_the_original_for_completed_kinds():
    before = _session()
    after = before.copy()
    after.zones = MapZones(no_mop=(Rect(0, 0, 400, 400),))
    after.names[2] = " Bathroom "
    after.order = [2, 1]
    original = before.saved(after, ["zones", "names"])
    assert original.zones == after.zones and original.names[2] == "Bathroom"
    assert before.names[2] == "Bath"  # a copy
    assert [e.kind for e in after.changes(original, R2209)] == ["order"]


def test_hidden_areas_are_a_local_step_never_in_the_robots_zones():
    before = _session(zones=MapZones(no_go=(Rect(0, 0, 500, 500),)))
    after = before.copy()
    after.zones = replace(before.zones, hidden=(Rect(1000, 1000, 2000, 2000),))
    assert after.changes(before, R2209) == [MapEdit("hidden_areas", None)]
    after.zones = replace(after.zones, no_mop=(Rect(0, 0, 400, 400),))
    edits = after.changes(before, R2209)
    assert [e.kind for e in edits] == ["zones", "hidden_areas"]
    assert edits[0].payload == {
        "vw": {"line": [], "rect": [[0, 0, 500, 500]], "mop": [[0, 0, 400, 400]]}
    }
    # read-only robot zones never stop the hidden areas
    after.zones_known = False
    assert [e.kind for e in after.changes(before, R2209)] == ["hidden_areas"]


def test_saved_advances_zones_and_hidden_areas_separately():
    before = _session()
    after = before.copy()
    after.zones = MapZones(no_mop=(Rect(0, 0, 400, 400),), hidden=(Rect(0, 0, 900, 900),))
    only_zones = before.saved(after, ["zones"])
    assert only_zones.zones == MapZones(no_mop=(Rect(0, 0, 400, 400),))
    assert [e.kind for e in after.changes(only_zones, R2209)] == ["hidden_areas"]
    only_hidden = before.saved(after, ["hidden_areas"])
    assert only_hidden.zones == MapZones(hidden=(Rect(0, 0, 900, 900),))
    assert [e.kind for e in after.changes(only_hidden, R2209)] == ["zones"]
    assert save_failure_text(RuntimeError("x"), "zones", ["hidden_areas"]) == (
        "Saved hidden areas; zones failed: x"
    )


def test_save_failure_text_names_the_failed_and_the_completed_steps():
    err = RuntimeError("the robot refused the map change (code -1)")
    assert save_failure_text(err, "names", ["zones"]) == (
        "Saved zones; room names failed: the robot refused the map change (code -1)"
    )
    assert save_failure_text(err, "order", ["zones", "names", "settings"]).startswith(
        "Saved zones, room names and room settings; cleaning order failed: "
    )
    assert save_failure_text(err, "room_settings", []) == (
        "Saving Use room settings failed: the robot refused the map change (code -1)"
    )
    assert save_failure_text(err, None, []) == f"Saving failed: {err}"


def test_are_neighbours():
    nei = {1: frozenset({4}), 2: frozenset({4}), 4: frozenset({1, 2})}
    assert are_neighbours(nei, 1, 4) and are_neighbours(nei, 4, 2)
    assert not are_neighbours(nei, 1, 2)
    assert are_neighbours({}, 1, 2)  # no data: any pair
    assert are_neighbours(nei, 7, 8)  # no data on either room


def test_merge_split_payloads():
    assert merge_payload(7, 3, 4) == {"msr": [3, 4], "mapid": 7}
    assert split_payload(7, 5, Line(0, 10, 900, 10)) == {"dsrid": [0, 10, 900, 10, 5], "mapid": 7}


def test_remap_names():
    names = {1: "Kitchen", 2: "Bath", 3: "Hall"}
    assert remap_after_merge(names, kept=2, removed=3) == {1: "Kitchen", 2: "Bath"}
    assert remap_after_split(names, seg=2, new_ids={11}) == {
        1: "Kitchen",
        2: "Bath",
        3: "Hall",
        11: "Bath 2",
    }


def test_zones_close_to_allows_the_robots_rounding():
    drawn = MapZones(
        no_go=(Rect(112, 238, 1012, 1137),),
        no_mop=(Rect(0, 0, 500, 500), Rect(2000, 2000, 2600, 2600)),
        walls=(Line(1000, 4020, 2013, 4020),),
    )
    stored = MapZones(
        no_go=(Rect(100, 250, 1000, 1150),),
        no_mop=(Rect(2000, 2000, 2600, 2600), Rect(0, 0, 500, 500)),  # another order
        walls=(Line(2000, 4000, 1000, 4000),),  # drawn the other way round
    )
    assert drawn.close_to(stored) and stored.close_to(drawn)
    assert MapZones().close_to(MapZones())


def test_zones_close_to_rejects_real_differences():
    zone = MapZones(no_go=(Rect(0, 0, 1000, 1000),))
    assert not zone.close_to(MapZones(no_go=(Rect(0, 0, 1000, 1060),)))  # 60 mm off
    assert not zone.close_to(MapZones())  # a zone missing
    assert not zone.close_to(MapZones(no_mop=(Rect(0, 0, 1000, 1000),)))  # another kind
    assert not zone.close_to(zone.__class__(no_go=zone.no_go * 2))  # an extra one
