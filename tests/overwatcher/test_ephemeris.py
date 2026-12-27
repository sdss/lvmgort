#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_ephemeris.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from gort.overwatcher.calibrations import CalibrationState


if TYPE_CHECKING:
    import pathlib

    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..services import SimulatedRedis
    from ..simulation import Clock, SimulatedAPI


@pytest.mark.parametrize(
    "hours,strict,observer",
    [
        (-0.1, False, False),
        (-0.08, False, True),
        (0.01, True, True),
        (7.8, True, True),
        (7.9, True, False),
        (8.01, False, False),
    ],
)
async def test_is_night(
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    hours: float,
    strict: bool,
    observer: bool,
) -> None:
    """In observer mode the night starts 5 minutes earlier and ends 10 before."""

    api.set_night(hours, length=8)
    await overwatcher.ephemeris.update_ephemeris()

    assert overwatcher.ephemeris.is_night() is strict
    assert overwatcher.ephemeris.is_night(mode="observer") is observer


async def test_no_data(overwatcher: Overwatcher, logs: LogRecorder) -> None:
    assert not overwatcher.ephemeris.is_night()
    assert overwatcher.ephemeris.time_to_evening_twilight() is None
    assert overwatcher.ephemeris.time_to_morning_twilight() is None
    assert "Ephemeris data not available. is_night() returns False." in logs


async def test_time_to_twilight(ready: Overwatcher) -> None:
    ephemeris = ready.ephemeris

    assert ephemeris.time_to_evening_twilight() == pytest.approx(-7200, abs=0.1)
    assert ephemeris.time_to_morning_twilight() == pytest.approx(6 * 3600, abs=0.1)
    assert ephemeris.time_to_morning_twilight(mode="observer") == pytest.approx(
        6 * 3600 - 600, abs=0.1
    )


async def test_monitor(
    overwatcher: Overwatcher, api: SimulatedAPI, clock: Clock
) -> None:
    await overwatcher.ephemeris.run()
    await clock.advance(1)

    assert overwatcher.ephemeris.ephemeris is not None
    assert overwatcher.ephemeris.ephemeris.SJD == 61055
    assert overwatcher.calibrations.schedule.sjd == 61055

    # The ephemeris are only updated when the SJD changes.
    await clock.advance(600)
    assert api.requests.count("GET /ephemeris/summary") == 1


async def test_monitor_retries(
    overwatcher: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    notifications: Notifications,
) -> None:
    api.fail("GET /ephemeris/summary")

    await overwatcher.ephemeris.run()
    await clock.advance(61)

    assert overwatcher.ephemeris.ephemeris is None
    assert set(notifications) == {
        (
            "ERROR Failed getting ephemeris data for 61055: "
            "failed request to /ephemeris/summary"
        )
    }

    api.set("GET /ephemeris/summary", api.ephemeris)
    await clock.advance(60)
    assert overwatcher.ephemeris.ephemeris is not None


async def test_monitor_new_sjd(
    ready: Overwatcher,
    api: SimulatedAPI,
    clock: Clock,
    redis_db: SimulatedRedis,
    notifications: Notifications,
) -> None:
    """When the SJD changes everything is reset and the Overwatcher disabled."""

    await ready.ephemeris.run()
    await clock.advance(1)
    ready.state.enabled = True
    ready.troubleshooter.error_tracking[1] = {
        "hash": 1,
        "count": 1,
        "last_seen": clock.time(),
        "reset_on_success": False,
    }
    ready.calibrations.schedule.calibrations[0].state = CalibrationState.DONE

    # The SJD changes at 14:24 UTC.
    await clock.advance(11 * 3600)
    assert ready.ephemeris.sjd == 61055
    assert ready.state.enabled

    await clock.advance(0.5 * 3600)
    assert ready.ephemeris.sjd == 61056
    assert ready.calibrations.schedule.sjd == 61056
    assert ready.calibrations.schedule.calibrations[0].state == "waiting"
    assert redis_db.data["overwatcher:observer:61056"] == {"focused": False}
    assert not ready.state.enabled
    assert ready.troubleshooter.error_tracking == {}
    assert notifications == ["INFO The Overwatcher has been disabled."]


async def test_monitor_new_log_file(
    ready: Overwatcher, clock: Clock, tmp_path: pathlib.Path
) -> None:
    """The log changes to a new file with the SJD, in the same directory."""

    ready.gort.log.start_file_logger(str(tmp_path / "61055.log"), rotating=False)
    await ready.ephemeris.run()

    await clock.advance(12 * 3600)

    assert ready.gort.get_log_path() == str(tmp_path / "61056.log")
    assert (tmp_path / "61056.log").exists()
