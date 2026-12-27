#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_night.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING, Any


"""Simulations of complete nights, with the Overwatcher running."""

import httpx
import pytest


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..simulation import Clock, SimulatedAPI, SimulatedLVM


@pytest.fixture()
async def night(
    overwatcher: Overwatcher, api: SimulatedAPI, clock: Clock, lvm: SimulatedLVM
) -> AsyncGenerator[Callable[..., Any]]:
    """Starts the Overwatcher some time before the sunset, and enables it."""

    async def _night(hours: float, **kwargs):
        api.set_night(hours, **kwargs)
        api.actors = {}
        api.tasks("GET /macros/power_cycle_ag_cameras")
        api.set("GET /logs/night-logs/create", True)
        api.set("GET /logs/night-logs/0/email", True)
        lvm.write_files = False

        await overwatcher.run()
        await clock.advance(30)
        overwatcher.state.enabled = True

    yield _night

    # Finish the current tile. See test_two_immediate_stops.
    overwatcher.state.enabled = False
    await overwatcher.observer.stop_observing(block=True)


async def test_short_night(
    night: Callable[..., Any],
    api: SimulatedAPI,
    overwatcher: Overwatcher,
    clock: Clock,
    lvm: SimulatedLVM,
    notifications: Notifications,
) -> None:
    """From one hour and a half before sunset to the post-observing tasks."""

    await night(-2.7, length=2)
    api.tiles = [api.tile(ii) for ii in range(1, 100)]

    # Just before the evening twilight.
    await clock.advance(2.6 * 3600)
    cals = overwatcher.calibrations.schedule.calibrations
    assert [str(cal.state) for cal in cals][:3] == ["done", "done", "done"]
    assert overwatcher.daily_tasks["ags_power_cycle"].done
    assert overwatcher.daily_tasks["pre_observing"].done

    await clock.advance(3600)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing

    # After the morning twilight.
    await clock.advance(1.2 * 3600)
    assert "CLOSED" in lvm.dome
    assert not overwatcher.state.observing
    assert not any(mount["is_enabled"] for mount in lvm.mounts.values())

    await clock.advance(1800)
    assert overwatcher.daily_tasks["post_observing"].done
    assert notifications.matching("CRITICAL") == []
    assert notifications.matching("ERROR") == []


async def test_bad_weather(
    night: Callable[..., Any],
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    notifications: Notifications,
) -> None:
    """The dome is closed if the wind increases, and it opens again later."""

    await night(1)
    await clock.advance(1800)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing

    api.alerts["wind_alert"] = True
    await clock.advance(300)
    assert "CLOSED" in lvm.dome
    assert not overwatcher.state.observing
    assert overwatcher.state.enabled

    await clock.advance(1800)
    assert "CLOSED" in lvm.dome

    api.alerts["wind_alert"] = False
    await clock.advance(600)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing


async def test_rain(
    night: Callable[..., Any],
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
) -> None:
    """After the rain it does not open again until it is enabled."""

    await night(1)
    await clock.advance(1800)
    api.alerts["rain"] = True
    await clock.advance(300)
    assert "CLOSED" in lvm.dome

    api.alerts["rain"] = False
    await clock.advance(1800)
    assert "CLOSED" in lvm.dome
    assert not overwatcher.state.enabled


async def test_alerts_time_out(
    night: Callable[..., Any],
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
) -> None:
    """The dome closes if there are no alerts for three minutes, and opens later."""

    await night(1)
    await clock.advance(1800)
    assert overwatcher.state.observing

    api.set("GET /alerts/summary", httpx.ReadTimeout(""))
    await clock.advance(140)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing

    await clock.advance(160)
    assert "CLOSED" in lvm.dome
    assert not overwatcher.state.observing

    api.set("GET /alerts/summary", api.alerts)
    await clock.advance(600)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing


async def test_engineering_mode_opening(
    night: Callable[..., Any],
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
) -> None:
    """Engineering mode does not prevent opening, but it does not override alerts."""

    api.alerts.update(wind_alert=True, engineering_override=True)
    await night(1)
    await clock.advance(1200)
    assert "CLOSED" in lvm.dome

    api.alerts["wind_alert"] = False
    await clock.advance(900)
    assert "OPEN" in lvm.dome
    assert overwatcher.state.observing

    api.alerts["wind_alert"] = True
    await clock.advance(600)
    assert "CLOSED" in lvm.dome
    assert not overwatcher.state.observing
    assert overwatcher.state.enabled
