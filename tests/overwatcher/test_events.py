#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_events.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import json

from typing import TYPE_CHECKING

import pytest

from gort.enums import ErrorCode, Event
from gort.tile import Tile


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..services import SimulatedDatabase, SimulatedEvents
    from ..simulation import Clock, SimulatedAPI


@pytest.fixture()
async def monitor(ready: Overwatcher, clock: Clock) -> None:
    await ready.events.run()
    await clock.settle()


async def test_write_to_database(
    monitor: None,
    ready: Overwatcher,
    events: SimulatedEvents,
    clock: Clock,
    database: SimulatedDatabase,
) -> None:
    await ready.gort.notify_event(Event.RECIPE_START, payload={"recipe_name": "test"})
    await clock.settle()

    row = database.rows("gortdb.event")[0]
    assert row["event"] == "RECIPE_START"
    assert json.loads(row["payload"]) == {"recipe_name": "test"}
    assert row["date"].startswith("2026-01-15 03:00:00")


@pytest.mark.parametrize(
    "event,payload,notification",
    [
        (Event.DOME_OPENING, {}, "INFO The dome is opening ..."),
        (Event.DOME_OPEN, {}, "INFO The dome is now open."),
        (Event.DOME_CLOSING, {}, "INFO The dome is closing ..."),
        (Event.DOME_CLOSED, {}, "INFO The dome is now closed."),
        (
            Event.EMERGENCY_SHUTDOWN,
            {},
            "WARNING An emergency shutdown was triggered.",
        ),
        (
            Event.OBSERVER_NEW_TILE,
            {"tile_id": 10, "dither_position": 2},
            "INFO Observing tile 10 on dither position #2.",
        ),
        (
            Event.OBSERVER_NEW_TILE,
            {"tile_id": 10, "reobserved": True, "ancillary": True},
            "INFO Observing tile 10 on dither position #0 (reobserving).",
        ),
        (
            Event.OBSERVER_NEW_TILE,
            {"tile_id": 10, "ancillary": True},
            "INFO Observing tile 10 on dither position #0 (ancillary).",
        ),
        (Event.OBSERVER_NEW_TILE, {}, None),
        (Event.RECIPE_END, {}, None),
        (
            Event.ERROR,
            {"error": "It failed."},
            (
                "ERROR An error event was reported. "
                "Error 0 (UNCATEGORISED_ERROR): it failed."
            ),
        ),
    ],
)
async def test_notifications(
    monitor: None,
    events: SimulatedEvents,
    clock: Clock,
    notifications: Notifications,
    event,
    payload,
    notification,
) -> None:
    events.publish(event, payload)
    await clock.advance(1)

    assert notifications == ([notification] if notification else [])


async def test_other_messages_are_ignored(
    monitor: None, events: SimulatedEvents, clock: Clock, database: SimulatedDatabase
) -> None:
    events.publish(Event.DOME_OPEN, message_type="notification")
    await clock.settle()

    assert database.rows("gortdb.event") == []


async def test_unknown_event(
    monitor: None, events: SimulatedEvents, clock: Clock, database: SimulatedDatabase
) -> None:
    events.publish(None)
    await clock.settle()

    assert database.rows("gortdb.event")[0]["event"] == "UNCATEGORISED"


async def test_database_down(
    monitor: None,
    events: SimulatedEvents,
    clock: Clock,
    database: SimulatedDatabase,
    logs: LogRecorder,
    notifications: Notifications,
) -> None:
    database.down = True
    events.publish(Event.DOME_OPEN)
    await clock.advance(1)

    assert "Failed to write event DOME_OPEN to the database" in logs
    assert notifications == ["INFO The dome is now open."]


@pytest.fixture()
def observing(ready: Overwatcher, monkeypatch: pytest.MonkeyPatch) -> None:
    observer = ready.gort.observer
    monkeypatch.setattr(observer, "is_running", lambda: True)
    monkeypatch.setattr(observer, "_tile", Tile.from_scheduler())


async def test_error_while_observing(
    monitor: None,
    observing: None,
    events: SimulatedEvents,
    clock: Clock,
    api: SimulatedAPI,
    notifications: Notifications,
) -> None:
    payload = {"error": "It failed", "error_code": ErrorCode.ACQUISITION_FAILED.value}
    events.publish(Event.ERROR, payload)
    events.publish(Event.ERROR)
    await clock.advance(1)

    prefix = "ERROR An error event was reported while observing tile 1234. "
    assert notifications == [
        f"{prefix}Error 801 (ACQUISITION_FAILED): it failed.",
        f"{prefix}Error 0 (UNCATEGORISED_ERROR): unespecified error.",
    ]
    comments = api.payloads("POST /logs/night-logs/comments/add")
    assert comments[0] == {
        "mjd": 61055,
        "category": "overwatcher",
        "comment": "Tile 1234 - Error reported. Error 801 (ACQUISITION_FAILED): "
        "it failed. Data quality may have been affected.",
    }


async def test_unknown_error_code(
    monitor: None,
    observing: None,
    events: SimulatedEvents,
    clock: Clock,
    notifications: Notifications,
) -> None:
    events.publish(Event.ERROR, {"error": "It failed.", "error_code": 12345})
    await clock.advance(1)

    prefix = "ERROR An error event was reported while observing tile 1234. "
    assert notifications == [
        f"{prefix}Error 0 (UNCATEGORISED_ERROR, unknown code 12345): it failed."
    ]
