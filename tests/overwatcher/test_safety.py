#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_safety.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture()
async def monitor(ready: Overwatcher, dome_open: None, clock: Clock) -> Any:
    """Runs only the safety and alerts modules, with the dome open."""

    await ready.alerts.run()
    await ready.safety.run()
    await clock.advance(1)

    return ready.safety.tasks[0]


async def test_safe(monitor: Any, clock: Clock, sent: SentCommands) -> None:
    await clock.advance(3600)

    assert sent.matching("dome close") == []
    assert monitor.unsafe_since is None


async def test_closes_the_dome_after_five_minutes(
    monitor: Any,
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    api.alerts["wind_alert"] = True

    await clock.advance(300)
    assert sent.matching("dome close") == []

    await clock.advance(120)
    assert sent.matching("dome close") == ["lvmecp dome close --force"]
    assert "CLOSED" in lvm.dome
    assert notifications[0] == (
        "ERROR Safety alerts detected and the dome remains open. Closing the dome."
    )
    assert not ready.state.enabled


async def test_waits_again_if_conditions_improve(
    monitor: Any, api: SimulatedAPI, clock: Clock, sent: SentCommands
) -> None:
    for _ in range(3):
        api.alerts["wind_alert"] = True
        await clock.advance(240)
        api.alerts["wind_alert"] = False
        await clock.advance(120)

    assert sent.matching("dome close") == []
    assert monitor.unsafe_since is None


async def test_dome_closed(
    monitor: Any, api: SimulatedAPI, clock: Clock, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    lvm.dome = {"CLOSED"}
    api.alerts["wind_alert"] = True
    await clock.advance(3600)

    assert sent.matching("dome close") == []


async def test_e_stops(
    monitor: Any, api: SimulatedAPI, clock: Clock, sent: SentCommands
) -> None:
    """With the emergency stops pressed the dome is not closed."""

    api.alerts.update(wind_alert=True, e_stops=True)
    await clock.advance(3600)

    assert sent.matching("dome close") == []


async def test_works_in_local_mode(
    monitor: Any, api: SimulatedAPI, clock: Clock, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    """The command is sent without any check."""

    lvm.safety.add("LOCAL")
    api.alerts["rain"] = True
    await clock.advance(480)

    assert sent.matching("dome close") == ["lvmecp dome close --force"]


async def test_failed_closing(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    """After three attempts it gives up for good, with a critical alert."""

    sent.fail("lvmecp dome close")
    api.alerts["wind_alert"] = True
    await clock.advance(3600)

    assert len(sent.matching("dome close")) == 3
    assert monitor.failed
    assert len(notifications.matching("CRITICAL")) == 1
    assert "Please close the dome immediately!!!" in notifications[1]


async def test_failure_is_not_reset(
    monitor: Any, api: SimulatedAPI, clock: Clock, sent: SentCommands
) -> None:
    """It does not try again, not even if the conditions are safe for a while."""

    sent.fail("lvmecp dome close")
    api.alerts["wind_alert"] = True
    await clock.advance(600)

    sent.succeed("lvmecp dome close")
    api.alerts["wind_alert"] = False
    await clock.advance(600)
    assert monitor.failed

    api.alerts["wind_alert"] = True
    await clock.advance(3600)
    assert len(sent.matching("dome close")) == 3


async def test_stops_if_no_data(
    monitor: Any, clock: Clock, sent: SentCommands, notifications: Notifications
) -> None:
    """The task ends, without closing the dome, on the fourth failure in a row."""

    sent.fail("lvmecp status")

    await clock.advance(120)
    assert notifications == []

    await clock.advance(120)
    assert notifications == [
        (
            "CRITICAL The safety monitor task has failed to get safety data three times "
            "in a row. The task will stop."
        )
    ]
    assert monitor._task_runner.done()
    assert sent.matching("dome close") == []

    # It is not started again, even when the data is available.
    sent.succeed("lvmecp status")
    await clock.advance(600)
    assert monitor._task_runner.done()


async def test_recovers_data(
    monitor: Any, clock: Clock, sent: SentCommands, notifications: Notifications
) -> None:
    sent.fail("lvmecp status")
    await clock.advance(60)
    assert monitor.n_get_data_failures > 0

    sent.succeed("lvmecp status")
    await clock.advance(60)
    assert monitor.n_get_data_failures == 0
    assert notifications == []
