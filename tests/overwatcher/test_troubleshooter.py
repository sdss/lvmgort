#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_troubleshooter.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort.enums import ErrorCode
from gort.exceptions import (
    GortError,
    TroubleshooterCriticalError,
    TroubleshooterTimeoutError,
)
from gort.overwatcher.troubleshooter.recipes import TroubleshooterRecipe


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture()
def cleanups(
    ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """Records the calls to the clean-up."""

    calls = []

    async def cleanup(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ready.gort, "cleanup", cleanup)

    return calls


def acquisition_error(tile_id: int | None = 1234):
    return GortError(
        "Acquisition failed.",
        error_code=ErrorCode.ACQUISITION_FAILED,
        payload={"tile_id": tile_id} if tile_id else {},
    )


def test_recipes(ready: Overwatcher) -> None:
    """The recipes are sorted by priority. The clean-up is the last one."""

    assert list(ready.troubleshooter.recipes) == [
        "acquisition_failed",
        "scheduler_failed",
        "spectrograph_not_idle",
        "cleanup",
    ]


async def test_unknown_error(
    ready: Overwatcher, cleanups: list[dict[str, Any]], notifications: Notifications
) -> None:
    assert await ready.troubleshooter.handle(ValueError("It failed."))

    assert cleanups == [
        {"readout": False, "turn_lamps_off": True, "home_telescopes": False}
    ]
    assert notifications == [
        (
            "WARNING Troubleshooting error of type UNCATEGORISED_ERROR: "
            "Error 0 (UNCATEGORISED_ERROR): it failed."
        ),
        (
            "WARNING Error could not be handled or no troubleshooting recipes match. "
            "Running clean-up recipe."
        ),
    ]


async def test_string(ready: Overwatcher, cleanups: list[dict[str, Any]]) -> None:
    assert await ready.troubleshooter.handle("It failed.")
    assert len(cleanups) == 1

    with pytest.raises(TypeError, match="must be an exception or a string"):
        await ready.troubleshooter.handle(1)  # ty: ignore[invalid-argument-type]


async def test_repeated_errors(
    ready: Overwatcher,
    cleanups: list[dict[str, Any]],
    notifications: Notifications,
) -> None:
    """The telescopes are homed the second time, and the fourth it shuts down."""

    for ii in range(4):
        assert await ready.troubleshooter.handle("It failed.") is (ii < 3)

    assert [call["home_telescopes"] for call in cleanups] == [False, True, True]
    assert notifications.matching("CRITICAL Shutting down due to critical error")
    assert ready.state.shutdown_pending
    assert not ready.state.shutdown_close_dome
    assert not ready.state.enabled


async def test_different_errors(
    ready: Overwatcher, cleanups: list[dict[str, Any]]
) -> None:
    """Each error is counted separately."""

    for ii in range(5):
        assert await ready.troubleshooter.handle(f"Error {ii}.")

    assert not any(call["home_telescopes"] for call in cleanups)
    assert not ready.state.shutdown_pending


async def test_reset(ready: Overwatcher, cleanups: list[dict[str, Any]]) -> None:
    troubleshooter = ready.troubleshooter
    await troubleshooter.handle("It failed.")
    (error,) = troubleshooter.error_tracking.values()

    error.update(count=2, last_seen=100)
    await troubleshooter.reset()
    assert (error["count"], error["last_seen"]) == (0, 0)

    await troubleshooter.reset(clear_all_tracking=True)
    assert troubleshooter.error_tracking == {}


async def test_wait_until_ready(
    ready: Overwatcher, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    troubleshooter = ready.troubleshooter
    await troubleshooter.wait_until_ready(10)

    async def cleanup(**_):
        await asyncio.sleep(100)

    monkeypatch.setattr(ready.gort, "cleanup", cleanup)
    task = asyncio.create_task(troubleshooter.handle("It failed."))
    await clock.advance(1)

    assert troubleshooter.troubleshooting
    assert ready.is_troubleshooting()
    with pytest.raises(TroubleshooterTimeoutError):
        await troubleshooter.wait_until_ready(10)

    await task
    assert not troubleshooter.troubleshooting


async def test_recipe_error(
    ready: Overwatcher,
    api: SimulatedAPI,
    cleanups: list[dict[str, Any]],
    notifications: Notifications,
) -> None:
    """If the recipe fails, the clean-up runs."""

    api.fail("PUT /tile_status")
    await ready.troubleshooter.handle(acquisition_error())

    assert notifications.matching("ERROR Error running recipe acquisition_failed")
    assert len(cleanups) == 1


async def test_base_recipe() -> None:
    with pytest.raises(NotImplementedError):
        TroubleshooterRecipe.match(None, None)  # ty: ignore[invalid-argument-type]


async def test_run_cleanup(ready: Overwatcher, cleanups: list[dict[str, Any]]) -> None:
    await ready.troubleshooter.run_cleanup()
    assert len(cleanups) == 1


@pytest.mark.parametrize("code", [701, 702, 703])
async def test_scheduler(
    ready: Overwatcher, cleanups: list[dict[str, Any]], clock: Clock, code: int
) -> None:
    assert await ready.troubleshooter.handle(GortError("No tiles.", error_code=code))

    assert clock.elapsed == 60
    assert cleanups == []


async def test_spectrograph_not_idle(
    ready: Overwatcher, lvm: SimulatedLVM, cleanups: list[dict[str, Any]]
) -> None:
    lvm.spec_status["sp1"] = {"READOUT_PENDING"}
    error = GortError("Not idle.", error_code=ErrorCode.SECTROGRAPH_NOT_IDLE)

    assert await ready.troubleshooter.handle(error)
    assert lvm.spec_status["sp1"] == {"IDLE"}
    assert cleanups == []


@pytest.mark.parametrize(
    "recipe", ["acquisition_failed", "scheduler_failed", "spectrograph_not_idle"]
)
async def test_recipes_need_an_error(
    ready: Overwatcher, notifications: Notifications, recipe: str
) -> None:
    assert not await ready.troubleshooter.recipes[recipe].handle()
    assert notifications.matching("error_model must be provided")


class TestAcquisitionFailed:
    async def test_disables_tile(
        self,
        ready: Overwatcher,
        api: SimulatedAPI,
        cleanups: list[dict[str, Any]],
        notifications: Notifications,
    ) -> None:
        """If all the cameras work, the tile is disabled."""

        assert await ready.troubleshooter.handle(acquisition_error())

        assert api.params("PUT /tile_status") == [
            {
                "tile_id": "1234",
                "note": "Acquisition failed: error 801 (ACQUISITION_FAILED): "
                "acquisition failed.",
            }
        ]
        assert notifications[-1] == (
            "WARNING tile_id=1234 has been disabled. Continuing observations."
        )
        assert cleanups == []

    async def test_no_tile_id(
        self, ready: Overwatcher, api: SimulatedAPI, notifications: Notifications
    ) -> None:
        assert await ready.troubleshooter.handle(acquisition_error(None))

        assert api.requests.count("PUT /tile_status") == 0
        assert notifications.matching("ERROR Cannot disable tile without a")

    async def test_many_failures(
        self,
        ready: Overwatcher,
        notifications: Notifications,
    ) -> None:
        """The Overwatcher is disabled and the main task will run the shutdown."""

        # It does not matter that the tiles are different.
        for tile_id in [1, 2]:
            assert await ready.troubleshooter.handle(acquisition_error(tile_id))
        assert ready.state.enabled

        assert not await ready.troubleshooter.handle(acquisition_error(3))
        assert ready.state.shutdown_pending
        assert not ready.state.shutdown_close_dome
        assert not ready.state.enabled
        assert notifications.matching("CRITICAL Shutting down due to critical error")

    async def test_cameras_not_responding(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        api: SimulatedAPI,
        notifications: Notifications,
    ) -> None:
        """If they ping but do not reply, they are reconnected."""

        camera = lvm.ag_cameras["sci"].pop("east")
        sent.on(
            "lvm.sci.agcam reconnect",
            lambda: lvm.ag_cameras["sci"].update(east=camera),
        )

        assert await ready.troubleshooter.handle(acquisition_error())
        assert len(sent.matching("agcam reconnect")) == 4
        assert api.requests.count("PUT /tile_status") == 0

    async def test_cannot_reconnect(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        notifications: Notifications,
    ) -> None:
        lvm.ag_cameras["sci"].pop("east")

        assert await ready.troubleshooter.handle(acquisition_error())
        assert "INFO Unable to reconnect AG cameras." in notifications
        assert api.requests.count("PUT /tile_status") == 1

    async def test_power_cycle(
        self,
        ready: Overwatcher,
        pings: set[str],
        api: SimulatedAPI,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        """The cameras that do not ping are power cycled."""

        pings.add("10.8.38.111")
        api.tasks("GET /macros/power_cycle_ag_cameras")
        api.set(
            "GET /tasks/power_cycle_ag_cameras/result",
            lambda _: pings.clear(),
        )

        assert await ready.troubleshooter.handle(acquisition_error())
        assert api.params("GET /macros/power_cycle_ag_cameras") == [
            {"cameras": "sci-east"}
        ]
        assert notifications.matching("WARNING Found 1 AG cameras that are down")
        assert "INFO AG cameras have been power cycled and are now pinging." in (
            notifications
        )
        assert api.requests.count("PUT /tile_status") == 0

    async def test_power_cycle_error(
        self,
        ready: Overwatcher,
        pings: set[str],
        api: SimulatedAPI,
    ) -> None:
        """Other errors handling the cameras are ignored, and disable the tile."""

        pings.add("10.8.38.111")
        api.fail("GET /macros/power_cycle_ag_cameras")

        assert await ready.troubleshooter.handle(acquisition_error())
        assert not ready.state.shutdown_pending
        assert api.requests.count("PUT /tile_status") == 1

    async def test_power_cycle_fails(
        self,
        ready: Overwatcher,
        pings: set[str],
        api: SimulatedAPI,
    ) -> None:
        pings.add("10.8.38.117")
        api.tasks("GET /macros/power_cycle_ag_cameras")

        assert not await ready.troubleshooter.handle(acquisition_error())
        assert ready.state.shutdown_pending
        assert not ready.state.enabled
        assert api.requests.count("PUT /tile_status") == 0

    async def test_power_cycle_times_out(
        self, ready: Overwatcher, pings: set[str], api: SimulatedAPI, clock: Clock
    ) -> None:
        pings.add("10.8.38.117")
        api.tasks("GET /macros/power_cycle_ag_cameras")
        api.set("GET /tasks/power_cycle_ag_cameras/ready", False)

        recipe: Any = ready.troubleshooter.recipes["acquisition_failed"]
        with pytest.raises(TroubleshooterCriticalError, match="timed out"):
            await recipe._handle_disconnected_cameras()

        assert clock.elapsed == pytest.approx(300, abs=10)

    @pytest.mark.parametrize("recovers", [True, False])
    async def test_restarts_actors(
        self,
        ready: Overwatcher,
        pings: set[str],
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        recovers: bool,
    ) -> None:
        """If they ping but do not reply after the power cycle, restart the actors."""

        pings.add("10.8.38.117")
        camera = lvm.ag_cameras["spec"].pop("east")
        api.tasks("GET /macros/power_cycle_ag_cameras")
        api.set(
            "GET /tasks/power_cycle_ag_cameras/result",
            lambda _: pings.clear(),
        )
        restart = "GET /kubernetes/deployments/lvmagcam/restart"
        if recovers:
            api.set(restart, lambda _: lvm.ag_cameras["spec"].update(east=camera))

        recipe: Any = ready.troubleshooter.recipes["acquisition_failed"]
        if recovers:
            assert await recipe._handle_disconnected_cameras()
        else:
            with pytest.raises(
                TroubleshooterCriticalError, match="cannot be reconnected"
            ):
                await recipe._handle_disconnected_cameras()

        assert restart in api.requests

    async def test_continues_without_camera(
        self,
        ready: Overwatcher,
        pings: set[str],
        api: SimulatedAPI,
        notifications: Notifications,
    ) -> None:
        """If the camera is not needed it continues, and does not try again."""

        ts = ready.troubleshooter
        power_cycle = "GET /macros/power_cycle_ag_cameras"

        pings.add("10.8.38.111")
        api.tasks(power_cycle)

        assert await ts.handle(acquisition_error())
        assert ready.state.enabled
        assert ts.failed_cameras == {"sci-east"}
        assert notifications.matching(
            "ERROR AG cameras sci-east cannot be recovered: error"
        )
        assert api.requests.count("PUT /tile_status") == 1
        assert api.requests.count(power_cycle) == 1

        recipe: Any = ts.recipes["acquisition_failed"]
        assert not await recipe._handle_disconnected_cameras()
        assert api.requests.count(power_cycle) == 1

        # If another camera fails it tries again. Now sci does not have any camera.
        pings.add("10.8.38.112")
        with pytest.raises(TroubleshooterCriticalError):
            await recipe._handle_disconnected_cameras()
        assert api.requests.count(power_cycle) == 2

        # The cameras that recover are forgotten.
        pings.clear()
        assert not await recipe._handle_disconnected_cameras()
        assert ts.failed_cameras == set()

        # It tries again when the observing loop restarts.
        ts.failed_cameras.add("sci-east")
        await ts.reset(clear_all_tracking=True)
        assert ts.failed_cameras == set()

    async def test_recovered_after_time_out(
        self, ready: Overwatcher, pings: set[str], api: SimulatedAPI
    ) -> None:
        """The power cycle is not reported as complete but the cameras work."""

        def ready_callback(_: Any) -> bool:
            pings.clear()
            return False

        pings.add("10.8.38.117")
        api.tasks("GET /macros/power_cycle_ag_cameras")
        api.set("GET /tasks/power_cycle_ag_cameras/ready", ready_callback)

        recipe: Any = ready.troubleshooter.recipes["acquisition_failed"]
        assert await recipe._handle_disconnected_cameras()
