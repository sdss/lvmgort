#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_calibrations.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort.exceptions import GortError
from gort.overwatcher.calibrations import (
    CalibrationModel,
    CalibrationSchedule,
    CalibrationsOverwatcher,
    CalibrationState,
)
from gort.recipes.calibrations import ExposureTimeTooLong


if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable

    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..services import SimulatedRedis
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


HOUR = 3600


def calibration(name="test", min_start_time=-100, **kwargs):
    return {
        "name": name,
        "recipe": "test_recipe",
        "min_start_time": min_start_time,
        "time_mode": "secs_after_sunset",
        **kwargs,
    }


@pytest.fixture()
def recipes(ready: Overwatcher, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Records the recipes that are run. They can be made to fail."""

    class Recipes(list):
        error: BaseException | None = None

        async def execute(self, recipe, **kwargs):
            self.append((recipe, kwargs))
            if self.error:
                raise self.error

    recipes = Recipes()
    monkeypatch.setattr(ready.gort, "execute_recipe", recipes.execute)

    return recipes


@pytest.fixture()
def set_schedule(ready: Overwatcher) -> Callable[..., Any]:
    """Changes the calibrations."""

    def _set_schedule(*calibrations):
        ready.calibrations.schedule.update_schedule(list(calibrations), reset=True)
        return ready.calibrations.schedule.calibrations

    return _set_schedule


class TestSchedule:
    async def test_default(self, ready: Overwatcher, redis_db: SimulatedRedis) -> None:
        """The calibrations in the default file."""

        schedule = ready.calibrations.schedule
        assert ready.ephemeris.ephemeris is not None
        sunset = ready.ephemeris.ephemeris.sunset
        sunset = (sunset - 2440587.5) * 86400

        assert schedule.sjd == 61055
        assert {
            cal.name: (
                None if cal.start_time is None else round(cal.start_time - sunset),
                None
                if cal.max_start_time is None
                else round(cal.max_start_time - sunset),
                cal.model.disabled,
            )
            for cal in schedule.calibrations
        } == {
            "twilight_flats_sunset": (0, 300, False),
            "quick_cals": (1800, 3600, False),
            "bias_sequence": (None, 3600, False),
            "long_term_calibrations": (3600, None, True),
        }
        assert redis_db.data["overwatcher:calibrations:61055"]["quick_cals"] == {
            "name": "quick_cals",
            "state": "waiting",
        }

    async def test_state_from_redis(
        self, ready: Overwatcher, redis_db: SimulatedRedis
    ) -> None:
        """If the Overwatcher is restarted the state is read from Redis."""

        redis_db.set("overwatcher:calibrations:61055", ".quick_cals.state", "done")
        await ready.calibrations.reset()

        cal = ready.calibrations.schedule.get_calibration("quick_cals")
        assert cal is not None
        assert cal.state == CalibrationState.DONE
        assert cal.is_finished()

        ready.calibrations.schedule.update_schedule(
            ready.calibrations.cals_file, reset=True
        )
        cal = ready.calibrations.schedule.get_calibration("quick_cals")
        assert cal is not None
        assert cal.state == CalibrationState.WAITING

    async def test_new_calibration_not_in_redis(
        self, ready: Overwatcher, redis_db: SimulatedRedis
    ) -> None:
        ready.calibrations.schedule.update_schedule([calibration("new")])

        assert redis_db.data["overwatcher:calibrations:61055"]["new"] == {
            "name": "new",
            "state": "waiting",
        }

    async def test_get_calibration(self, ready: Overwatcher) -> None:
        assert ready.calibrations.schedule.get_calibration("bad") is None

    async def test_no_ephemeris(
        self, overwatcher: Overwatcher, logs: LogRecorder
    ) -> None:
        overwatcher.calibrations.schedule.update_schedule([calibration()])

        assert overwatcher.calibrations.schedule.calibrations == []
        assert "Ephemeris are not available. Not updating schedule." in logs

    async def test_no_calibrations(self, ready: Overwatcher, logs: LogRecorder) -> None:
        ready.calibrations.schedule.update_schedule([])
        assert "No calibrations found." in logs

    async def test_file(
        self, ready: Overwatcher, tmp_path: pathlib.Path, logs: LogRecorder
    ) -> None:
        file = tmp_path / "cals.yaml"
        file.write_text("- {name: a, recipe: test_recipe, after: b}")
        await ready.calibrations.reset(file)
        assert [cal.name for cal in ready.calibrations.schedule.calibrations] == ["a"]

        file.write_text("a: 1")
        await ready.calibrations.reset(file)
        assert (
            "Error updating calibrations schedule: calibrations file is badly" in logs
        )

    async def test_file_from_config(
        self, ready: Overwatcher, tmp_path: pathlib.Path
    ) -> None:
        """The file in the configuration replaces the default one."""

        default = CalibrationsOverwatcher(ready).cals_file
        assert str(default).endswith("etc/calibrations.yaml")

        file = tmp_path / "cals.yaml"
        file.write_text(
            "- {name: a, recipe: twilight_flats, min_start_time: 0, "
            "time_mode: secs_after_sunset, extra_args: {km_angles: [-128.8, 96.2]}}"
        )
        ready.config["overwatcher"]["calibrations_file"] = str(file)

        cals = CalibrationsOverwatcher(ready)
        await cals.reset()
        (cal,) = cals.schedule.calibrations
        assert cal.model.extra_args == {"km_angles": [-128.8, 96.2]}

        # A file passed explicitly has priority.
        assert CalibrationsOverwatcher(ready, default).cals_file == default

    async def test_update_on_init(self, ready: Overwatcher) -> None:
        schedule = CalibrationSchedule(ready.calibrations, [calibration()])
        assert len(schedule.calibrations) == 1

    def test_model_requires_start(self) -> None:
        with pytest.raises(Exception, match="min_start_time or after are required"):
            CalibrationModel(name="test", recipe="test_recipe")

    @pytest.mark.parametrize(
        "mode,min_time,max_time,expected",
        [
            ("secs_before_sunrise", 900, 600, ("sunrise", -900, -600)),
            ("secs_after_sunset", 900, None, ("sunset", 900, None)),
            # The UTC times are hours since the midnight before the sunset.
            ("utc", 22, 23, ("utc", 22 * HOUR, 23 * HOUR)),
            ("utc", 22, 1, ("utc", 22 * HOUR, 25 * HOUR)),
        ],
    )
    async def test_time_modes(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        mode,
        min_time,
        max_time,
        expected,
    ) -> None:
        cal = set_schedule(
            calibration(
                min_start_time=min_time, max_start_time=max_time, time_mode=mode
            )
        )[0]

        ephemeris = ready.ephemeris.ephemeris
        assert ephemeris is not None
        reference = {
            "sunset": (ephemeris.sunset - 2440587.5) * 86400,
            "sunrise": (ephemeris.sunrise - 2440587.5) * 86400,
            "utc": (ephemeris.SJD - 1 - 40587) * 86400,
        }[expected[0]]

        assert cal.start_time == pytest.approx(reference + expected[1], abs=0.1)
        if expected[2] is None:
            assert cal.max_start_time is None
        else:
            assert cal.max_start_time == pytest.approx(reference + expected[2], abs=0.1)

    async def test_time_mode_jd(self, set_schedule: Callable[..., Any]) -> None:
        cal = set_schedule(
            calibration(time_mode="jd", min_start_time=2461000, max_start_time=2461001)
        )[0]
        assert cal.start_time == (2461000 - 2440587.5) * 86400
        assert cal.max_start_time == cal.start_time + 86400


class TestGetNext:
    async def get_next(self, ready):
        cal = await ready.calibrations.schedule.get_next()
        return cal.name if cal else None

    async def test_priority(
        self, ready: Overwatcher, set_schedule: Callable[..., Any]
    ) -> None:
        set_schedule(calibration("a"), calibration("b", priority=6))
        assert await self.get_next(ready) == "b"

    async def test_running(
        self, ready: Overwatcher, set_schedule: Callable[..., Any]
    ) -> None:
        cals = set_schedule(calibration("a"), calibration("b"))
        cals[1].state = CalibrationState.RUNNING
        assert await self.get_next(ready) == "b"

    async def test_retrying(
        self, ready: Overwatcher, set_schedule: Callable[..., Any]
    ) -> None:
        cals = set_schedule(calibration("a", min_start_time=20 * HOUR))
        cals[0].state = CalibrationState.RETRYING
        assert await self.get_next(ready) == "a"

    async def test_troubleshooting(
        self, ready: Overwatcher, set_schedule: Callable[..., Any]
    ) -> None:
        set_schedule(calibration("a"))
        ready.state.troubleshooting = True
        assert await self.get_next(ready) is None

    async def test_disabled(
        self, ready: Overwatcher, set_schedule: Callable[..., Any]
    ) -> None:
        set_schedule(calibration("a", disabled=True))
        assert await self.get_next(ready) is None

    @pytest.mark.parametrize("state", ["DONE", "FAILED", "CANCELLED"])
    async def test_after(
        self, ready: Overwatcher, set_schedule: Callable[..., Any], state: str
    ) -> None:
        """It waits until the previous one finishes, even if it failed."""

        cals = set_schedule(
            calibration("a", min_start_time=20 * HOUR, priority=6),
            calibration("b", min_start_time=None, after="a"),
        )
        assert await self.get_next(ready) is None

        cals[0].state = CalibrationState[state]
        assert await self.get_next(ready) == "b"

    async def test_too_late(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        notifications: Notifications,
        api: SimulatedAPI,
    ) -> None:
        cals = set_schedule(calibration("a", max_start_time=0))
        assert await self.get_next(ready) is None

        assert cals[0].state == CalibrationState.FAILED
        assert notifications == [
            "ERROR Skipping calibration a as it's too late to start it."
        ]
        assert api.payloads("POST /logs/night-logs/comments/add")[0]["comment"] == (
            "Calibration a failed. Reason: too late to start the calibration. "
            "See log for more details."
        )

    @pytest.mark.parametrize(
        "dome,seconds,starts",
        [
            (None, 0, True),
            (None, 10, False),
            # The dome is closed. There are 200 seconds to open it.
            ("closed", 10, False),
            ("open", 190, True),
            ("open", 210, False),
        ],
    )
    async def test_dome_buffer(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        dome: str | None,
        seconds: int,
        starts: bool,
    ) -> None:
        start = 3.2 * HOUR + seconds
        set_schedule(calibration("a", min_start_time=start - 0.1, dome=dome))
        assert (await self.get_next(ready) == "a") is starts


class TestRunCalibration:
    async def test_run(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        redis_db: SimulatedRedis,
        notifications: Notifications,
    ) -> None:
        cal = set_schedule(calibration(extra_args={"fail": False}))[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == [("test_recipe", {"fail": False})]
        assert notifications == [
            "INFO Running calibration test.",
            "INFO Running recipe 'test_recipe' for calibration test.",
            "INFO Calibration test is done.",
        ]
        # The state is only set to done by the monitor task.
        assert cal.state == CalibrationState.RUNNING
        assert ready.calibrations.is_calibrating()
        data = redis_db.data["overwatcher:calibrations:61055"]
        assert data["test"]["state"] == "running"

    async def test_finished(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        logs: LogRecorder,
    ) -> None:
        cal = set_schedule(calibration())[0]
        cal.state = CalibrationState.FAILED
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert "Calibration test is already finished. Skipping." in logs

    async def test_dry_run(
        self, ready: Overwatcher, set_schedule: Callable[..., Any], recipes: Any
    ) -> None:
        ready.state.dry_run = True
        cal = set_schedule(calibration())[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.DONE

    async def test_another_running(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        notifications: Notifications,
    ) -> None:
        cals = set_schedule(calibration("a"), calibration("b"))
        cals[0].state = CalibrationState.RUNNING
        await ready.calibrations.run_calibration(cals[1])

        assert recipes == []
        assert cals[1].state == CalibrationState.RETRYING
        assert notifications == [
            "WARNING Cannot run b. A calibration is already running!"
        ]

    async def test_not_allowed(
        self, ready: Overwatcher, set_schedule: Callable[..., Any], recipes: Any
    ) -> None:
        ready.state.allow_calibrations = False
        cal = set_schedule(calibration())[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.RETRYING

    async def test_max_try_time_zero(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        notifications: Notifications,
    ) -> None:
        ready.state.allow_calibrations = False
        cal = set_schedule(calibration(max_try_time=0))[0]
        await ready.calibrations.run_calibration(cal)

        assert cal.state == CalibrationState.FAILED

    async def test_too_late(
        self, ready: Overwatcher, set_schedule: Callable[..., Any], recipes: Any
    ) -> None:
        cal = set_schedule(calibration(max_start_time=0))[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.FAILED

    @pytest.mark.parametrize("immediate", [True, False])
    async def test_stops_observing(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        monkeypatch: pytest.MonkeyPatch,
        immediate: bool,
    ) -> None:
        calls = []

        async def stop_observing(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(ready.observer, "stop_observing", stop_observing)
        ready.state.observing = True

        cal = set_schedule(calibration(abort_observing=immediate))[0]
        await ready.calibrations.run_calibration(cal)

        assert calls == [
            {"reason": "Scheduled calibration", "immediate": immediate, "block": True}
        ]
        assert len(recipes) == 1

    @pytest.mark.parametrize("current", ["OPEN", "CLOSED"])
    @pytest.mark.parametrize("dome", ["open", "closed", None])
    async def test_moves_dome(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        lvm: SimulatedLVM,
        current: str,
        dome: str | None,
    ) -> None:
        lvm.dome = {current, "DRIVE_AVAILABLE"}

        cal = set_schedule(calibration(dome=dome))[0]
        await ready.calibrations.run_calibration(cal)

        assert (dome or current).upper() in lvm.dome
        assert len(recipes) == 1

    async def test_waits_for_dome(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        lvm: SimulatedLVM,
        clock: Clock,
    ) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}
        lvm.create_task(lvm.move_dome("close"))
        await clock.advance(1)

        cal = set_schedule(calibration(dome="open"))[0]
        await ready.calibrations.run_calibration(cal)

        assert "OPEN" in lvm.dome
        assert clock.elapsed == pytest.approx(122, abs=5)

    async def test_dome_keeps_moving(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        lvm: SimulatedLVM,
    ) -> None:
        lvm.dome = {"MOTOR_CLOSING", "MOVING"}
        cal = set_schedule(calibration(dome="open"))[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.FAILED

    async def test_dome_unsafe(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        sent: SentCommands,
    ) -> None:
        ready.state.safe = False
        cal = set_schedule(calibration(dome="open"))[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.FAILED

    async def test_dome_closes_only_if_safe(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        dome_open: None,
        lvm: SimulatedLVM,
    ) -> None:
        """If it is not safe the calibration does not close the dome either."""

        ready.state.safe = False
        cal = set_schedule(calibration(dome="closed"))[0]
        await ready.calibrations.run_calibration(cal)

        assert cal.state == CalibrationState.FAILED
        assert "OPEN" in lvm.dome

    async def test_dome_disabled(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        lvm: SimulatedLVM,
    ) -> None:
        """The dome is only moved if the Overwatcher is enabled."""

        ready.state.enabled = False
        cal = set_schedule(calibration(dome="open"))[0]
        await ready.calibrations.run_calibration(cal)

        assert recipes == []
        assert cal.state == CalibrationState.RETRYING

    async def test_disabled_without_moving_the_dome(
        self, ready: Overwatcher, set_schedule: Callable[..., Any], recipes: Any
    ) -> None:
        """Calibrations are taken when disabled, if the dome is in position."""

        ready.state.enabled = False
        cal = set_schedule(calibration(dome="closed"))[0]
        await ready.calibrations.run_calibration(cal)

        assert len(recipes) == 1


class TestMonitor:
    """The task that runs the calibrations when it is time."""

    @pytest.fixture()
    async def monitor(self, ready: Overwatcher, recipes: Any) -> None:
        await ready.calibrations.run()

    async def test_done(
        self,
        monitor: None,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
    ) -> None:
        cals = set_schedule(calibration("a"), calibration("b", after="a"))
        await clock.advance(60)

        assert len(recipes) == 2
        assert [cal.state for cal in cals] == [CalibrationState.DONE] * 2

    async def test_not_allowed(
        self,
        monitor: None,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
    ) -> None:
        ready.state.allow_calibrations = False
        cals = set_schedule(calibration())
        await clock.advance(60)

        assert recipes == []
        assert cals[0].state == CalibrationState.WAITING

    async def test_failed(
        self,
        monitor: None,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """If the recipe fails it is not tried again."""

        recipes.error = GortError("Bad lamp.")
        cals = set_schedule(calibration())
        await clock.advance(600)

        assert len(recipes) == 1
        assert cals[0].state == CalibrationState.FAILED
        assert notifications[-1] == (
            "ERROR Error running calibration test: "
            "error 0 (UNCATEGORISED_ERROR): bad lamp."
        )

    async def test_exposure_too_long(
        self,
        monitor: None,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """Twilight flats that end because it is too dark are not an error."""

        recipes.error = ExposureTimeTooLong("Too long.")
        cals = set_schedule(calibration())
        await clock.advance(60)

        assert cals[0].state == CalibrationState.DONE
        assert notifications[-2:] == [
            "WARNING Too long.",
            "INFO Calibration test is done.",
        ]

    async def test_retries_until_max_try_time(
        self,
        monitor: None,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """The time counts since the last time that it was marked as running."""

        ready.state.enabled = False
        cals = set_schedule(calibration(dome="open", max_try_time=100))
        await clock.advance(1000)

        assert recipes == []
        # It has been trying for much longer than 100 seconds.
        assert cals[0].state == CalibrationState.RETRYING

    async def test_retry_succeeds(
        self,
        monitor: None,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
    ) -> None:
        ready.state.enabled = False
        cals = set_schedule(calibration(dome="open"))
        await clock.advance(60)
        ready.state.enabled = True
        await clock.advance(120)

        assert len(recipes) == 1
        assert cals[0].state == CalibrationState.DONE

    @pytest.mark.parametrize("close_after", [True, False])
    @pytest.mark.parametrize("fails", [True, False])
    async def test_close_dome_after(
        self,
        monitor: None,
        set_schedule: Callable[..., Any],
        recipes: Any,
        clock: Clock,
        lvm: SimulatedLVM,
        close_after: bool,
        fails: bool,
    ) -> None:
        """The dome is also closed if the calibration fails."""

        if fails:
            recipes.error = ValueError()
        cals = set_schedule(calibration(dome="open", close_dome_after=close_after))
        await clock.advance(200)

        assert ("CLOSED" in lvm.dome) is close_after
        assert cals[0].is_finished()

    async def test_dome_locked(
        self,
        monitor: None,
        ready: Overwatcher,
        dome_open: None,
        set_schedule: Callable[..., Any],
        clock: Clock,
        lvm: SimulatedLVM,
        notifications: Notifications,
    ) -> None:
        ready.dome.locked = True
        cals = set_schedule(calibration(close_dome_after=True))
        await clock.advance(200)

        assert "OPEN" in lvm.dome
        assert cals[0].state == CalibrationState.DONE
        assert notifications[-1] == (
            "WARNING Dome is locked. Not closing it after calibration."
        )

    @pytest.mark.parametrize("close_after", [True, False])
    async def test_cancel(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        clock: Clock,
        lvm: SimulatedLVM,
        dome_open: None,
        notifications: Notifications,
        close_after: bool,
    ) -> None:
        await ready.calibrations.run()
        cals = set_schedule(calibration(close_dome_after=close_after))
        await clock.advance(12)
        assert ready.calibrations.is_calibrating()

        await ready.calibrations.cancel()

        assert cals[0].state == CalibrationState.CANCELLED
        assert not ready.calibrations.is_calibrating()
        assert ("CLOSED" in lvm.dome) is close_after
        assert "WARNING Cancelling calibration test." in notifications

        # The monitor continues.
        cals = set_schedule(calibration("other"))
        await clock.advance(20)
        assert cals[0].state == CalibrationState.DONE

    async def test_cancel_nothing(
        self, ready: Overwatcher, notifications: Notifications
    ) -> None:
        await ready.calibrations.cancel()
        assert notifications == []

    async def test_module_cancel_does_not_stop_the_tasks(
        self, monitor: None, ready: Overwatcher
    ) -> None:
        """The method that stops the modules has been overridden."""

        await ready.calibrations.cancel()
        assert ready.calibrations.is_running
        task_runner = ready.calibrations.tasks[0]._task_runner
        assert task_runner is not None and not task_runner.done()

    @pytest.mark.parametrize("recorded", [True, False])
    async def test_stop(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        recorded: bool,
    ) -> None:
        """Stopping the module also stops the monitor if it is calibrating."""

        async def run_calibration(calibration):
            if recorded:
                await calibration.record_state(CalibrationState.RUNNING)
            await asyncio.sleep(1000)

        monkeypatch.setattr(ready.calibrations, "run_calibration", run_calibration)
        await ready.calibrations.run()
        cals = set_schedule(calibration())
        await clock.advance(12)
        assert ready.calibrations.is_task_running()

        await asyncio.wait_for(ready.calibrations.stop(), 60)

        assert cals[0].state == CalibrationState.CANCELLED
        assert ready.calibrations.tasks[0]._task_runner is None
        assert not ready.calibrations.is_running

    async def test_fails_to_close_dome_on_cancel(
        self,
        ready: Overwatcher,
        set_schedule: Callable[..., Any],
        clock: Clock,
        dome_open: None,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        sent.fail("lvmecp dome close")
        await ready.calibrations.run()
        set_schedule(calibration(close_dome_after=True))
        await clock.advance(12)
        await ready.calibrations.cancel()

        assert notifications.matching("ERROR Error closing the dome after calibration")
