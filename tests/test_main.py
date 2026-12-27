#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_main.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import os
from collections.abc import Generator

from typing import Any

import pytest
from click.testing import CliRunner, Result

from gort.__main__ import gort as cli
from gort.overwatcher.actor import OverwatcherActor

from .markers import bug
from .simulation import SentCommands, SimulatedLoop, SimulatedLVM


@pytest.fixture(autouse=True)
def loop(monkeypatch: pytest.MonkeyPatch) -> Generator[SimulatedLoop]:
    """The event loop in which the commands run."""

    # Restore the variable that is set by the CLI.
    monkeypatch.setenv("GORT_OVERRIDE_OVERWATCHER", "0")

    loop = SimulatedLoop()
    monkeypatch.setattr("sdsstools.daemonizer.get_event_loop", lambda: loop)
    yield loop
    loop.close()


def run(*args: str, **kwargs: Any) -> Result:
    """Runs a command."""

    return CliRunner().invoke(cli, args, **kwargs)


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The recipes that have been executed, and their arguments."""

    calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_recipe(_: Any, recipe: str, **kwargs: Any) -> None:
        calls.append((recipe, kwargs))

    monkeypatch.setattr("gort.gort.Gort.execute_recipe", execute_recipe)
    return calls


#: Default options of the ``cleanup`` recipe.
CLEANUP = {"turn_lamps_off": True, "home_telescopes": False, "reconnect_ags": True}


@pytest.mark.parametrize(
    "args,expected",
    [
        (
            ["startup"],
            ("startup", {"open_enclosure": True, "confirm_open": True, "focus": True}),
        ),
        (
            ["startup", "--no-open-enclosure", "--no-confirm-open", "--no-focus"],
            (
                "startup",
                {"open_enclosure": False, "confirm_open": False, "focus": False},
            ),
        ),
        (["shutdown"], ("shutdown", {"park_telescopes": True})),
        (["shutdown", "--no-park"], ("shutdown", {"park_telescopes": False})),
        (["cleanup"], ("cleanup", {"readout": False, **CLEANUP})),
        (["cleanup", "--readout"], ("cleanup", {"readout": True, **CLEANUP})),
        (["recipe", "quick_cals"], ("quick_cals", {})),
    ],
)
def test_recipes(
    calls: list[tuple[str, dict[str, Any]]],
    args: list[str],
    expected: tuple[str, dict[str, Any]],
) -> None:
    assert run(*args).exit_code == 0
    assert calls == [expected]


def test_dome(lvm: SimulatedLVM, sent: SentCommands) -> None:
    """``close`` forces the dome to close. If needed, parks the telescopes."""

    lvm.mounts["sci"].update(altitude_degs=50.0)
    assert run("open").exit_code == 0
    assert "OPEN" in lvm.dome
    sent.clear()

    assert run("close").exit_code == 0
    assert "CLOSED" in lvm.dome
    assert sent.matching("dome open", "dome close") == ["lvmecp dome close --force"]
    assert len(sent.matching("goto")) == 1


def test_focus(sent: SentCommands) -> None:
    assert run("focus").exit_code == 0
    assert len(sent.matching("guider focus")) == 4


def test_observe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def observe(_: Any, **kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr("gort.gort.Gort.observe", observe)
    assert run("observe").exit_code == 0
    assert calls == [{"show_progress": True}]


def test_overwatcher_running(lvm: SimulatedLVM, sent: SentCommands) -> None:
    """The commands are not allowed if the Overwatcher is running."""

    lvm.overwatcher_status = {"enabled": True}
    result = run("open")
    assert result.exit_code == 1
    assert "overwatcher is running" in str(result.exception)
    assert "CLOSED" in lvm.dome

    assert run("--override-overwatcher", "open").exit_code == 0
    assert os.environ["GORT_OVERRIDE_OVERWATCHER"] == "1"
    assert "OPEN" in lvm.dome


@pytest.mark.parametrize("telescopes", [[], ["sci", "skye"]])
def test_pointing_model(monkeypatch: pytest.MonkeyPatch, telescopes: list[str]) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def pointing_model(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("gort.pointing.pointing_model", pointing_model)
    result = run("pointing-model", *telescopes, "-n", "5", "-a", "50", "60")
    assert result.exit_code == 0

    # By default the new points are added disabled, unlike in the function.
    defaults = {"home": False, "add_points": True, "disable_on_addition": True}
    expected = tuple(telescopes) or ("sci", "spec", "skye", "skyw")
    assert calls == [
        (
            (None, 5, (50, 60), (0, 355)),
            {"telescopes": expected, "calculate_offset": True, **defaults},
        )
    ]


class TestOverwatcher:
    @pytest.fixture()
    def started(self, monkeypatch: pytest.MonkeyPatch) -> list[OverwatcherActor]:
        """The actors that have been started."""

        started: list[OverwatcherActor] = []

        async def start(actor: OverwatcherActor) -> None:
            started.append(actor)

        monkeypatch.setattr(OverwatcherActor, "start", start)
        return started

    def start(self, loop: SimulatedLoop, **kwargs: Any) -> None:
        """Runs the function that the daemon executes for 20 seconds."""

        # Do not use the daemon, which creates a file with the PID in /var/tmp.
        command: Any = cli.commands["overwatcher"]
        coro = command.group_cb.__wrapped__(**kwargs)
        with pytest.raises(TimeoutError):
            loop.run_until_complete(asyncio.wait_for(coro, 20))

    def test_start(self, loop: SimulatedLoop, started: list[OverwatcherActor]) -> None:
        self.start(loop)
        assert [actor.name for actor in started] == ["lvm.overwatcher"]

    def test_options(
        self,
        loop: SimulatedLoop,
        started: list[OverwatcherActor],
        tmp_path: Any,
        config: Any,
    ) -> None:
        file = tmp_path / "config.yml"
        file.write_text("overwatcher:\n  actor:\n    name: test.overwatcher\n")
        self.start(loop, config=str(file), dry_run=True, verbosity="WARNING")
        assert started[0].name == "test.overwatcher"
        assert started[0].overwatcher.state.dry_run

    @pytest.mark.parametrize(
        "verbosity",
        [
            *["DEBUG", "INFO", "WARNING"],
            pytest.param("ERROR", marks=bug("gort does not accept this level")),
            pytest.param("CRITICAL", marks=bug("gort does not accept this level")),
        ],
    )
    def test_verbosity(
        self, loop: SimulatedLoop, started: list[OverwatcherActor], verbosity: str
    ) -> None:
        self.start(loop, verbosity=verbosity)
        assert len(started) == 1
