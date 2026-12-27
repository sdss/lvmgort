#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_tasks.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort.overwatcher.calibrations import CalibrationState
from gort.overwatcher.helpers.tasks import PostObservingTask

from .test_calibrations import calibration


if TYPE_CHECKING:
    from collections.abc import Callable

    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..services import SimulatedRedis
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture(autouse=True)
def actions(
    ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[Any, dict[str, Any]]]:
    """Records the recipes that are run."""

    actions = []

    async def execute_recipe(recipe, **kwargs):
        actions.append((recipe, kwargs))

    monkeypatch.setattr(ready.gort, "execute_recipe", execute_recipe)

    return actions


@pytest.fixture()
async def set_night(ready: Overwatcher, api: SimulatedAPI) -> Callable[..., Any]:
    async def _set_night(hours):
        api.set_night(hours)
        await ready.ephemeris.update_ephemeris()

    return _set_night


#: Hours between the sunset and the evening twilight in the simulation.
SUNSET = -1.2


@pytest.mark.parametrize(
    "minutes_to_sunset,runs",
    [(31, False), (29, True), (11, True), (9, False), (-1, False)],
)
async def test_pre_observing(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    actions: list[tuple[Any, dict[str, Any]]],
    notifications: Notifications,
    minutes_to_sunset: int,
    runs: bool,
) -> None:
    await set_night(SUNSET - minutes_to_sunset / 60)
    await ready.daily_tasks["pre_observing"].run()

    assert ready.daily_tasks["pre_observing"].done is runs
    assert actions == ([("pre-observing", {"reboot_ags": True})] if runs else [])
    if runs:
        assert notifications == [
            "INFO Running daily task pre_observing.",
            "INFO Task pre_observing has been completed.",
        ]


@pytest.mark.parametrize("problem", ["exposing", "error", "calibrating", "observing"])
async def test_pre_observing_not_idle(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    lvm: SimulatedLVM,
    sent: SentCommands,
    actions: list[tuple[Any, dict[str, Any]]],
    problem: str,
) -> None:
    await set_night(SUNSET - 20 / 60)
    if problem == "exposing":
        lvm.spec_status["sp1"] = {"EXPOSING"}
    elif problem == "error":
        sent.fail("lvmscp.sp1 status")
    else:
        setattr(ready.state, problem, True)

    await ready.daily_tasks["pre_observing"].run()
    assert actions == []


async def test_failed_task_is_done(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    notifications: Notifications,
) -> None:
    """The tasks are not repeated, even if they fail."""

    async def fail(*_, **__):
        raise ValueError("It failed.")

    await set_night(SUNSET - 20 / 60)
    monkeypatch.setattr(ready.gort, "execute_recipe", fail)
    await ready.daily_tasks["pre_observing"].run()

    assert ready.daily_tasks["pre_observing"].done
    assert "CRITICAL Error running pre-observing task: it failed." in notifications


async def test_error_in_task(
    ready: Overwatcher, monkeypatch: pytest.MonkeyPatch, notifications: Notifications
) -> None:
    task = ready.daily_tasks["pre_observing"]

    async def run():
        return True

    async def fail():
        raise ValueError("It failed.")

    monkeypatch.setattr(task, "_should_run", run)
    monkeypatch.setattr(task, "_run_internal", fail)
    await task.run()

    assert task.done
    assert "ERROR Error running daily task pre_observing: it failed." in notifications


async def test_no_ephemeris(
    ready: Overwatcher, actions: list[tuple[Any, dict[str, Any]]]
) -> None:
    ready.ephemeris.ephemeris = None
    await ready.daily_tasks.run_all()
    assert actions == []


async def test_done_is_saved(
    ready: Overwatcher,
    redis_db: SimulatedRedis,
    clock: Clock,
    set_night: Callable[..., Any],
    actions: list[tuple[Any, dict[str, Any]]],
) -> None:
    """The status is stored in Redis, and it is reset when the MJD changes."""

    task = ready.daily_tasks["pre_observing"]
    task.mark_done()

    key = "overwatcher:daily_tasks:pre_observing"
    assert redis_db.data[key] == {"name": "pre_observing", "mjd": 61055, "done": True}

    new = type(task)(ready)
    assert new.done
    assert new.mjd == 61055

    await set_night(SUNSET - 20 / 60)
    await task.run()
    assert actions == []

    await clock.advance(86400)
    await set_night(SUNSET - 20 / 60)
    await task.run()
    assert task.mjd == 61056
    assert len(actions) == 1


async def test_disabled_in_config(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    actions: list[tuple[Any, dict[str, Any]]],
) -> None:
    ready.config["overwatcher"]["tasks"]["pre_observing"] = {"disabled": True}
    await set_night(SUNSET - 20 / 60)
    await ready.daily_tasks["pre_observing"].run()

    assert actions == []


@pytest.mark.parametrize(
    "minutes_to_sunset,runs", [(61, False), (59, True), (51, True), (49, False)]
)
async def test_power_cycle(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    api: SimulatedAPI,
    notifications: Notifications,
    minutes_to_sunset: int,
    runs: bool,
) -> None:
    api.tasks("GET /macros/power_cycle_ag_cameras")
    await set_night(SUNSET - minutes_to_sunset / 60)
    await ready.daily_tasks["ags_power_cycle"].run()

    assert ready.daily_tasks["ags_power_cycle"].done is runs
    requests = [req for req in api.requests if "power_cycle" in req]
    assert (len(requests) > 0) is runs
    assert ("INFO AG cameras have been power cycled." in notifications) is runs


@pytest.mark.parametrize(
    "minutes_after_twilight,runs", [(14, False), (16, True), (29, True), (31, False)]
)
async def test_post_observing(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    dome_open: None,
    lvm: SimulatedLVM,
    actions: list[tuple[Any, dict[str, Any]]],
    minutes_after_twilight: int,
    runs: bool,
) -> None:
    ready.calibrations.schedule.calibrations = []
    await set_night(8 + minutes_after_twilight / 60)
    await ready.daily_tasks["post_observing"].run()

    assert ready.daily_tasks["post_observing"].done is runs
    assert ("CLOSED" in lvm.dome) is runs
    assert actions == ([("post-observing", {"send_email": True})] if runs else [])


async def test_post_observing_specs_error(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    sent: SentCommands,
    actions: list[tuple[Any, dict[str, Any]]],
) -> None:
    await set_night(8.3)
    sent.fail("lvmscp.sp1 status")
    await ready.daily_tasks["post_observing"].run()
    assert actions == []


async def test_post_observing_dome_fails(
    ready: Overwatcher,
    set_night: Callable[..., Any],
    dome_open: None,
    sent: SentCommands,
    actions: list[tuple[Any, dict[str, Any]]],
    notifications: Notifications,
) -> None:
    sent.fail("lvmecp dome close")
    await set_night(8.3)
    await ready.daily_tasks["post_observing"].run()

    assert notifications.matching("CRITICAL Error closing the dome")
    assert actions[0][0] == "post-observing"


class TestRecovery:
    """Retakes in the morning the calibrations that were not taken."""

    @pytest.fixture()
    async def recover(
        self, ready: Overwatcher, set_night: Callable[..., Any]
    ) -> Callable[..., Any]:
        async def _recover(state=None, wait=True, names=("test",), **kwargs):
            schedule = ready.calibrations.schedule
            cals = [calibration(name, **kwargs) for name in names]
            schedule.update_schedule(cals, reset=True)
            for cal in schedule.calibrations:
                cal.state = state or CalibrationState.WAITING

            await set_night(8.3)

            task = ready.daily_tasks["post_observing"]
            assert isinstance(task, PostObservingTask)
            await task.run()
            assert task._recovery_task is not None
            if wait:
                await task._recovery_task

            return schedule.calibrations

        return _recover

    async def test_no_dome(
        self,
        recover: Callable[..., Any],
        actions: list[tuple[Any, dict[str, Any]]],
        sent: SentCommands,
    ) -> None:
        await recover()

        assert actions[1:] == [("test_recipe", {})]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"allow_post_observing_recovery": False},
            {"dome": "open"},
            {"disabled": True},
            {"state": CalibrationState.DONE},
        ],
    )
    async def test_not_recovered(
        self,
        recover: Callable[..., Any],
        actions: list[tuple[Any, dict[str, Any]]],
        kwargs,
    ) -> None:
        await recover(**kwargs)
        assert len(actions) == 1

    async def test_dome_closed(
        self, recover: Callable[..., Any], actions: list[tuple[Any, dict[str, Any]]]
    ) -> None:
        """The dome is already closed, so it can be recovered."""

        await recover(dome="closed")
        assert len(actions) == 2

    async def test_failed(
        self, recover: Callable[..., Any], actions: list[tuple[Any, dict[str, Any]]]
    ) -> None:
        await recover(state=CalibrationState.FAILED)
        assert len(actions) == 2

    async def test_notification(
        self, recover: Callable[..., Any], notifications: Notifications
    ) -> None:
        await recover()
        assert "INFO Calibration test recovered." in notifications

    @pytest.mark.parametrize("dome", ["open", "closed"])
    async def test_dome_open(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        dome_open: None,
        sent: SentCommands,
        actions: list[tuple[Any, dict[str, Any]]],
        dome: str,
    ) -> None:
        """If the dome cannot be closed the calibrations are not recovered."""

        sent.fail("lvmecp dome close")
        await recover(dome=dome)
        assert len(actions) == 1

    async def test_calibrations_not_allowed(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        actions: list[tuple[Any, dict[str, Any]]],
    ) -> None:
        ready.state.allow_calibrations = False
        await recover()
        assert len(actions) == 1

    @pytest.mark.parametrize(
        "state", [CalibrationState.WAITING, CalibrationState.FAILED]
    )
    async def test_too_late(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        actions: list[tuple[Any, dict[str, Any]]],
        redis_db: SimulatedRedis,
        state: CalibrationState,
    ) -> None:
        """The maximum start time, in the evening, does not apply."""

        cals = await recover(state=state, max_start_time=3600)

        assert len(actions) == 2
        assert cals[0].state == CalibrationState.DONE
        sjd = ready.calibrations.schedule.sjd
        data = redis_db.data[f"overwatcher:calibrations:{sjd}"]
        assert data["test"]["state"] == "done"

    async def test_recipe_fails(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
        sent: SentCommands,
    ) -> None:
        """An error does not prevent recovering the others and cleaning up."""

        recipes = []

        async def execute_recipe(recipe, **kwargs):
            recipes.append(recipe)
            if len(recipes) == 2:
                raise ValueError("Bad lamp.")

        monkeypatch.setattr(ready.gort, "execute_recipe", execute_recipe)
        sent.clear()
        cals = await recover(names=("a", "b"))

        assert [cal.state for cal in cals] == [
            CalibrationState.FAILED,
            CalibrationState.DONE,
        ]
        assert "INFO Error recovering calibration a: bad lamp." in notifications
        assert "INFO Calibration b recovered." in notifications
        assert sent.matching("pwi")

    async def test_cannot_run(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        """The monitor does not retry a calibration that cannot be recovered."""

        async def run_calibration(calibration, recovery):
            await calibration.record_state(CalibrationState.RETRYING)

        monkeypatch.setattr(ready.calibrations, "run_calibration", run_calibration)
        cals = await recover()

        assert cals[0].state == CalibrationState.FAILED
        assert "INFO Failed to recover calibration test." in notifications

    async def test_another_running(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        actions: list[tuple[Any, dict[str, Any]]],
        notifications: Notifications,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(ready.calibrations, "is_calibrating", lambda: True)
        await recover()

        assert len(actions) == 1
        assert "nother calibration is running" in "".join(notifications)

    async def test_cleanup_fails(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        async def park():
            raise ValueError("It failed.")

        monkeypatch.setattr(ready.gort.telescopes, "park", park)
        await recover()

        assert notifications.matching("ERROR Error cleaning up after post-observing")

    @pytest.fixture()
    def slow_recipe(
        self, ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
    ) -> list[str]:
        """Calibrations that take 15 minutes, like the real ones."""

        recipes = []

        async def execute_recipe(recipe, **kwargs):
            recipes.append(recipe)
            if recipe == "test_recipe":
                await asyncio.sleep(900)

        monkeypatch.setattr(ready.gort, "execute_recipe", execute_recipe)

        return recipes

    async def test_monitor_does_not_interfere(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        slow_recipe: list[str],
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """The monitor is running, but each calibration is taken only once."""

        cals = await recover(
            state=CalibrationState.FAILED,
            wait=False,
            names=("a", "b"),
            max_start_time=3600,
        )
        await ready.calibrations.run()
        assert ready.daily_tasks["post_observing"].done

        await clock.advance(2000)
        assert slow_recipe == ["post-observing", "test_recipe", "test_recipe"]
        assert [cal.state for cal in cals] == [CalibrationState.DONE] * 2
        assert not notifications.matching("already running")

    async def test_calibrations_are_cancelled(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        slow_recipe: list[str],
        clock: Clock,
    ) -> None:
        """If the calibrations are cancelled the others are not recovered."""

        cals = await recover(wait=False, names=("a", "b"))
        await clock.advance(60)
        assert ready.calibrations.is_calibrating()

        await ready.calibrations.cancel()
        await clock.advance(60)

        assert slow_recipe == ["post-observing", "test_recipe"]
        assert cals[0].state == CalibrationState.CANCELLED
        assert cals[1].state == CalibrationState.WAITING

    async def test_cancel(
        self,
        ready: Overwatcher,
        recover: Callable[..., Any],
        slow_recipe: list[str],
        clock: Clock,
    ) -> None:
        cals = await recover(wait=False)
        await clock.advance(60)
        await ready.daily_tasks["post_observing"].cancel()

        assert cals[0].state == CalibrationState.CANCELLED
        assert not ready.calibrations.is_task_running()
