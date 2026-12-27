#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_alerts.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest

from gort.overwatcher.alerts import ACTIVE_ALARM_DESCRIPTIONS, ActiveAlert


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..simulation import Clock, SimulatedAPI


async def update(overwatcher, clock):
    await overwatcher.alerts.update_status()
    overwatcher.alerts.last_updated = clock.time()
    return await overwatcher.alerts.is_safe()


async def test_safe(ready: Overwatcher, clock: Clock) -> None:
    assert await update(ready, clock) == (True, ActiveAlert(0))


async def test_no_data_is_unsafe(overwatcher: Overwatcher) -> None:
    assert await overwatcher.alerts.is_safe() == (False, ActiveAlert.UNKNOWN)


@pytest.mark.parametrize(
    "key,alert,safe",
    [
        ("rain", ActiveAlert.RAIN, False),
        ("humidity_alert", ActiveAlert.HUMIDITY, False),
        ("dew_point_alert", ActiveAlert.DEW_POINT, False),
        ("wind_alert", ActiveAlert.WIND, False),
        ("e_stops", ActiveAlert.E_STOPS, False),
        ("door_alert", ActiveAlert.DOOR, False),
        ("camera_temperature_alert", ActiveAlert.CAMERA_TEMPERATURE, True),
        ("o2_alert", ActiveAlert.O2, True),
        ("heater_alert", ActiveAlert(0), True),
    ],
)
async def test_alerts(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, key, alert, safe
) -> None:
    api.alerts[key] = True

    assert await update(ready, clock) == (safe, alert)


async def test_several_alerts(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock
) -> None:
    api.alerts.update(rain=True, wind_alert=True)

    assert await update(ready, clock) == (False, ActiveAlert.RAIN | ActiveAlert.WIND)


async def test_dome_locked(ready: Overwatcher, clock: Clock) -> None:
    ready.dome.locked = True

    assert await update(ready, clock) == (False, ActiveAlert.DOME_LOCKED)


@pytest.mark.parametrize("rain", [True, False])
async def test_engineering_override(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, rain: bool
) -> None:
    """The override is reported, but it does not make it safe."""

    api.alerts.update(rain=rain, engineering_override=True)

    alerts = ActiveAlert.ENGINEERING_OVERRIDE
    if rain:
        alerts |= ActiveAlert.RAIN
    assert await update(ready, clock) == (not rain, alerts)


@pytest.mark.parametrize("network", ["lco", "internet"])
async def test_connectivity_requires_several_failures(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, network: str
) -> None:
    api.set(
        "GET /alerts/connectivity",
        {"lco": True, "internet": True} | {network: False},
    )

    for _ in range(2):
        assert await update(ready, clock) == (True, ActiveAlert(0))
        assert ready.alerts.connectivity.is_connected

    assert await update(ready, clock) == (False, ActiveAlert.DISCONNECTED)
    assert not ready.alerts.connectivity.is_connected

    api.set("GET /alerts/connectivity", {"lco": True, "internet": True})
    assert await update(ready, clock) == (True, ActiveAlert(0))


async def test_connectivity_timeout_counts_as_failure(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock
) -> None:
    api.set("GET /alerts/connectivity", httpx.ReadTimeout("Timed out."))

    for _ in range(3):
        safe, _ = await update(ready, clock)

    assert not safe


@pytest.mark.parametrize("rain", [True, False])
@pytest.mark.parametrize("failure", ["time_out", "error", "incomplete"])
async def test_failure_keeps_alerts(
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    failure: str,
    rain: bool,
) -> None:
    """The last known alerts are used until the data is marked as unavailable."""

    api.alerts["rain"] = rain
    assert (await update(ready, clock))[0] is not rain

    if failure == "incomplete":
        api.alerts["rain"] = None
        await ready.alerts.update_status()
        assert ready.alerts.missing_alerts == ["rain"]
    elif failure == "error":
        api.fail("GET /alerts/summary")
        with pytest.raises(Exception, match="/alerts/summary"):
            await ready.alerts.update_status()
    else:
        api.set("GET /alerts/summary", httpx.ReadTimeout(""))
        with pytest.raises(TimeoutError, match="Timed out retrieving /alerts/summary"):
            await ready.alerts.update_status()

    alerts = ActiveAlert.RAIN if rain else ActiveAlert(0)
    assert await ready.alerts.is_safe() == (not rain, alerts)

    await clock.advance(181)
    unavailable = ActiveAlert.ALERTS_DATA_UNAVAILABLE
    assert await ready.alerts.is_safe() == (False, unavailable)


async def test_missing_alert_is_not_kept(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock
) -> None:
    """Alerts that are not critical may be missing, and then they are not active."""

    api.alerts["door_alert"] = True
    assert not (await update(ready, clock))[0]
    api.alerts["door_alert"] = None
    assert (await update(ready, clock))[0]


async def test_connectivity_is_updated_on_failure(
    ready: Overwatcher, api: SimulatedAPI
) -> None:
    api.fail("GET /alerts/summary")
    api.set("GET /alerts/connectivity", {"lco": True, "internet": False})
    for _ in range(3):
        with pytest.raises(Exception, match="/alerts/summary"):
            await ready.alerts.update_status()
    assert not ready.alerts.connectivity.is_connected


async def test_old_data_is_unsafe(
    ready: Overwatcher, clock: Clock, notifications: Notifications
) -> None:
    """Also if the task that updates the alerts is not running."""

    await clock.advance(179)
    assert (await ready.alerts.is_safe())[0]

    await clock.advance(2)
    for _ in range(2):
        unavailable = ActiveAlert.ALERTS_DATA_UNAVAILABLE
        assert await ready.alerts.is_safe() == (False, unavailable)

    assert notifications == ["CRITICAL Failed to retrieve alerts data multiple times."]


async def test_idle(
    ready: Overwatcher, clock: Clock, notifications: Notifications
) -> None:
    ready.state.idle = True

    assert await update(ready, clock) == (True, ActiveAlert(0))
    await clock.advance(600)
    assert await update(ready, clock) == (True, ActiveAlert(0))
    await clock.advance(1)
    assert await update(ready, clock) == (True, ActiveAlert.IDLE)
    assert notifications == ["INFO Overwatcher has been idle for over 600 s."]

    ready.state.idle = False
    assert await update(ready, clock) == (True, ActiveAlert(0))
    assert ready.alerts.overwatcher_idle_since == 0


@pytest.mark.parametrize("state", ["enabled", "night"])
async def test_idle_only_if_it_could_observe(
    ready: Overwatcher, clock: Clock, state: str
) -> None:
    ready.state.idle = True
    setattr(ready.state, state, False)

    await update(ready, clock)
    await clock.advance(700)
    assert await update(ready, clock) == (True, ActiveAlert(0))


class TestMonitor:
    """The task that updates the alerts."""

    @pytest.fixture()
    async def monitor(self, ready: Overwatcher) -> None:
        await ready.alerts.run()

    async def test_updates(
        self, monitor: None, ready: Overwatcher, api: SimulatedAPI, clock: Clock
    ) -> None:
        await clock.advance(1)
        assert ready.alerts.last_updated == clock.start
        assert ready.alerts.state is not None
        assert ready.alerts.state.rain is False

        api.alerts["rain"] = True
        await clock.advance(30)
        assert ready.alerts.last_updated == clock.start + 30
        assert ready.alerts.state.rain is True

    @pytest.mark.parametrize("key", ["rain", "humidity_alert", "wind_alert"])
    async def test_incomplete_data(
        self,
        monitor: None,
        ready: Overwatcher,
        api: SimulatedAPI,
        clock: Clock,
        logs: LogRecorder,
        key: str,
    ) -> None:
        await clock.advance(1)
        api.alerts[key] = None
        await clock.advance(60)

        assert ready.alerts.last_updated == clock.start
        assert "Failed retriving alerts data: incomplete weather data" in logs

    @pytest.mark.parametrize("failure", ["time_out", "error"])
    async def test_unavailable(
        self,
        monitor: None,
        ready: Overwatcher,
        api: SimulatedAPI,
        clock: Clock,
        notifications: Notifications,
        failure: str,
    ) -> None:
        await clock.advance(1)

        if failure == "error":
            api.fail("GET /alerts/summary")
        else:
            api.set("GET /alerts/summary", httpx.ReadTimeout(""))
        await clock.advance(175)
        assert (await ready.alerts.is_safe())[0]
        assert notifications == []

        await clock.advance(30)
        assert not (await ready.alerts.is_safe())[0]
        assert len(notifications) == 1
        assert notifications[0].startswith(
            "CRITICAL Failed to retrieve alerts data multiple times: "
        )

        # It is notified only once.
        await clock.advance(300)
        assert len(notifications) == 1

        api.set("GET /alerts/summary", api.alerts)
        await clock.advance(30)
        assert (await ready.alerts.is_safe())[0]
        assert notifications[1:] == [
            "INFO @here [RESOLVED]: Alerts data is now available."
        ]
        assert ready.alerts.last_error is None
        channels = notifications.payloads[-1]["slack_channels"]
        assert channels == ["lvm-overwatcher", "lvm-alerts"]


def test_all_alerts_have_a_description() -> None:
    assert set(ACTIVE_ALARM_DESCRIPTIONS) == set(ActiveAlert)
