#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_spec.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from gort import Gort
from gort.exceptions import ErrorCode, GortSpecError, RemoteCommandError
from gort.exposure import Exposure

from ..simulation import SentCommands, SimulatedLVM


if TYPE_CHECKING:
    from gort.devices.spec import Spectrograph

    from ..conftest import LogRecorder


@pytest.fixture()
def sp1(gort_client: Gort) -> Spectrograph:
    return gort_client.specs.sp1


class TestStatus:
    @pytest.mark.parametrize(
        "labels,idle,errored,exposing,reading",
        [
            ({"IDLE"}, True, False, False, False),
            ({"IDLE", "READOUT_PENDING"}, False, False, False, False),
            ({"IDLE", "ERROR"}, False, True, False, False),
            ({"EXPOSING"}, False, False, True, False),
            ({"READING"}, False, False, False, True),
        ],
    )
    async def test_status(
        self,
        gort_client: Gort,
        lvm: SimulatedLVM,
        labels: set[str],
        idle: bool,
        errored: bool,
        exposing: bool,
        reading: bool,
    ) -> None:
        """All must be idle, but only one must have the other states."""

        lvm.spec_status["sp1"] = labels
        specs = gort_client.specs
        assert await specs.are_idle() == await specs.sp1.is_idle() == idle
        assert await specs.are_errored() == await specs.sp1.is_errored() == errored
        assert await specs.are_exposing() == await specs.sp1.is_exposing() == exposing
        assert await specs.are_reading() == await specs.sp1.is_reading() == reading
        assert await specs.sp2.is_idle()

    async def test_all(self, gort_client: Gort) -> None:
        status = await gort_client.specs.status()
        assert status["sp2"] == {"controller": "sp2", "status_names": ["IDLE"]}

    def test_exposure_number(self, gort_client: Gort) -> None:
        assert gort_client.specs.get_expno() == 100
        with open(gort_client.config["specs"]["nextExposureNumber"], "w"):
            pass
        assert gort_client.specs.get_expno() == 1


class TestReset:
    async def test_reset(self, sp1: Spectrograph, sent: SentCommands) -> None:
        await sp1.reset()
        assert "lvmscp.sp1 reset" in sent
        assert sent.matching("open", "close") == []

    async def test_shutter(self, sp1: Spectrograph, lvm: SimulatedLVM) -> None:
        lvm.mechanics["sp1"]["shutter"] = True
        await sp1.reset()
        assert not lvm.mechanics["sp1"]["shutter"]

    async def test_full(
        self, sp1: Spectrograph, lvm: SimulatedLVM, logs: LogRecorder
    ) -> None:
        """Powers everything on, closes the shutter, and opens the Hartmann doors."""

        lvm.relays["sp1"]["hartmann_left"] = False
        lvm.mechanics["sp1"] = {
            "shutter": True,
            "hartmann_left": False,
            "hartmann_right": True,
        }
        await sp1.reset(full=True)
        assert all(lvm.relays["sp1"].values())
        assert not lvm.mechanics["sp1"]["shutter"]
        assert lvm.mechanics["sp1"]["hartmann_left"]
        assert "WARNING (sp1) Opening sp1 left HD." in logs

    async def test_shutter_fails(
        self,
        sp1: Spectrograph,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        """If the shutter does not close it tries again with a full reset."""

        lvm.mechanics["sp1"]["shutter"] = True
        sent.fail("lvmieb.sp1 shutter close", times=1)
        await sp1.reset()
        assert not lvm.mechanics["sp1"]["shutter"]
        assert "WARNING (sp1) Trying a full reset." in logs

    async def test_ieb_fails(self, sp1: Spectrograph, sent: SentCommands) -> None:
        """If the state of the shutter is unknown it tries to close it, but fails."""

        sent.fail("lvmieb.sp1 shutter status")
        with pytest.raises(GortSpecError, match="Cannot confirm that the sp1 shutter"):
            await sp1.reset()
        assert len(sent.matching("shutter close")) == 2

    async def test_ieb_all_fails(self, sp1: Spectrograph, sent: SentCommands) -> None:
        for command in ["shutter status", "hartmann status", "wago"]:
            sent.fail(f"lvmieb.sp1 {command}")
        with pytest.raises(GortSpecError, match="Cannot confirm that the sp1 shutter"):
            await sp1.reset()
        assert len(sent.matching("shutter close")) == 2

    async def test_ieb_recovers(
        self,
        sp1: Spectrograph,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        """If the shutter is reported after closing it a full reset is not needed."""

        lvm.mechanics["sp1"]["shutter"] = True
        sent.fail("lvmieb.sp1 shutter status", times=1)
        await sp1.reset()
        assert not lvm.mechanics["sp1"]["shutter"]
        assert len(sent.matching("shutter close")) == 1
        assert "WARNING (sp1) Trying a full reset." not in logs

    async def test_hartmann_unknown(
        self, sp1: Spectrograph, sent: SentCommands
    ) -> None:
        sent.fail("lvmieb.sp1 hartmann status")
        await sp1.reset()
        with pytest.raises(GortSpecError, match="left Hartmann door"):
            await sp1.reset(full=True)

    async def test_all(self, gort_client: Gort, sent: SentCommands) -> None:
        gort_client.specs.last_exposure = Exposure(gort_client)
        await gort_client.specs.reset()
        assert len(sent.matching("lvmscp")) == 3
        assert gort_client.specs.last_exposure is None


class TestAbort:
    async def test_abort(self, gort_client: Gort, sent: SentCommands) -> None:
        await gort_client.specs.abort()
        assert sent.matching("lvmscp.sp1", "shutter close") == [
            "lvmscp.sp1 abort",
            "lvmscp.sp1 reset",
            "lvmieb.sp1 shutter close",
            "lvmieb.sp2 shutter close",
            "lvmieb.sp3 shutter close",
        ]

    async def test_abort_fails(self, sp1: Spectrograph, sent: SentCommands) -> None:
        """An error aborting is ignored."""

        sent.fail("lvmscp.sp1 abort")
        await sp1.abort()
        assert "lvmscp.sp1 reset" in sent

    async def test_initialise(self, gort_client: Gort, sent: SentCommands) -> None:
        await gort_client.specs.initialise()
        assert sent == ["lvmscp.sp1 init", "lvmscp.sp2 init", "lvmscp.sp3 init"]


class TestIEB:
    async def test_status(
        self, sp1: Spectrograph, sent: SentCommands, logs: LogRecorder
    ) -> None:
        status = await sp1.ieb.status()
        assert set(status) == {
            *["sp1_shutter", "sp1_hartmann_left", "sp1_hartmann_right"],
            *["sp1_pressures", "sp1_sensors", "sp1_relays"],
        }

        # The commands that fail are ignored.
        sent.fail("lvmieb.sp1 transducer")
        assert "sp1_pressures" not in await sp1.ieb.status()
        assert len(logs.matching("WARNING (ieb.sp1)")) == 1

    async def test_power(self, sp1: Spectrograph, lvm: SimulatedLVM) -> None:
        await sp1.ieb.power(["shutter", "left"], on=False)
        assert lvm.relays["sp1"] == {
            "shutter": False,
            "hartmann_left": False,
            "hartmann_right": True,
        }
        await sp1.ieb.power("hl")
        await sp1.ieb.power("hr", on=False)
        assert lvm.relays["sp1"]["hartmann_left"]
        assert not lvm.relays["sp1"]["hartmann_right"]

    async def test_open_close(self, sp1: Spectrograph, lvm: SimulatedLVM) -> None:
        await sp1.ieb.open("shutter")
        await sp1.ieb.close(["left", "hr"])
        assert lvm.mechanics["sp1"] == {
            "shutter": True,
            "hartmann_left": False,
            "hartmann_right": False,
        }

    async def test_powers_on(self, sp1: Spectrograph, lvm: SimulatedLVM) -> None:
        lvm.relays["sp1"]["shutter"] = False
        await sp1.ieb.open("shutter")
        assert lvm.mechanics["sp1"]["shutter"]

    async def test_init(self, sp1: Spectrograph, sent: SentCommands) -> None:
        """The Hartmann doors are initialised and homed at the same time."""

        await sp1.ieb.init(["shutter", "left", "right"])
        assert sent.matching("init", "home") == [
            "lvmieb.sp1 shutter init",
            "lvmieb.sp1 hartmann init",
            "lvmieb.sp1 shutter home",
            "lvmieb.sp1 hartmann home",
        ]

    async def test_invalid(self, sp1: Spectrograph) -> None:
        for coro in [
            sp1.ieb.power("nope"),
            sp1.ieb.open("nope"),
            sp1.ieb.do("shutter", "nope"),
        ]:
            with pytest.raises(GortSpecError, match="Invalid") as err:
                await coro
            assert err.value.error_code == ErrorCode.USAGE_ERROR


class TestExpose:
    async def test_expose(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        exposure = await gort_client.specs.expose(5, flavour="arc", object="Lamps")
        assert isinstance(exposure, Exposure)
        assert exposure.done()
        assert [exp["spec"] for exp in lvm.exposures] == ["sp1", "sp2", "sp3"]
        assert lvm.exposures[0]["flavour"] == "arc"
        assert lvm.exposures[0]["header"]["OBJECT"] == "Lamps"

    async def test_count(self, gort_client: Gort) -> None:
        """Only the last one is not read when using ``async_readout``."""

        exposures = await gort_client.specs.expose(5, count=2, async_readout=True)
        assert isinstance(exposures, list)
        assert [exp.exp_no for exp in exposures] == [100, 101]
        assert [exp.done() for exp in exposures] == [True, False]
        await exposures[1]

    @pytest.mark.parametrize("exposure_time", [None, 0])
    async def test_bias(
        self, gort_client: Gort, lvm: SimulatedLVM, exposure_time: float | None
    ) -> None:
        await gort_client.specs.expose(exposure_time, flavour="object")
        assert lvm.exposures[0]["flavour"] == "bias"

    async def test_waits(self, gort_client: Gort, logs: LogRecorder) -> None:
        """Waits for the previous exposure to be read."""

        first = await gort_client.specs.expose(5, async_readout=True)
        assert isinstance(first, Exposure) and not first.done()
        await gort_client.specs.expose(5)
        assert first.done()
        assert "Waiting for previous exposure to read out." in logs

    async def test_not_idle(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        lvm.spec_status["sp2"] = {"EXPOSING"}
        with pytest.raises(GortSpecError, match="not idle") as err:
            await gort_client.specs.expose(5)
        assert err.value.error_code == ErrorCode.SECTROGRAPH_NOT_IDLE
        with pytest.raises(GortSpecError, match="not idle"):
            await gort_client.specs.sp2.expose()

    async def test_invalid_count(self, gort_client: Gort) -> None:
        with pytest.raises(GortSpecError, match="invalid count"):
            await gort_client.specs.expose(5, count=0)

    async def test_one(self, sp1: Spectrograph, sent: SentCommands) -> None:
        await sp1.expose(exposure_time=1, seqno=5)
        assert len(sent.matching("lvmscp.sp1 expose")) == 1
        sent.fail("lvmscp.sp1 expose")
        with pytest.raises(RemoteCommandError):
            await sp1.reset()
            await sp1.expose(exposure_time=1, seqno=5)
