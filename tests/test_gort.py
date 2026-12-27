#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_gort.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import logging
import pathlib
import subprocess
import sys

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort, GortClient
from gort.enums import Event
from gort.exceptions import (
    ErrorCode,
    GortError,
    GortObserverCancelledError,
    GortObserverError,
)
from gort.tile import Tile

from .markers import bug
from .services import SimulatedEvents
from .simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from .conftest import LogRecorder


class TestInit:
    async def test_init(self, lvm: SimulatedLVM) -> None:
        gort = Gort(log_file_path=False)
        assert not gort.connected
        assert await gort.init() is gort
        assert gort.connected
        assert lvm.clients == [gort]
        assert len(gort.actors) == 40
        # The second time it does not connect again.
        await gort.init()
        assert lvm.clients == [gort]

    async def test_overwatcher_running(
        self, lvm: SimulatedLVM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lvm.overwatcher_status = {"enabled": False}
        with pytest.raises(GortError, match="overwatcher is running") as err:
            await Gort(log_file_path=False).init()
        assert err.value.error_code == ErrorCode.OVERATCHER_RUNNING

        await Gort(log_file_path=False, override_overwatcher=True).init()

        monkeypatch.setenv("GORT_OVERRIDE_OVERWATCHER", "1")
        await Gort(log_file_path=False).init()
        with pytest.raises(GortError):
            await Gort(log_file_path=False, override_overwatcher=False).init()

    async def test_actor_down(self, lvm: SimulatedLVM) -> None:
        """If an actor is down it does not have commands, but there are no errors."""

        lvm.down.add("lvm.sci.agcam")
        gort = await Gort(log_file_path=False).init()
        assert gort.ags.sci.actor.commands == {}
        with pytest.raises(AttributeError):
            await gort.ags.sci.status()

    async def test_config_file(self, tmp_path: pathlib.Path) -> None:
        """The file only needs to have the values that change."""

        file = tmp_path / "config.yaml"
        file.write_text("ags:\n  default_exposure_time: 12.5\n")
        gort = Gort(config_file=file, log_file_path=False)
        assert gort.config["ags"]["default_exposure_time"] == 12.5
        assert "sci" in gort.config["ags"]["devices"]


class TestLog:
    def test_default_path(self, tmp_path: pathlib.Path) -> None:
        gort = GortClient()
        assert gort.get_log_path() == str(tmp_path / "gort-61055.log")
        gort.log.debug("Hello")
        assert "Hello" in (tmp_path / "gort-61055.log").read_text()

    @bug("if the log cannot be created, the temporary file is never used")
    def test_fallback(self, config: Any) -> None:
        """``sdsstools`` catches the error, so ``gort`` does not know that it failed."""

        config["logging"]["path"] = "/dev/null/gort.log"
        log_path = GortClient().get_log_path()
        assert log_path is not None

        path = pathlib.Path(log_path)
        assert path.name.startswith("gort-") and path.exists()
        path.unlink()

    def test_path(self, tmp_path: pathlib.Path) -> None:
        gort = GortClient(log_file_path=tmp_path / "other.log")
        assert gort.get_log_path() == str(tmp_path / "other.log")

    @pytest.mark.parametrize(
        "verbosity,level",
        [
            *[("debug", 10), ("INFO", 20), (30, 30), (None, 30)],
            *[("error", 40), ("CRITICAL", 50), (40, 40)],
        ],
    )
    def test_verbosity(self, verbosity: str | int | None, level: int) -> None:
        gort = GortClient(log_file_path=False)
        gort.set_verbosity(verbosity)
        assert gort.log.sh.level == level

    def test_invalid_verbosity(self) -> None:
        with pytest.raises(ValueError, match="Invalid verbosity"):
            GortClient(log_file_path=False, verbosity="nope")


class TestExceptions:
    async def test_event(
        self, gort_client: Gort, logs: LogRecorder, events: SimulatedEvents
    ) -> None:
        """Exceptions that are not handled are logged and emit an event."""

        async def fail() -> None:
            raise GortObserverError("Failed.", payload={"tile_id": 1})

        task = asyncio.create_task(fail())
        await asyncio.sleep(0.1)
        del task
        await asyncio.sleep(0.1)

        assert events.payloads(Event.ERROR) == [
            {
                "tile_id": 1,
                "error": "Error 800 (OBSERVER_ERROR): failed.",
                "error_class": "GortObserverError",
                "error_code": 800,
            }
        ]

    async def test_no_event(self, gort_client: Gort, events: SimulatedEvents) -> None:
        for error in [ValueError("Failed"), GortObserverCancelledError()]:
            gort_client.exception_handler(gort_client.log, type(error), error, None)
        await asyncio.sleep(0.1)
        assert events.names == []

    def test_no_loop(self) -> None:
        gort = GortClient(log_file_path=False)
        records: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        gort.log.addHandler(handler)

        error = GortError("Failed")
        sys.excepthook(GortError, error, None)
        assert "Cannot emit error event: no running event loop." in records

    async def test_no_exception(self, gort_client: Gort) -> None:
        """Other errors use the default handler of the loop."""

        contexts = []

        class Loop:
            def default_exception_handler(self, context: dict) -> None:
                contexts.append(context)

        gort_client.asyncio_exception_handler(Loop(), {"message": "Hello"})
        assert contexts == [{"message": "Hello"}]


class TestEvents:
    async def test_not_serialisable(
        self, gort_client: Gort, logs: LogRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The event is emitted without payload."""

        sent = []

        async def send_event(event: Event, payload: dict | None = None) -> None:
            if payload:
                raise TypeError("Object of type X is not JSON serializable")
            sent.append(event)

        monkeypatch.setattr("gort.gort.send_event", send_event)
        await gort_client.notify_event(Event.ERROR, {"a": object()})
        assert sent == [Event.ERROR]
        assert "ERROR Failed to notify event ERROR" in logs

    @bug("other TypeErrors when emitting an event are ignored silently")
    async def test_type_error(
        self, gort_client: Gort, logs: LogRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def send_event(*_: Any, **__: Any) -> None:
            raise TypeError("Something else")

        monkeypatch.setattr("gort.gort.send_event", send_event)
        try:
            await gort_client.notify_event(Event.ERROR)
        except TypeError:
            return
        assert "Something else" in logs


class TestObserve:
    """The observing loop of the library, which the Overwatcher does not use."""

    @pytest.fixture()
    def observed(self, gort_client: Gort, monkeypatch: pytest.MonkeyPatch) -> Observed:
        """Records the observations. The elements of ``results`` are the results."""

        observed = Observed()
        monkeypatch.setattr(gort_client.observer, "observe_tile", observed.observe_tile)
        return observed

    async def test_dithers(
        self, gort_client: Gort, observed: Observed, api: SimulatedAPI
    ) -> None:
        api.tiles = [api.tile(1, [0, 1, 2]), api.tile(2, [5])]
        await gort_client.observe(n_tile_positions=3)
        assert observed == [(1, 0), (1, 1), (1, 2)]
        assert observed.keep_guiding == [True, True, False]

    async def test_count(
        self, gort_client: Gort, observed: Observed, api: SimulatedAPI
    ) -> None:
        api.tiles = [api.tile(ii) for ii in range(1, 10)]
        await gort_client.observe(n_tile_positions=4)
        assert observed == [(1, 0), (2, 0), (3, 0), (4, 0)]

    async def test_count_dithers(
        self, gort_client: Gort, observed: Observed, api: SimulatedAPI
    ) -> None:
        """Counts dither positions, and can stop in the middle of a tile."""

        api.tiles = [api.tile(ii, [0, 1]) for ii in range(1, 10)]
        await gort_client.observe(n_tile_positions=3)
        assert observed == [(1, 0), (1, 1), (2, 0)]

    async def test_stops(
        self, gort_client: Gort, observed: Observed, api: SimulatedAPI
    ) -> None:
        """Stops if an observation is not successful, for example if cancelled."""

        api.tiles = [api.tile(ii, [0, 1]) for ii in range(1, 10)]
        observed.results = [True, True, False]
        await gort_client.observe()
        assert observed == [(1, 0), (1, 1), (2, 0)]

    async def test_acquisition_fails(
        self, gort_client: Gort, observed: Observed, api: SimulatedAPI
    ) -> None:
        """The tile is disabled and the loop continues."""

        api.tiles = [api.tile(1, [0, 1]), api.tile(2)]
        code = ErrorCode.ACQUISITION_FAILED
        observed.results = [
            GortObserverError("Failed", error_code=code, payload={"tile_id": 1}),
            GortObserverError("Failed", error_code=code),
        ]
        await gort_client.observe(n_tile_positions=1)
        assert observed == [(1, 0), (2, 0), (2, 0)]
        params = api.params("PUT /tile_status")
        assert params == [{"tile_id": "1", "note": "Acquisition failed"}]

        observed.results = [GortObserverError("Failed", error_code=code)]
        with pytest.raises(GortObserverError):
            await gort_client.observe(disable_tile_on_error=False)

    @pytest.mark.parametrize("wait,seconds", [(True, 60), (30, 30), (False, None)])
    async def test_no_tiles(
        self,
        gort_client: Gort,
        observed: Observed,
        api: SimulatedAPI,
        clock: Clock,
        wait: bool | float,
        seconds: float | None,
    ) -> None:
        api.tiles = [api.tile(-1), api.tile(1)]
        t0 = clock.elapsed
        if seconds is None:
            with pytest.raises(GortError, match="could not find a valid tile"):
                await gort_client.observe(1, wait_if_no_tiles=wait)
        else:
            await gort_client.observe(1, wait_if_no_tiles=wait)
            assert observed == [(1, 0)]
            assert clock.elapsed - t0 == pytest.approx(seconds, abs=2)

    async def test_other_error(
        self, gort_client: Gort, observed: Observed, events: SimulatedEvents
    ) -> None:
        """Runs the cleanup and raises the error."""

        observed.results = [GortError("Other")]
        with pytest.raises(GortError, match="other"):
            await gort_client.observe()
        assert events.names.count("RECIPE_START") == 2


class Observed(list[tuple[int | None, int]]):
    """Records the observations instead of running them."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[bool | Exception] = []
        self.keep_guiding: list[bool] = []

    async def observe_tile(
        self, tile: Tile, dither_position: int, keep_guiding: bool, **_: Any
    ) -> tuple[bool, list]:
        self.append((tile.tile_id, dither_position))
        self.keep_guiding.append(keep_guiding)
        result = self.results.pop(0) if self.results else True
        if isinstance(result, Exception):
            raise result
        return result, []


class TestEmergencyShutdown:
    @pytest.fixture(autouse=True)
    def dome_open(self, lvm: SimulatedLVM) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}

    async def test_shutdown(
        self, gort_client: Gort, lvm: SimulatedLVM, events: SimulatedEvents
    ) -> None:
        await gort_client.emergency_shutdown()
        assert "CLOSED" in lvm.dome
        assert events.names[0] == "EMERGENCY_SHUTDOWN"

    async def test_overcurrent(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """If the shutdown fails, closes again in overcurrent mode without parking.

        Here the shutdown closes the dome but fails because it cannot park.

        """

        lvm.mounts["sci"].update(altitude_degs=50.0)
        sent.fail("lvm.sci.pwi goto")
        await gort_client.emergency_shutdown()
        assert sent.matching("dome close") == [
            "lvmecp dome close",
            "lvmecp dome close --force --overcurrent",
        ]
        assert "CLOSED" in lvm.dome

    async def test_retries(self, gort_client: Gort, sent: SentCommands) -> None:
        """The whole process is tried three times."""

        sent.fail("lvmecp dome close")
        with pytest.raises(GortError):
            await gort_client.emergency_shutdown()
        assert len(sent.matching("--overcurrent")) == 3


class TestScripts:
    async def test_run(
        self, gort_client: Gort, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commands: list[str] = []

        class Process:
            async def communicate(self) -> None:
                pass

        async def create(command: str) -> Process:
            commands.append(command)
            return Process()

        monkeypatch.setattr(asyncio, "create_subprocess_shell", create)
        monkeypatch.setattr(subprocess, "run", lambda cmd, **_: commands.append(cmd))

        await gort_client.run_script("cleanup")
        gort_client.run_script_sync("cleanup.py")
        for command in commands:
            assert command.startswith("python ")
            assert pathlib.Path(command.split()[1]).name == "cleanup.py"

    async def test_restart(self, gort_client: Gort, api: SimulatedAPI) -> None:
        await gort_client.restart_kubernetes_deployments("lvmecp")
        assert api.requests == ["GET /kubernetes/deployments/lvmecp/restart"]
