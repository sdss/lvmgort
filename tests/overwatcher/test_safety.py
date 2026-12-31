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


async def test_engineering_mode(
    monitor: Any, api: SimulatedAPI, clock: Clock, lvm: SimulatedLVM
) -> None:
    """Engineering mode does not prevent closing the dome."""

    api.alerts["engineering_override"] = True
    await clock.advance(1200)
    assert "OPEN" in lvm.dome

    api.alerts["wind_alert"] = True
    await clock.advance(480)
    assert "CLOSED" in lvm.dome


@pytest.mark.parametrize("change", ["wind", "enabled", "night", "no_data"])
async def test_door_open_daytime(
    monitor: Any,
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    sent: SentCommands,
    notifications: Notifications,
    change: str,
) -> None:
    """If disabled during daytime, the door does not close the dome by itself."""

    ready.state.enabled = False
    api.set_night(12)
    await ready.ephemeris.update_ephemeris()

    api.alerts["door_alert"] = True
    await clock.advance(1800)
    assert sent.matching("dome close") == []
    assert notifications == []

    # As soon as something else changes the dome is closed, after the usual delay.
    if change == "wind":
        api.alerts["wind_alert"] = True
    elif change == "enabled":
        ready.state.enabled = True
    elif change == "night":
        api.set_night(2)
        await ready.ephemeris.update_ephemeris()
    else:
        ready.alerts.alerts_data_unavailable = True
        api.alerts["rain"] = None

    await clock.advance(240)
    assert sent.matching("dome close") == []
    await clock.advance(240)
    assert "CLOSED" in lvm.dome


async def test_door_check_fails(
    monitor: Any,
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If we cannot tell whether it is daytime, the dome is closed."""

    def fail(alerts: Any) -> bool:
        raise ValueError("It failed.")

    monkeypatch.setattr(ready.alerts, "is_daytime_door_alert", fail)
    api.alerts["door_alert"] = True
    await clock.advance(480)
    assert "CLOSED" in lvm.dome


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
    lvm: SimulatedLVM,
    sent: SentCommands,
    notifications: Notifications,
    ready: Overwatcher,
) -> None:
    """It tries twice quickly, and then every minute until the dome closes."""

    sent.fail("lvmecp dome close")
    api.alerts["wind_alert"] = True
    await clock.advance(400)
    assert len(sent.matching("dome close")) == 3
    assert len(notifications.matching("CRITICAL")) == 1
    assert "Please close the dome immediately!!!" in notifications[1]

    # There is a critical alert, which is not silenced, every five minutes.
    n_attempts = len(sent.matching("dome close"))
    await clock.advance(1800)
    assert len(sent.matching("dome close")) - n_attempts == pytest.approx(30, abs=1)
    assert len(notifications.matching("CRITICAL")) == pytest.approx(7, abs=1)
    assert all(payload["slack"] for payload in notifications.payloads)

    sent.succeed("lvmecp dome close")
    await clock.advance(120)
    assert "CLOSED" in lvm.dome
    assert notifications.matching("has managed to close the dome")
    assert not ready.state.enabled

    n_attempts = len(sent.matching("dome close"))
    await clock.advance(3600)
    assert len(sent.matching("dome close")) == n_attempts


async def test_partially_open(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    sent: SentCommands,
) -> None:
    """It keeps trying if the dome is neither open nor closed."""

    lvm.dome = {"POSITION_UNKNOWN", "DRIVE_AVAILABLE"}
    sent.fail("lvmecp dome close", times=5)
    api.alerts["rain"] = True
    await clock.advance(900)
    assert len(sent.matching("dome close")) == 6
    assert "CLOSED" in lvm.dome


async def test_command_does_not_close(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    """If the command succeeds but the dome remains open it is a failure."""

    sent.reply("lvmecp dome close")
    api.alerts["rain"] = True
    await clock.advance(600)
    assert len(sent.matching("dome close")) > 3
    assert notifications.matching("CRITICAL The safety monitor task has failed")


async def test_command_blocks(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    """If the command never ends it times out and it tries again."""

    sent.block("lvmecp dome close")
    api.alerts["rain"] = True
    await clock.advance(1200)
    assert len(sent.matching("dome close")) > 1
    assert notifications.matching("CRITICAL The safety monitor task has failed")


@pytest.mark.parametrize("stuck", [False, True])
async def test_already_closing(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    sent: SentCommands,
    stuck: bool,
) -> None:
    """It does not interfere if the dome is closing, unless it never closes."""

    lvm.dome = {"MOTOR_CLOSING", "MOVING", "DRIVE_AVAILABLE"}
    api.alerts["rain"] = True
    await clock.advance(500)
    assert sent.matching("dome close") == []

    if not stuck:
        lvm.dome = {"CLOSED", "DRIVE_AVAILABLE"}
    await clock.advance(300)
    assert bool(sent.matching("dome close")) is stuck


async def test_stops_if_safe(
    monitor: Any, api: SimulatedAPI, clock: Clock, sent: SentCommands
) -> None:
    """If it is safe it stops trying. If it is unsafe again, it starts over."""

    sent.fail("lvmecp dome close")
    api.alerts["wind_alert"] = True
    await clock.advance(600)

    api.alerts["wind_alert"] = False
    await clock.advance(120)
    n_attempts = len(sent.matching("dome close"))
    await clock.advance(600)
    assert len(sent.matching("dome close")) == n_attempts

    api.alerts["wind_alert"] = True
    await clock.advance(270)
    assert len(sent.matching("dome close")) == n_attempts
    await clock.advance(120)
    assert len(sent.matching("dome close")) > n_attempts


async def test_shutdown_fails(
    monitor: Any,
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    lvm: SimulatedLVM,
    sent: SentCommands,
    monkeypatch: pytest.MonkeyPatch,
    notifications: Notifications,
) -> None:
    """The Overwatcher is disabled anyway, and the dome is not closed again."""

    async def shutdown(**_: Any) -> None:
        raise ValueError("It failed.")

    monkeypatch.setattr(ready, "shutdown", shutdown)
    api.alerts["rain"] = True
    await clock.advance(900)
    assert "CLOSED" in lvm.dome
    assert len(sent.matching("dome close")) == 1
    assert not ready.state.enabled
    assert notifications.matching("CRITICAL") == []


class TestNoData:
    async def test_closes(
        self,
        monitor: Any,
        clock: Clock,
        sent: SentCommands,
        notifications: Notifications,
        lvm: SimulatedLVM,
    ) -> None:
        """Without the status of the dome, closes after three minutes, only once."""

        sent.fail("lvmecp status")
        await clock.advance(175)
        assert notifications == []
        assert sent.matching("dome close") == []

        await clock.advance(150)
        assert notifications[0].startswith(
            "CRITICAL The safety monitor task cannot determine"
        )
        assert sent.matching("dome close") == ["lvmecp dome close --force"]
        assert "CLOSED" in lvm.dome

        await clock.advance(1800)
        assert len(sent.matching("dome close")) == 1

        sent.succeed("lvmecp status")
        await clock.advance(60)
        assert notifications[-1] == "INFO Safety data is available again."
        assert not monitor._task_runner.done()

    async def test_time_out(
        self, monitor: Any, clock: Clock, sent: SentCommands
    ) -> None:
        """The time that it takes to fail getting the data is included."""

        sent.block("lvmecp status")
        await clock.advance(300)
        assert len(sent.matching("dome close")) == 1

    async def test_ecp_down(
        self,
        monitor: Any,
        clock: Clock,
        sent: SentCommands,
        lvm: SimulatedLVM,
    ) -> None:
        """If the ECP does not reply at all it keeps trying until it does."""

        sent.fail("lvmecp")
        await clock.advance(3600)
        assert len(sent.matching("dome close")) > 30

        sent.succeed("lvmecp")
        await clock.advance(400)
        # The status is available again and the conditions are safe.
        assert "OPEN" in lvm.dome

    async def test_recovers(
        self,
        monitor: Any,
        clock: Clock,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        for _ in range(3):
            sent.fail("lvmecp status")
            await clock.advance(120)
            sent.succeed("lvmecp status")
            await clock.advance(60)

        assert monitor.no_data_since is None
        assert sent.matching("dome close") == []
        assert notifications == []

    async def test_alerts(
        self,
        monitor: Any,
        ready: Overwatcher,
        clock: Clock,
        sent: SentCommands,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the alerts fail, the dome is closed unless it was already."""

        async def is_safe() -> None:
            raise ValueError("It failed.")

        monkeypatch.setattr(ready.alerts, "is_safe", is_safe)
        await clock.advance(260)
        assert len(sent.matching("dome close")) == 1
        await clock.advance(1800)
        assert len(sent.matching("dome close")) == 1

    async def test_was_unsafe(
        self, monitor: Any, api: SimulatedAPI, clock: Clock, sent: SentCommands
    ) -> None:
        """Losing the data does not restart the time since it is unsafe."""

        api.alerts["rain"] = True
        await clock.advance(240)
        sent.fail("lvmecp status")
        await clock.advance(170)
        assert len(sent.matching("dome close")) == 1

    @pytest.mark.parametrize(
        "alert,closes",
        [("e_stops", False), ("engineering_override", True)],
    )
    async def test_alert_before_losing_data(
        self,
        monitor: Any,
        api: SimulatedAPI,
        clock: Clock,
        sent: SentCommands,
        notifications: Notifications,
        alert: str,
        closes: bool,
    ) -> None:
        """With the e-stops there is only a notification."""

        api.alerts[alert] = True
        await clock.advance(60)
        sent.fail("lvmecp status")
        await clock.advance(1800)
        assert bool(sent.matching("dome close")) is closes
        assert len(notifications.matching("CRITICAL")) == 1


async def test_never_ends(
    monitor: Any,
    api: SimulatedAPI,
    clock: Clock,
    sent: SentCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not even with an unexpected error or if the notifications fail."""

    async def fail(*_: Any, **__: Any) -> None:
        raise ValueError("It failed.")

    with monkeypatch.context() as context:
        context.setattr(type(monitor), "check", fail)
        await clock.advance(600)
    assert not monitor._task_runner.done()

    monkeypatch.setattr(monitor.overwatcher, "notify", fail)
    api.alerts["rain"] = True
    await clock.advance(480)
    assert sent.matching("dome close") == ["lvmecp dome close --force"]
