#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_actor.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import json
import pathlib

from typing import TYPE_CHECKING, Any

import click
import jsonschema
import pytest

from clu.actor import AMQPActor

import gort
from gort.overwatcher.actor import OverwatcherActor
from gort.overwatcher.calibrations import CalibrationState
from gort.overwatcher.transparency import TransparencyQuality
from gort.tile import Tile

from ..markers import bug


if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

    from gort.overwatcher import Overwatcher

    from ..conftest import Notifications
    from ..services import SimulatedRedis
    from ..simulation import Clock, SentCommands, SimulatedLVM


START_MONITORING = "transparency start-monitoring"


@pytest.fixture()
def run(
    ready: Overwatcher, overwatcher_actor: OverwatcherActor, clock: Clock
) -> Callable[..., Any]:
    """Runs a command and returns whether it succeeded, and its keywords."""

    # The mock replies are added by setup_test_actor().
    actor: Any = overwatcher_actor

    async def _run(command_string: str):
        actor.mock_replies.clear()
        command = await actor.invoke_mock_command(command_string)
        await command
        await clock.settle()

        keywords = {}
        for reply in actor.mock_replies:
            keywords.update(reply)

        return command.status.did_succeed, keywords

    return _run


async def test_status(run: Callable[..., Any], ready: Overwatcher) -> None:
    assert await run("status") == (
        True,
        {
            "status": {
                "sjd": 61055,
                "running": True,
                "enabled": True,
                "idle": True,
                "observing": False,
                "calibrating": False,
                "safe": True,
                "alerts": [],
                "night": True,
                "allow_calibrations": True,
                "dry_run": False,
            }
        },
    )


async def test_enable(
    run: Callable[..., Any], ready: Overwatcher, notifications: Notifications
) -> None:
    ready.state.enabled = False

    for _ in range(2):
        assert await run("enable") == (True, {})
        assert ready.state.enabled

    assert notifications == ["INFO Overwatcher has been enabled."]


async def test_disable(
    run: Callable[..., Any],
    ready: Overwatcher,
    dome_open: None,
    lvm: SimulatedLVM,
    notifications: Notifications,
) -> None:
    for _ in range(2):
        succeeded, _ = await run("disable")
        assert succeeded
        assert not ready.state.enabled

    assert "OPEN" in lvm.dome
    assert notifications == ["INFO Overwatcher has been disabled."]


@pytest.mark.parametrize("close", [True, False])
async def test_disable_now(
    run: Callable[..., Any],
    ready: Overwatcher,
    dome_open: None,
    lvm: SimulatedLVM,
    close: bool,
) -> None:
    succeeded, _ = await run("disable --now" + (" --close-dome" if close else ""))

    assert succeeded
    assert not ready.state.enabled
    assert ("CLOSED" in lvm.dome) is close


async def test_disable_close_dome_requires_now(
    run: Callable[..., Any], ready: Overwatcher
) -> None:
    succeeded, keywords = await run("disable --close-dome")

    assert not succeeded
    assert keywords == {"error": "--now is required when using --close."}
    assert ready.state.enabled


async def test_reset(run: Callable[..., Any], ready: Overwatcher) -> None:
    ready.dome.locked = True
    assert (await run("reset"))[0]
    assert not ready.dome.locked


@pytest.mark.parametrize("force", [True, False])
async def test_shutdown(
    run: Callable[..., Any],
    ready: Overwatcher,
    lvm: SimulatedLVM,
    sent: SentCommands,
    force: bool,
) -> None:
    """With the dome closed it only does something if it is forced."""

    assert (await run("shutdown" + (" --force" if force else "")))[0]

    assert not ready.state.enabled
    assert len(sent.matching("guider stop")) == (4 if force else 0)


class TestCalibrations:
    async def test_enable(
        self, run: Callable[..., Any], ready: Overwatcher, notifications: Notifications
    ) -> None:
        group = "calibrations"
        commands = overwatcher_commands(group)
        disable = next(name for name in commands if name.startswith("disable"))
        enable = next(name for name in commands if name.startswith("enable"))

        assert (await run(f"{group} {disable}"))[0]
        assert not ready.state.allow_calibrations
        assert (await run(f"{group} {enable}"))[0]
        assert ready.state.allow_calibrations

        assert notifications == [
            "INFO Calibrations have been disabled.",
            "INFO Calibrations have been enabled.",
        ]

    async def test_list(self, run: Callable[..., Any]) -> None:
        succeeded, keywords = await run("calibrations list")

        assert succeeded
        assert keywords["calibrations_sjd"] == 61055
        assert keywords["calibrations"][:3] == [
            {
                "name": "twilight_flats_sunset",
                "start_time": "23:48:00",
                "max_start_time": "23:52:59",
                "after": None,
                "time_to_cal": -11520.0,
                "status": "waiting",
                "requires_dome": "open",
                "close_dome_after": True,
                "disabled": False,
            },
            {
                "name": "quick_cals",
                "start_time": "00:18:00",
                "max_start_time": "00:47:59",
                "after": None,
                "time_to_cal": -9720.0,
                "status": "waiting",
                "requires_dome": "closed",
                "close_dome_after": False,
                "disabled": False,
            },
            {
                "name": "bias_sequence",
                "start_time": None,
                "max_start_time": "00:47:59",
                "after": "quick_cals",
                "time_to_cal": None,
                "status": "waiting",
                "requires_dome": "closed",
                "close_dome_after": False,
                "disabled": False,
            },
        ]

    @pytest.fixture()
    def cals(self, ready: Overwatcher) -> Callable[..., Any]:
        cals = ready.calibrations.schedule.calibrations
        cals[0].state = CalibrationState.DONE
        cals[1].state = CalibrationState.FAILED
        cals[2].state = CalibrationState.CANCELLED

        return lambda: [str(cal.state) for cal in cals][:3]

    @pytest.mark.parametrize(
        "command,states",
        [
            ("", ["done", "waiting", "waiting"]),
            ("--include-done", ["waiting", "waiting", "waiting"]),
            ("quick_cals", ["done", "waiting", "cancelled"]),
            ("bad_name", ["done", "failed", "cancelled"]),
        ],
    )
    async def test_reset(
        self,
        run: Callable[..., Any],
        ready: Overwatcher,
        cals: Callable[..., Any],
        redis_db: SimulatedRedis,
        command: str,
        states,
    ) -> None:
        assert (await run(f"calibrations reset {command}"))[0]
        assert cals() == states

        data = redis_db.data["overwatcher:calibrations:61055"]
        assert [cal["state"] for cal in data.values()][:3] == states

    async def test_long_term(self, run: Callable[..., Any], ready: Overwatcher) -> None:
        name = "schedule-long-term-calibrations"
        cal = ready.calibrations.schedule.get_calibration("long_term_calibrations")
        assert cal is not None
        cal.state = CalibrationState.DONE

        assert (await run(f"calibrations {name}"))[0]
        assert not cal.model.disabled
        assert cal.state == CalibrationState.WAITING

        assert (await run(f"calibrations {name} --remove"))[0]
        assert cal.model.disabled

        assert (await run(f"calibrations {name} --now"))[0]
        assert not cal.model.disabled

        ready.calibrations.schedule.calibrations = []
        succeeded, keywords = await run(f"calibrations {name}")
        assert not succeeded
        assert keywords == {"error": "Long-term calibrations are not defined."}


def overwatcher_commands(name: str) -> list[str]:
    group = OverwatcherActor.parser.commands[name]
    assert isinstance(group, click.Group)
    return list(group.commands)


class TestObserver:
    async def test_status(self, run: Callable[..., Any]) -> None:
        assert await run("observer status") == (
            True,
            {
                "observer_status": {
                    "observing": False,
                    "cancelling": False,
                    "focusing": False,
                    "troubleshooting": False,
                    "tile_id": None,
                    "dither_position": None,
                    "stage": None,
                    "standard_no": None,
                }
            },
        )

    async def test_observing(
        self,
        run: Callable[..., Any],
        ready: Overwatcher,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        observer = ready.gort.observer
        monkeypatch.setattr(ready.observer, "observe_loop", asyncio.Future())
        monkeypatch.setattr(observer, "is_running", lambda: True)
        monkeypatch.setattr(observer, "get_running_stage", lambda: "slew")
        monkeypatch.setattr(observer, "_tile", Tile.from_scheduler())
        assert observer._tile is not None
        observer._tile.set_dither_position(0)

        _, keywords = await run("observer status")
        status = keywords["observer_status"]
        assert status["observing"]
        assert status["tile_id"] == 1234
        assert status["stage"] == "slew"

    async def test_focus_sweep(
        self, run: Callable[..., Any], ready: Overwatcher
    ) -> None:
        assert (await run("observer schedule-focus-sweep"))[0]
        assert ready.observer.force_focus


class TestTransparency:
    @bug("'unknown' is lower case, which the schema rejects, so an error is reported")
    async def test_stale(self, run: Callable[..., Any]) -> None:
        succeeded, keywords = await run("transparency status")

        assert succeeded
        assert "Transparency data is stale." in keywords.values()
        assert keywords["transparency"]["quality"] == "unknown"

    async def test_status(
        self, run: Callable[..., Any], ready: Overwatcher, clock: Clock
    ) -> None:
        await ready.transparency.run()
        await clock.advance(1)

        _, keywords = await run("transparency status")
        assert keywords["transparency"] == {
            "telescope": "sci",
            "mean_zp": -23.0,
            "quality": "GOOD",
            "trend": "FLAT",
        }

    async def test_no_zero_point(
        self, run: Callable[..., Any], ready: Overwatcher, clock: Clock
    ) -> None:
        ready.transparency.last_updated = clock.time()
        _, keywords = await run("transparency status")
        assert keywords["transparency"]["mean_zp"] is None

    async def test_monitoring(
        self,
        overwatcher_actor: OverwatcherActor,
        run: Callable[..., Any],
        ready: Overwatcher,
        clock: Clock,
    ) -> None:
        ready.transparency.quality["sci"] = TransparencyQuality.BAD

        command = await overwatcher_actor.invoke_mock_command(START_MONITORING)
        await clock.advance(70)
        assert ready.transparency.is_monitoring()
        assert not command.status.is_done

        assert (await run("transparency stop-monitoring"))[0]
        assert not ready.transparency.is_monitoring()
        await clock.advance(2)
        assert command.status.did_succeed


class TestConfig:
    async def test_show(self, run: Callable[..., Any], ready: Overwatcher) -> None:
        succeeded, keywords = await run("config show")
        assert succeeded
        assert keywords["configuration"]["overwatcher"] == ready.config["overwatcher"]

    async def test_reload(self, run: Callable[..., Any], ready: Overwatcher) -> None:
        """The configuration is read again from the file."""

        ready.config["observer"]["acquisition_timeout"] = 1

        succeeded, keywords = await run("config reload")
        assert succeeded
        assert "configuration" not in keywords
        assert ready.config["observer"]["acquisition_timeout"] == 180

        _, keywords = await run("config reload --show")
        assert "configuration" in keywords


async def test_invalid_command(run: Callable[..., Any]) -> None:
    assert not (await run("bad"))[0]


async def test_start(overwatcher: Overwatcher, mocker: MockerFixture) -> None:
    """Starting the actor also starts the Overwatcher."""

    start = mocker.patch.object(AMQPActor, "start")

    actor = OverwatcherActor("lvm.overwatcher")
    await actor.start()

    assert actor.overwatcher is overwatcher
    assert overwatcher.state.running
    start.assert_awaited_once()


def test_schema() -> None:
    """The schema is valid and includes the keywords of the commands."""

    path = pathlib.Path(gort.__file__).parent / "etc" / "actor_schema.json"
    schema = json.loads(path.read_text())
    jsonschema.Draft7Validator.check_schema(schema)

    for keyword in [
        "status",
        "observer_status",
        "calibrations",
        "calibrations_sjd",
        "transparency",
        "configuration",
    ]:
        assert keyword in schema["properties"]
