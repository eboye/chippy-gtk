import json
from dataclasses import replace

import pytest
from gi.repository import GLib

from chippy.controller import (
    MAP_PENDING,
    MAP_WAIT_INTERVAL,
    MAP_WAIT_LIMIT,
    OFFLINE_ERROR,
    MapNotUpdated,
    ThreadRunner,
    VacuumController,
    next_interval,
)
from chippy.core.cloud import CloudSessionExpired
from chippy.core.device import DeviceError
from chippy.core.fake import FakeMap, FakeVacuum, _cell_mm, build_fake_payload, fake_saved_payload
from chippy.core.mapedit import Line, MapZones, Rect, RoomSetting, rename_payload
from chippy.core.profiles import R2209
from chippy.mapmodel import room_areas
from chippy.store import MapCache, RoomStore


class InlineRunner:
    def run(self, func, callback):
        try:
            result, error = func(), None
        except Exception as err:  # noqa: BLE001
            result, error = None, err
        callback(result, error)

    def shutdown(self):
        pass


class ManualScheduler:
    def __init__(self):
        self.pending = []

    def call_later(self, seconds, fn, name="poll"):
        self.pending.append((seconds, fn, name))
        return len(self.pending)

    def cancel(self, handle):
        self.pending[handle - 1] = (None, None, None)

    def armed(self, name):
        return [p for p in self.pending if p[1] and p[2] == name]

    def fire_named(self, name):
        """Fire the latest pending timer called `name`; drop the older ones. Returns its delay."""
        seconds, fn, _ = self.armed(name)[-1]
        self.pending = [(None, None, None) if p[2] == name else p for p in self.pending]
        fn()
        return seconds

    def fire(self):
        return self.fire_named("poll")


@pytest.fixture
def parts(tmp_path):
    return dict(
        rooms=RoomStore(tmp_path / "rooms.json", legacy=tmp_path / "none.json"),
        map_cache=MapCache(tmp_path / "map.payload"),
    )


def make(
    parts,
    vacuum=None,
    fetch=build_fake_payload,
    clock=lambda: 0.0,
    fetch_cleanset=None,
    relocate=None,
):
    sched = ManualScheduler()
    ctl = VacuumController(
        vacuum or FakeVacuum(),
        R2209,
        parts["rooms"],
        parts["map_cache"],
        fetch,
        runner=InlineRunner(),
        scheduler=sched,
        clock=clock,
        fetch_cleanset=fetch_cleanset,
        relocate=relocate,
    )
    events = []
    for sig in ("snapshot-changed", "rooms-changed", "map-changed"):
        ctl.connect(sig, lambda *_a, s=sig: events.append(s))
    for sig in ("action-failed", "map-failed"):
        ctl.connect(sig, lambda _c, msg, s=sig: events.append((s, msg)))
    ctl.connect("notify-user", lambda _c, t, b: events.append(("notify", t, b)))
    ctl.connect("robot-moved", lambda _c, ip: events.append(("robot-moved", ip)))
    return ctl, sched, events


def test_next_interval():
    assert next_interval("docked", 0) == 15
    assert next_interval("cleaning", 0) == 5
    assert next_interval("returning", 2) == 5
    assert next_interval("docked", 3) == 60


def test_start_polls_and_loads_the_map(parts):
    ctl, sched, events = make(parts)
    ctl.start()
    assert ctl.snapshot.state == "docked"
    assert "snapshot-changed" in events and "map-changed" in events
    assert {r.id for r in ctl.visible_rooms()} == {1, 2, 3, 4}  # 5 is tiny → hidden once
    assert parts["rooms"].hidden == {5}
    assert parts["map_cache"].load() == build_fake_payload()
    assert sched.pending[-1][0] == 15


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        (0, []),
        (68, [("reminder", "Mopping done: clean the mop")]),
        (11, [("attention", "Dust bin full")]),
        (47, [("error", "Robot is blocked")]),
    ],
)
def test_notices_carry_fault_severity(parts, fault, expected):
    ctl, _sched, _events = make(parts, vacuum=FakeVacuum(fault=fault))
    ctl.start()
    assert ctl.notices() == expected


def test_cached_map_shows_before_the_cloud(parts):
    parts["map_cache"].save(build_fake_payload())

    def failing():
        raise RuntimeError("cloud down")

    ctl, _, events = make(parts, fetch=failing)
    ctl.start()
    assert ctl.grid is not None
    assert ("map-failed", "cloud down") in events


def test_offline_after_three_failures(parts):
    class Dead(FakeVacuum):
        def poll(self):
            raise OSError("timeout")

    ctl, sched, _ = make(parts, vacuum=Dead())
    ctl.start()
    assert ctl.snapshot.state == "offline" or ctl.failures == 1
    sched.fire()
    sched.fire()
    assert ctl.failures == 3 and ctl.snapshot.state == "offline"
    assert ctl.snapshot.error == OFFLINE_ERROR
    assert sched.pending[-1][0] == 60


def test_a_robot_with_a_new_address_is_found_after_one_failed_poll(parts):
    robot = FakeVacuum()
    robot.answers_at = "10.0.0.9"
    searches = []

    def relocate():
        searches.append(robot.ip)
        robot.move_to(robot.answers_at)
        return robot.ip

    fetches = []

    def fetch():
        fetches.append(robot.ip)
        return build_fake_payload()

    ctl, sched, events = make(parts, vacuum=robot, fetch=fetch, relocate=relocate)
    ctl.start()
    assert searches == ["127.0.0.1"]
    assert fetches[-1] == "10.0.0.9"  # the map is fetched again through the new address
    assert ("robot-moved", "10.0.0.9") in events
    assert ctl.snapshot.state == "docked" and ctl.failures == 0
    assert len(sched.armed("poll")) == 1  # the found robot is polled on the normal timer


def test_the_robot_is_looked_for_now_and_then_while_offline(parts):
    class Dead(FakeVacuum):
        def poll(self):
            raise OSError("timeout")

    searches = []

    def relocate():
        searches.append(ctl.failures)
        return None  # not found, or still at the same address

    ctl, sched, events = make(parts, vacuum=Dead(), relocate=relocate)
    ctl.start()
    for _ in range(11):
        sched.fire()
    assert searches == [1, 5, 10]
    assert not [e for e in events if isinstance(e, tuple) and e[0] == "robot-moved"]
    assert ctl.snapshot.state == "offline"


def test_a_failed_search_is_only_logged(parts):
    class Dead(FakeVacuum):
        def poll(self):
            raise OSError("timeout")

    def relocate():
        raise OSError("network unreachable")

    ctl, sched, events = make(parts, vacuum=Dead(), relocate=relocate)
    ctl.start()
    sched.fire()
    assert ctl.failures == 2 and len(sched.armed("poll")) == 1
    assert not [e for e in events if isinstance(e, tuple) and e[0] == "action-failed"]


def test_actions_poke_and_report_errors(parts):
    ctl, sched, events = make(parts)
    ctl.start()
    ctl.act("start")
    assert ctl.snapshot.state == "cleaning"
    assert sched.pending[-1][0] == 5
    done = []
    ctl.act("set_suction", "nope", on_done=done.append)
    assert isinstance(done[0], ValueError)
    # the poke after the failure may add a snapshot-changed, so look at the failure events only
    failures = [e for e in events if isinstance(e, tuple) and e[0] == "action-failed"]
    assert len(failures) == 1 and "nope" in failures[0][1]
    assert failures[0][1].startswith("Set suction failed")


def test_clean_rooms_uses_current_levels(parts):
    seen = {}

    class Spy(FakeVacuum):
        def clean_rooms(self, ids, suction, water, rooms=None):
            seen.update(ids=ids, suction=suction, water=water)
            super().clean_rooms(ids, suction, water, rooms)

    ctl, _, _ = make(parts, vacuum=Spy())
    ctl.start()
    ctl.clean_rooms([2, 1])
    assert seen == {"ids": [2, 1], "suction": "standard", "water": "medium"}


class RoomsSpy(FakeVacuum):
    def __init__(self, room_settings):
        super().__init__()
        self.room_settings = room_settings
        self.calls = []

    def poll(self):
        return replace(super().poll(), room_settings=self.room_settings)

    def clean_rooms(self, ids, suction, water, rooms=None):
        self.calls.append((ids, suction, water, rooms))
        super().clean_rooms(ids, suction, water, rooms)


# the robot's stored settings: room 2 strong, high mopping, two passes; room 1 the defaults
CLEANSET = {"2": [2, 4, 2, 1, -1], "1": [1, 3, 1, 2, -1]}


def test_clean_rooms_sends_stored_room_settings_when_they_are_on(parts):
    vac = RoomsSpy(True)
    ctl, _, _ = make(parts, vacuum=vac, fetch_cleanset=lambda: CLEANSET)
    ctl.start()
    done = []
    ctl.clean_rooms([2, 1], on_done=done.append)
    assert done == [None]
    ids, suction, water, rooms = vac.calls[0]
    assert (ids, suction, water) == ([2, 1], "standard", "medium")
    assert rooms[2] == RoomSetting("strong", "high", 2)
    assert rooms[1] == RoomSetting("standard", "medium", 1)


def test_clean_rooms_ignores_stored_settings_when_they_are_off(parts):
    vac = RoomsSpy(False)
    fetched = []

    def fetch():
        fetched.append(1)
        return CLEANSET

    ctl, _, _ = make(parts, vacuum=vac, fetch_cleanset=fetch)
    ctl.start()
    ctl.clean_rooms([2])
    assert vac.calls == [([2], "standard", "medium", None)] and not fetched


@pytest.mark.parametrize("answer", ["unreadable", None, RuntimeError("cloud down")])
def test_clean_rooms_still_starts_when_stored_settings_cant_be_read(parts, answer):
    vac = RoomsSpy(True)

    def fetch():
        if isinstance(answer, Exception):
            raise answer
        return answer

    ctl, _, events = make(parts, vacuum=vac, fetch_cleanset=fetch)
    ctl.start()
    done = []
    ctl.clean_rooms([2], on_done=done.append)
    assert done == [None] and vac.calls == [([2], "standard", "medium", None)]
    assert ctl.snapshot.state == "cleaning"
    assert not [e for e in events if isinstance(e, tuple) and e[0] == "action-failed"]


def test_clean_rooms_after_stop_reports_without_starting(parts):
    vac = RoomsSpy(True)
    ctl, _, _ = make(parts, vacuum=vac, fetch_cleanset=lambda: CLEANSET)
    ctl.start()
    ctl.stop()
    done = []
    ctl.clean_rooms([2], on_done=done.append)
    assert len(done) == 1 and isinstance(done[0], RuntimeError) and not vac.calls


def test_finished_notification(parts):
    ctl, sched, events = make(parts)
    ctl.start()
    ctl.act("start")
    ctl.act("dock")
    for _ in range(4):
        sched.fire()
    assert any(
        e[0] == "notify" and e[1] == "Cleaning finished" for e in events if isinstance(e, tuple)
    )


def test_rename_and_hide(parts):
    ctl, _, events = make(parts)
    ctl.start()
    events.clear()
    ctl.rename_room(1, "Lounge")
    ctl.set_room_hidden(2, True)
    assert [r.name for r in ctl.visible_rooms()] == ["Lounge", "Bedroom", "Hallway"]
    assert events.count("rooms-changed") == 2


def test_encrypted_map_profile_does_not_fetch(parts):
    from dataclasses import replace

    calls = []
    ctl, _, events = make(parts, fetch=lambda: calls.append(1) or b"")
    ctl.profile = replace(R2209, map_format="encrypted")
    ctl.refresh_map()
    assert calls == []
    assert events[-1] == ("map-failed", "This model's map can't be shown yet")


def _run_on_main_loop(func):
    runner = ThreadRunner()
    got = []
    ctx = GLib.MainContext.default()
    timed_out = []
    timeout_id = GLib.timeout_add_seconds(5, lambda: timed_out.append(1) or GLib.SOURCE_REMOVE)
    try:
        runner.run(func, lambda result, error: got.append((result, error)))
        for _ in range(200):
            if got or timed_out:
                break
            ctx.iteration(True)
    finally:
        if not timed_out:
            GLib.source_remove(timeout_id)
        runner.shutdown()
    return got


def test_thread_runner_delivers_result_on_main_loop():
    assert _run_on_main_loop(lambda: 41 + 1) == [(42, None)]


def test_thread_runner_delivers_error_on_main_loop():
    def boom():
        raise ValueError("bad")

    got = _run_on_main_loop(boom)
    assert len(got) == 1
    result, error = got[0]
    assert result is None and isinstance(error, ValueError) and str(error) == "bad"


class DeferredRunner:
    def __init__(self):
        self.jobs = []

    def run(self, func, callback):
        self.jobs.append((func, callback))

    def shutdown(self):
        pass


def test_late_results_after_stop_are_ignored(parts):
    runner = DeferredRunner()
    ctl = VacuumController(
        FakeVacuum(),
        R2209,
        parts["rooms"],
        parts["map_cache"],
        build_fake_payload,
        runner=runner,
        scheduler=ManualScheduler(),
    )
    events = []
    for sig in ("snapshot-changed", "rooms-changed", "map-changed"):
        ctl.connect(sig, lambda *_a, s=sig: events.append(s))
    ctl.connect("action-failed", lambda *_a: events.append("action-failed"))
    ctl.start()
    ctl.act("start", on_done=lambda err: events.append("on_done"))
    ctl.stop()
    jobs, runner.jobs = runner.jobs, []
    for func, callback in jobs:
        try:
            callback(func(), None)
        except Exception as err:  # noqa: BLE001
            callback(None, err)
    assert events == ["on_done"]
    assert parts["map_cache"].load() is None
    late = []
    ctl.act("start", on_done=late.append)
    ctl.clean_rooms([1], on_done=late.append)
    assert [str(e) for e in late] == ["Chippy has stopped"] * 2
    ctl.refresh_map()
    ctl.poke()
    assert runner.jobs == []


def test_thread_runner_shutdown_does_not_log_cancelled_jobs(caplog):
    import threading

    gate = threading.Event()
    runner = ThreadRunner()
    for _ in range(3):  # 2 workers busy + queued jobs that get cancelled
        runner.run(lambda: gate.wait(2), lambda *_: None)
    runner.shutdown()
    gate.set()
    ctx = GLib.MainContext.default()
    for _ in range(20):
        ctx.iteration(False)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


# live position ------------------------------------------------------------
def test_live_updates_only_while_cleaning(parts):
    from chippy.core.fake import fake_live_payload

    steps = iter(range(100))
    ctl, sched, events = make(parts)
    ctl._fetch_live = lambda: fake_live_payload(next(steps))
    ctl.connect("live-changed", lambda *_a: events.append("live-changed"))
    ctl.start()
    assert ctl.live is None and sched.armed("live") == []
    ctl.act("start")  # → cleaning → live timer armed
    assert len(sched.armed("live")) == 1
    sched.fire()  # polls while the live timer is armed must not add a second one
    sched.fire()
    assert len(sched.armed("live")) == 1
    sched.fire_named("live")
    assert ctl.live is not None and ctl.live.robot is not None
    first = ctl.live.robot
    sched.fire_named("live")
    assert ctl.live.robot != first
    ctl.act("stop")  # idle → live cleared
    assert ctl.live is None and events.count("live-changed") >= 3
    assert sched.armed("live") == []


def test_live_backs_off_after_empty_answers(parts):
    ctl, sched, _ = make(parts)
    ctl._fetch_live = lambda: None
    ctl.start()
    ctl.act("start")
    delays = [sched.fire_named("live") for _ in range(4)]
    assert delays[:3] == [5, 5, 5] and delays[3] == 30
    assert len(sched.armed("live")) == 1
    ctl.stop()
    assert sched.armed("live") == []


def test_live_failures_count_as_empty_and_success_resets(parts):
    from chippy.core.fake import fake_live_payload

    answers = [b"junk", RuntimeError("cloud down"), None, fake_live_payload(0), None]

    def fetch():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    ctl, sched, events = make(parts)
    ctl._fetch_live = fetch
    ctl.start()
    ctl.act("start")
    delays = [sched.fire_named("live") for _ in range(5)]
    assert delays == [5, 5, 5, 30, 5]  # 3 failures → back off; a frame resets the count
    assert ctl.live is None  # the last answer was empty: no stale position
    assert sched.armed("live")[-1][0] == 5
    assert not [e for e in events if isinstance(e, tuple)]  # no toasts for live failures


def test_live_disabled_without_fetcher_map_or_plain_format(parts):
    from dataclasses import replace

    ctl, sched, _ = make(parts)  # no fetch_live_payload
    ctl.start()
    ctl.act("start")
    assert sched.armed("live") == []

    ctl, sched, _ = make(parts)
    ctl._fetch_live = lambda: None
    ctl.profile = replace(R2209, map_format="encrypted")
    ctl.start()
    ctl.act("start")
    assert sched.armed("live") == []


def test_live_waits_for_a_saved_map(parts, tmp_path):
    from chippy.store import MapCache

    def no_map():
        raise RuntimeError("cloud down")

    parts["map_cache"] = MapCache(tmp_path / "empty.payload")
    ctl, sched, _ = make(parts, fetch=no_map)
    ctl._fetch_live = lambda: None
    ctl.start()
    ctl.act("start")
    assert ctl.grid is None and sched.armed("live") == []


def test_live_result_after_leaving_cleaning_or_stop_is_ignored(parts):
    from chippy.core.fake import fake_live_payload

    runner = DeferredRunner()
    sched = ManualScheduler()
    ctl = VacuumController(
        FakeVacuum(),
        R2209,
        parts["rooms"],
        parts["map_cache"],
        build_fake_payload,
        runner=runner,
        scheduler=sched,
        fetch_live_payload=lambda: fake_live_payload(0),
    )
    events = []
    ctl.connect("live-changed", lambda *_a: events.append("live-changed"))

    def drain():
        jobs, runner.jobs = runner.jobs, []
        for func, callback in jobs:
            try:
                callback(func(), None)
            except Exception as err:  # noqa: BLE001
                callback(None, err)

    ctl.start()
    drain()
    ctl.act("start")
    drain()  # action → poke
    drain()  # poll → cleaning → live armed
    sched.fire_named("live")  # live fetch in flight
    sched.fire()  # a poll while the answer is out must not arm a second live timer
    in_flight = [j for j in runner.jobs if j[0].__name__ == "work_live"]
    runner.jobs = [j for j in runner.jobs if j[0].__name__ != "work_live"]
    drain()
    assert ctl.snapshot.state == "cleaning" and sched.armed("live") == []
    runner.jobs = in_flight
    ctl.act("stop")
    jobs = runner.jobs
    runner.jobs = [j for j in jobs if j[0].__name__ != "work_live"]
    drain()
    drain()  # idle → live loop stopped
    runner.jobs = [j for j in jobs if j[0].__name__ == "work_live"]
    drain()  # the stale live answer arrives
    assert ctl.live is None and events == []

    ctl.act("start")
    drain()
    drain()
    sched.fire_named("live")
    ctl.stop()
    drain()
    assert ctl.live is None and events == []
    assert sched.armed("live") == []


# expired Xiaomi session ------------------------------------------------------
def test_expired_session_from_live_stops_cloud_work_but_not_polls(parts):
    from chippy.core.cloud import CloudSessionExpired

    calls = {"map": 0, "live": 0}

    def fetch_map():
        calls["map"] += 1
        return build_fake_payload()

    def fetch_live():
        calls["live"] += 1
        raise CloudSessionExpired()

    vacuum = FakeVacuum()
    polls = []
    real_poll = vacuum.poll
    vacuum.poll = lambda: polls.append(1) or real_poll()
    ctl, sched, events = make(parts, vacuum=vacuum, fetch=fetch_map)
    ctl._fetch_live = fetch_live
    expired = []
    ctl.connect("cloud-expired", lambda *_a: expired.append(1))
    ctl.start()
    ctl.act("start")
    assert len(sched.armed("live")) == 1
    sched.fire_named("live")
    assert expired == [1] and ctl.cloud_expired
    assert sched.armed("live") == [] and ctl.live is None  # no backoff retries
    before = len(polls)
    for _ in range(3):
        sched.fire()  # polling over miIO goes on, still cleaning
    assert len(polls) == before + 3 and ctl.snapshot.state == "cleaning"
    assert sched.armed("live") == []  # the live loop is not re-armed
    ctl.refresh_map()
    assert calls == {"map": 1, "live": 1}  # no further cloud fetches
    assert expired == [1]
    assert not [e for e in events if isinstance(e, tuple) and e[0] == "map-failed"]


def test_expired_session_from_map_refresh_is_signalled_once(parts):
    from chippy.core.cloud import CloudSessionExpired

    calls = []

    def fetch_map():
        calls.append(1)
        raise CloudSessionExpired()

    ctl, sched, events = make(parts, fetch=fetch_map)
    ctl._fetch_live = lambda: pytest.fail("live fetch after expiry")
    expired = []
    ctl.connect("cloud-expired", lambda *_a: expired.append(1))
    ctl.start()
    ctl.refresh_map()
    ctl.refresh_map()
    assert calls == [1] and expired == [1]
    ctl.act("start")
    assert sched.armed("live") == []
    sched.fire()
    assert ctl.snapshot.state == "cleaning"


def test_device_and_cloud_work_use_separate_runners(parts):
    device, cloud = DeferredRunner(), DeferredRunner()
    ctl = VacuumController(
        FakeVacuum(),
        R2209,
        parts["rooms"],
        parts["map_cache"],
        build_fake_payload,
        runner=device,
        cloud_runner=cloud,
        scheduler=ManualScheduler(),
    )
    ctl.start()
    ctl.act("start")
    assert [f.__name__ for f, _ in cloud.jobs] == ["work"]  # the map
    assert len(device.jobs) == 2  # the poll and the action
    stopped = []
    device.shutdown = lambda: stopped.append("device")
    cloud.shutdown = lambda: stopped.append("cloud")
    ctl.stop()
    assert stopped == ["device", "cloud"]


def test_a_stuck_cloud_request_does_not_block_polls():
    import threading

    device, cloud = ThreadRunner(name="t-device"), ThreadRunner(name="t-cloud")
    gate = threading.Event()
    try:
        for _ in range(4):  # more stuck cloud jobs than cloud workers
            cloud.run(lambda: gate.wait(10), lambda *_: None)
        got = []
        device.run(lambda: "polled", lambda result, error: got.append(result))
        ctx = GLib.MainContext.default()
        for _ in range(200):
            if got:
                break
            ctx.iteration(True)
        assert got == ["polled"]
    finally:
        gate.set()
        device.shutdown()
        cloud.shutdown()


def test_thread_runner_shutdown_returns_with_a_job_stuck_forever():
    import threading
    import time

    runner = ThreadRunner()
    started = threading.Event()
    runner.run(lambda: started.set() or threading.Event().wait(), lambda *_: None)
    assert started.wait(5)
    t0 = time.monotonic()
    runner.shutdown()
    runner.shutdown()  # idempotent
    assert time.monotonic() - t0 < 0.5
    runner.run(lambda: pytest.fail("ran after shutdown"), lambda *_: None)


def test_process_with_a_stuck_runner_job_exits_promptly():
    import subprocess
    import sys

    script = (
        "import threading\n"
        "from chippy.controller import ThreadRunner\n"
        "runner = ThreadRunner()\n"
        "started = threading.Event()\n"
        "runner.run(lambda: started.set() or threading.Event().wait(), lambda *_: None)\n"
        "assert started.wait(5)\n"
        "runner.shutdown()\n"
        "print('exiting')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "exiting"


def with_map_id(payload, map_id):
    doc = json.loads(payload)
    doc["curr_id"] = map_id
    return json.dumps(doc).encode()


def edit_ctl(parts, cleanset=None, map_id=7, fetch_cleanset=None, **kw):
    fm = FakeMap()
    vac = FakeVacuum(fake_map=fm)
    ctl, sched, events = make(
        parts,
        vacuum=vac,
        fetch=lambda: with_map_id(fake_saved_payload(fm), map_id),
        fetch_cleanset=fetch_cleanset or (lambda: cleanset),
        **kw,
    )
    ctl.start()
    return ctl, vac, fm, events


def test_can_edit_false_while_cleaning_or_before_map(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    assert ctl.can_edit
    ctl.act("start")
    assert ctl.snapshot.state == "cleaning"
    assert not ctl.can_edit
    ctl2, _s, _e = make(parts)
    assert not ctl2.can_edit  # no map yet


def test_current_frame_is_the_saved_map(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    assert ctl.current_frame is not None
    assert ctl.current_frame.zones == ctl._frame.zones
    ctl2, _s, _e = make(parts)
    assert ctl2.current_frame is None


def test_begin_edit_defaults_without_cleanset(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    out = []
    ctl.begin_edit(lambda session, error: out.append((session, error)))
    session, error = out[0]
    assert error is None
    assert session.settings_known is False
    assert session.order == [1, 2, 3, 4, 5]  # 5 is hidden, but still the robot's room
    assert set(session.settings) == {1, 2, 3, 4, 5}
    assert session.names[1] == "Living room"
    assert session.use_room_settings is False
    assert session.map_id == 7


def test_begin_edit_uses_cleanset(parts):
    cleanset = {"1": [3, 3, 2, 2, -1], "2": [1, 1, 1, 1, -1]}
    ctl, _vac, _fm, _ev = edit_ctl(parts, cleanset=cleanset)
    out = []
    ctl.begin_edit(lambda session, error: out.append((session, error)))
    session = out[0][0]
    assert session.settings_known is True
    assert session.order == [2, 1, 3, 4, 5]
    assert session.settings[1].passes == 2


def test_save_edit_sends_zones_then_names_clears_local_and_refreshes(parts):
    ctl, vac, fm, events = edit_ctl(parts)
    parts["rooms"].rename(2, "Local kitchen")
    ctl._rebuild_rooms()
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    original = out[0]
    edited = original.copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    edited.names[2] = "Cuisine"
    saved, done = [], []
    ctl.connect("edit-saved", lambda _c: saved.append(1))
    ctl.save_edit(original, edited, lambda *args: done.append(args))
    assert done == [(None, None, ["zones", "names"])]
    assert saved == [1]
    assert [set(e) - {"mapid"} for e in vac.edits] == [{"vw"}, {"nsr"}]
    assert 2 not in parts["rooms"].names
    assert ctl._frame.zones.no_go == (Rect(0, 0, 500, 500),)
    assert {r.id: r.name for r in ctl.rooms}[2] == "Cuisine"


def test_hidden_areas_are_saved_locally_and_never_sent(parts):
    ctl, vac, _fm, _ev = edit_ctl(parts)
    area = Rect.of(*_cell_mm(18, 6), *_cell_mm(24, 2))  # display cells 18..23 x 2..5
    before = room_areas(ctl.grid)[1]
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    original = out[0]
    assert original.zones.hidden == ()
    edited = original.copy()
    edited.zones = replace(edited.zones, hidden=(area,))
    done = []
    ctl.save_edit(original, edited, lambda *args: done.append(args))
    assert done == [(None, None, ["hidden_areas"])]
    assert vac.edits == []  # nothing reached the robot
    assert parts["rooms"].areas(7) == (area,)
    assert ctl.hidden_areas == (area,)
    assert ctl.grid.seg_at(20, 4) == 0 and room_areas(ctl.grid)[1] == before - 24
    assert ctl._frame.zones.hidden == ()  # the robot's zones stay its own
    # the next session starts from them; the map read again keeps them hidden
    ctl.begin_edit(lambda s, e: out.append(s))
    assert out[-1].zones.hidden == (area,)
    ctl.refresh_map()
    assert ctl.grid.seg_at(20, 4) == 0


def test_cached_map_starts_with_its_hidden_areas(parts):
    area = Rect.of(*_cell_mm(18, 6), *_cell_mm(24, 2))
    parts["rooms"].set_areas(7, [area])
    parts["map_cache"].save(with_map_id(fake_saved_payload(FakeMap()), 7))

    def offline():
        raise RuntimeError("offline")

    ctl, _s, events = make(parts, fetch=offline)
    ctl.start()
    assert ("map-failed", "offline") in events  # only the cached map shows
    assert ctl.grid.seg_at(20, 4) == 0


@pytest.mark.parametrize(("code", "unsupported"), [(-4004, True), (-1, False), (None, False)])
def test_save_edit_stops_at_first_failure(parts, code, unsupported):
    ctl, vac, fm, _ev = edit_ctl(parts)
    real = vac.update_map

    def flaky(payload):
        if "nsr" in payload:
            raise DeviceError("nope", code=code)
        real(payload)

    vac.update_map = flaky
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    original = out[0]
    edited = original.copy()
    edited.names[1] = "Salon"
    edited.order = [4, 3, 2, 1]
    edited.settings = {k: type(v)("turbo", v.water, v.passes) for k, v in edited.settings.items()}
    saved, done = [], []
    ctl.connect("edit-saved", lambda _c: saved.append(1))
    ctl.save_edit(original, edited, lambda *args: done.append(args))
    assert done[0][1] == "names"
    assert done[0][0] is not None and done[0][2] == []
    assert vac.edits == []
    # only "no such action/property" codes mean the model can't do it
    assert ("names" in edited.unsupported) is unsupported
    assert edited.names[1] == "Salon"  # the staged edit is kept either way
    assert saved == []


def test_merge_rooms_drops_merged_name(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    parts["rooms"].rename(2, "Kitchen local")
    done = []
    ctl.merge_rooms(ctl._map_id, 1, 2, done.append)
    assert done == [None]
    assert vac.edits[0]["msr"] == [1, 2]
    assert 2 not in parts["rooms"].names
    assert 2 not in {r.id for r in ctl.rooms}


def test_merge_keeps_the_remaining_rooms_robot_name(parts):
    """The r2209 drops the kept room's name when merging; Chippy sends it again."""
    ctl, vac, fm, _ev = edit_ctl(parts)
    kept = {r.id: r.name for r in ctl.rooms}[1]
    done = []
    ctl.merge_rooms(ctl._map_id, 1, 2, done.append)
    assert done == [None]
    assert [list(e) for e in vac.edits] == [["msr", "mapid"], ["nsr", "mapid"]]
    assert vac.edits[1] == rename_payload(ctl._map_id, {1: kept})
    assert fm.names[1] == kept
    assert {r.id: r.name for r in ctl.rooms}[1] == kept


def test_merge_does_not_rename_an_unnamed_room(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    fm.names.pop(1)  # the robot never had a name for room 1
    ctl.refresh_map()
    done = []
    ctl.merge_rooms(ctl._map_id, 1, 2, done.append)
    assert done == [None]
    assert [list(e) for e in vac.edits] == [["msr", "mapid"]]


def test_merge_still_succeeds_when_the_name_is_refused(parts):
    ctl, vac, fm, ev = edit_ctl(parts)
    real = vac.update_map

    def refuse_names(payload):
        if "nsr" in payload:
            raise DeviceError("the robot refused the map change (code -1)", code=-1)
        real(payload)

    vac.update_map = refuse_names
    ctl.connect("action-failed", lambda _c, msg: ev.append(("failed", msg)))
    done = []
    ctl.merge_rooms(ctl._map_id, 1, 2, done.append)
    assert done == [None]  # the merge happened; never report it as failed
    assert any(e[0] == "failed" and "name" in e[1] for e in ev if isinstance(e, tuple))


def test_split_room_names_new_room(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    ids_before = {r.id for r in ctl.rooms}
    seg1_cells = [
        (c, r) for r, row in enumerate(fm.layout) for c, ch in enumerate(row) if ch == "1"
    ]
    assert seg1_cells
    cs = sorted(c for c, _ in seg1_cells)
    mid = (cs[0] + cs[-1] + 1) / 2
    x, y1 = _cell_mm(mid, 0)
    _x, y2 = _cell_mm(mid, len(fm.layout))
    done = []
    ctl.split_room(ctl._map_id, 1, Line(x, y2, x, y1), done.append)
    assert done == [None]
    new_ids = {r.id for r in ctl.rooms} - ids_before
    assert len(new_ids) == 1
    assert parts["rooms"].names == {new_ids.pop(): "Living room 2"}  # from the robot's name


def test_merge_refresh_failure_is_pending_not_an_error(parts):
    """The robot merged; the cloud never showed it: retried, then MapNotUpdated (not a
    failure that would bring the pre-merge session back)."""
    fm = FakeMap()
    vac = FakeVacuum(fake_map=fm)
    calls = []

    def fetch():
        if calls:
            raise RuntimeError("cloud down")
        calls.append(1)
        return build_fake_payload(fake_map=fm)

    ctl, sched, _e = make(parts, vacuum=vac, fetch=fetch)
    ctl.start()
    parts["rooms"].rename(4, "Gone")
    done = []
    ctl.merge_rooms(ctl._map_id, 2, 4, done.append)
    delays = []
    while not done:
        delays.append(sched.fire_named("map-retry"))
    assert delays == [2, 4, 6]
    assert len(done) == 1 and isinstance(done[0], MapNotUpdated)
    assert str(done[0]) == MAP_PENDING
    assert 4 not in parts["rooms"].names  # the robot merged it: its name goes


def test_edit_callbacks_after_stop(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    original = out[0]
    ctl.stop()
    got = []
    ctl.begin_edit(lambda s, e: got.append((s, e)))
    ctl.save_edit(original, original.copy(), lambda e, k, d: got.append((e, k)))
    ctl.merge_rooms(1, 1, 2, lambda e: got.append(e))
    ctl.split_room(1, 1, Line(0, 0, 1, 1), lambda e: got.append(e))
    assert len(got) == 4
    assert isinstance(got[0][1], RuntimeError)  # begin_edit: (session, error)
    assert isinstance(got[1][0], RuntimeError)  # save_edit: (error, kind)
    assert isinstance(got[2], RuntimeError) and isinstance(got[3], RuntimeError)


def test_transport_error_stops_save_but_is_not_unsupported(parts):
    ctl, vac, _fm, _ev = edit_ctl(parts)

    def broken(payload):
        raise TimeoutError("timed out")

    vac.update_map = broken
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.names[1] = "Salon"
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    assert isinstance(done[0][0], TimeoutError) and done[0][1] == "names"
    assert edited.unsupported == set()


def test_begin_edit_cleanset_session_expired(parts):
    def expired():
        raise CloudSessionExpired()

    ctl, _vac, _fm, _ev = edit_ctl(parts, fetch_cleanset=expired)
    out = []
    ctl.begin_edit(lambda s, e: out.append((s, e)))
    assert out[0][0] is None and isinstance(out[0][1], CloudSessionExpired)
    assert ctl.cloud_expired


class HoldingRunner:
    """Queues jobs without running them, like a pool whose queue stop() drops."""

    def __init__(self):
        self.jobs = []

    def run(self, func, callback):
        self.jobs.append((func, callback))

    def shutdown(self):
        self.jobs.clear()


def test_stop_with_save_in_flight_calls_back_once(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.names[1] = "Salon"
    holder = HoldingRunner()
    ctl._runner = holder
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    assert holder.jobs and not done
    func, callback = holder.jobs[0]
    ctl.stop()
    assert done == [(done[0][0], None, [])] and str(done[0][0]) == "Chippy has stopped"
    callback(func(), None)  # a late delivery is ignored
    assert len(done) == 1


def test_stop_with_begin_and_merge_in_flight_calls_back_once(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts)
    holder = HoldingRunner()
    ctl._runner = ctl._cloud_runner = holder
    begun, merged = [], []
    ctl.begin_edit(lambda s, e: begun.append((s, e)))
    ctl.merge_rooms(7, 1, 2, merged.append)
    ctl.stop()
    assert len(begun) == 1 and begun[0][0] is None
    assert len(merged) == 1 and str(merged[0]) == "Chippy has stopped"


def test_unknown_settings_with_the_switch_on_save_only_what_changed(parts):
    """The real robot: "Use room settings" on, cleanset unreadable. The session starts clean
    and a zone-only save sends only the zones (never customeClean defaults)."""
    ctl, vac, fm, _ev = edit_ctl(parts, cleanset=None)
    fm.room_settings = True
    ctl.poke()
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    original = out[0]
    assert original.use_room_settings and not original.settings_known
    assert original.copy().changes(original, R2209) == []  # not dirty at the start
    edited = original.copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    done = []
    ctl.save_edit(original, edited, lambda *args: done.append(args))
    assert done == [(None, None, ["zones"])]
    assert [set(e) - {"mapid"} for e in vac.edits] == [{"vw"}]


def test_session_covers_every_robot_room_but_no_local_only_id(parts):
    ctl, _vac, _fm, _ev = edit_ctl(parts, cleanset={"1": [3, 3, 2, 2, -1]})
    parts["rooms"].rename(42, "Ghost")  # a name for a room the robot doesn't have
    parts["rooms"].rename(5, "Nook")
    ctl._rebuild_rooms()
    assert 42 in {r.id for r in ctl.rooms} and 5 not in {r.id for r in ctl.visible_rooms()}
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    session = out[0]
    assert set(session.settings) == set(session.names) == {1, 2, 3, 4, 5}
    assert sorted(session.order) == [1, 2, 3, 4, 5]
    assert session.names[5] == "Nook"  # the displayed name
    edited = session.copy()
    edited.settings[1] = type(edited.settings[1])("turbo", "high", 3)
    edited.order = [2, 1, 3, 4, 5]
    steps = {e.kind: e.payload for e in edited.changes(session, R2209)}
    assert [row[0] for row in steps["settings"]["customeClean"]] == [1, 2, 3, 4, 5]
    assert steps["order"] == {"cleanOrder": [2, 1, 3, 4, 5]}


def test_can_edit_needs_a_poll_and_the_room_settings_switch(parts):
    class SilentVacuum(FakeVacuum):
        def __init__(self):
            super().__init__()
            self.fail = True

        def poll(self):
            if self.fail:
                raise OSError("no answer")
            return super().poll()

    vac = SilentVacuum()
    ctl, _s, _e = make(parts, vacuum=vac)
    ctl.start()
    assert ctl.current_frame is not None and not ctl.can_edit  # no successful poll yet
    vac.fail = False
    ctl.poke()
    assert ctl.can_edit
    ctl.snapshot = replace(ctl.snapshot, room_settings=None)
    assert not ctl.can_edit  # the switch's value is unknown


def test_merge_waits_for_the_map_to_show_it(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    fm.lag = 1  # the first fetch after the edit still has the old map
    done = []
    ctl.merge_rooms(ctl._map_id, 2, 4, done.append)
    assert done == [] and 4 in {r.id for r in ctl.rooms}
    assert ctl._scheduler.fire_named("map-retry") == 2
    assert done == [] and 4 not in {r.id for r in ctl.rooms}  # merged; the name follows
    assert ctl._scheduler.fire_named("map-retry") == 2  # the restored name lags too
    assert done == [None]
    assert {r.id: r.name for r in ctl.rooms}[2] == "Kitchen"


def test_split_waits_for_the_new_room_and_names_it(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    fm.lag = 2
    xs = sorted({c for row in fm.layout for c, ch in enumerate(row) if ch == "1"})
    mid = (xs[0] + xs[-1] + 1) / 2
    (x, y1), (_x, y2) = _cell_mm(mid, 0), _cell_mm(mid, len(fm.layout))
    done = []
    ctl.split_room(ctl._map_id, 1, Line(x, y2, x, y1), done.append)
    assert ctl._scheduler.fire_named("map-retry") == 2
    assert done == []
    assert ctl._scheduler.fire_named("map-retry") == 4
    assert done == [None]
    assert parts["rooms"].names == {6: "Living room 2"}


def test_save_waits_for_zones_and_names_then_drops_the_local_names(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    fm.lag = 1
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    edited.names[3] = " Guest room "
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    assert done == []
    # meanwhile the new name shows from the local store
    assert {r.id: r.name for r in ctl.rooms}[3] == "Guest room"
    assert parts["rooms"].names[3] == "Guest room"
    ctl._scheduler.fire_named("map-retry")
    assert done == [(None, None, ["zones", "names"])]
    assert 3 not in parts["rooms"].names and ctl.cloud_names[3] == "Guest room"


def test_save_that_never_shows_is_pending_but_saved(parts):
    ctl, vac, fm, events = edit_ctl(parts)
    fm.lag = 10
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.names[3] = "Guest room"
    saved, done = [], []
    ctl.connect("edit-saved", lambda _c: saved.append(1))
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    while not done:
        ctl._scheduler.fire_named("map-retry")
    assert isinstance(done[0][0], MapNotUpdated) and done[0][1:] == (None, ["names"])
    assert saved == [1]
    assert parts["rooms"].names[3] == "Guest room"  # kept until the robot's map has it


def test_partial_failure_reports_the_completed_steps(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    real = vac.update_map

    def refuse_names(payload):
        if "nsr" in payload:
            raise DeviceError("the robot refused the map change (code -1)", code=-1)
        real(payload)

    vac.update_map = refuse_names
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    edited.names[3] = "Guest room"
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    error, failed, done_kinds = done[0]
    assert failed == "names" and done_kinds == ["zones"] and error.code == -1
    assert fm.zones == edited.zones
    assert edited.unsupported == set()


def test_save_stops_when_the_robot_starts_cleaning(parts):
    ctl, vac, fm, _ev = edit_ctl(parts)
    real = vac.update_map

    def zones_then_clean(payload):
        real(payload)
        vac.start()  # someone starts a clean from the phone
        ctl.poke()

    vac.update_map = zones_then_clean
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    edited.names[3] = "Guest room"
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    error, failed, done_kinds = done[0]
    assert str(error) == "the robot started cleaning"
    assert failed == "names" and done_kinds == ["zones"]
    assert [set(e) - {"mapid"} for e in vac.edits] == [{"vw"}]


def test_an_older_map_answer_never_replaces_a_newer_one(parts):
    runner = DeferredRunner()
    fm = FakeMap()
    ctl = VacuumController(
        FakeVacuum(fake_map=fm),
        R2209,
        parts["rooms"],
        parts["map_cache"],
        lambda: build_fake_payload(fake_map=fm),
        runner=runner,
        scheduler=ManualScheduler(),
    )
    ctl.refresh_map()  # old map, fetched before the change ...
    old_func, old_callback = runner.jobs.pop()
    old_result = old_func()
    fm.zones = MapZones(no_go=(Rect(0, 0, 500, 500),))
    got = []
    ctl.refresh_map(lambda frame, error: got.append(frame))  # new map
    new = runner.jobs.pop()
    func, callback = new
    callback(func(), None)
    old_callback(old_result, None)  # ... but answered last
    assert ctl.current_frame.zones == fm.zones
    assert parts["map_cache"].load() == build_fake_payload(fake_map=fm)
    assert got[0].zones == fm.zones


def test_a_lagging_merge_pauses_editing_until_the_map_shows_it(parts):
    ctl, _vac, fm, events = edit_ctl(parts)
    fm.lag = 10
    done = []
    ctl.merge_rooms(ctl._map_id, 2, 4, done.append)
    while not done:
        ctl._scheduler.fire_named("map-retry")
    assert isinstance(done[0], MapNotUpdated)
    # the robot merged, but the map still shows room 4: a session from it would undo that
    assert ctl.map_updating and not ctl.can_edit
    refused = []
    ctl.begin_edit(lambda s, e: refused.append((s, e)))
    assert refused[0][0] is None
    assert ctl._scheduler.fire_named("map-wait") == MAP_WAIT_INTERVAL
    assert ctl.map_updating and 4 in {r.id for r in ctl.rooms}  # still the old map
    fm.lag = 0  # the cloud catches up
    events.clear()
    ctl._scheduler.fire_named("map-wait")
    assert not ctl.map_updating and ctl.can_edit
    assert 4 not in {r.id for r in ctl.rooms}
    assert "map-changed" in events
    assert not ctl._scheduler.armed("map-wait")


def test_the_map_wait_gives_up_after_its_limit(parts):
    now = [0.0]
    ctl, _vac, fm, events = edit_ctl(parts, clock=lambda: now[0])
    fm.lag = 100
    done = []
    ctl.merge_rooms(ctl._map_id, 2, 4, done.append)
    while not done:
        ctl._scheduler.fire_named("map-retry")
    fires = 0
    while ctl._scheduler.armed("map-wait"):
        now[0] += MAP_WAIT_INTERVAL
        ctl._scheduler.fire_named("map-wait")
        fires += 1
    assert fires == MAP_WAIT_LIMIT // MAP_WAIT_INTERVAL
    assert not ctl.map_updating and ctl.can_edit  # never stuck: editing comes back


def test_stop_ends_the_map_wait(parts):
    ctl, _vac, fm, _ev = edit_ctl(parts)
    fm.lag = 10
    done = []
    ctl.merge_rooms(ctl._map_id, 2, 4, done.append)
    while not done:
        ctl._scheduler.fire_named("map-retry")
    ctl.stop()
    assert not ctl.map_updating and not ctl._scheduler.armed("map-wait")


def test_a_late_rename_drops_the_local_name_once_the_map_shows_it(parts):
    ctl, _vac, fm, _ev = edit_ctl(parts)
    fm.lag = 10
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.names[3] = "Guest room"
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    while not done:
        ctl._scheduler.fire_named("map-retry")
    assert isinstance(done[0][0], MapNotUpdated) and not ctl.can_edit
    assert parts["rooms"].names[3] == "Guest room"  # shown from the local copy meanwhile
    fm.lag = 0
    ctl._scheduler.fire_named("map-wait")
    assert ctl.can_edit and ctl.cloud_names[3] == "Guest room"
    assert 3 not in parts["rooms"].names  # the robot's name is shown now


def test_zones_the_robot_rounds_still_count_as_saved(parts):
    ctl, _vac, fm, _ev = edit_ctl(parts)
    fm.zone_grid = 50
    out = []
    ctl.begin_edit(lambda s, e: out.append(s))
    edited = out[0].copy()
    edited.zones = MapZones(
        no_go=(Rect(112, 238, 1012, 1137),),
        walls=(Line(1000, 4020, 2013, 4020),),
    )
    done = []
    ctl.save_edit(out[0], edited, lambda *args: done.append(args))
    assert done == [(None, None, ["zones"])]  # confirmed at once, not "map will update"
    assert fm.zones != edited.zones  # the robot really did move the corners
    assert not ctl.map_updating and ctl.can_edit
