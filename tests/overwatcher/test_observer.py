#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_observer.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import datetime

from typing import TYPE_CHECKING, Any

import pytest

from gort.enums import ErrorCode
from gort.exceptions import GortError, GortObserverError
from gort.overwatcher.observer import CancelObserveLoopError
from gort.overwatcher.transparency import TransparencyQuality

from ..simulation import SentCommands, SimulatedLoop


if TYPE_CHECKING:
    from collections.abc import Callable

    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..services import SimulatedDatabase, SimulatedRedis
    from ..simulation import Clock, SimulatedAPI, SimulatedLVM


def set_offline(overwatcher: Overwatcher, ips: list[str]) -> None:
    """Marks as offline the AG cameras with these IPs."""

    for ag in overwatcher.gort.ags.values():
        ag.offline_cameras = [
            f"{ag.name}-{side}" for side, ip in ag.ips.items() if ip in ips
        ]


class Tiles(list):
    """Records the tiles that are observed, without observing them."""

    def __init__(self):
        #: Errors to raise in the next observations.
        self.errors: list[Exception | None] = []
        self.duration: float = 1000
        self.exposures: list[asyncio.Future] = []

    async def observe_tile(self, tile, dither_position, **kwargs):
        self.append((tile.tile_id, dither_position))
        self.kwargs = kwargs

        await asyncio.sleep(self.duration)
        if self.errors and (error := self.errors.pop(0)):
            raise error

        exposure = asyncio.Future()
        exposure.set_result(True)
        self.exposures.append(exposure)

        return True, [exposure]


@pytest.fixture()
def tiles(ready: Overwatcher, monkeypatch: pytest.MonkeyPatch) -> Tiles:
    tiles = Tiles()
    monkeypatch.setattr(ready.gort.observer, "observe_tile", tiles.observe_tile)

    return tiles


@pytest.fixture()
def focused(sent: SentCommands) -> Callable[..., Any]:
    """The telescopes have been focused recently."""

    def _focused(age: float = 0):
        now = datetime.datetime(2026, 1, 15, 3)
        reference = now - datetime.timedelta(seconds=age)
        reply = {
            "reference_focus": {"focus": 35.0, "timestamp": reference.isoformat()},
            "current_focus": {"focus": 35.0, "timestamp": now.isoformat()},
        }
        sent.reply("lvm.sci.guider focus-info", reply)

    _focused()

    return _focused


@pytest.fixture()
async def monitor(
    ready: Overwatcher, tiles: Tiles, focused: Callable[..., Any]
) -> None:
    """Runs the modules needed to observe. The focus sweeps have been done."""

    ready.observer.mjd_focus = True
    await ready.observer.run()


class TestStart:
    """The conditions in which the observations start."""

    async def test_start(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        clock: Clock,
        lvm: SimulatedLVM,
        notifications: Notifications,
    ) -> None:
        """The startup runs first, with the dome closed."""

        await clock.advance(2000)

        assert "OPEN" in lvm.dome
        assert tiles[0] == (1234, 0)
        assert ready.observer.is_observing
        assert notifications[:2] == [
            "INFO Starting observations.",
            "INFO Running the start-up sequence and opening the dome.",
        ]

    async def test_dome_open(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        clock: Clock,
        dome_open: None,
        lvm: SimulatedLVM,
    ) -> None:
        """If the dome is open and there are darks the startup is not needed."""

        ready.observer.night_darks = True
        await clock.advance(100)
        assert len(tiles) == 1
        assert not any(motor["homed"] for motor in lvm.motors.values())

    @pytest.mark.parametrize(
        "state,value",
        [
            ("enabled", False),
            ("safe", False),
            ("calibrating", True),
            ("troubleshooting", True),
            ("dry_run", True),
        ],
    )
    async def test_does_not_start(
        self,
        ready: Overwatcher,
        tiles: Tiles,
        focused: Callable[..., Any],
        clock: Clock,
        dome_open: None,
        state: str,
        value: bool,
    ) -> None:
        setattr(ready.state, state, value)
        await ready.observer.run()
        await clock.advance(100)
        assert tiles == []

    @pytest.mark.parametrize("hours", [-1, 7.9, 10])
    async def test_daytime(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        api: SimulatedAPI,
        clock: Clock,
        dome_open: None,
        hours: float,
    ) -> None:
        api.set_night(hours)
        await ready.ephemeris.update_ephemeris()
        await clock.advance(100)
        assert tiles == []

    async def test_waits_for_twilight(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        api: SimulatedAPI,
        clock: Clock,
        dome_open: None,
        notifications: Notifications,
    ) -> None:
        """It can start 5 minutes early, but waits for the twilight to observe."""

        api.set_night(-200 / 3600)
        await ready.ephemeris.update_ephemeris()

        await clock.advance(190)
        assert tiles == []
        assert notifications.matching("INFO Waiting until evening twilight")

        await clock.advance(60)
        assert len(tiles) == 1

    async def test_startup_fails(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        clock: Clock,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        """The dome fails to open, which disables the Overwatcher."""

        sent.fail("lvmecp dome open")
        await clock.advance(1000)

        assert tiles == []
        assert not ready.state.enabled
        assert "Startup routine failed." in logs

    async def test_start_observing(
        self, ready: Overwatcher, tiles: Tiles, notifications: Notifications
    ) -> None:
        ready.state.calibrating = True
        with pytest.raises(GortError, match="annot start observing while calibrating"):
            await ready.observer.start_observing()

        ready.state.calibrating = False
        ready.state.safe = False
        with pytest.raises(GortError, match="annot safely open the telescope"):
            await ready.observer.start_observing()

        ready.state.dry_run = True
        await ready.observer.start_observing()
        assert not ready.observer.is_observing


@pytest.fixture()
async def observing(
    ready: Overwatcher, monitor: None, dome_open: None, clock: Clock
) -> None:
    """Starts observing."""

    await clock.advance(100)
    assert ready.observer.is_observing


class TestLoop:
    async def test_dithers(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        api: SimulatedAPI,
        clock: Clock,
        dome_open: None,
    ) -> None:
        api.tiles = [api.tile(1, [0, 1]), api.tile(2)]
        await clock.advance(3100)

        assert tiles == [(1, 0), (1, 1), (2, 0), (2, 0)]
        assert tiles.kwargs == {
            "exposure_time": 900,
            "n_exposures": 1,
            "async_readout": True,
            "keep_guiding": True,
            "skip_slew_when_acquired": True,
            "run_cleanup": False,
            "cleanup_on_interrupt": True,
            "show_progress": False,
            "guide_telescopes": None,
        }

    async def test_error(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        notifications: Notifications,
        logs: LogRecorder,
    ) -> None:
        """The troubleshooter handles the error and it continues observing."""

        tiles.errors = [GortObserverError("It failed.")]
        await clock.advance(1100)

        assert notifications.matching("WARNING Troubleshooting error of type OBSERVER")
        assert "INFO Cleanup recipe has completed." in logs
        await clock.advance(500)
        assert len(tiles) == 2

    @pytest.mark.parametrize("success", [True, False])
    async def test_repeated_errors(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        success: bool,
    ) -> None:
        """Three acquisition failures end the loop, unless a tile is observed."""

        error = GortObserverError(
            "Science telescope is not guiding.",
            error_code=ErrorCode.ACQUISITION_FAILED,
            payload={"tile_id": 1234},
        )
        tiles.duration = 100
        tiles.errors = [None, error, error, None if success else error, error, error]
        # The first tile has already started and takes 1000 seconds.
        await clock.advance(1700)

        assert ready.observer.is_observing is success
        assert ready.state.enabled is success
        assert ready.state.shutdown_pending is not success

    async def test_not_result(
        self,
        monkeypatch: pytest.MonkeyPatch,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        async def observe_tile(**_):
            await asyncio.sleep(100)
            return False, []

        monkeypatch.setattr(ready.gort.observer, "observe_tile", observe_tile)
        await clock.advance(1200)
        assert notifications.matching("the observation ended with error state")

        # The count of this error is not reset, so it does not continue forever.
        await clock.advance(1200)
        assert not ready.state.enabled
        assert ready.state.shutdown_pending

    async def test_twilight(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        api: SimulatedAPI,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """It does not start an exposure in the last 10 minutes before twilight."""

        api.set_night(7.8)
        await ready.ephemeris.update_ephemeris()
        await clock.advance(1200)

        assert len(tiles) == 1
        assert not ready.observer.is_observing
        assert ready.state.shutdown_pending
        assert notifications[-2:] == [
            (
                "INFO Twilight will be reached before the next exposure completes. "
                "Stopping observations now."
            ),
            "INFO The observing loop has ended.",
        ]

    async def test_bad_transparency(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """Bad transparency ends the observations and closes the dome."""

        ready.state.enabled = False
        ready.transparency.quality["sci"] = TransparencyQuality.BAD
        await clock.advance(1200)

        assert len(tiles) == 1
        assert ready.state.shutdown_pending
        assert notifications.matching("WARNING Transparency is bad.")

    async def test_cameras_not_pinging(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        pings: set[str],
        api: SimulatedAPI,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """If the cameras cannot be recovered it stops observing and shuts down."""

        api.tasks("GET /macros/power_cycle_ag_cameras")
        pings.add("10.8.38.117")
        await clock.advance(1200)

        assert len(tiles) == 1
        assert not ready.observer.is_observing
        assert not ready.state.enabled
        assert ready.state.shutdown_pending
        assert not ready.state.shutdown_close_dome
        assert notifications.matching("CRITICAL Shutting down due to critical error")
        assert notifications.matching("ERROR Critical error while checking AG cameras")
        assert notifications.matching("pre-observe checks failed.")

        # It does not start again nor keep power cycling the cameras.
        n_power_cycles = api.requests.count("GET /macros/power_cycle_ag_cameras")
        await clock.advance(3600)
        assert not ready.observer.is_observing
        assert (
            api.requests.count("GET /macros/power_cycle_ag_cameras") == n_power_cycles
        )

    @pytest.mark.parametrize(
        "cameras,guide_telescopes",
        [
            # One of the science cameras.
            (["10.8.38.111"], None),
            # One of the cameras of a sky telescope.
            (["10.8.38.113"], None),
            # Both cameras of a sky telescope.
            (["10.8.38.113", "10.8.38.114"], ["sci", "skyw", "spec"]),
        ],
    )
    async def test_some_cameras_not_pinging(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        pings: set[str],
        api: SimulatedAPI,
        clock: Clock,
        cameras: list[str],
        guide_telescopes: list[str] | None,
    ) -> None:
        """Continues observing without them, and tries to recover them only once."""

        api.tasks("GET /macros/power_cycle_ag_cameras")
        pings.update(cameras)
        await clock.advance(5000)

        assert len(tiles) >= 4
        assert ready.state.enabled
        assert ready.observer.is_observing
        assert api.requests.count("GET /macros/power_cycle_ag_cameras") == 1
        assert tiles.kwargs["guide_telescopes"] == guide_telescopes

        # If the cameras come back they are used again.
        pings.clear()
        await clock.advance(2100)
        assert ready.troubleshooter.failed_cameras == set()
        assert tiles.kwargs["guide_telescopes"] is None

    @pytest.mark.parametrize(
        "offline,guide_telescopes",
        [
            (["10.8.38.111"], None),
            (["10.8.38.113", "10.8.38.114"], ["sci", "skyw", "spec"]),
        ],
    )
    async def test_offline_cameras(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        pings: set[str],
        api: SimulatedAPI,
        clock: Clock,
        offline: list[str],
        guide_telescopes: list[str] | None,
    ) -> None:
        """Does not try to recover the cameras that are marked as offline."""

        set_offline(ready, offline)
        pings.update(offline)
        await clock.advance(3000)

        assert len(tiles) >= 3
        assert ready.state.enabled
        assert ready.observer.is_observing
        assert api.requests.count("GET /macros/power_cycle_ag_cameras") == 0
        assert tiles.kwargs["guide_telescopes"] == guide_telescopes

    @pytest.mark.parametrize("responds", [True, False])
    async def test_offline_camera_needed(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        pings: set[str],
        api: SimulatedAPI,
        clock: Clock,
        notifications: Notifications,
        responds: bool,
    ) -> None:
        """Shuts down if it is not possible to observe without the offline cameras."""

        set_offline(ready, ["10.8.38.117"])
        if not responds:
            pings.add("10.8.38.117")
        await clock.advance(1200)

        assert len(tiles) == 1
        assert not ready.observer.is_observing
        assert not ready.state.enabled
        assert ready.state.shutdown_pending
        assert notifications.matching(
            "cannot observe without the AG cameras that are marked as offline: "
            "spec-east."
        )
        assert api.requests.count("GET /macros/power_cycle_ag_cameras") == 0

    async def test_errored_specs(
        self,
        observing: None,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        tiles: Tiles,
        sent: SentCommands,
        clock: Clock,
    ) -> None:
        lvm.spec_status["sp1"] = {"ERROR", "IDLE"}
        await clock.advance(1100)

        assert lvm.spec_status["sp1"] == {"IDLE"}
        assert len(tiles) == 2

    async def test_troubleshooter_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        async def reset():
            pass

        ready.state.enabled = False
        monkeypatch.setattr(ready.troubleshooter, "reset", reset)
        ready.troubleshooter._event.clear()
        await clock.advance(1400)

        assert notifications.matching("CRITICAL The troubleshooter timed out")
        assert not ready.observer.is_observing


class TestStop:
    async def test_after_tile(
        self,
        observing: None,
        ready: Overwatcher,
        tiles: Tiles,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        ready.state.enabled = False
        await ready.observer.stop_observing(reason="Testing")

        assert ready.observer.is_cancelling
        assert ready.gort.observer.cancelling
        await clock.advance(500)
        assert ready.observer.is_observing

        await clock.advance(600)
        assert not ready.observer.is_observing
        assert not ready.observer.is_cancelling
        assert len(tiles) == 1
        assert notifications[-2:] == [
            (
                "INFO Stopping observations after the current tile completes. "
                "Reason: testing."
            ),
            "INFO The observing loop has ended.",
        ]

    async def test_immediate(
        self, observing: None, ready: Overwatcher, clock: Clock, logs: LogRecorder
    ) -> None:
        ready.state.enabled = False
        await ready.observer.stop_observing(immediate=True)

        assert not ready.observer.is_observing
        assert clock.elapsed < 200
        assert "INFO Cleanup recipe has completed." in logs

    async def test_immediate_cameras_exposing(
        self,
        observing: None,
        ready: Overwatcher,
        clock: Clock,
        lvm: SimulatedLVM,
        sent: SentCommands,
    ) -> None:
        """The cameras are not reconnected, and it does not wait for them."""

        lvm.ag_cameras["sci"]["east"] = "exposing"
        ready.state.enabled = False
        sent.clear()

        t0 = clock.elapsed
        await ready.observer.stop_observing(immediate=True)

        assert len(sent.matching("guider stop")) >= 4
        assert sent.matching("agcam reconnect") == []
        assert clock.elapsed - t0 < 10

    async def test_block(
        self, observing: None, ready: Overwatcher, clock: Clock
    ) -> None:
        ready.state.enabled = False
        await ready.observer.stop_observing(block=True)

        assert not ready.observer.is_observing
        assert clock.elapsed > 1000

    @pytest.mark.parametrize("block", [True, False])
    async def test_while_starting(
        self, ready: Overwatcher, monitor: None, tiles: Tiles, clock: Clock, block: bool
    ) -> None:
        """The startup finishes, but no tile is observed."""

        await clock.advance(5)
        assert ready.observer.is_observing
        ready.state.enabled = False

        await ready.observer.stop_observing(immediate=True, block=block)
        assert ready.observer._starting_observations is not block

        await clock.advance(1000)
        assert tiles == []

    async def test_not_observing(
        self, ready: Overwatcher, notifications: Notifications
    ) -> None:
        await ready.observer.stop_observing()
        ready.observer.cancel()
        assert notifications == []
        assert not ready.observer.is_cancelling

    async def test_dry_run(self, observing: None, ready: Overwatcher) -> None:
        ready.state.dry_run = True
        await ready.observer.stop_observing()
        assert not ready.observer.is_cancelling


class TestNextTile:
    @pytest.fixture()
    def no_tile(self, api: SimulatedAPI) -> None:
        api.set("GET /next_tile", api.tile(-999))

    async def test_waits(
        self,
        ready: Overwatcher,
        no_tile: None,
        api: SimulatedAPI,
        clock: Clock,
        database: SimulatedDatabase,
        notifications: Notifications,
    ) -> None:
        task = asyncio.create_task(ready.observer.get_next_tile())
        await clock.advance(1300)
        assert not task.done()

        api.set("GET /next_tile", api.tile(5))
        assert (await task).tile_id == 5

        assert len(notifications.matching("was unable to find a valid tile")) == 1
        assert len(notifications.matching("Still unable to find a valid tile")) == 1

        rows = database.rows("gortdb.overhead")
        assert len(rows) == 22
        assert rows[0]["duration"] == 60
        assert rows[0]["tile_id"] is None

    async def test_max_wait(
        self, ready: Overwatcher, no_tile: None, clock: Clock
    ) -> None:
        with pytest.raises(CancelObserveLoopError) as err:
            await ready.observer.get_next_tile(max_wait=300)

        assert err.value.shutdown
        assert clock.elapsed == pytest.approx(360, abs=1)

    async def test_no_wait(
        self, ready: Overwatcher, no_tile: None, clock: Clock
    ) -> None:
        with pytest.raises(GortError) as err:
            await ready.observer.get_next_tile(wait=False)

        assert err.value.error_code == ErrorCode.SCHEDULER_CANNOT_FIND_TILE
        assert clock.elapsed == 0

    async def test_database_down(
        self,
        ready: Overwatcher,
        no_tile: None,
        clock: Clock,
        database: SimulatedDatabase,
        logs: LogRecorder,
    ) -> None:
        database.down = True
        with pytest.raises(CancelObserveLoopError):
            await ready.observer.get_next_tile(max_wait=100)
        assert "Failed to record overheads" in logs


class TestFocus:
    @pytest.mark.parametrize(
        "age,mjd_focus,expected",
        [(100, True, False), (7201, True, True), (100, False, True)],
    )
    async def test_should_focus(
        self,
        ready: Overwatcher,
        focused: Callable[..., Any],
        age: int,
        mjd_focus: bool,
        expected: bool,
    ) -> None:
        focused(age)
        ready.observer.mjd_focus = mjd_focus

        assert await ready.observer.should_focus() is expected
        assert await ready.observer.should_focus(force=True)

    @pytest.mark.parametrize("require,expected", [(True, True), (False, False)])
    async def test_never(
        self, ready: Overwatcher, config: Any, require: bool, expected: bool
    ) -> None:
        focus = ready.config["overwatcher"]["observer"]["focus"]
        focus.update(every=0, require_mjd_sweep=require)

        assert await ready.observer.should_focus() is expected
        ready.observer.mjd_focus = True
        assert not await ready.observer.should_focus()

    async def test_on_error(self, ready: Overwatcher) -> None:
        ready.config["overwatcher"]["observer"]["focus"].update(every=0, on_error=True)
        assert await ready.observer.should_focus(is_error=True)
        assert not await ready.observer.should_focus()

    async def test_sweep(
        self, ready: Overwatcher, sent: SentCommands, redis_db: SimulatedRedis
    ) -> None:
        await ready.observer.reset()
        ready.observer.force_focus = True

        assert await ready.observer.focus_sweep()

        assert len(sent.matching("guider focus")) == 4
        assert ready.observer.mjd_focus
        assert not ready.observer.force_focus
        assert not ready.observer.focusing
        assert redis_db.data["overwatcher:observer:61055"] == {"focused": True}

        ready.observer.mjd_focus = False
        await ready.observer.reset()
        assert ready.observer.mjd_focus

    async def test_sweep_fails(
        self,
        ready: Overwatcher,
        monkeypatch: pytest.MonkeyPatch,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        calls = []

        async def focus(**_: Any):
            calls.append(clock.elapsed)
            raise ValueError("It failed.")

        monkeypatch.setattr(ready.gort.guiders, "focus", focus)
        assert not await ready.observer.focus_sweep()

        assert len(calls) == 2
        assert not ready.observer.mjd_focus
        assert notifications[-1] == (
            "WARNING Failed twice while focusing the telescopes: it failed. "
            "Continuing without a focus sweep."
        )

    async def test_sweep_bad_focus(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        """If a telescope does not focus the sweep is repeated once."""

        lvm.best_focus["skye"] = {"focus": 35, "fwhm": 1, "r2": 0.1}
        assert not await ready.observer.focus_sweep()

        assert len(sent.matching("guider focus -")) == 8
        assert not ready.observer.mjd_focus
        assert notifications[-1].startswith("WARNING Failed twice while focusing")

    async def test_sweep_second_attempt(
        self, ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        results = [False, True]

        async def focus(**_: Any):
            return results.pop(0)

        monkeypatch.setattr(ready.gort.guiders, "focus", focus)
        assert await ready.observer.focus_sweep()
        assert ready.observer.mjd_focus

    async def test_sweep_without_cameras(
        self, ready: Overwatcher, monkeypatch: pytest.MonkeyPatch, sent: SentCommands
    ) -> None:
        """The sky telescopes that do not have working cameras are not focused."""

        telescopes = ["sci", "skyw", "spec"]
        monkeypatch.setattr(ready.observer, "get_guide_telescopes", lambda: telescopes)
        sent.fail("lvm.skye.guider focus")

        assert await ready.observer.focus_sweep()
        assert len(sent.matching("guider focus -")) == 3

    async def test_retry_interval(
        self, ready: Overwatcher, focused: Callable[..., Any], clock: Clock
    ) -> None:
        """After a failed sweep it waits before trying again, unless it is forced."""

        ready.observer.mjd_focus = False
        ready.observer._last_failed_focus = clock.start + clock.elapsed

        await clock.advance(3500)
        assert not await ready.observer.should_focus()
        assert await ready.observer.should_focus(force=True)

        await clock.advance(200)
        assert await ready.observer.should_focus()

    async def test_bad_focus_in_the_loop(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        lvm: SimulatedLVM,
        sent: SentCommands,
        clock: Clock,
        dome_open: None,
    ) -> None:
        """It continues observing, without focusing before each tile."""

        lvm.best_focus["sci"] = {"focus": 35, "fwhm": 1, "r2": 0.1}
        ready.observer.mjd_focus = False
        await clock.advance(3000)

        assert len(sent.matching("guider focus -")) == 8
        assert len(tiles) > 1

    async def test_redis_down(
        self, ready: Overwatcher, redis_db: SimulatedRedis, logs: LogRecorder
    ) -> None:
        redis_db.down = True
        assert await ready.observer.focus_sweep()
        assert "Failed to update Redis with MJD focus" in logs

    async def test_in_the_loop(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        sent: SentCommands,
        clock: Clock,
        dome_open: None,
    ) -> None:
        ready.observer.force_focus = True
        await clock.advance(200)

        assert len(sent.matching("guider focus -")) == 4
        assert len(tiles) == 1


class TestNightDarks:
    """The AG darks taken before sunset are not used to guide."""

    async def test_startup(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        sent: SentCommands,
        clock: Clock,
        redis_db: SimulatedRedis,
    ) -> None:
        """The startup takes the darks. They are not repeated."""

        await ready.observer.reset()
        await clock.advance(2000)

        assert len(tiles) > 0
        assert len(sent.matching('guider expose -f "dark"')) == 4
        assert redis_db.data["overwatcher:observer:61055"]["night_darks"]

    async def test_dome_open(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        sent: SentCommands,
        clock: Clock,
        dome_open: None,
        notifications: Notifications,
    ) -> None:
        """Without the startup, the loop takes the darks, but only once."""

        await ready.observer.reset()
        await clock.advance(200)

        assert len(tiles) == 1
        assert len(sent.matching('guider expose -f "dark"')) == 4
        assert any("Taking them now." in message for message in notifications)

        # The loop starts again. It also remembers it if the Overwatcher restarts.
        await ready.observer.stop_observing(immediate=True)
        ready.observer.night_darks = False
        await ready.observer.reset()
        assert ready.observer.night_darks

        await clock.advance(200)
        assert len(tiles) == 2
        assert len(sent.matching('guider expose -f "dark"')) == 4

    async def test_fails(
        self,
        ready: Overwatcher,
        monitor: None,
        tiles: Tiles,
        sent: SentCommands,
        clock: Clock,
        dome_open: None,
        notifications: Notifications,
    ) -> None:
        """It continues observing, and tries again when the loop restarts."""

        sent.fail('lvm.sci.guider expose -f "dark"')
        await clock.advance(200)

        assert len(tiles) == 1
        assert not ready.observer.night_darks
        assert any(
            message.startswith("WARNING Failed to take AG darks")
            for message in notifications
        )

    async def test_redis_down(
        self, ready: Overwatcher, redis_db: SimulatedRedis, logs: LogRecorder
    ) -> None:
        redis_db.down = True
        assert await ready.observer.take_night_darks()
        assert ready.observer.night_darks
        assert "Failed to update Redis with AG darks" in logs


async def test_reset_without_sjd(
    monkeypatch: pytest.MonkeyPatch, ready: Overwatcher, logs: LogRecorder
) -> None:
    monkeypatch.setattr(ready.ephemeris, "sjd", None)
    await ready.observer.reset()
    assert not ready.observer.mjd_focus
    assert "Cannot get SJD from ephemeris." in logs


async def test_post_exposure(ready: Overwatcher) -> None:
    observer = ready.observer
    assert await observer.post_exposure(True)

    with pytest.raises(GortError, match="o exposure was returned"):
        await observer.post_exposure(False)

    observer._cancelling = True
    assert not await observer.post_exposure(True)


async def test_next_exposure_completes(
    observing: None, ready: Overwatcher, clock: Clock
) -> None:
    assert ready.observer.next_exposure_completes > 0
    await ready.observer.stop_observing(immediate=True)
    assert ready.observer.next_exposure_completes == 0


@pytest.mark.parametrize("n_stops", [1, 2])
def test_immediate_stops(
    dome_open: None,
    sent: SentCommands,
    n_stops: int,
) -> None:
    """Stops the observations, immediately, while acquiring.

    The second one happens in ``finish_observation()``. If that raises a
    ``KeyboardInterrupt``, ``asyncio`` propagates it and the Overwatcher ends. Since that
    would also end the tests, this one uses its own event loop.

    """

    from gort import Gort
    from gort.overwatcher import Overwatcher

    sent.take("lvm.sci.guider stop", 1)

    async def observe() -> None:
        client = Gort(log_file_path=False, use_rich_output=False)
        overwatcher = Overwatcher(await client.init())
        await overwatcher.ephemeris.update_ephemeris()

        observer = overwatcher.observer
        observer.mjd_focus = True
        observer.observe_loop = asyncio.create_task(observer.observe_loop_task())

        while client.observer.get_running_stage() != "acquire":
            await asyncio.sleep(1)
        await asyncio.sleep(5)

        stops = []
        for _ in range(n_stops):
            stops.append(asyncio.create_task(observer.stop_observing(immediate=True)))
            await asyncio.sleep(0.5)
        await asyncio.gather(*stops)

        assert not observer.is_observing

    loop = SimulatedLoop()
    interrupted = False
    try:
        loop.run_until_complete(observe())
    except KeyboardInterrupt:
        interrupted = True
    finally:
        loop.close()

    assert not interrupted
