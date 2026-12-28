#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_recipes.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import pathlib

from typing import TYPE_CHECKING, Any

import polars
import pytest

from gort import Gort
from gort.enums import Event
from gort.exceptions import GortError
from gort.recipes import calibrations, recipes
from gort.recipes.base import BaseRecipe
from gort.recipes.calibrations import (
    get_next_km_angle,
    get_pa_position,
    set_km_angle_done,
    set_pa_position,
)

from .services import SimulatedEvents, SimulatedRedis
from .simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from .conftest import LogRecorder


#: Hours since the evening twilight at which the sun sets, and rises.
SUNSET = -1.2
SUNRISE = 9.2

ALL_ARCS = {"HgNe", "Neon", "Argon", "Xenon"}


@pytest.fixture()
def gort(gort_client: Gort, lvm: SimulatedLVM) -> Gort:
    """A :obj:`.Gort` instance with the telescopes homed."""

    lvm.write_files = False
    for telescope in gort_client.telescopes.values():
        telescope.is_homed = True
    return gort_client


@pytest.fixture()
def lamps(gort: Gort, lvm: SimulatedLVM, sent: SentCommands) -> list[set[str]]:
    """The lamps that are on when each one of the exposures starts."""

    lamps: list[set[str]] = []

    def expose() -> None:
        lamps.append({lamp for lamp, on in lvm.outlets["calib"].items() if on})

    sent.on("lvmscp.sp1 expose", expose)
    return lamps


def exposures(lvm: SimulatedLVM) -> list[tuple[str, float]]:
    """Returns the type and exposure time of the exposures taken."""

    return [
        (exposure["flavour"], exposure.get("exposure_time", 0))
        for exposure in lvm.exposures
        if exposure["spec"] == "sp1"
    ]


class TestBase:
    def test_registered(self) -> None:
        assert set(recipes) == {
            *["startup", "shutdown", "cleanup", "pre-observing", "post-observing"],
            *["reboot-ags", "test_recipe", "quick_cals", "bias_sequence"],
            *["twilight_flats", "long_term_calibrations"],
        }

    def test_invalid(self) -> None:
        with pytest.raises(ValueError, match="name attribute not defined"):
            type(BaseRecipe)("NoName", (BaseRecipe,), {})
        with pytest.raises(ValueError, match="recipe method not defined"):
            type(BaseRecipe)("NoRecipe", (BaseRecipe,), {"name": "no-recipe"})
        assert "no-recipe" not in recipes

    async def test_events(self, gort: Gort, events: SimulatedEvents) -> None:
        await gort.execute_recipe("test_recipe", fail=False)
        with pytest.raises(ValueError, match="Test recipe failed"):
            await gort.execute_recipe("test_recipe", fail=True)
        with pytest.raises(ValueError, match="Cannot find recipe 'nope'"):
            await gort.execute_recipe("nope")

        names = ["RECIPE_START", "RECIPE_END", "RECIPE_START", "RECIPE_FAILED"]
        assert events.names == names
        assert events.payloads(Event.RECIPE_FAILED) == [
            {
                "recipe_name": "test_recipe",
                "args": [],
                "kwargs": {"fail": True},
                "error": "Test recipe failed.",
            }
        ]


class TestStartup:
    async def test_startup(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.lights = {"TELESCOPE_BRIGHT", "SPECTROGRAPH_ROOM"}
        lvm.outlets["calib"]["Neon"] = True
        await gort.startup(confirm_open=False)

        assert "OPEN" in lvm.dome
        assert lvm.lights == set()
        assert not any(lvm.outlets["calib"].values())
        assert all(motor["homed"] == 1 for motor in lvm.motors.values())

        steps = ["findHome", "agcam reconnect", 'expose -f "dark"', "dome open"]
        order = [cmd for cmd in sent.matching(*steps, "sci.guider focus")]
        assert ["findHome" in cmd for cmd in order[:4]] == [True] * 4
        assert order[-2:] == ["lvmecp dome open", order[-1]]
        assert "guider focus" in order[-1]

    async def test_do_not_open(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """It does not focus either."""

        await gort.startup(open_enclosure=False)
        assert "CLOSED" in lvm.dome
        assert sent.matching("guider focus") == []

    @pytest.mark.parametrize("confirm", [True, False])
    async def test_confirm(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        monkeypatch: pytest.MonkeyPatch,
        confirm: bool,
        logs: LogRecorder,
    ) -> None:
        monkeypatch.setattr("rich.prompt.Confirm.ask", lambda *_, **__: confirm)
        await gort.startup(focus=False)
        assert ("OPEN" in lvm.dome) is confirm
        assert "Do not open the dome if you have not checked" in logs

    async def test_fails(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """Any error stops the startup, before opening the dome."""

        sent.fail("lvm.skye.agcam reconnect")
        with pytest.raises(GortError):
            await gort.startup(confirm_open=False)
        assert "CLOSED" in lvm.dome


class TestShutdown:
    @pytest.fixture(autouse=True)
    def dome_open(self, lvm: SimulatedLVM) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}

    async def test_shutdown(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, logs: LogRecorder
    ) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0, is_enabled=True)
        lvm.outlets["calib"]["Neon"] = True
        await gort.shutdown()

        assert "CLOSED" in lvm.dome
        assert not any(lvm.outlets["calib"].values())
        assert not any(mount["is_enabled"] for mount in lvm.mounts.values())
        assert "The shutdown recipe has completed." in logs
        # The telescope is parked before closing.
        order = sent.matching("sci.pwi goto", "dome close")
        assert "goto" in order[0]
        assert order[1] == "lvmecp dome close"

    async def test_options(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, logs: LogRecorder
    ) -> None:
        lvm.overwatcher_status = {"enabled": True}
        await gort.shutdown(
            park_telescopes=False,
            additional_close=True,
            disable_overwatcher=True,
            show_message=False,
        )
        assert sent.matching("dome close") == [
            "lvmecp dome close",
            "lvmecp dome close --force",
        ]
        assert "lvm.overwatcher disable --now" in sent
        assert sent.matching("goto") == []
        assert "The shutdown recipe has completed." not in logs

    async def test_do_not_park(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """``park_telescopes=False`` only affects the end of the recipe.

        The dome is closed with the default options, which park the telescopes.

        """

        lvm.mounts["sci"].update(altitude_degs=50.0)
        await gort.shutdown(park_telescopes=False)
        assert len(sent.matching("goto")) == 1

    async def test_errors(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, logs: LogRecorder
    ) -> None:
        """If a step fails it runs the others and fails at the end."""

        sent.fail("lvmnps.calib all-off")
        sent.fail("lvm.sci.guider stop")
        with pytest.raises(RuntimeError, match="There were errors"):
            await gort.shutdown()
        assert "CLOSED" in lvm.dome
        assert len(logs.matching("ERROR Error during shutdown")) == 2

    async def test_dome_fails(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """If the dome does not close it tries again, and then parks the telescopes."""

        sent.fail("lvmecp dome close")
        with pytest.raises(RuntimeError, match="There were errors"):
            await gort.shutdown()
        assert "OPEN" in lvm.dome
        assert len(sent.matching("dome close")) == 2
        assert len(sent.matching("goto")) == 4

    @pytest.mark.parametrize("park_telescopes", [True, False])
    async def test_park_fails(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
        park_telescopes: bool,
    ) -> None:
        """If the telescopes cannot be parked, it closes the dome anyway."""

        lvm.mounts["sci"].update(altitude_degs=50.0)
        sent.fail("lvm.sci.pwi goto")

        shutdown = gort.shutdown(park_telescopes=park_telescopes, additional_close=True)
        if park_telescopes:
            with pytest.raises(RuntimeError, match="There were errors"):
                await shutdown
        else:
            await shutdown

        assert "CLOSED" in lvm.dome
        assert "ERROR Failed to close the dome" in logs
        # The additional close is not skipped.
        assert sent.matching("dome close") == [
            "lvmecp dome close",
            "lvmecp dome close --force",
        ]

    async def test_park_times_out(self, gort: Gort, lvm: SimulatedLVM) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0)
        lvm.slew_time = 1000
        await gort.shutdown(park_telescopes=False)
        assert "CLOSED" in lvm.dome

    async def test_dome_recovers(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """If the second attempt to close works, the recipe does not fail."""

        sent.fail("lvmecp dome close", times=1)
        await gort.shutdown()
        assert "CLOSED" in lvm.dome
        assert len(sent.matching("dome close")) == 2

    async def test_local(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """The dome is never moved in local mode."""

        lvm.safety.add("LOCAL")
        with pytest.raises(RuntimeError, match="There were errors"):
            await gort.shutdown()
        assert sent.matching("dome close") == []


class TestCleanup:
    async def test_idle(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.lights = {"TELESCOPE_RED"}
        lvm.outlets["calib"]["Neon"] = True
        await gort.cleanup()
        assert len(sent.matching("guider stop")) == 4
        assert len(sent.matching("agcam reconnect")) == 4
        assert lvm.lights == set()
        assert not lvm.outlets["calib"]["Neon"]
        assert sent.matching("findHome") == []

    async def test_options(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """Even with ``turn_lamps_off=False`` it turns off the lights in the dome."""

        lvm.lights = {"TELESCOPE_RED"}
        lvm.outlets["calib"]["Neon"] = True
        await gort.cleanup(turn_lamps_off=False, home_telescopes=True)
        assert lvm.outlets["calib"]["Neon"]
        assert lvm.lights == set()
        assert len(sent.matching("findHome")) == 4

    async def test_exposing(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.spec_status["sp1"] = {"EXPOSING"}
        await gort.cleanup()
        assert sent.matching("abort") == ["lvmscp.sp1 abort"]
        assert await gort.specs.are_idle()

    async def test_reading(self, gort: Gort, sent: SentCommands, clock: Clock) -> None:
        """Waits until the exposure has been read, plus 10 seconds."""

        exposure = await gort.specs.expose(1, async_readout=True)
        t0 = clock.elapsed
        await gort.cleanup()
        assert sent.matching("abort") == []
        assert clock.elapsed - t0 > 60
        assert exposure.done()  # ty: ignore[missing-union-attribute]

    @pytest.mark.parametrize("readout", [True, False])
    async def test_pending(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, readout: bool
    ) -> None:
        lvm.spec_status["sp1"] = {"IDLE", "READOUT_PENDING"}
        lvm.exposures.append({"spec": "sp1"})
        sent.reply("lvmscp.sp1 read")
        task = asyncio.create_task(gort.cleanup(readout=readout))
        await asyncio.sleep(10)
        lvm.spec_status["sp1"] = {"IDLE"}
        await task
        assert len(sent.matching("lvmscp.sp1 read")) == int(readout)
        assert len(sent.matching("lvmscp.sp1 abort")) == int(not readout)

    async def test_spec_fails(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, logs: LogRecorder
    ) -> None:
        lvm.spec_status["sp1"] = {"EXPOSING"}
        sent.fail("lvmscp.sp1 reset", times=1)
        await gort.cleanup()
        assert "WARNING Resetting the spectrographs." in logs

    async def test_cameras_down(
        self,
        gort: Gort,
        api: SimulatedAPI,
        pings: set[str],
        logs: LogRecorder,
        sent: SentCommands,
    ) -> None:
        """Power cycles the cameras. If they are still down it is not an error."""

        api.tasks("GET /macros/power_cycle_ag_cameras")
        pings.add("10.8.38.111")
        await gort.cleanup()
        assert "GET /macros/power_cycle_ag_cameras" in api.requests
        assert "ERROR Error checking AG cameras" in logs

    async def test_cameras_exposing(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """An exposure continues after stopping the guiders. It waits for it."""

        cameras = lvm.ag_cameras["sci"]
        cameras["east"] = "exposing"

        def finish_exposure() -> None:
            asyncio.get_running_loop().call_later(15, cameras.update, {"east": "idle"})

        states: list[str] = []
        sent.on("lvm.sci.guider stop", finish_exposure)
        sent.on("lvm.sci.agcam reconnect", lambda: states.append(cameras["east"]))

        await gort.cleanup()
        assert states == ["idle"]

    async def test_do_not_reconnect(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
    ) -> None:
        """The cameras are not used, and it does not wait for them."""

        lvm.ag_cameras["sci"]["east"] = "exposing"

        t0 = clock.elapsed
        await gort.cleanup(reconnect_ags=False)
        assert sent.matching("agcam") == []
        assert clock.elapsed - t0 < 5

    async def test_cameras_locked(
        self, gort: Gort, api: SimulatedAPI, sent: SentCommands
    ) -> None:
        """The actors are restarted and it reconnects again."""

        sent.reply("lvm.sci.agcam reconnect", {"error": "arv-device-error-quark"})
        sent.on(
            "lvm.sci.agcam get-command-model",
            lambda: sent.succeed("lvm.sci.agcam reconnect"),
        )
        await gort.cleanup()
        assert "GET /kubernetes/deployments/lvmagcam/restart" in api.requests

    async def test_reconnect_fails(self, gort: Gort, sent: SentCommands) -> None:
        sent.fail("lvm.sci.agcam reconnect")
        with pytest.raises(GortError):
            await gort.cleanup()


class TestPreObserving:
    @pytest.fixture(autouse=True)
    def night_log(self, api: SimulatedAPI) -> None:
        api.set("GET /logs/night-logs/create", True)
        api.tasks("GET /macros/power_cycle_ag_cameras")

    async def test_pre_observing(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        sent: SentCommands,
        api: SimulatedAPI,
        logs: LogRecorder,
    ) -> None:
        await gort.execute_recipe("pre-observing")
        assert "INFO All actors are pinging." in logs
        # They are homed twice, since park() marks them as not homed.
        assert len(sent.matching("findHome")) == 8
        assert exposures(lvm) == [("bias", 0)]
        assert len(sent.matching('expose -f "dark"')) == 4
        assert api.requests[-1] == "GET /logs/night-logs/create"
        # The dome is not opened and the axes remain enabled.
        assert "CLOSED" in lvm.dome
        assert all(mount["is_enabled"] for mount in lvm.mounts.values())

    async def test_actors_down(
        self, gort: Gort, api: SimulatedAPI, logs: LogRecorder
    ) -> None:
        api.actors["lvmecp"] = False
        api.set("GET /actors/actor-to-deployment", {"lvmecp": "lvmecp"})
        api.set("GET /actors/deployment-to-actors", {"lvmecp": ["lvmecp"]})
        await gort.execute_recipe("pre-observing")
        assert "WARNING Failed to ping actors: ['lvmecp']." in logs
        assert "GET /kubernetes/deployments/lvmecp/restart" in api.requests

        requests = api.requests.count("GET /actors/ping")
        await gort.execute_recipe("pre-observing", check_actors=False)
        assert api.requests.count("GET /actors/ping") == requests

    async def test_cameras(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        logs: LogRecorder,
    ) -> None:
        lvm.ag_cameras["sci"].pop("west")
        await gort.execute_recipe("pre-observing")
        assert "ERROR Not all AG cameras were successfully reconnected." in logs
        assert "WARNING Consider power cycling the AG cameras." in logs

        lvm.ag_cameras["sci"]["west"] = "idle"
        await gort.execute_recipe("pre-observing", reboot_ags=True)
        assert "GET /macros/power_cycle_ag_cameras" in api.requests


class TestPostObserving:
    EMAIL = "GET /logs/night-logs/0/email"

    @pytest.fixture(autouse=True)
    def email(self, api: SimulatedAPI) -> None:
        api.set(self.EMAIL, True)

    async def test_closed(
        self, gort: Gort, sent: SentCommands, api: SimulatedAPI, logs: LogRecorder
    ) -> None:
        """If everything is closed and parked it does not do much."""

        await gort.execute_recipe("post-observing")
        assert sent.matching("goto", "dome close") == []
        assert api.params(self.EMAIL) == [{"only_if_not_sent": "true"}]
        assert "WARNING LVMCORE_DIR environment variable is not set." in logs

    async def test_open(
        self, gort: Gort, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}
        lvm.mounts["sci"]["is_tracking"] = True
        await gort.execute_recipe("post-observing")
        assert sent.matching("dome close") == ["lvmecp dome close --overcurrent"]
        assert not lvm.mounts["sci"]["is_enabled"]

    async def test_errors(
        self,
        gort: Gort,
        sent: SentCommands,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        logs: LogRecorder,
    ) -> None:
        """No error fails the recipe, not even if the dome does not close."""

        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}
        sent.fail("lvmecp dome close")
        api.fail(self.EMAIL)
        await gort.execute_recipe("post-observing", force_park=True)
        assert "OPEN" in lvm.dome
        assert len(logs.matching("ERROR Error running post-observing task")) == 1
        assert "ERROR Error sending night log email" in logs

    async def test_email_message(self, gort: Gort, logs: LogRecorder) -> None:
        await gort.execute_recipe("post-observing")
        assert "Night log had already been sent." not in logs
        assert "INFO Night log email has been sent" in logs

    @pytest.mark.parametrize("fail", [True, False])
    async def test_overwatcher(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
        fail: bool,
    ) -> None:
        lvm.overwatcher_status = {"enabled": True}
        if fail:
            sent.fail("lvm.overwatcher disable")
        await gort.execute_recipe("post-observing", send_email=False)
        assert "lvm.overwatcher disable" in sent
        assert ("Overwatcher has been disabled." in logs) is not fail
        assert ("Failed to disable the overwatcher." in logs) is fail

    async def test_lvmcore(
        self,
        gort: Gort,
        api: SimulatedAPI,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        logs: LogRecorder,
    ) -> None:
        monkeypatch.setenv("LVMCORE_DIR", str(tmp_path / "lvmcore"))
        await gort.execute_recipe("post-observing")
        assert f"LVMCORE_DIR {tmp_path / 'lvmcore'} does not exist." in logs

        (tmp_path / "lvmcore").mkdir()
        api.set("GET /logs/exposures/data/61055", {})
        await gort.execute_recipe("post-observing")
        file = tmp_path / "lvmcore/exposure_list/exposure_list_61055.parquet"
        assert len(polars.read_parquet(file)) == 0

        api.fail("GET /logs/exposures/data/61055")
        await gort.execute_recipe("post-observing")
        assert "WARNING Failed to write exposure list" in logs


class TestRebootAGs:
    async def test_reboot(
        self, gort: Gort, api: SimulatedAPI, logs: LogRecorder
    ) -> None:
        api.tasks("GET /macros/power_cycle_ag_cameras")
        await gort.execute_recipe("reboot-ags")
        assert "AG cameras have been power-cycled and are connected." in logs

    async def test_not_idle(
        self, gort: Gort, lvm: SimulatedLVM, logs: LogRecorder, api: SimulatedAPI
    ) -> None:
        """The recipe does not fail."""

        lvm.ag_cameras["sci"]["east"] = "exposing"
        await gort.execute_recipe("reboot-ags")
        assert "ERROR Some cameras are not idle." in logs
        assert api.requests == []

    async def test_fails(
        self, gort: Gort, api: SimulatedAPI, logs: LogRecorder
    ) -> None:
        api.fail("GET /macros/power_cycle_ag_cameras")
        await gort.execute_recipe("reboot-ags")
        assert "ERROR Error power-cycling AG cameras" in logs


class TestPositionAngle:
    KEY = "gort:calibrations:pa"

    def test_pa(self, redis_db: SimulatedRedis) -> None:
        """It increases once per SJD. Never wraps."""

        assert get_pa_position() == 0
        set_pa_position(350)
        assert redis_db.data[self.KEY] == [61055, 350]
        assert get_pa_position() == 350

        redis_db.data[self.KEY] = [61054, 350]
        assert get_pa_position() == 380
        assert get_pa_position(offset=10) == 360

    def test_redis_down(self, redis_db: SimulatedRedis) -> None:
        redis_db.down = True
        with pytest.warns(UserWarning, match="Defaulting to PA=0"):
            assert get_pa_position() == 0
        with pytest.warns(UserWarning, match="Failed setting"):
            set_pa_position(10)


class TestKMirrorAngles:
    KEY = "gort:calibrations:km_angles"

    def test_next(self, redis_db: SimulatedRedis) -> None:
        angles = [-98.8, 126.2]
        assert get_next_km_angle(angles) == -98.8
        set_km_angle_done(-98.8)
        set_km_angle_done(-98.8)
        assert redis_db.data[self.KEY] == [-98.8]
        assert get_next_km_angle(angles) == 126.2
        set_km_angle_done(126.2)
        assert get_next_km_angle(angles) is None

    def test_redis_down(self, redis_db: SimulatedRedis) -> None:
        redis_db.down = True
        with pytest.warns(UserWarning, match="Ignoring the k-mirror angles"):
            assert get_next_km_angle([10]) is None
        with pytest.warns(UserWarning, match="Failed setting"):
            set_km_angle_done(10)


class TestQuickCals:
    async def test_sequence(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        lamps: list[set[str]],
        sent: SentCommands,
    ) -> None:
        await gort.execute_recipe("quick_cals")
        assert exposures(lvm) == [
            *[("arc", 10), ("arc", 50), ("flat", 20), ("flat", 150)]
        ]
        assert lamps == [ALL_ARCS, ALL_ARCS, {"Quartz"}, {"LDLS"}]
        assert not any(lvm.outlets["calib"].values())

        assert "lvm.sci.pwi gotoAltAzJ2000 70.804 130.183" in sent
        header = lvm.exposures[0]["header"]
        assert header["CALIBFIB"].startswith("P1-")
        assert header["POSCIPA"] is None
        assert "POSPECRA" not in header

    @pytest.mark.parametrize("pa", [30, "auto"])
    async def test_pa(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        redis_db: SimulatedRedis,
        sent: SentCommands,
        pa: float | str,
    ) -> None:
        """With ``auto`` uses the value in Redis but, unlike the flats, does not save."""

        redis_db.data["gort:calibrations:pa"] = [61054, 0]
        await gort.execute_recipe("quick_cals", pa=pa)
        assert lvm.exposures[0]["header"]["POSKYEPA"] == 30
        assert len(sent.matching("slewStart")) == 3
        assert "-30" in sent.matching("slewStart")[0]
        assert redis_db.data["gort:calibrations:pa"] == [61054, 0]

    async def test_lamps_on_error(
        self, gort: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """If an exposure fails the lamps are left on."""

        sent.fail("lvmscp.sp1 expose")
        with pytest.raises(GortError):
            await gort.execute_recipe("quick_cals")
        assert {lamp for lamp, on in lvm.outlets["calib"].items() if on} == ALL_ARCS

    @pytest.mark.parametrize("recipe", ["quick_cals", "bias_sequence"])
    async def test_not_idle(self, gort: Gort, lvm: SimulatedLVM, recipe: str) -> None:
        lvm.spec_status["sp1"] = {"READING"}
        with pytest.raises(RuntimeError, match="not idle"):
            await gort.execute_recipe(recipe)


async def test_bias_sequence(gort: Gort, lvm: SimulatedLVM, sent: SentCommands) -> None:
    await gort.execute_recipe("bias_sequence", count=3)
    assert exposures(lvm) == [("bias", 0)] * 3
    assert "lvm.sci.pwi gotoAltAzJ2000 -16.4 272" in sent


async def test_long_term(
    gort: Gort, lvm: SimulatedLVM, lamps: list[set[str]], sent: SentCommands
) -> None:
    await gort.execute_recipe("long_term_calibrations")
    assert exposures(lvm) == [
        *[("flat", 20)] * 12,
        *[("flat", 150)] * 12,
        *[("arc", 10), ("arc", 50)] * 12,
        *[("bias", 0)] * 7,
    ]
    assert lamps[:12] == [{"Quartz"}] * 12
    assert lamps[12:24] == [{"LDLS"}] * 12
    assert lamps[24:48] == [ALL_ARCS] * 24
    assert lamps[48:] == [set()] * 7

    fibres = [exp["header"].get("CALIBFIB") for exp in lvm.exposures[::3]]
    assert fibres[:12] == [f"P1-{ii}" for ii in range(1, 13)]
    # At the end they are parked with the axes enabled.
    assert sent.matching("setEnabled 0") == []


class TestTwilightFlats:
    @pytest.fixture(autouse=True)
    def dome_open(self, lvm: SimulatedLVM) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}

    @pytest.fixture()
    def fibres(self, lvm: SimulatedLVM) -> Any:
        """Returns the fibres that have been observed."""

        def _fibres() -> list[str]:
            return [exp["header"]["CALIBFIB"] for exp in lvm.exposures[::3]]

        return _fibres

    async def test_sunset(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        sent: SentCommands,
        fibres: Any,
    ) -> None:
        """Starts after the sunset and finishes when the 12 fibres are observed."""

        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe("twilight_flats", start_fibre=11)

        assert "lvm.sci.pwi gotoAltAzJ2000 40.0 270.0" in sent
        assert fibres()[:3] == ["P1-11", "P1-12", "P1-1"]
        assert len(fibres()) == len(set(fibres())) == 12

        exp_times = [exp_time for _, exp_time in exposures(lvm)]
        assert exp_times == sorted(exp_times)
        assert exp_times[0] == 1
        assert exp_times[-1] == 300
        assert {flavour for flavour, _ in exposures(lvm)} == {"flat"}

    async def test_extra(
        self, gort: Gort, lvm: SimulatedLVM, api: SimulatedAPI, fibres: Any
    ) -> None:
        """If there is time, repeats fibres while the exposures are under 100 s."""

        lvm.readout_time = 5
        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe("twilight_flats", start_fibre=1)
        assert len(fibres()) > 12
        assert fibres()[12] == "P1-1"
        assert max(exp_time for _, exp_time in exposures(lvm)) <= 100

    async def test_sunrise(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        sent: SentCommands,
        fibres: Any,
    ) -> None:
        """Starts 15 minutes before the sunrise. Finishes if it takes 12 in time."""

        lvm.readout_time = 5
        api.set_night(SUNRISE - 0.5)
        await gort.execute_recipe("twilight_flats", start_fibre=1, secondary=True)
        assert "lvm.sci.pwi gotoAltAzJ2000 40.0 90.0" in sent
        assert fibres() == [f"P2-{ii}" for ii in range(1, 13)]
        exp_times = [exp_time for _, exp_time in exposures(lvm)]
        assert exp_times == sorted(exp_times, reverse=True)

    async def test_sunrise_ends(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        fibres: Any,
        logs: LogRecorder,
    ) -> None:
        """With the usual readout time there is only time for about 8 fibres."""

        api.set_night(SUNRISE - 0.5)
        async with asyncio.timeout(2 * 3600):
            await gort.execute_recipe("twilight_flats")

        assert 0 < len(fibres()) < 12
        assert exposures(lvm)[-1][1] >= 1
        assert f"Took flats for {len(fibres())}/12 fibres." in logs

    async def test_sunrise_too_late(
        self, gort: Gort, lvm: SimulatedLVM, api: SimulatedAPI
    ) -> None:
        api.set_night(SUNRISE + 0.5)
        with pytest.raises(RuntimeError, match="Too late"):
            async with asyncio.timeout(3600):
                await gort.execute_recipe("twilight_flats")
        assert lvm.exposures == []

    async def test_do_not_wait(self, gort: Gort, api: SimulatedAPI) -> None:
        api.set_night(SUNSET - 0.5)
        with pytest.raises(RuntimeError, match="Too early"):
            await gort.execute_recipe("twilight_flats", wait=False)

    async def test_late_sunset(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        config: Any,
    ) -> None:
        """The exposure time is limited to 300 seconds."""

        api.set_night(SUNSET + 0.7)
        await gort.execute_recipe("twilight_flats")
        assert exposures(lvm) == [("flat", 300)] * 12

        gort.config["recipes"]["twilight_flats"]["clip_to_max_exposure_time"] = False
        with pytest.raises(GortError, match="exposure time is now too long"):
            await gort.execute_recipe("twilight_flats")

    async def test_pa(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        redis_db: SimulatedRedis,
    ) -> None:
        """Saves the position angle at the end."""

        redis_db.data["gort:calibrations:pa"] = [61054, 30]
        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe("twilight_flats", pa="auto")
        assert lvm.exposures[0]["header"]["POSCIPA"] == 60
        assert lvm.exposures[0]["header"]["POSPECPA"] is None
        assert redis_db.data["gort:calibrations:pa"] == [61055, 60]

    async def test_km_angles(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        redis_db: SimulatedRedis,
        sent: SentCommands,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Uses the next k-mirror angle, without changing the position angle."""

        def km_angle_to_pa(km_angle: float, *_: Any, home_offset: float) -> float:
            assert km_angle == -128.8
            return home_offset

        monkeypatch.setattr(calibrations, "km_angle_to_pa", km_angle_to_pa)

        redis_db.data["gort:calibrations:pa"] = [61054, 780]
        redis_db.data["gort:calibrations:km_angles"] = [126.2]
        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe(
            "twilight_flats", pa="auto", km_angles=[126.2, -128.8]
        )

        for telescope in ["sci", "skye", "skyw"]:
            assert lvm.motors[f"lvm.{telescope}.km"]["Position"] == -128.8
        assert sent.matching("slewStart") == []
        header = lvm.exposures[0]["header"]
        assert header["POSCIPA"] == 134.58
        assert header["POSKYEPA"] == 134.3838
        assert header["POSPECPA"] is None
        assert redis_db.data["gort:calibrations:km_angles"] == [126.2, -128.8]
        assert redis_db.data["gort:calibrations:pa"] == [61054, 780]

    async def test_km_angles_pa_error(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        redis_db: SimulatedRedis,
        logs: LogRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The flats are taken even if the position angle cannot be calculated."""

        def km_angle_to_pa(*_: Any, **__: Any) -> float:
            raise ValueError("It failed.")

        monkeypatch.setattr(calibrations, "km_angle_to_pa", km_angle_to_pa)

        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe("twilight_flats", km_angles=[-98.8])
        assert lvm.exposures[0]["header"]["POSCIPA"] is None
        assert redis_db.data["gort:calibrations:km_angles"] == [-98.8]
        assert "Cannot calculate the position angle of sci: it failed." in logs

    async def test_km_angles_done(
        self,
        gort: Gort,
        lvm: SimulatedLVM,
        api: SimulatedAPI,
        redis_db: SimulatedRedis,
    ) -> None:
        """After all the angles have been observed goes back to using the PA."""

        redis_db.data["gort:calibrations:pa"] = [61054, 780]
        redis_db.data["gort:calibrations:km_angles"] = [126.2]
        api.set_night(SUNSET - 0.5)
        await gort.execute_recipe("twilight_flats", pa="auto", km_angles=[126.2])
        assert lvm.exposures[0]["header"]["POSCIPA"] == 810
        assert redis_db.data["gort:calibrations:pa"] == [61055, 810]

    async def test_km_angles_incomplete(
        self,
        gort: Gort,
        api: SimulatedAPI,
        redis_db: SimulatedRedis,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        """If a fibre could not be observed the angle is repeated the next time."""

        api.set_night(SUNSET - 0.5)
        for spec in ["sp1", "sp2", "sp3"]:
            sent.fail(f"lvmscp.{spec} expose", times=2)
        await gort.execute_recipe("twilight_flats", km_angles=[-98.8])
        assert "gort:calibrations:km_angles" not in redis_db.data
        assert "Only 11/12 fibres were observed." in logs

    async def test_dome_closed(self, gort: Gort, lvm: SimulatedLVM) -> None:
        lvm.dome = {"CLOSED"}
        with pytest.raises(RuntimeError, match="Dome must be open"):
            await gort.execute_recipe("twilight_flats")

    async def test_not_idle(self, gort: Gort, sent: SentCommands) -> None:
        sent.reply("lvmscp.sp1 status", {"status": {"status_names": ["ERROR", "IDLE"]}})
        with pytest.raises(RuntimeError, match="not idle"):
            await gort.execute_recipe("twilight_flats")

    async def test_failed_exposure(
        self,
        gort: Gort,
        api: SimulatedAPI,
        sent: SentCommands,
        events: SimulatedEvents,
    ) -> None:
        """An error in an exposure is reported but the recipe continues."""

        api.set_night(SUNSET - 0.5)
        for spec in ["sp1", "sp2", "sp3"]:
            sent.fail(f"lvmscp.{spec} expose", times=1)
        await gort.execute_recipe("twilight_flats", start_fibre=1)
        (payload,) = events.payloads(Event.ERROR)
        assert payload["error_code"] == 900 and payload["ignore"]

    async def test_repeats_failed(
        self, gort: Gort, api: SimulatedAPI, sent: SentCommands, fibres: Any
    ) -> None:
        api.set_night(SUNSET - 0.5)
        for spec in ["sp1", "sp2", "sp3"]:
            sent.fail(f"lvmscp.{spec} expose", times=1)
        await gort.execute_recipe("twilight_flats", start_fibre=1)
        assert fibres() == [f"P1-{ii}" for ii in range(1, 13)]

    async def test_skips_failed(
        self,
        gort: Gort,
        api: SimulatedAPI,
        sent: SentCommands,
        fibres: Any,
        logs: LogRecorder,
        events: SimulatedEvents,
    ) -> None:
        """A fibre is only repeated once. The reset can also fail."""

        api.set_night(SUNSET - 0.5)
        for spec in ["sp1", "sp2", "sp3"]:
            sent.fail(f"lvmscp.{spec} expose", times=2)

        specs_reset = gort.specs.reset
        n_resets = 0

        async def reset(*args: Any, **kwargs: Any) -> None:
            nonlocal n_resets
            n_resets += 1
            if len(events.payloads(Event.ERROR)) == 1 and n_resets == failing:
                raise ValueError("It failed.")
            await specs_reset(*args, **kwargs)

        # Cleanup, first exposure, and then the reset after the error.
        failing = 3
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(gort.specs, "reset", reset)
            await gort.execute_recipe("twilight_flats", start_fibre=1)

        assert fibres() == [f"P1-{ii}" for ii in range(2, 13)]
        assert len(events.payloads(Event.ERROR)) == 2
        assert "Error resetting the spectrographs: it failed." in logs
        assert "Skipping this fibre" in logs
