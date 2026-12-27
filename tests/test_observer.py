#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_observer.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.enums import Event, GuiderStatus, ObserverStageStatus
from gort.exceptions import ErrorCode, GortError, GortObserverError
from gort.exposure import Exposure
from gort.observer import GortObserver, Standards
from gort.tile import Tile

from .services import SimulatedDatabase, SimulatedEvents
from .simulation import (
    TELESCOPES,
    Clock,
    SentCommands,
    SimulatedAPI,
    SimulatedLVM,
)


if TYPE_CHECKING:
    from .conftest import LogRecorder


DONE = ObserverStageStatus.DONE
FAILED = ObserverStageStatus.FAILED
WAITING = ObserverStageStatus.WAITING


@pytest.fixture()
def observer(gort_client: Gort, lvm: SimulatedLVM) -> GortObserver:
    """The observer, with the telescopes homed."""

    lvm.write_files = False
    for telescope in gort_client.telescopes.values():
        telescope.is_homed = True
    return gort_client.observer


@pytest.fixture()
def tile(api: SimulatedAPI) -> Tile:
    """A tile with three standards, two dither positions, and PA=10."""

    api.calibrators = api.get_calibrators(3)
    api.tiles = [api.tile(1234, [0, 1])]
    return Tile.from_scheduler()


class TestObserveTile:
    async def test_observe(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        sent: SentCommands,
        events: SimulatedEvents,
        database: SimulatedDatabase,
        api: SimulatedAPI,
    ) -> None:
        success, exposures = await observer.observe_tile(tile, run_cleanup=False)

        assert success
        assert [exp.exp_no for exp in exposures] == [100]
        assert exposures[0].done()
        assert exposures[0].object == "tile_id=1234"
        assert set(observer.stages.values()) == {DONE}
        assert not observer.is_running()

        # Everything stops at the end.
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}
        assert observer.guide_task is not None and observer.guide_task.done()

        assert events.names[:7] == [
            "OBSERVER_NEW_TILE",
            "OBSERVER_STAGE_RUNNING",
            "OBSERVER_STAGE_DONE",
            "OBSERVER_STAGE_RUNNING",
            "OBSERVER_STAGE_DONE",
            "OBSERVER_STAGE_RUNNING",
            "OBSERVER_ACQUISITION_START",
        ]
        payload = {"tile_id": 1234, "dither_position": 0, "stage": "slew"}
        assert events.payloads(Event.OBSERVER_STAGE_RUNNING)[0] == payload
        payload = {"tile_id": 1234, "dither_position": 0}
        payload |= {"reobserved": False, "ancillary": False}
        assert events.payloads(Event.OBSERVER_NEW_TILE) == [payload]

        assert len(api.payloads("PUT /register_observation")) == 1

        overheads = [row["stage"] for row in database.rows("gortdb.overhead")]
        assert overheads == [
            "slew:stop-guiders",
            "slew:slew",
            "acquisition:stop-guiders",
            "acquisition:start-guide-loop",
            "acquisition:acquire",
            "expose:pre-exposure-1",
            "exposure:register-exposure-1",
            "standards:standard-2-slew",
            "standards:standard-2-acquire",
            "standards:standard-3-slew",
            "standards:standard-3-acquire",
            "expose:integration-1",
            "expose:stop-guiders-1",
            "finish-observation",
        ]

    async def test_commands(
        self, observer: GortObserver, tile: Tile, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """The order of the main commands sent to the science telescope."""

        await observer.observe_tile(tile, run_cleanup=False, exposure_time=100)

        words = ["adjust-focus", "stop", "goto", "slewStart", "guide ", "expose"]
        commands = [
            " ".join(cmd.split()[:2])
            for cmd in sent.matching(*words)
            if cmd.startswith(("lvm.sci", "lvmscp.sp1"))
        ]
        assert commands[:2] == ["lvm.sci.guider adjust-focus", "lvm.sci.guider stop"]
        assert set(commands[2:4]) == {
            "lvm.sci.km slewStart",
            "lvm.sci.pwi gotoRaDecJ2000",
        }
        assert commands[4:] == [
            "lvm.sci.guider guide",
            "lvmscp.sp1 expose",
            "lvm.sci.guider stop",
        ]

        # The K-mirror and the guider use -PA. The former stops 1.5 degrees before.
        slew = next(cmd for cmd in sent.matching("slewStart") if "sci" in cmd)
        assert "-11.5" in slew
        assert lvm.guiding["sci"]["pa"] == -10
        assert lvm.guiding["sci"]["guide_tolerance"] == 2
        assert lvm.guiding["skye"]["guide_tolerance"] == 3

    async def test_scheduler(self, observer: GortObserver, api: SimulatedAPI) -> None:
        api.calibrators = api.get_calibrators(1)
        await observer.observe_tile(run_cleanup=False, exposure_time=10)
        assert observer.tile.tile_id == 1234
        assert repr(observer) == "<GortObserver (tile_id=1234)>"

    @pytest.mark.parametrize("use_scheduler", [True, False])
    async def test_coordinates(
        self, observer: GortObserver, use_scheduler: bool
    ) -> None:
        success, _ = await observer.observe_tile(
            ra=95,
            dec=-30,
            use_scheduler=use_scheduler,
            run_cleanup=False,
            exposure_time=10,
        )
        assert success
        assert observer.tile.tile_id is None

    async def test_invalid(self, observer: GortObserver) -> None:
        with pytest.raises(GortError, match="not enough information"):
            await observer.observe_tile(use_scheduler=False)
        with pytest.raises(GortError, match="not enough information"):
            await observer.observe_tile(ra=1)
        with pytest.raises(GortObserverError, match="no tile has been set"):
            _ = observer.tile

    async def test_cleanup(
        self, observer: GortObserver, tile: Tile, events: SimulatedEvents
    ) -> None:
        await observer.observe_tile(tile, exposure_time=10)
        payload = events.payloads(Event.RECIPE_START)[0]
        assert payload["recipe_name"] == "cleanup"
        assert payload["kwargs"]["turn_lamps_off"] is False

    async def test_no_focus(
        self, observer: GortObserver, tile: Tile, sent: SentCommands
    ) -> None:
        await observer.observe_tile(
            tile, exposure_time=10, run_cleanup=False, adjust_focus=False
        )
        assert sent.matching("adjust-focus") == []

    @pytest.mark.parametrize("pa,wrapped", [(20, 20), (45, 345), (90, 30)])
    async def test_wrap_pa(
        self, observer: GortObserver, tile: Tile, pa: float, wrapped: float
    ) -> None:
        """The PA is changed to an equivalent one between -30 and 30."""

        tile.sci_coords.pa = pa
        await observer.observe_tile(tile, exposure_time=10, run_cleanup=False)
        assert tile.sci_coords.pa % 360 == wrapped

    async def test_count(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI
    ) -> None:
        _, exposures = await observer.observe_tile(
            tile, n_exposures=2, exposure_time=100, run_cleanup=False
        )
        assert [exp.exp_no for exp in exposures] == [100, 101]
        payloads = api.payloads("PUT /register_observation")
        assert [payload["exposure_no"] for payload in payloads] == [100, 101]

    async def test_overheads_fail(
        self,
        observer: GortObserver,
        tile: Tile,
        database: SimulatedDatabase,
        logs: LogRecorder,
    ) -> None:
        database.down = True
        success, _ = await observer.observe_tile(
            tile, exposure_time=10, run_cleanup=False
        )
        assert success
        assert "Failed saving overheads to database: the database is down." in logs


class TestDithers:
    """Observes several positions of the same tile."""

    async def observe(
        self, observer: GortObserver, tile: Tile, dither: int, **kwargs: Any
    ) -> Exposure:
        result, exposures = await observer.observe_tile(
            tile,
            dither_position=dither,
            exposure_time=200,
            async_readout=True,
            run_cleanup=False,
            **kwargs,
        )
        assert result
        return exposures[0]

    async def test_skips_slew(
        self,
        observer: GortObserver,
        tile: Tile,
        sent: SentCommands,
        lvm: SimulatedLVM,
        clock: Clock,
        gort_client: Gort,
    ) -> None:
        first = await self.observe(observer, tile, 0, keep_guiding=True)
        assert not first.done()
        assert lvm.guider_status["sci"] == GuiderStatus.GUIDING

        sent.clear()
        second = await self.observe(observer, tile, 1)
        assert first.done()
        assert second.exp_no == 101
        assert lvm.guider_pixels["sci"] == [2489.3, 981.5]

        # Only the spec telescope moves, to the first and the following standards.
        assert {cmd.split()[0] for cmd in sent.matching("goto")} == {"lvm.spec.pwi"}
        assert sent.to("lvm.spec.fibsel").count("moveToHome") == 1
        await second

    async def test_keeps_skies(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI
    ) -> None:
        """The skies are not reacquired, so the ones in the new tile are replaced."""

        await self.observe(observer, tile, 0, keep_guiding=True)

        api.calibrators["sky_pks"] = [21, 22]
        new_tile = Tile.from_scheduler()
        exposure = await self.observe(observer, new_tile, 1)
        assert new_tile.sky_coords["skye"].pk == 11
        await exposure

    @pytest.mark.parametrize("reason", ["tile", "guiding", "option"])
    async def test_slews(
        self, observer: GortObserver, tile: Tile, sent: SentCommands, reason: str
    ) -> None:
        """It slews if anything has changed."""

        await self.observe(observer, tile, 0, keep_guiding=reason != "guiding")

        new_tile = Tile.from_scheduler()
        if reason == "tile":
            new_tile.tile_id = 55

        sent.clear()
        exposure = await self.observe(
            observer, new_tile, 1, skip_slew_when_acquired=reason != "option"
        )
        assert len(sent.matching("sci.pwi goto")) == 1
        await exposure

    async def test_no_standards(
        self, observer: GortObserver, api: SimulatedAPI
    ) -> None:
        api.calibrators = api.get_calibrators(0)
        tile = Tile.from_scheduler()
        await self.observe(observer, tile, 0, keep_guiding=True)
        second = await self.observe(observer, tile, 1)
        await second

        assert not second.error
        payloads = api.payloads("PUT /register_observation")
        assert [payload["dither"] for payload in payloads] == [0, 1]
        assert payloads[1]["standards"] == []

    async def test_first_standard_fails(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        await self.observe(observer, tile, 0, keep_guiding=True)
        lvm.separations["spec"] = [100.0]
        with pytest.raises(Exception, match=r"re-acquire first standard|unhandled"):
            await self.observe(observer, tile, 1)

    async def test_set_dither_not_guiding(
        self, observer: GortObserver, tile: Tile
    ) -> None:
        observer.set_tile(tile)
        with pytest.raises(GortObserverError, match="sci guider must be active"):
            await observer.set_dither_position(1)


class TestAcquisition:
    @pytest.mark.parametrize("telescope", ["sci", "spec"])
    async def test_fails(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        clock: Clock,
        events: SimulatedEvents,
        telescope: str,
    ) -> None:
        """The science and spec telescopes are required."""

        lvm.separations[telescope] = [50.0]
        with pytest.raises(GortObserverError, match="telescope is not guiding") as err:
            await observer.observe_tile(tile, run_cleanup=False)

        assert err.value.error_code == ErrorCode.ACQUISITION_FAILED
        assert err.value.payload["tile_id"] == 1234
        assert err.value.payload["telescope"] == telescope
        assert 180 < clock.elapsed < 240
        assert observer.stages == {"slew": DONE, "acquire": FAILED, "expose": WAITING}
        assert "OBSERVER_STAGE_FAILED" in events.names
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}

    async def test_sky(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        logs: LogRecorder,
    ) -> None:
        """Only one sky telescope is required, but it waits for both."""

        lvm.separations["skye"] = [50.0]
        success, _ = await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=10, acquisition_timeout=60
        )
        assert success
        assert "WARNING (GortObserver) Some acquisitions timed out." in logs
        assert "WARNING (GortObserver) skye telescope is not guiding." in logs

    @pytest.mark.parametrize("telescopes", [["skye", "skyw"], ["skye"]])
    async def test_no_sky(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        telescopes: list[str],
    ) -> None:
        """It fails if none of the sky telescopes with coordinates is guiding."""

        for telescope in ["skye", "skyw"]:
            lvm.separations[telescope] = [50.0]
            if telescope not in telescopes:
                tile.sky_coords.pop(telescope)

        with pytest.raises(GortObserverError, match="none of the sky") as err:
            await observer.observe_tile(
                tile, run_cleanup=False, exposure_time=10, acquisition_timeout=60
            )

        assert err.value.error_code == ErrorCode.ACQUISITION_FAILED
        assert err.value.payload["tile_id"] == 1234
        assert lvm.exposures == []
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}

    @pytest.mark.parametrize("skyw_guides", [True, False])
    async def test_guide_telescopes(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        clock: Clock,
        sent: SentCommands,
        skyw_guides: bool,
    ) -> None:
        """A telescope can be slewed without guiding, and it does not wait for it."""

        telescopes = ["sci", "skyw", "spec"]
        lvm.separations["skye"] = [50.0]

        if skyw_guides:
            success, _ = await observer.observe_tile(
                tile,
                run_cleanup=False,
                exposure_time=10,
                guide_telescopes=telescopes,
            )
            assert success
            # The default acquisition timeout is 180 seconds.
            assert clock.elapsed < 180
            assert "POSKYERA" in lvm.exposures[0]["header"]
        else:
            lvm.separations["skyw"] = [50.0]
            with pytest.raises(GortObserverError, match="none of the sky"):
                await observer.observe_tile(
                    tile, run_cleanup=False, guide_telescopes=telescopes
                )

        assert len(sent.matching("lvm.skye.pwi gotoRaDecJ2000")) == 1
        assert sent.matching("lvm.skye.guider guide") == []

    async def test_sky_not_requested(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        """If the sky telescopes are not used they are not required."""

        observer.set_tile(tile)
        await observer.acquire(telescopes=["sci"])
        assert lvm.guider_status["sci"] & GuiderStatus.GUIDING
        await observer.finish_observation()

    async def test_no_standards(
        self,
        observer: GortObserver,
        lvm: SimulatedLVM,
        logs: LogRecorder,
        sent: SentCommands,
    ) -> None:
        """Without standards the mask blocks the fibres."""

        tile = Tile.from_coordinates(95, -30, spec_coords=[])
        success, _ = await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=10
        )
        assert success
        assert "WARNING (GortObserver) Not using spec: blocking fibre mask." in logs
        assert set(lvm.guiding) == {"sci", "skye", "skyw"}
        assert sent.to("lvm.spec.fibsel")[-1] == "moveRelative 500"

    async def test_no_skies(self, observer: GortObserver, api: SimulatedAPI) -> None:
        tile = Tile.from_coordinates(95, -30, sky_coords={}, spec_coords=[])
        success, _ = await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=10
        )
        assert success
        assert api.payloads("PUT /register_observation")[0]["skies"] == []

    async def test_tolerance(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        await observer.observe_tile(
            tile, guide_tolerance=10, run_cleanup=False, exposure_time=10
        )
        tolerances = {lvm.guiding[tel]["guide_tolerance"] for tel in TELESCOPES}
        assert tolerances == {10}

    async def test_corrections(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        """The spec telescope does not apply corrections after the acquisition."""

        observer.set_tile(tile)
        await observer.slew()
        await observer.acquire()
        assert lvm.corrections == dict.fromkeys(TELESCOPES, True) | {"spec": False}

        # Acquiring again stops the previous guiders.
        await observer.acquire(telescopes=["sci"])
        assert observer.guide_task is not None and not observer.guide_task.done()
        await observer.finish_observation()

    async def test_overheads(
        self,
        observer: GortObserver,
        tile: Tile,
        sent: SentCommands,
        database: SimulatedDatabase,
    ) -> None:
        """The overheads are recorded even if the stage fails."""

        sent.fail("lvm.sci.pwi goto")
        with pytest.raises(GortError):
            await observer.observe_tile(tile, run_cleanup=False)
        assert "slew:slew" in observer.overheads
        stages = [row["stage"] for row in database.rows("gortdb.overhead")]
        assert "slew:slew" in stages

    def test_overheads_no_tile(self, observer: GortObserver) -> None:
        """The original error is raised if the tile is not set."""

        with (
            pytest.raises(ValueError, match="It failed"),
            observer.register_overhead("test"),
        ):
            raise ValueError("It failed")
        assert observer.overheads == {}


class TestExposure:
    async def test_header(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        await observer.observe_tile(tile, dither_position=1, run_cleanup=False)
        header = lvm.exposures[0]["header"]

        assert header["OBJECT"] == "tile_id=1234"
        assert header["TILE_ID"][0] == 1234
        assert header["DPOS"][0] == 1
        assert (header["REOBS"][0], header["ANCILLRY"][0]) == (False, False)
        assert (header["POSCIRA"], header["POSCIDE"]) == tuple(
            pytest.approx(value, abs=1e-6)
            for value in tile.sci_coords.get_dither_radec()
        )
        assert header["POSCIPA"] == 10
        assert (header["POSKYERA"], header["SKYWNAME"]) == (101, "sky-west")
        assert header["GSCIFR0"][0] < header["GSCIFRN"][0]

        assert [header[f"STD{ii}ID"] for ii in [1, 2, 3]] == [5000, 5001, 5002]
        assert [header[f"STD{ii}FIB"] for ii in [1, 2, 3]] == ["P1-2", "P1-1", "P1-12"]
        assert [header[f"STD{ii}ACQ"] for ii in [1, 2, 3]] == [True] * 3
        assert sum(header[f"STD{ii}EXP"] for ii in [1, 2, 3]) == pytest.approx(
            850, abs=30
        )

    async def test_register(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI, clock: Clock
    ) -> None:
        """The exposure is registered 5 seconds before it ends."""

        times: list[float] = []

        def register(_: Any) -> dict[str, bool]:
            times.append(clock.elapsed)
            return {"success": True}

        api.set("PUT /register_observation", register)
        _, exposures = await observer.observe_tile(tile, run_cleanup=False)

        payload = api.payloads("PUT /register_observation")[0]
        assert payload.pop("jd") == pytest.approx(exposures[0].start_time.jd)
        assert payload.pop("standards") == [100, 101, 102]
        assert payload == {
            "tile_id": 1234,
            "exposure_no": 100,
            "dither": 0,
            "exposure_time": 900,
            "seeing": -999,
            "skies": [11, 12],
        }
        start = exposures[0].start_time.unix - clock.start  # ty: ignore[unsupported-operator]
        assert times[0] - start == pytest.approx(895, abs=1)

    async def test_register_standards(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI, lvm: SimulatedLVM
    ) -> None:
        await observer.observe_tile(tile, run_cleanup=False)
        payload = api.payloads("PUT /register_observation")[0]
        assert lvm.exposures[0]["header"]["STD3ACQ"]
        assert payload["standards"] == [100, 101, 102]

    async def test_register_standard_not_acquired(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI, lvm: SimulatedLVM
    ) -> None:
        """Only the standards that were acquired are registered."""

        await observer.observe_tile(tile, run_cleanup=False, exposure_time=60)
        payload = api.payloads("PUT /register_observation")[0]
        header = lvm.exposures[0]["header"]

        acquired = [header[f"STD{ii}ACQ"] for ii in [1, 2, 3]]
        assert not all(acquired)
        assert payload["standards"] == [
            pk for pk, acq in zip([100, 101, 102], acquired, strict=True) if acq
        ]

    async def test_register_fails(
        self,
        observer: GortObserver,
        tile: Tile,
        api: SimulatedAPI,
        logs: LogRecorder,
    ) -> None:
        api.fail("PUT /register_observation")
        success, _ = await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=10
        )
        assert success
        assert "Failed registering exposure: failed registering observation" in logs

    @pytest.mark.parametrize("exposure_time", [1, 5])
    async def test_short(
        self,
        observer: GortObserver,
        tile: Tile,
        api: SimulatedAPI,
        exposure_time: float,
    ) -> None:
        """They are registered when the exposure starts."""

        success, exposures = await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=exposure_time
        )
        assert success

        payload = api.payloads("PUT /register_observation")[0]
        assert payload["exposure_time"] == exposure_time
        assert payload["jd"] == pytest.approx(exposures[0].start_time.jd)
        assert payload["standards"] == [100]

    async def test_cancelled_is_not_registered(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI, clock: Clock
    ) -> None:
        """An exposure that is interrupted is not registered later."""

        task = asyncio.create_task(observer.observe_tile(tile, run_cleanup=False))
        while observer._current_exposure is None:
            await clock.advance(5)
        await clock.advance(100)
        task.cancel()
        await task

        await clock.advance(1000)
        assert api.payloads("PUT /register_observation") == []

    async def test_register_several(
        self, observer: GortObserver, tile: Tile, api: SimulatedAPI
    ) -> None:
        """Each exposure is registered once."""

        await observer.observe_tile(
            tile, run_cleanup=False, exposure_time=10, n_exposures=2
        )
        payloads = api.payloads("PUT /register_observation")
        assert [payload["exposure_no"] for payload in payloads] == [100, 101]

    async def test_fails(
        self,
        observer: GortObserver,
        tile: Tile,
        sent: SentCommands,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
    ) -> None:
        """If the exposure fails it is not registered, and the guiders stop."""

        sent.fail("lvmscp.sp1 expose")
        with pytest.raises(GortError, match="exposure failed"):
            await observer.observe_tile(tile, run_cleanup=False)
        assert api.payloads("PUT /register_observation") == []
        assert observer.stages["expose"] == FAILED
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}

    async def test_options(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        """Uses the methods, without ``observe_tile()``."""

        starts: list[int] = []

        async def callback() -> None:
            starts.append(1)

        observer.set_tile(tile)
        await observer.slew()
        await observer.acquire()
        exposure = await observer.expose(
            10, object="Name", exposure_starts_callback=callback
        )
        assert isinstance(exposure, Exposure)
        assert lvm.exposures[0]["header"]["OBJECT"] == "Name"
        assert starts == [1]
        assert lvm.guider_status["sci"] == GuiderStatus.GUIDING
        await observer.finish_observation()
        assert lvm.guider_status["sci"] == GuiderStatus.IDLE

        tile.object = "M42"
        await observer.expose(10)
        assert lvm.exposures[-1]["header"]["OBJECT"] == "M42"


class TestStandards:
    async def test_positions(
        self, observer: GortObserver, tile: Tile, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """The mask positions are ordered by the number of motor steps."""

        assert observer.mask_positions[:4] == ["P1-2", "P1-1", "P1-12", "P1-11"]
        assert len(observer.mask_positions) == 12

        await observer.observe_tile(tile, run_cleanup=False)
        moves = [cmd for cmd in sent.to("lvm.spec.fibsel") if "move" in cmd]
        assert moves == [
            *["moveToHome", "moveAbsolute 215"],  # Slew
            "moveAbsolute 215",
            *["moveRelative 500", "moveAbsolute 1650"],
            *["moveRelative 500", "moveAbsolute 3210"],
        ]

    async def test_too_short(
        self, observer: GortObserver, tile: Tile, logs: LogRecorder, lvm: SimulatedLVM
    ) -> None:
        """Less than 30 seconds per standard. It stops 60 seconds before the end."""

        await observer.observe_tile(tile, run_cleanup=False, exposure_time=80)
        assert "Exposure time is too short to observe this many standards." in logs
        header = lvm.exposures[0]["header"]
        assert [header[f"STD{ii}ACQ"] for ii in [1, 2, 3]] == [True, False, False]

    async def test_acquisition_fails(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        events: SimulatedEvents,
    ) -> None:
        """If a standard is not acquired it continues with the next one."""

        observer.set_tile(tile)
        await observer.slew()
        await observer.acquire()
        lvm.separations["spec"] = [100.0]
        await observer.expose(900)
        await observer.finish_observation()

        header = lvm.exposures[0]["header"]
        assert [header[f"STD{ii}ACQ"] for ii in [1, 2, 3]] == [True, False, False]
        payloads = events.payloads(Event.OBSERVER_STANDARD_ACQUISITION_FAILED)
        assert [payload["n_standard"] for payload in payloads] == [2, 3]
        assert payloads[0]["reason"] == "timeout"
        assert payloads[0]["fibsel_position"] == "P1-1"

    async def test_none(self, observer: GortObserver, api: SimulatedAPI) -> None:
        api.calibrators = api.get_calibrators(0)
        observer.set_tile(Tile.from_scheduler())
        standards = observer.standards
        assert isinstance(standards, Standards) and not observer.has_standards
        await standards.start_iterating(100)
        assert standards.iterate_task is None
        await standards.cancel()
        assert standards.to_header() == {}

        observer.reset()
        assert not observer.has_standards


class TestCancel:
    async def test_during_expose(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        logs: LogRecorder,
    ) -> None:
        """If ``cancelling`` is set, the exposure finishes and is read."""

        task = asyncio.create_task(
            observer.observe_tile(tile, run_cleanup=False, async_readout=True)
        )
        await asyncio.sleep(300)
        observer.cancelling = True
        success, exposures = await task
        assert success and exposures[0].done()
        assert "Reading exposure before cancelling." in logs
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}

    async def test_before_expose(
        self, observer: GortObserver, tile: Tile, lvm: SimulatedLVM
    ) -> None:
        task = asyncio.create_task(observer.observe_tile(tile, run_cleanup=False))
        await asyncio.sleep(5)
        observer.cancelling = True
        assert await task == (False, [])
        assert lvm.exposures == []
        assert observer.stages == {"slew": DONE, "acquire": WAITING, "expose": WAITING}

    async def test_task_cancelled(
        self,
        observer: GortObserver,
        tile: Tile,
        lvm: SimulatedLVM,
        logs: LogRecorder,
    ) -> None:
        """Cancelling the task is equivalent to an interruption by the user.

        The task is not cancelled. It ends normally after stopping the guiders. The
        stage and the exposure are left running.

        """

        task = asyncio.create_task(observer.observe_tile(tile, run_cleanup=False))
        await asyncio.sleep(100)
        task.cancel()
        assert await task == (False, [])
        assert "WARNING (GortObserver) Observation interrupted by user." in logs
        assert set(lvm.guider_status.values()) == {GuiderStatus.IDLE}
        assert observer.get_running_stage() == "expose"
        assert lvm.spec_status["sp1"] == {"EXPOSING"}


async def test_log_event(
    observer: GortObserver, tile: Tile, events: SimulatedEvents, logs: LogRecorder
) -> None:
    observer.set_tile(tile)
    observer.write_to_log(
        "Hello", "error", header="", event=Event.ERROR, extra_payload={"a": 1}
    )
    await asyncio.sleep(0.1)
    assert "ERROR Hello" in logs
    payload = {"observer": True, "message": "Hello", "level": "error"}
    assert events.payloads(Event.ERROR) == [payload | {"tile_id": 1234, "a": 1}]
