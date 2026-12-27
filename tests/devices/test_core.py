#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_core.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from packaging.version import Version

from gort import Gort
from gort.devices.nps import NPS
from gort.devices.spec import Spectrograph
from gort.exceptions import GortError, GortWarning

from ..markers import bug
from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from ..conftest import LogRecorder


class TestDevice:
    async def test_version(self, gort_client: Gort, sent: SentCommands) -> None:
        guider = gort_client.guiders.sci
        assert guider.version == Version("1.2.3")

        sent.fail("lvm.sci.guider version")
        await guider.init()
        assert guider.version == Version("1.2.3")

    @bug("the version of the telescope actors is never retrieved")
    async def test_telescope_version(self, gort_client: Gort) -> None:
        assert gort_client.telescopes.sci.version == Version("1.2.3")

    def test_log(self, gort_client: Gort, logs: LogRecorder) -> None:
        device = gort_client.nps.calib
        device.write_to_log("Hello", "warning")
        device.write_to_log("Hello", "error", header="[head] ")
        device.write_to_log("Hello", "nope")
        gort_client.nps.write_to_log("Hello", "info")

        assert logs.messages == [
            "WARNING (calib) Hello",
            "ERROR [head] Hello",
            "INFO (calib) Hello",
            "INFO (NPSSet) Hello",
        ]


class TestDeviceSet:
    def test_access(self, gort_client: Gort) -> None:
        specs = gort_client.specs
        assert list(specs) == ["sp1", "sp2", "sp3"]
        assert specs.sp1 is specs["sp1"]
        with pytest.raises(AttributeError):
            _ = specs.sp4

    async def test_call(self, gort_client: Gort) -> None:
        """Accepts methods from the class or from a device."""

        specs = gort_client.specs
        assert await specs.call_device_method(Spectrograph.is_idle) == [True] * 3
        assert await specs.call_device_method(specs.sp1.is_idle) == [True] * 3

        with pytest.raises(GortError, match="not callable"):
            await specs.call_device_method("is_idle")  # ty: ignore[invalid-argument-type]
        with pytest.raises(GortError, match="does not belong"):
            await specs.call_device_method(NPS.all_off)

    async def test_send_all(self, gort_client: Gort, sent: SentCommands) -> None:
        await gort_client.specs.send_command_all("reset", devices=["sp1", "sp3"])
        assert sent == ["lvmscp.sp1 reset", "lvmscp.sp3 reset"]

    async def test_init_fails(
        self, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        """The errors when initialising a device are only logged."""

        sent.fail("lvm.sci.pwi status")
        await gort_client.telescopes.init()
        assert "ERROR (TelescopeSet) Failed initialising device sci with error" in logs


class TestRestart:
    async def test_restart(
        self, gort_client: Gort, api: SimulatedAPI, clock: Clock
    ) -> None:
        t0 = clock.elapsed
        assert await gort_client.specs.restart()
        assert api.requests == [
            "GET /kubernetes/deployments/lvmscp/restart",
            "GET /kubernetes/deployments/list",
        ]
        assert clock.elapsed - t0 == pytest.approx(15, abs=1)

    async def test_not_running(
        self, gort_client: Gort, api: SimulatedAPI, logs: LogRecorder
    ) -> None:
        api.deployments.remove("lvmscp")
        assert await gort_client.specs.restart() is False
        assert "ERROR (SpectrographSet) Deployment lvmscp did not restart." in logs

    async def test_actor_down(
        self, gort_client: Gort, lvm: SimulatedLVM, api: SimulatedAPI
    ) -> None:
        """If an actor does not respond there is only a warning."""

        lvm.errored.add("lvmscp.sp1")
        with pytest.warns(GortWarning, match=r"Cannot get model for actor lvmscp.sp1"):
            assert await gort_client.specs.restart()


class TestNPS:
    async def test_status(self, gort_client: Gort) -> None:
        calib = gort_client.nps.calib
        status = await calib.status()
        assert {outlet["name"] for outlet in status} >= {"Argon", "LDLS"}
        assert await calib.status("Argon") == {"name": "Argon", "state": False}

    async def test_on_off(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        calib = gort_client.nps.calib
        await calib.on("Argon")
        await calib.on("Neon")
        await calib.off("Argon")
        assert [ll for ll, on in lvm.outlets["calib"].items() if on] == ["Neon"]
        await calib.all_off()
        assert not any(lvm.outlets["calib"].values())

    async def test_retries(self, gort_client: Gort, sent: SentCommands) -> None:
        sent.fail("lvmnps.calib on", times=2)
        await gort_client.nps.calib.on("Argon")
        assert len(sent) == 3

        sent.fail("lvmnps.calib off")
        with pytest.raises(GortError):
            await gort_client.nps.calib.off("Argon")


async def test_telemetry(gort_client: Gort) -> None:
    status = await gort_client.telemetry.sci.status()
    assert status["sensor1"]["temperature"] == 10
    assert set(status) == {"sensor1", "sensor2"}
