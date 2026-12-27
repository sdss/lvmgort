#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_ag.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.exceptions import GortDeviceError

from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from ..conftest import LogRecorder


SCI_EAST = "10.8.38.111"
SCI_WEST = "10.8.38.112"

ALL_CAMERAS = [
    *["sci-east", "sci-west", "spec-east"],
    *["skye-east", "skye-west", "skyw-east", "skyw-west"],
]


@pytest.fixture()
def power_cycles(api: SimulatedAPI) -> SimulatedAPI:
    """Allows to power cycle the cameras."""

    api.tasks("GET /macros/power_cycle_ag_cameras")
    return api


class TestCameras:
    def test_n_cameras(self, gort_client: Gort) -> None:
        assert gort_client.ags.n_cameras == 7
        assert gort_client.ags.spec.n_cameras == 1

    async def test_idle(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        assert await gort_client.ags.are_idle()
        lvm.ag_cameras["sci"]["west"] = "exposing"
        assert not await gort_client.ags.are_idle()
        assert not await gort_client.ags.sci.is_idle()

    async def test_alive(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        assert await gort_client.ags.list_alive_cameras() == ALL_CAMERAS

        lvm.ag_cameras["skye"].pop("west")
        sent.fail("lvm.sci.agcam status")
        alive = await gort_client.ags.list_alive_cameras()
        assert set(ALL_CAMERAS) - set(alive) == {"sci-east", "sci-west", "skye-west"}

    async def test_bad_status(
        self, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sent.reply("lvm.spec.agcam status", {"text": "Hello"})
        assert "spec-east" not in await gort_client.ags.list_alive_cameras()
        assert "WARNING (AGSet) Error parsing status reply from lvm.spec.agcam" in logs

    @pytest.mark.parametrize("flavour", ["object", "bias", "dark", "flat"])
    async def test_expose(
        self, gort_client: Gort, sent: SentCommands, flavour: str
    ) -> None:
        await gort_client.ags.expose(2, flavour=flavour)
        assert len(sent) == 4
        assert sent[0].startswith("lvm.sci.agcam expose")
        assert f"--{flavour}" in sent[0]


class TestReconnect:
    async def test_reconnect(self, gort_client: Gort) -> None:
        assert await gort_client.ags.reconnect() == ALL_CAMERAS

    async def test_error(
        self, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sent.reply("lvm.sci.agcam reconnect", {"error": "Something."}, {"text": "a"})
        await gort_client.ags.reconnect()
        assert "ERROR (sci) Error reconnecting sci cameras: Something." in logs

    async def test_locked(self, gort_client: Gort, sent: SentCommands) -> None:
        sent.reply("lvm.sci.agcam reconnect", {"error": "arv-device-error-quark"})
        with pytest.raises(GortDeviceError, match="may be in locked mode"):
            await gort_client.ags.reconnect()


class TestWaitUntilIdle:
    """If a camera is reconnected while it is exposing it may get locked."""

    async def test_reconnect_waits(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
    ) -> None:
        cameras = lvm.ag_cameras["sci"]
        cameras["west"] = "exposing"

        states: list[str] = []
        sent.on("lvm.sci.agcam reconnect", lambda: states.append(cameras["west"]))

        t0 = clock.elapsed
        asyncio.get_running_loop().call_later(5, lambda: cameras.update(west="idle"))
        await gort_client.ags.reconnect()

        assert states == ["idle"]
        assert clock.elapsed - t0 == pytest.approx(5, abs=1)

    async def test_idle(self, gort_client: Gort, clock: Clock) -> None:
        t0 = clock.elapsed
        assert await gort_client.ags.sci.wait_until_idle()
        assert clock.elapsed - t0 < 1

    @pytest.mark.parametrize("timeout", [None, 5])
    async def test_timeout(
        self,
        gort_client: Gort,
        lvm: SimulatedLVM,
        clock: Clock,
        logs: LogRecorder,
        timeout: float | None,
    ) -> None:
        lvm.ag_cameras["sci"]["west"] = "exposing"

        t0 = clock.elapsed
        assert not await gort_client.ags.sci.wait_until_idle(timeout=timeout)
        assert clock.elapsed - t0 == pytest.approx(timeout or 30, abs=1)
        assert "Timed out waiting for the sci cameras to be idle." in logs

    async def test_reconnects_after_timeout(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """A camera that never becomes idle may be recovered by reconnecting."""

        lvm.ag_cameras["sci"]["west"] = "exposing"
        await gort_client.ags.reconnect()
        assert "lvm.sci.agcam reconnect" in sent

    async def test_no_status(
        self, gort_client: Gort, sent: SentCommands, clock: Clock
    ) -> None:
        """Does not delay reconnecting the cameras when they are not responding."""

        sent.fail("lvm.sci.agcam status")

        t0 = clock.elapsed
        assert not await gort_client.ags.sci.wait_until_idle()
        assert clock.elapsed - t0 < 1

        await gort_client.ags.reconnect()
        assert "lvm.sci.agcam reconnect" in sent

    async def test_no_state(self, gort_client: Gort, sent: SentCommands) -> None:
        """A disconnected camera does not report its state."""

        sent.reply("lvm.sci.agcam status", {"status": {"camera": "east"}}, {"text": ""})
        assert await gort_client.ags.sci.wait_until_idle()


class TestCheck:
    async def test_check(self, gort_client: Gort) -> None:
        assert await gort_client.ags.check_cameras()
        assert await gort_client.ags.sci.check_camera(status=False)
        with pytest.raises(ValueError, match="At least one of"):
            await gort_client.ags.sci.check_camera(ping=False, status=False)

    async def test_no_ping(self, gort_client: Gort, pings: set[str]) -> None:
        pings.add(SCI_EAST)
        with pytest.raises(GortDeviceError, match=r"not responding: sci-east\."):
            await gort_client.ags.sci.check_camera()
        with pytest.raises(GortDeviceError, match="one or more AG cameras are not"):
            await gort_client.ags.check_cameras(allow_power_cycle=False)

    async def test_no_status(self, gort_client: Gort, sent: SentCommands) -> None:
        sent.fail("lvm.spec.agcam status")
        with pytest.raises(GortDeviceError, match="not responding"):
            await gort_client.ags.spec.check_camera()

    @pytest.mark.parametrize(
        "telescope,cameras", [("sci", "sci-east, sci-west"), ("spec", "spec-east")]
    )
    async def test_names(
        self, gort_client: Gort, sent: SentCommands, telescope: str, cameras: str
    ) -> None:
        sent.fail(f"lvm.{telescope}.agcam status")
        with pytest.raises(GortDeviceError, match=rf"not responding: {cameras}\.$"):
            await gort_client.ags[telescope].check_camera()

    async def test_no_ips(self, gort_client: Gort, sent: SentCommands) -> None:
        """The status is checked even if the IPs are not configured."""

        gort_client.ags.sci.ips = {"east": None, "west": None}
        assert await gort_client.ags.sci.check_camera()
        sent.fail("lvm.sci.agcam status")
        with pytest.raises(GortDeviceError, match=r"not responding: sci\.$"):
            await gort_client.ags.sci.check_camera()

    async def test_power_cycle(
        self, gort_client: Gort, power_cycles: SimulatedAPI, pings: set[str]
    ) -> None:
        """If a camera does not ping they are all power cycled, only once."""

        pings.add(SCI_EAST)
        with pytest.raises(GortDeviceError):
            await gort_client.ags.check_cameras()
        assert power_cycles.requests.count("GET /macros/power_cycle_ag_cameras") == 1

    async def test_recovers(
        self, gort_client: Gort, power_cycles: SimulatedAPI, pings: set[str]
    ) -> None:
        pings.add(SCI_EAST)

        def reboot(_: Any) -> str:
            pings.clear()
            return "power_cycle_ag_cameras"

        power_cycles.set("GET /macros/power_cycle_ag_cameras", reboot)
        assert await gort_client.ags.check_cameras()


@pytest.mark.parametrize(
    "failed,can_observe",
    [
        ([], True),
        (["sci-east"], True),
        (["sci-east", "sci-west"], False),
        (["spec-east"], False),
        (["skye-east", "skye-west"], True),
        (["sci-west", "skye-east", "skyw-east", "skyw-west"], True),
        (["skye-east", "skye-west", "skyw-east", "skyw-west"], False),
    ],
)
def test_can_observe(gort_client: Gort, failed: list[str], can_observe: bool) -> None:
    """At least one camera in sci, in spec, and in one of the sky telescopes."""

    assert gort_client.ags.can_observe(failed) is can_observe


class TestOffline:
    """Cameras that are disabled in the configuration."""

    @pytest.fixture()
    def config(self, config: Any) -> Any:
        config["ags"]["offline_cameras"] = ["sci-east"]
        return config

    def test_n_cameras(self, config: Any, gort_client: Gort) -> None:
        assert gort_client.ags.n_cameras == 6
        assert gort_client.ags.sci.offline_cameras == ["sci-east"]

    async def test_check(self, config: Any, gort_client: Gort, pings: set[str]) -> None:
        pings.add(SCI_EAST)
        assert await gort_client.ags.sci.check_camera()

    async def test_alive(self, config: Any, gort_client: Gort) -> None:
        """The offline cameras are not included even if they respond."""

        alive = await gort_client.ags.list_alive_cameras()
        assert alive == [cam for cam in ALL_CAMERAS if cam != "sci-east"]

    def test_can_observe(self, config: Any, gort_client: Gort) -> None:
        """The offline cameras are considered not working."""

        assert gort_client.ags.can_observe([])
        assert not gort_client.ags.can_observe(["sci-west"])

    async def test_power_cycle(
        self, config: Any, gort_client: Gort, power_cycles: SimulatedAPI
    ) -> None:
        assert await gort_client.ags.power_cycle()

    async def test_other_fails(
        self, config: Any, gort_client: Gort, pings: set[str]
    ) -> None:
        """The other camera is still checked."""

        pings.add(SCI_WEST)
        with pytest.raises(GortDeviceError, match=r"not responding: sci-west\.$"):
            await gort_client.ags.sci.check_camera()

    async def test_status_fails(
        self, config: Any, gort_client: Gort, sent: SentCommands
    ) -> None:
        sent.fail("lvm.sci.agcam status")
        with pytest.raises(GortDeviceError, match=r"not responding: sci-west\.$"):
            await gort_client.ags.sci.check_camera()

    async def test_all_offline(
        self, config: Any, gort_client: Gort, pings: set[str], sent: SentCommands
    ) -> None:
        gort_client.ags.sci.offline_cameras.append("sci-west")
        pings.update([SCI_EAST, SCI_WEST])
        sent.fail("lvm.sci.agcam status")
        assert await gort_client.ags.sci.check_camera()


class TestPowerCycle:
    async def test_power_cycle(
        self, gort_client: Gort, power_cycles: SimulatedAPI, clock: Clock
    ) -> None:
        t0 = clock.elapsed
        assert await gort_client.ags.power_cycle()
        assert power_cycles.requests[0] == "GET /macros/power_cycle_ag_cameras"
        assert "GET /kubernetes/deployments/lvmagcam/restart" in power_cycles.requests
        # 3 s for the task, plus 15 s for the actors and another 15 s for the cameras.
        assert clock.elapsed - t0 == pytest.approx(33, abs=1)

    async def test_fails(
        self,
        gort_client: Gort,
        power_cycles: SimulatedAPI,
        lvm: SimulatedLVM,
        sent: SentCommands,
    ) -> None:
        """If a camera is missing it reconnects before trying again."""

        lvm.ag_cameras["sci"].pop("west")
        with pytest.raises(RuntimeError, match="Not all cameras are responding"):
            await gort_client.ags.power_cycle()
        assert "lvm.sci.agcam reconnect" in sent

    async def test_reconnects(
        self,
        gort_client: Gort,
        power_cycles: SimulatedAPI,
        lvm: SimulatedLVM,
        sent: SentCommands,
    ) -> None:
        lvm.ag_cameras["sci"].pop("west")
        sent.on(
            "lvm.sci.agcam reconnect",
            lambda: lvm.ag_cameras["sci"].update(west="idle"),
        )
        assert await gort_client.ags.power_cycle()
