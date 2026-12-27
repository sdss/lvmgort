#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_guider.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.enums import GuiderStatus
from gort.exceptions import ErrorCode, GortGuiderError, RemoteCommandError

from ..simulation import Clock, SentCommands, SimulatedLVM


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine

    from gort.devices.guider import Guider

    from ..conftest import LogRecorder


GUIDER = "lvm.sci.guider"


@pytest.fixture()
def sci(gort_client: Gort) -> Guider:
    """The guider of the science telescope, which is homed."""

    for telescope in gort_client.telescopes.values():
        telescope.is_homed = True
    return gort_client.guiders.sci


@pytest.fixture()
async def guide(sci: Guider) -> AsyncGenerator[Callable[..., Coroutine]]:
    """Guides in the background."""

    tasks: list[asyncio.Task] = []

    async def _guide(ra: float = 10, dec: float = 20, **kwargs: Any) -> asyncio.Task:
        tasks.append(asyncio.create_task(sci.guide(ra, dec, **kwargs)))
        await asyncio.sleep(1)
        return tasks[-1]

    yield _guide

    await sci.stop()
    await asyncio.gather(*tasks)


class TestGuide:
    async def test_guide(
        self, sci: Guider, guide: Any, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        task = await guide(guide_tolerance=3)
        assert len(sent.matching("guider guide")) == 1
        assert sci.status == GuiderStatus.ACQUIRING

        await asyncio.sleep(16)
        assert sci.status == GuiderStatus.GUIDING
        assert sci.separation == 0.5

        # It ends when it is stopped.
        assert not task.done()
        await sci.stop()
        await asyncio.sleep(1)
        assert task.done()
        assert sci.status == GuiderStatus.IDLE
        assert lvm.guiding["sci"]["ra"] == 10

    async def test_pixel(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        """The pixel can be the name of a fibre."""

        spec = gort_client.guiders.spec
        task = asyncio.create_task(spec.guide(1, 2, pixel="P1-1"))
        await asyncio.sleep(1)
        assert lvm.guider_pixels["spec"] == [2658.7, 1570.6]
        await spec.stop()
        await task

        with pytest.raises(GortGuiderError, match="Invalid pixel name 'P3-1'") as err:
            await spec.guide(1, 2, pixel="P3-1")
        assert err.value.error_code == ErrorCode.INVALID_PIXEL_NAME

    async def test_current_position(self, guide: Any, lvm: SimulatedLVM) -> None:
        lvm.mounts["sci"].update(ra_j2000_hours=2.0, dec_j2000_degs=-10.0)
        await guide(ra=None, dec=None)
        assert (lvm.guiding["sci"]["ra"], lvm.guiding["sci"]["dec"]) == (30, -10)

    async def test_not_idle(self, sci: Guider, guide: Any) -> None:
        await guide()
        with pytest.raises(GortGuiderError, match="not IDLE"):
            await sci.guide(1, 2)

    @pytest.mark.parametrize("version", ["0.99.0", "0.3.9", "0.4.0"])
    async def test_pa(
        self, sci: Guider, guide: Any, sent: SentCommands, version: str
    ) -> None:
        """The PA is not sent if the version of the actor does not support it."""

        sci.version = type(sci.version)(version)
        await guide(pa=15)
        assert sent.matching("guider guide")[0].endswith("15") == (version == "0.4.0")

    async def test_fails(self, sci: Guider, sent: SentCommands) -> None:
        sent.fail(f"{GUIDER} guide")
        with pytest.raises(RemoteCommandError):
            await sci.guide(1, 2)

    async def test_monitor(
        self, guide: Any, logs: LogRecorder, sci: Guider, lvm: SimulatedLVM
    ) -> None:
        """Every 30 seconds outputs the mean values."""

        lvm.separations["sci"] = [1.0]
        await guide()
        await asyncio.sleep(31)
        assert "INFO (sci) Last: sep=1.0 arcsec; fwhm=1.5 arcsec; mode='guide'" in logs
        assert "INFO (sci) Average (30 s): sep=1.0 arcsec; fwhm=1.5 arcsec" in logs

    async def test_no_monitor(self, guide: Any, logs: LogRecorder, sci: Guider) -> None:
        await guide(monitor=False)
        await asyncio.sleep(31)
        assert "Average" not in logs
        assert sci.guider_monitor.get_dataframe() is None

    async def test_all(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        task = asyncio.create_task(gort_client.guiders.guide(1, 2))
        await asyncio.sleep(1)
        assert set(lvm.guiding) == {"sci", "spec", "skye", "skyw"}
        await gort_client.guiders.stop()
        await task


class TestWait:
    async def test_guiding(self, sci: Guider, guide: Any) -> None:
        await guide()
        result = await sci.wait_until_guiding()
        assert result == (True, GuiderStatus.GUIDING, 0.5, False)

    async def test_tolerance(
        self, sci: Guider, guide: Any, lvm: SimulatedLVM, clock: Clock
    ) -> None:
        lvm.separations["sci"] = [2.0, 1.0, 0.2]
        await guide()
        result = await sci.wait_until_guiding(guide_tolerance=0.5)
        assert result[2] == 0.2

    async def test_timeout(
        self,
        gort_client: Gort,
        sci: Guider,
        guide: Any,
        lvm: SimulatedLVM,
        clock: Clock,
    ) -> None:
        """It does not raise an exception."""

        lvm.separations["sci"] = [100.0]
        await guide()
        t0 = clock.elapsed
        results = await gort_client.guiders.wait_until_guiding(["sci"], timeout=20)
        assert results == {"sci": (False, GuiderStatus.ACQUIRING, 100, True)}
        assert clock.elapsed - t0 == pytest.approx(20)

    async def test_drifting(self, sci: Guider) -> None:
        """A telescope that is drifting is not guiding."""

        sci.separation = 1
        sci.status = GuiderStatus.GUIDING | GuiderStatus.DRIFTING
        assert (await sci.wait_until_guiding(timeout=5))[0] is False


class TestFocus:
    async def test_focus(
        self, sci: Guider, sent: SentCommands, lvm: SimulatedLVM, logs: LogRecorder
    ) -> None:
        assert await sci.focus() == (35.1, 1.4)
        assert "gotoAltAzJ2000 90 0" in sent.to("lvm.sci.pwi")
        assert lvm.mounts["sci"]["is_tracking"]
        assert "INFO (sci) Best focus: 1.4 arcsec at 35.1 DT" in logs

    async def test_in_place(self, sci: Guider, sent: SentCommands) -> None:
        await sci.focus(inplace=True, guess=34)
        assert sent.matching("goto") == []
        assert "34" in sent.matching("guider focus")[0]

    async def test_adjust(self, sci: Guider, sent: SentCommands) -> None:
        await sci.adjust_focus()
        assert sent == [f"{GUIDER} adjust-focus"]

    async def test_not_idle(
        self, sci: Guider, guide: Any, sent: SentCommands, logs: LogRecorder
    ) -> None:
        """If it is guiding it stops first."""

        await guide()
        await sci.focus(inplace=True)
        assert "WARNING (sci) Guider is not idle. Stopping it before focusing." in logs

    @pytest.mark.parametrize(
        "best_focus,error",
        [
            ({"focus": 0.1, "fwhm": 1, "r2": 0.9}, "does not seem to be correct"),
            ({"focus": 35, "fwhm": 1, "r2": 0.4}, "does not seem to be correct"),
            (None, "best_focus keyword was not emitted"),
        ],
    )
    async def test_bad_focus(
        self,
        sci: Guider,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
        best_focus: dict | None,
        error: str,
    ) -> None:
        """Logs an error and returns -999, but it does not raise an exception."""

        lvm.best_focus["sci"] = best_focus  # ty: ignore[invalid-assignment]
        assert await sci.focus() == (-999, -999)
        assert len(logs.matching(error)) == 1

    async def test_command_fails(self, sci: Guider, sent: SentCommands) -> None:
        sent.fail(f"{GUIDER} focus")
        assert await sci.focus() == (-999, -999)

    async def test_all(
        self, sci: Guider, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        assert await gort_client.guiders.focus(guess={"spec": 30}) is True
        commands = sent.matching("guider focus")
        assert len(commands) == 4
        assert ["30" in command for command in commands].count(True) == 1
        best_focus = "sci: 1.4, spec: 1.4, skye: 1.4, skyw: 1.4"
        assert f"INFO (GuiderSet) Best focus: {best_focus}" in logs

        sent.clear()
        await gort_client.guiders.focus(inplace=True, guess=33)
        assert all("33" in command for command in sent.matching("guider focus"))

    async def test_all_fails(
        self, sci: Guider, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        """It fails if any of the telescopes fails."""

        sent.fail(f"{GUIDER} focus")
        assert await gort_client.guiders.focus() is False
        assert "ERROR (GuiderSet) Failed to focus: sci." in logs

    async def test_some_telescopes(
        self, sci: Guider, gort_client: Gort, sent: SentCommands
    ) -> None:
        sent.fail(f"{GUIDER} focus")
        assert await gort_client.guiders.focus(telescopes=["spec", "skye"]) is True
        commands = sent.matching("guider focus")
        assert {cmd.split()[0] for cmd in commands} == {
            "lvm.spec.guider",
            "lvm.skye.guider",
        }

    async def test_step_size(
        self, sci: Guider, gort_client: Gort, sent: SentCommands
    ) -> None:
        """``GuiderSet.focus()`` does not use the step size in the configuration, 0.2.

        That is also the default in the actor, so it is not included in the command.

        """

        await gort_client.guiders.focus()
        assert "-s 0.5" in sent.matching(f"{GUIDER} focus")[0]
        await sci.focus()
        assert "-s" not in sent.matching(f"{GUIDER} focus")[1]

    async def test_info(self, sci: Guider) -> None:
        info = await sci.get_focus_info()
        assert info["reference_focus"]["age"] == 3600
        assert info["current_focus"]["timestamp"].tzinfo is not None

    async def test_info_no_reference(self, sci: Guider, sent: SentCommands) -> None:
        reply = {
            "reference_focus": {"focus": None, "timestamp": None},
            "current_focus": {"focus": 35, "timestamp": "2026-01-01T03:00:00Z"},
        }
        sent.reply(f"{GUIDER} focus-info", reply)
        assert (await sci.get_focus_info())["reference_focus"]["age"] is None


class TestExpose:
    async def test_expose(self, gort_client: Gort, sent: SentCommands) -> None:
        await gort_client.guiders.expose(exposure_time=2)
        assert len(sent.matching("guider expose")) == 4

    async def test_continuous(self, sci: Guider, sent: SentCommands) -> None:
        task = asyncio.create_task(sci.expose(continuous=True))
        await asyncio.sleep(18)
        task.cancel()
        assert len(sent.matching("guider expose")) == 4

    async def test_darks(
        self, sci: Guider, gort_client: Gort, sent: SentCommands
    ) -> None:
        """The telescopes move to the park position, but they are not disabled."""

        await gort_client.guiders.take_darks()
        assert len(sent.matching("gotoAltAzJ2000 -60 90")) == 4
        assert len(sent.matching('guider expose -f "dark"')) == 4
        assert sent.matching("setEnabled 0") == []


class TestPixel:
    async def test_pixel(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        spec = gort_client.guiders.spec
        await spec.set_pixel((10, 20))
        assert lvm.guider_pixels["spec"] == [10, 20]
        await spec.set_pixel("P1-2")
        assert lvm.guider_pixels["spec"] == [2912.2, 1423.5]
        await spec.set_pixel()
        assert lvm.guider_pixels["spec"] is None

        with pytest.raises(GortGuiderError, match="Invalid pixel name"):
            await spec.set_pixel("P3-1")

    async def test_corrections(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        await gort_client.guiders.apply_corrections(False)
        assert not any(lvm.corrections.values())
        await gort_client.guiders.sci.apply_corrections()
        assert lvm.corrections["sci"]


class TestMonitor:
    async def test_zenith(
        self, sci: Guider, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """By default, guides close to the zenith with a low cadence."""

        lvm.mounts["sci"].update(ra_j2000_hours=6.0, dec_j2000_degs=-29.0)
        task = asyncio.create_task(sci.monitor())
        await asyncio.sleep(100)

        assert sent.matching("goto") == [
            "lvm.sci.pwi gotoAltAzJ2000 90 0",
            "lvm.sci.pwi gotoRaDecJ2000 6.0 -29.0",
        ]
        assert lvm.guiding["sci"]["ra"] == 90
        assert lvm.guiding["sci"]["sleep"] == 60

        await sci.stop()
        await task

    async def test_coordinates(
        self, sci: Guider, gort_client: Gort, lvm: SimulatedLVM
    ) -> None:
        task = asyncio.create_task(gort_client.guiders.monitor(ra=30, dec=10))
        await asyncio.sleep(50)
        assert [params["ra"] for params in lvm.guiding.values()] == [30] * 4
        await gort_client.guiders.stop()
        await task

    async def test_invalid(self, sci: Guider, sent: SentCommands) -> None:
        with pytest.raises(ValueError, match="Both RA and Dec"):
            await sci.monitor(ra=30)

        sent.reply("lvm.sci.pwi status", {"is_connected": True, "is_enabled": True})
        sent.reply("lvm.sci.pwi goto")
        with pytest.raises((GortGuiderError, KeyError)):
            await sci.monitor()


def test_related_devices(gort_client: Gort) -> None:
    sci = gort_client.guiders.sci
    assert sci.ag is gort_client.ags.sci
    assert sci.telescope is gort_client.telescopes.sci
