#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_dome.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort.exceptions import GortError
from gort.overwatcher.helpers.dome import DomeStatus


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..simulation import Clock, SentCommands, SimulatedLVM


DRIVE = {"DRIVE_AVAILABLE", "DRIVE_ENABLED"}


@pytest.mark.parametrize(
    "labels,status",
    [
        ({"OPEN"}, DomeStatus.OPEN),
        ({"CLOSED"}, DomeStatus.CLOSED),
        ({"MOTOR_OPENING", "MOVING"}, DomeStatus.OPENING | DomeStatus.MOVING),
        ({"MOTOR_CLOSING", "MOVING"}, DomeStatus.CLOSING | DomeStatus.MOVING),
        ({"OPEN", "MOVING"}, DomeStatus.OPENING | DomeStatus.MOVING),
        ({"CLOSED", "MOVING"}, DomeStatus.CLOSING | DomeStatus.MOVING),
        ({"POSITION_UNKNOWN"}, DomeStatus.UNKNOWN),
    ],
)
async def test_status(
    ready: Overwatcher, lvm: SimulatedLVM, labels: set[str], status: DomeStatus
) -> None:
    lvm.dome = labels

    assert await ready.dome.status() == status
    assert await ready.dome.is_opening() == bool(
        status & (DomeStatus.OPEN | DomeStatus.OPENING)
    )
    assert await ready.dome.is_closing() == bool(
        status & (DomeStatus.CLOSED | DomeStatus.CLOSING)
    )
    assert await ready.dome.is_closed() == (status == DomeStatus.CLOSED)
    assert await ready.dome.is_moving() == bool(status & DomeStatus.MOVING)


async def test_status_uses_the_last_value(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    """The actor is only asked if its status is not known or with ``force=True``."""

    assert await ready.dome.is_closed()
    sent.clear()

    lvm.dome = {"OPEN"}
    assert await ready.dome.is_closed()
    assert sent == []

    assert await ready.dome.status(force=True) == DomeStatus.OPEN
    assert not await ready.dome.is_closed()


async def test_open(
    ready: Overwatcher,
    lvm: SimulatedLVM,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    await ready.dome.open()

    assert "OPEN" in lvm.dome
    assert sent.matching("dome open", "dome close", "dome stop") == ["lvmecp dome open"]
    assert notifications == []

    sent.clear()
    await ready.dome.open()
    assert sent == []


async def test_close(
    ready: Overwatcher, dome_open: None, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    await ready.dome.close()

    assert "CLOSED" in lvm.dome
    assert sent.matching("dome ") == [
        "lvmecp dome status",
        "lvmecp dome status",
        "lvmecp dome close",
    ]

    sent.clear()
    await ready.dome.close()
    assert sent == []


@pytest.mark.parametrize("park", [True, False])
async def test_parks_before_moving(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, park: bool
) -> None:
    for mount in lvm.mounts.values():
        mount["altitude_degs"] = 60

    await ready.dome.open(park=park)

    n_parked = len(sent.matching("pwi gotoAltAzJ2000"))
    assert n_parked == (4 if park else 0)


async def test_open_unsafe(
    ready: Overwatcher, sent: SentCommands, notifications: Notifications
) -> None:
    """The dome is not opened, and it is locked."""

    ready.state.safe = False

    with pytest.raises(GortError):
        await ready.dome.open()

    assert sent.matching("dome open") == []
    assert ready.dome.locked
    assert not ready.state.enabled
    assert notifications[0].startswith("CRITICAL The dome has failed to open/close.")


async def test_locked(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    ready.dome.locked = True
    with pytest.raises(GortError):
        await ready.dome.open()
    assert sent.matching("dome open") == []

    ready.state.enabled = True
    ready.dome.reset()
    await ready.dome.open()
    assert "OPEN" in lvm.dome


async def test_e_stops_are_not_checked(ready: Overwatcher, lvm: SimulatedLVM) -> None:
    """It is up to the actor to refuse to move the dome with the e-stops pressed."""

    lvm.safety.add("E_STOP")
    await ready.dome.open()

    assert "OPEN" in lvm.dome


@pytest.mark.parametrize("problem", ["local", "drive_error", "no_drive"])
async def test_not_allowed_to_move(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, problem: str
) -> None:
    if problem == "local":
        lvm.safety.add("LOCAL")
    elif problem == "drive_error":
        lvm.dome.add("DRIVE_ERROR")
    else:
        lvm.dome.discard("DRIVE_AVAILABLE")

    with pytest.raises(GortError):
        await ready.dome.open()

    assert sent.matching("dome open") == []


async def test_failed_open(ready: Overwatcher, sent: SentCommands) -> None:
    sent.fail("lvmecp dome open")

    with pytest.raises(GortError, match="dome is not open after a move command"):
        await ready.dome.open()

    assert not ready.dome._move_lock.locked()


async def test_failed_open_does_not_release_other_locks(
    ready: Overwatcher, sent: SentCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another command can move the dome during the shutdown, and keeps its lock."""

    lock = ready.dome._move_lock

    async def shutdown(*_: Any, **__: Any) -> None:
        assert not lock.locked()
        await lock.acquire()

    monkeypatch.setattr(ready, "shutdown", shutdown)
    sent.fail("lvmecp dome open")

    with pytest.raises(GortError, match="dome is not open"):
        await ready.dome.open()

    assert lock.locked()


async def test_failed_open_and_shutdown(
    ready: Overwatcher, sent: SentCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the shutdown fails the dome is locked and the original error is raised."""

    async def shutdown(*_: Any, **__: Any) -> None:
        raise ValueError("The shutdown failed.")

    monkeypatch.setattr(ready, "shutdown", shutdown)
    sent.fail("lvmecp dome open")

    with pytest.raises(GortError, match="dome is not open"):
        await ready.dome.open()

    assert ready.dome.locked


async def test_failed_open_disables(
    ready: Overwatcher,
    lvm: SimulatedLVM,
    sent: SentCommands,
    notifications: Notifications,
) -> None:
    """If it fails opening it does not retry, and locks the dome."""

    sent.fail("lvmecp dome open")

    with pytest.raises(GortError):
        await ready.dome.open()

    assert len(sent.matching("dome open")) == 1
    assert ready.dome.locked
    assert not ready.state.enabled
    assert notifications[0].startswith("CRITICAL The dome has failed to open/close.")


async def test_close_retries_in_overcurrent_mode(
    ready: Overwatcher, dome_open: None, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    sent.fail("lvmecp dome close", times=1)

    await ready.dome.close()

    assert "CLOSED" in lvm.dome
    assert sent.matching("dome close") == [
        "lvmecp dome close",
        "lvmecp dome close --force --overcurrent",
    ]
    assert not ready.dome.locked


@pytest.mark.parametrize("retry,attempts", [(True, 2), (False, 1)])
async def test_failed_close(
    ready: Overwatcher,
    dome_open: None,
    sent: SentCommands,
    notifications: Notifications,
    retry: bool,
    attempts: int,
) -> None:
    """The dome is left open and locked: nothing else tries to close it."""

    sent.fail("lvmecp dome close")

    with pytest.raises(GortError):
        await ready.dome.close(retry=retry)

    assert len(sent.matching("dome close")) == attempts
    assert ready.dome.locked
    assert not ready.state.enabled
    assert notifications.matching("CRITICAL The dome has failed to open/close.")


async def test_command_fails_but_dome_moved(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
) -> None:
    """It is not an error if the dome ends in the correct position."""

    lvm.dome_time = 1
    sent.fail("lvmecp dome open")
    sent.on("lvmecp dome open", lambda: lvm.create_task(lvm.move_dome("open")))

    await ready.dome.open()

    assert "OPEN" in lvm.dome
    assert not ready.dome.locked


@pytest.mark.parametrize("action", ["open", "close"])
async def test_unknown_position(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, action: str
) -> None:
    """If the dome is not open or closed it is stopped, and then moved."""

    lvm.dome = {"POSITION_UNKNOWN"} | DRIVE
    await getattr(ready.dome, action)()

    assert sent.matching("dome stop", "dome open", "dome close") == [
        "lvmecp dome stop",
        f"lvmecp dome {action}",
    ]


@pytest.mark.parametrize("action", ["open", "close"])
async def test_waits_if_already_moving(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock, action: str
) -> None:
    lvm.dome = DRIVE | ({"OPEN"} if action == "close" else {"CLOSED"})
    lvm.create_task(lvm.move_dome(action))
    await clock.advance(10)

    await getattr(ready.dome, action)()

    assert sent.matching("dome stop", "dome open", "dome close") == []
    assert ("OPEN" if action == "open" else "CLOSED") in lvm.dome


@pytest.mark.parametrize("action", ["open", "close"])
async def test_already_moving_does_not_finish(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock, action: str
) -> None:
    """If the dome does not stop in time, stops it and sends the command again."""

    lvm.dome = DRIVE | ({"OPEN"} if action == "close" else {"CLOSED"})
    dome_time, lvm.dome_time = lvm.dome_time, 10000
    move = asyncio.create_task(lvm.move_dome(action))
    await clock.advance(10)

    def stop() -> None:
        assert clock.elapsed >= 250
        lvm.dome_time = dome_time

    sent.on("lvmecp dome stop", stop)
    await getattr(ready.dome, action)()

    assert sent.matching("dome stop", "dome open", "dome close") == [
        "lvmecp dome stop",
        f"lvmecp dome {action}",
    ]
    assert ("OPEN" if action == "open" else "CLOSED") in lvm.dome
    assert move.exception()


async def test_closing_is_interrupted(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
) -> None:
    """If somebody stops the dome while we wait, it is closed."""

    lvm.dome = DRIVE | {"MOTOR_CLOSING", "MOVING"}
    task = asyncio.create_task(ready.dome.close())
    await clock.advance(10)
    lvm.dome = DRIVE | {"OPEN"}
    await task

    assert "lvmecp dome close" in sent
    assert "CLOSED" in lvm.dome


async def test_old_closing_status(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
) -> None:
    """It does not wait if the last known status is not correct."""

    lvm.dome = DRIVE | {"MOTOR_CLOSING", "MOVING"}
    await ready.dome.status(force=True)
    lvm.dome = DRIVE | {"OPEN"}

    t0 = clock.elapsed
    await ready.dome.close()

    assert "CLOSED" in lvm.dome
    assert sent.matching("dome stop") == []
    assert clock.elapsed - t0 < 150


async def test_close_while_opening(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
) -> None:
    opening = asyncio.create_task(lvm.move_dome("open"))
    await clock.advance(10)

    await ready.dome.close()

    assert opening.exception()
    assert "CLOSED" in lvm.dome


async def test_concurrent_moves_wait(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    """The second command waits for the first one."""

    await asyncio.gather(ready.dome.open(), ready.dome.close())

    assert sent.matching("dome open", "dome close", "dome stop") == [
        "lvmecp dome open",
        "lvmecp dome close",
    ]
    assert "CLOSED" in lvm.dome


async def test_stop_fails(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    lvm.dome = {"MOTOR_OPENING", "MOVING"}

    with pytest.raises(GortError, match="still moving after a stop command"):
        await ready.dome.stop()


async def test_wait_until_idle(
    ready: Overwatcher, lvm: SimulatedLVM, clock: Clock
) -> None:
    lvm.create_task(lvm.move_dome("open"))
    await clock.advance(1)
    await ready.dome.wait_until_idle()
    assert 60 <= clock.elapsed <= 63

    lvm.create_task(lvm.move_dome("close"))
    await clock.advance(1)
    with pytest.raises(GortError, match="timed out waiting for the dome"):
        await ready.dome.wait_until_idle(timeout=20)
