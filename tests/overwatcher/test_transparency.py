#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_transparency.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import numpy
import pytest

from gort.exceptions import GortError
from gort.overwatcher.transparency import TransparencyQuality

from ..markers import bug


if TYPE_CHECKING:
    from collections.abc import Callable

    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture()
def update(ready: Overwatcher, api: SimulatedAPI) -> Callable[..., Any]:
    async def _update(zero_points):
        api.zero_points = {"sci": zero_points}
        task: Any = ready.transparency.tasks[0]
        await task.update_data()
        return (
            ready.transparency.get_quality_string("sci"),
            ready.transparency.get_trend_string("sci"),
        )

    return _update


@pytest.mark.parametrize(
    "zero_point,quality",
    [(-23.0, "GOOD"), (-22.5, "POOR"), (-22.0, "BAD"), (-22.25, "BAD")],
)
async def test_quality(
    ready: Overwatcher, update: Callable[..., Any], zero_point: float, quality: str
) -> None:
    assert await update(zero_point) == (quality, "FLAT")
    assert ready.transparency.zero_point["sci"] == zero_point


@bug(
    "a zero point exactly at the 'poor' limit is evaluated as bad, and closes the dome"
)
async def test_quality_poor_limit(update: Callable[..., Any]) -> None:
    assert await update(-22.75) == ("POOR", "FLAT")


@pytest.mark.parametrize("sign,trend", [(1, "WORSENING"), (-1, "IMPROVING")])
async def test_trend(update: Callable[..., Any], sign: int, trend: str) -> None:
    zero_points = [-26 + sign * 0.05 * ii for ii in range(60)]
    assert await update(zero_points) == ("GOOD", trend)


async def test_not_enough_data(ready: Overwatcher, update: Callable[..., Any]) -> None:
    """At least five measurements in the last five minutes are needed."""

    assert await update([-23.0] * 5) == ("GOOD", "FLAT")
    assert await update([-23.0] * 4) == ("UNKNOWN", "UNKNOWN")
    assert numpy.isnan(ready.transparency.zero_point["sci"])
    assert ready.transparency.quality["spec"] == TransparencyQuality.UNKNOWN


async def test_only_the_last_minutes_are_used(update: Callable[..., Any]) -> None:
    assert (await update([-22.0] * 45 + [-23.0] * 15))[0] == "GOOD"


async def test_request(
    update: Callable[..., Any], api: SimulatedAPI, clock: Clock
) -> None:
    await update(-23.0)

    params = api.params("GET /transparency")[0]
    assert float(params["end_time"]) == clock.start
    assert float(params["start_time"]) == clock.start - 3600


async def test_write_to_log(
    ready: Overwatcher, update: Callable[..., Any], logs: LogRecorder
) -> None:
    await update(-23.0)
    ready.transparency.write_to_log(["sci"])

    assert logs.messages[-1] == (
        "INFO (TransparencyOverwatcher) Transparency for sci: "
        "quality=GOOD; trend=FLAT; zp=-23.00"
    )


async def test_monitor_task(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, notifications: Notifications
) -> None:
    await ready.transparency.run()
    await clock.advance(1)
    assert ready.transparency.get_quality_string("sci") == "GOOD"
    assert ready.transparency.last_updated == clock.start

    api.fail("GET /transparency")
    await clock.advance(240)
    assert ready.transparency.get_quality_string("sci") == "GOOD"

    await clock.advance(600)
    assert ready.transparency.get_quality_string("sci") == "UNKNOWN"
    assert notifications == [
        (
            "ERROR Cannot retrieve transparency data. Will continue trying but "
            "transparency monitoring will be unavailable."
        )
    ]

    api.set("GET /transparency", lambda _: api.transparency())
    await clock.advance(60)
    assert ready.transparency.get_quality_string("sci") == "GOOD"


@bug("the name is the one of the alerts module")
def test_name(overwatcher: Overwatcher) -> None:
    assert overwatcher.transparency.name == "transparency"


class TestMonitoring:
    """The monitoring of the transparency with the sci telescope."""

    async def test_start_stop(
        self, ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
    ) -> None:
        for mount in lvm.mounts.values():
            mount["altitude_degs"] = 60

        await ready.transparency.start_monitoring()
        await ready.transparency.start_monitoring()
        await clock.advance(100)

        assert ready.transparency.is_monitoring()
        # The other telescopes are parked, and sci goes to zenith.
        assert set(sent.matching("gotoAltAz")) == {
            "lvm.sci.pwi gotoAltAzJ2000 90 0",
            "lvm.spec.pwi gotoAltAzJ2000 -60 90",
            "lvm.skye.pwi gotoAltAzJ2000 -60 90",
            "lvm.skyw.pwi gotoAltAzJ2000 -60 90",
        }
        assert len(sent.matching("guider guide")) == 1

        await ready.transparency.stop_monitoring()
        assert not ready.transparency.is_monitoring()
        assert sent[-4:] == [
            f"lvm.{tel}.guider stop" for tel in ["sci", "spec", "skye", "skyw"]
        ]

    async def test_stops_when_good(
        self, ready: Overwatcher, update: Callable[..., Any], clock: Clock
    ) -> None:
        await update(-22.0)
        await ready.transparency.start_monitoring()
        task = ready.transparency._monitor_task
        assert task is not None

        await clock.advance(100)
        assert not task.done()

        await update(-23.0)
        await clock.advance(60)
        await task

    async def test_guider_stops(
        self,
        ready: Overwatcher,
        update: Callable[..., Any],
        sent: SentCommands,
        clock: Clock,
    ) -> None:
        await update(-22.0)
        sent.fail("lvm.sci.guider guide")
        await ready.transparency.start_monitoring()
        task = ready.transparency._monitor_task
        assert task is not None

        with pytest.raises((GortError, asyncio.CancelledError)):
            await task
