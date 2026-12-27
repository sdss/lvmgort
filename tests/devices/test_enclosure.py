#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_enclosure.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.exceptions import (
    ErrorCode,
    GortEnclosureError,
    GortTelescopeError,
    RemoteCommandError,
)

from ..markers import bug
from ..services import SimulatedEvents
from ..simulation import SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from gort.devices.enclosure import Enclosure

    from ..conftest import LogRecorder


@pytest.fixture()
def enclosure(gort_client: Gort) -> Enclosure:
    return gort_client.enclosure


class TestOpen:
    async def test_open(
        self,
        enclosure: Enclosure,
        lvm: SimulatedLVM,
        sent: SentCommands,
        events: SimulatedEvents,
    ) -> None:
        await enclosure.open()

        assert "OPEN" in lvm.dome
        assert sent.matching("dome open") == ["lvmecp dome open"]
        assert events.names == ["DOME_OPENING", "DOME_OPEN"]
        assert await enclosure.is_open()
        assert not await enclosure.is_closed()

    async def test_already_open(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.dome = {"OPEN"}
        await enclosure.open()
        assert sent.matching("dome open") == []

    async def test_parks(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """Only the telescopes that are not parked are moved, before the dome."""

        lvm.mounts["sci"].update(altitude_degs=50.0, is_enabled=True)
        await enclosure.open()
        moves = sent.matching("goto", "dome open")
        assert moves == ["lvm.sci.pwi gotoAltAzJ2000 -60 90", "lvmecp dome open"]

    async def test_does_not_park(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0)
        await enclosure.open(park_telescopes=False)
        assert sent.matching("goto") == []
        assert "OPEN" in lvm.dome

    async def test_park_fails(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0)
        sent.fail("lvm.sci.pwi goto")
        with pytest.raises(RemoteCommandError):
            await enclosure.open()
        assert "CLOSED" in lvm.dome

    async def test_park_times_out(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0)
        sent.block("lvm.sci.pwi setConnected")
        with pytest.raises(TimeoutError):
            await enclosure.open()
        assert "CLOSED" in lvm.dome

    async def test_fails(
        self, enclosure: Enclosure, sent: SentCommands, events: SimulatedEvents
    ) -> None:
        sent.fail("lvmecp dome open")
        with pytest.raises(RemoteCommandError):
            await enclosure.open()
        assert events.names == ["DOME_OPENING"]
        assert not enclosure._dome_lock.locked()

    async def test_lock(self, enclosure: Enclosure, sent: SentCommands) -> None:
        """The dome cannot be closed until it has opened."""

        opening = asyncio.create_task(enclosure.open())
        await asyncio.sleep(10)
        await enclosure.close()
        assert opening.done()
        assert sent.matching("dome open", "dome close") == [
            "lvmecp dome open",
            "lvmecp dome close",
        ]


class TestNotAllowed:
    @pytest.mark.parametrize("method", ["open", "close"])
    @pytest.mark.parametrize(
        "labels",
        [
            {"DRIVE_ENABLED"},
            {"DRIVE_AVAILABLE", "DRIVE_ERROR"},
            {"DRIVE_AVAILABLE", "UNKNOWN"},
        ],
    )
    async def test_drive(
        self,
        enclosure: Enclosure,
        lvm: SimulatedLVM,
        sent: SentCommands,
        method: str,
        labels: set[str],
    ) -> None:
        """The state of the drive does not allow to move it."""

        lvm.dome = labels
        with pytest.raises(GortEnclosureError, match="Not allowed to move") as err:
            await getattr(enclosure, method)()
        assert err.value.error_code == ErrorCode.ENCLOSURE_ERROR
        assert sent.matching("dome open", "dome close") == []

    @pytest.mark.parametrize("method", ["open", "close"])
    async def test_local(
        self,
        enclosure: Enclosure,
        lvm: SimulatedLVM,
        sent: SentCommands,
        method: str,
    ) -> None:
        """Nothing can move in local mode. The message is the same for both."""

        lvm.dome = {"DRIVE_AVAILABLE"}
        lvm.safety.add("LOCAL")
        with pytest.raises(GortEnclosureError, match="Cannot open the enclosure") as e:
            await getattr(enclosure, method)()
        assert e.value.error_code == ErrorCode.ENCLOSURE_IN_LOCAL
        assert sent.matching("dome open", "dome close") == []

    async def test_bypass_local(
        self, enclosure: Enclosure, lvm: SimulatedLVM, gort_client: Gort
    ) -> None:
        gort_client.config["enclosure"]["bypass_local_mode"] = True
        lvm.safety.add("LOCAL")
        assert not await enclosure.is_local()
        await enclosure.open()
        assert "OPEN" in lvm.dome

    async def test_local_unknown(
        self, enclosure: Enclosure, sent: SentCommands
    ) -> None:
        """If the state is not known, it does not move."""

        sent.reply("lvmecp status", {"dome_status_labels": "CLOSED"})
        with pytest.raises(GortEnclosureError, match="if enclosure is in local"):
            await enclosure.open()
        with pytest.raises(GortEnclosureError, match="door status"):
            await enclosure.get_door_status()

    async def test_e_stops(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        """The e-stops are not checked. The command should fail in the ECP."""

        lvm.safety.add("E_STOP")
        await enclosure.open()
        assert "OPEN" in lvm.dome

    async def test_park_local(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        lvm.mounts["sci"].update(altitude_degs=50.0)
        lvm.safety.add("LOCAL")
        with pytest.raises(GortTelescopeError, match="local mode"):
            await enclosure._park_telescopes()


class TestClose:
    @pytest.fixture(autouse=True)
    def dome_open(self, lvm: SimulatedLVM) -> None:
        lvm.dome = {"OPEN", "DRIVE_AVAILABLE"}

    async def test_close(
        self,
        enclosure: Enclosure,
        lvm: SimulatedLVM,
        sent: SentCommands,
        events: SimulatedEvents,
    ) -> None:
        await enclosure.close()
        assert "CLOSED" in lvm.dome
        assert sent.matching("dome close") == ["lvmecp dome close"]
        assert events.names == ["DOME_CLOSING", "DOME_CLOSED"]

    async def test_overcurrent(self, enclosure: Enclosure, sent: SentCommands) -> None:
        await enclosure.close(mode="overcurrent")
        assert sent.matching("dome close") == ["lvmecp dome close --overcurrent"]

    async def test_already_closed(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """If it is already closed, the command is only sent with ``force``."""

        lvm.dome = {"CLOSED", "DRIVE_AVAILABLE"}
        await enclosure.close()
        assert sent.matching("dome close") == []
        await enclosure.close(force=True)
        assert sent.matching("dome close") == ["lvmecp dome close --force"]

    async def test_moving(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        """While it moves it is neither open nor closed."""

        lvm.dome = {"OPEN", "CLOSED", "MOVING"}
        assert not await enclosure.is_open()
        assert not await enclosure.is_closed()

    async def test_park_fails(
        self,
        enclosure: Enclosure,
        lvm: SimulatedLVM,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        """Does not close if the position of the telescopes is unknown."""

        lvm.mounts["sci"].update(altitude_degs=50.0)
        sent.fail("lvm.sci.pwi goto")

        with pytest.raises(GortEnclosureError, match="Not closing without knowing"):
            await enclosure.close()
        assert "OPEN" in lvm.dome

        await enclosure.close(force=True)
        assert "CLOSED" in lvm.dome
        assert "WARNING (enclosure) Closing dome because force=True" in logs


class TestStatus:
    async def test_status(self, enclosure: Enclosure, sent: SentCommands) -> None:
        await enclosure.status()
        assert "--no-registers" in sent[0]
        await enclosure.status(get_registers=True)
        assert "--no-registers" not in sent[1]

    async def test_retries(self, enclosure: Enclosure, sent: SentCommands) -> None:
        sent.fail("lvmecp status", times=2)
        await enclosure.status()
        assert len(sent) == 3

    async def test_door(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        status = {"door_closed": True, "door_locked": True, "local": False}
        assert await enclosure.get_door_status() == status

        lvm.safety = {"DOOR_CLOSED", "LOCAL"}
        status = {"door_closed": True, "door_locked": False, "local": True}
        assert await enclosure.get_door_status() == status

    async def test_stop(
        self, enclosure: Enclosure, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        opening = asyncio.create_task(enclosure.open())
        await asyncio.sleep(10)
        await enclosure.stop()
        with pytest.raises(RemoteCommandError):
            await opening
        assert "POSITION_UNKNOWN" in lvm.dome

    async def test_restart(self, enclosure: Enclosure, api: SimulatedAPI) -> None:
        await enclosure.restart()
        assert api.requests[0] == "GET /kubernetes/deployments/lvmecp/restart"

    @bug("restart() does not return whether it worked, contrary to the device sets")
    async def test_restart_result(self, enclosure: Enclosure) -> None:
        result: Any = await enclosure.restart()
        assert result is True


class TestLights:
    async def test_lights(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        light = enclosure.lights.telescope_red
        await light.on()
        assert lvm.lights == {"TELESCOPE_RED"}
        assert await light.status()
        await light.toggle()
        assert not await light.status()
        assert "telescope_red" in repr(enclosure.lights)

    async def test_no_change(self, enclosure: Enclosure, sent: SentCommands) -> None:
        """If the light is already in the desired state it only asks for the status."""

        await enclosure.lights.telescope_red.off()
        assert sent == ["lvmecp lights status"]

    async def test_all_off(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        lvm.lights = {"TELESCOPE_RED", "TELESCOPE_BRIGHT", "UTILITIES_ROOM"}
        await enclosure.lights.dome_all_off()
        assert lvm.lights == {"UTILITIES_ROOM"}

    async def test_no_status(self, enclosure: Enclosure, sent: SentCommands) -> None:
        sent.reply("lvmecp lights status", {})
        with pytest.raises((GortEnclosureError, KeyError)):
            await enclosure.lights.telescope_red.status()


class TestEStops:
    async def test_e_stops(self, enclosure: Enclosure, lvm: SimulatedLVM) -> None:
        assert not await enclosure.e_stops.status()
        await enclosure.e_stops.trigger()
        assert await enclosure.e_stops.status()
        await enclosure.e_stops.reset()
        assert "E_STOP" not in lvm.safety

    async def test_fails(self, enclosure: Enclosure, sent: SentCommands) -> None:
        sent.fail("lvmecp emergency-stop")
        with pytest.raises(GortEnclosureError, match="failed to trigger"):
            await enclosure.e_stops.trigger()
        assert len(sent) == 3

        sent.fail("lvmecp engineering-mode reset-e-stops")
        with pytest.raises(GortEnclosureError, match="failed to reset"):
            await enclosure.e_stops.reset()

    @bug("if the ECP does not report the safety status, the e-stops look released")
    async def test_unknown(self, enclosure: Enclosure, sent: SentCommands) -> None:
        sent.reply("lvmecp status", {"dome_status_labels": "CLOSED"})
        with pytest.raises(GortEnclosureError, match="status of the e-stops"):
            await enclosure.e_stops.status()
