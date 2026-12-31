#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_telescope.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.devices.telescope import MoTanDevice
from gort.exceptions import ErrorCode, GortTelescopeError, RemoteCommandError

from ..services import SimulatedEvents
from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from gort.devices.telescope import FibSel, Telescope, TelescopeSet

    from ..conftest import LogRecorder


PWI = "lvm.sci.pwi"
KM = "lvm.sci.km"


@pytest.fixture()
def sci(gort_client: Gort) -> Telescope:
    """The science telescope, homed."""

    telescope = gort_client.telescopes.sci
    telescope.is_homed = True
    return telescope


@pytest.fixture()
def telescopes(gort_client: Gort) -> TelescopeSet:
    """The telescopes, homed."""

    for telescope in gort_client.telescopes.values():
        telescope.is_homed = True
    return gort_client.telescopes


@pytest.fixture()
def fibsel(gort_client: Gort) -> FibSel:
    fibsel = gort_client.telescopes.spec.fibsel
    assert fibsel is not None
    return fibsel


class TestState:
    def test_devices(self, gort_client: Gort) -> None:
        telescopes = gort_client.telescopes
        assert telescopes.sci.km is not None and telescopes.sci.has_kmirror
        assert telescopes.sci.fibsel is None
        assert telescopes.spec.km is None and not telescopes.spec.has_kmirror
        assert telescopes.spec.fibsel is not None
        assert telescopes.sci.guider is gort_client.guiders.sci

    async def test_homed(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        """If the axes are enabled when ``gort`` starts, it is considered homed."""

        assert not gort_client.telescopes.sci.is_homed
        lvm.mounts["sci"]["is_enabled"] = True
        await gort_client.telescopes.init()
        assert gort_client.telescopes.sci.is_homed
        assert not gort_client.telescopes.spec.is_homed

    async def test_ready(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        assert not await sci.is_ready()
        await sci.initialise()
        assert await sci.is_ready()
        lvm.mounts["sci"]["is_connected"] = False
        assert not await sci.is_ready()

    @pytest.mark.parametrize(
        "status,parked",
        [
            ({}, True),
            ({"is_enabled": True}, False),
            ({"is_tracking": True}, False),
            ({"is_slewing": True}, False),
            ({"altitude_degs": -56, "azimuth_degs": 94}, True),
            ({"altitude_degs": -54}, False),
            ({"azimuth_degs": 96}, False),
        ],
    )
    async def test_parked(
        self, sci: Telescope, lvm: SimulatedLVM, status: dict[str, Any], parked: bool
    ) -> None:
        """The axes must be disabled, at less than 5 degrees from the position."""

        lvm.mounts["sci"].update(status)
        assert await sci.is_parked() == parked


class TestGoto:
    async def test_radec(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        await sci.goto_coordinates(ra=150, dec=-30, pa=20)

        assert sent.matching("goto") == [f"{PWI} gotoRaDecJ2000 10.0 -30.0"]
        slew = sent.matching("slewStart")[0]
        assert slew.startswith(f"{KM} slewStart")
        assert slew.endswith("10.0 -30")
        assert "--offset_angle 20" in slew
        assert lvm.mounts["sci"]["is_enabled"]
        assert lvm.mounts["sci"]["is_tracking"]

    @pytest.mark.parametrize("tracking", [True, False])
    async def test_altaz(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM, tracking: bool
    ) -> None:
        """In alt/az it does not move the K-mirror nor track, by default."""

        await sci.goto_coordinates(alt=60, az=90, altaz_tracking=tracking)
        assert sent.matching("goto") == [f"{PWI} gotoAltAzJ2000 60 90"]
        assert sent.to(KM) == []
        assert lvm.mounts["sci"]["is_tracking"] == tracking

    async def test_kmirror(self, sci: Telescope, sent: SentCommands) -> None:
        await sci.goto_coordinates(ra=150, dec=-30, kmirror=False)
        assert sent.to(KM) == []
        await sci.goto_coordinates(
            ra=150, dec=-30, kmirror_kwargs={"stop_degs_before": 1.5}
        )
        assert "--offset_angle -1.5" in sent.matching("slewStart")[0]

    @pytest.mark.parametrize(
        "ra,dec,command",
        [(400, -30, "24.0 -30.0"), (-10, -100, "0.0 -90.0")],
    )
    async def test_clipped(
        self, sci: Telescope, sent: SentCommands, ra: float, dec: float, command: str
    ) -> None:
        """Coordinates out of range are clipped. RA is not wrapped."""

        await sci.goto_coordinates(ra=ra, dec=dec)
        assert command in sent.matching("gotoRaDec")[0]

    async def test_not_homed(
        self, gort_client: Gort, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sci = gort_client.telescopes.sci
        await sci.goto_coordinates(alt=60, az=90)
        assert sent.matching("findHome", "goto") == [
            f"{PWI} findHome",
            f"{PWI} gotoAltAzJ2000 60 90",
        ]
        assert sci.is_homed
        assert "WARNING (sci) Telescope is not homed. Homing now." in logs

    async def test_local(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        lvm.safety.add("LOCAL")
        for coro in [
            sci.goto_coordinates(ra=0, dec=0),
            sci.goto_named_position("zenith"),
        ]:
            with pytest.raises(GortTelescopeError, match="local mode") as err:
                await coro
            assert err.value.error_code == ErrorCode.CANNOT_MOVE_LOCAL_MODE
        assert sent.to(PWI) == []

        await sci.goto_coordinates(alt=60, az=90, force=True)
        assert lvm.mounts["sci"]["altitude_degs"] == 60

    @pytest.mark.parametrize("coords", [{}, {"ra": 1}, {"alt": 1}])
    async def test_invalid(self, sci: Telescope, coords: dict[str, Any]) -> None:
        with pytest.raises(GortTelescopeError, match="Invalid coordinates"):
            await sci.goto_coordinates(**coords)

    async def test_both(self, sci: Telescope) -> None:
        with pytest.raises(AssertionError, match="Invalid input"):
            await sci.goto_coordinates(ra=1, dec=1, alt=1, az=1)

    async def test_retries(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """If the final position is not correct, it retries once."""

        lvm.mount_error["sci"] = 1

        def second_command() -> None:
            if len(sent.matching("goto")) == 2:
                lvm.mount_error["sci"] = 0

        sent.on(f"{PWI} goto", second_command)
        await sci.goto_coordinates(ra=150, dec=-30)
        assert len(sent.matching("goto")) == 2

    async def test_not_reached(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """After the second attempt the axes are disabled."""

        lvm.mount_error["sci"] = 1
        with pytest.raises(GortTelescopeError, match="failed to reach") as err:
            await sci.goto_coordinates(alt=60, az=90)
        error_code = ErrorCode.FAILED_REACHING_COMMANDED_POSITION
        assert err.value.error_code == error_code
        assert len(sent.matching("goto")) == 2
        assert not lvm.mounts["sci"]["is_enabled"]

    async def test_tolerance(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        lvm.mount_error["sci"] = 0.4
        await sci.goto_coordinates(alt=60, az=90)


class TestNamedPositions:
    async def test_position(self, telescopes: TelescopeSet, sent: SentCommands) -> None:
        await telescopes.goto_named_position("calibration")
        assert sent.matching("goto") == [
            "lvm.sci.pwi gotoAltAzJ2000 70.804 130.183",
            "lvm.spec.pwi gotoAltAzJ2000 56.414 252.558",
            "lvm.skye.pwi gotoAltAzJ2000 31.903 263.417",
            "lvm.skyw.pwi gotoAltAzJ2000 42.311 101.327",
        ]

    async def test_radec(self, sci: Telescope, sent: SentCommands) -> None:
        sci.config["named_positions"]["star"] = {"all": {"ra": 30, "dec": 10}}
        await sci.goto_named_position("star")
        assert sent.matching("goto") == [f"{PWI} gotoRaDecJ2000 2.0 10.0"]

    async def test_invalid(self, telescopes: TelescopeSet) -> None:
        positions = telescopes.sci.config["named_positions"]
        positions["other"] = {"spec": {"alt": 1, "az": 1}}
        positions["empty"] = {"all": {}}

        for name, error in [
            ("nope", "Invalid named position 'nope'"),
            ("other", "Cannot find position data"),
            ("empty", "coordinates found"),
        ]:
            with pytest.raises(GortTelescopeError, match=error) as err:
                await telescopes.sci.goto_named_position(name)
            assert err.value.error_code == ErrorCode.INVALID_TELESCOPE_POSITION

        with pytest.raises(GortTelescopeError, match="named position 'nope'"):
            await telescopes.goto_named_position("nope")


class TestPark:
    async def test_park(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        lvm.mounts["sci"].update(altitude_degs=60.0)
        await sci.park()
        assert sent.matching("goto", "setEnabled", "moveAbsolute") == [
            f"{PWI} setEnabled 1",
            f"{PWI} gotoAltAzJ2000 -60 90",
            f"{PWI} setEnabled 0",
            f'{KM} moveAbsolute 90 "deg"',
        ]
        assert await sci.is_parked()
        # It needs to be homed before it moves again.
        assert not sci.is_homed

    async def test_options(self, sci: Telescope, sent: SentCommands) -> None:
        await sci.park(alt_az=(10, 20), disable=False, kmirror=False)
        assert sent.matching("goto") == [f"{PWI} gotoAltAzJ2000 10 20"]
        assert sent.matching("setEnabled 0", KM) == []

        sent.clear()
        await sci.park(use_pw_park=True)
        assert sent.matching("park", "goto") == [f"{PWI} park"]

    async def test_local(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        lvm.safety.add("LOCAL")
        with pytest.raises(GortTelescopeError, match="local mode"):
            await sci.park()

    async def test_local_force(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        lvm.safety.add("LOCAL")
        await sci.park(force=True)
        assert await sci.is_parked()

    async def test_local_force_not_homed(
        self, sci: Telescope, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """The telescopes are never homed in local mode."""

        sci.is_homed = False
        lvm.safety.add("LOCAL")
        with pytest.raises(GortTelescopeError, match="Cannot home in local mode"):
            await sci.park(force=True)
        assert sent.matching("goto", "findHome", KM) == []


class TestHome:
    async def test_home(
        self, gort_client: Gort, sent: SentCommands, lvm: SimulatedLVM, clock: Clock
    ) -> None:
        t0 = clock.elapsed
        await gort_client.telescopes.sci.home()
        assert sent.to(PWI)[-1] == "findHome"
        assert lvm.motors[KM]["homed"] == 1
        assert lvm.motors["lvm.sci.foc"]["homed"] == 0
        assert gort_client.telescopes.sci.is_homed
        assert clock.elapsed - t0 >= 15

    async def test_all(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        await gort_client.telescopes.home(
            home_telescopes=False, home_fibsel=True, home_focusers=True
        )
        assert sent.matching("findHome") == []
        homed = [name for name, motor in lvm.motors.items() if motor["homed"]]
        assert sorted(homed) == [
            *["lvm.sci.foc", "lvm.sci.km", "lvm.skye.foc", "lvm.skye.km"],
            *["lvm.skyw.foc", "lvm.skyw.km", "lvm.spec.fibsel", "lvm.spec.foc"],
        ]

    async def test_local(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        lvm.safety.add("LOCAL")
        with pytest.raises(GortTelescopeError, match="Cannot home in local mode"):
            await gort_client.telescopes.sci.home()
        await asyncio.sleep(20)
        assert sent.matching("moveToHome") == []

    async def test_initialise(self, gort_client: Gort, sent: SentCommands) -> None:
        await gort_client.telescopes.sci.initialise(home=True)
        assert "lvm.sci.pwi findHome" in sent
        await gort_client.telescopes.initialise()
        assert len(sent.matching("setConnected 1")) == 4


class TestOffset:
    async def test_offset(self, sci: Telescope, sent: SentCommands) -> None:
        await sci.offset(ra=10, dec=-5)
        await sci.offset(axis0=1, axis1=2)
        assert sent.matching("offset") == [
            f"{PWI} offset --ra_add_arcsec 10 --dec_add_arcsec -5",
            f"{PWI} offset --axis0_add_arcsec 1 --axis1_add_arcsec 2",
        ]

    async def test_invalid(self, sci: Telescope) -> None:
        with pytest.raises(GortTelescopeError, match="at the same time"):
            await sci.offset(ra=1, axis0=1)
        with pytest.raises(GortTelescopeError, match="No offsets"):
            await sci.offset()

    @pytest.mark.parametrize(
        "axis,message",
        [("ra", "RA"), ("dec", "Dec"), ("axis0", "axis0"), ("axis1", "axis1")],
    )
    async def test_one(
        self,
        sci: Telescope,
        sent: SentCommands,
        logs: LogRecorder,
        axis: str,
        message: str,
    ) -> None:
        kwargs: dict[str, float] = {axis: 1}
        await sci.offset(**kwargs)
        assert sent.matching("offset") == [f"{PWI} offset --{axis}_add_arcsec 1"]
        assert any(f"Offsetting {message}=1.000." in log for log in logs.messages)


class TestSet:
    async def test_goto(self, telescopes: TelescopeSet, sent: SentCommands) -> None:
        """The PA is inverted for the K-mirror."""

        await telescopes.goto(
            sci=(15, 10, 20),
            spec=(30, 10),
            skye=(45, 10),
            skyw=(60, 10),
            sci_km_stop_degs_before=1,
        )
        assert [cmd.split(" ", 1)[1] for cmd in sent.matching("gotoRa")] == [
            f"gotoRaDecJ2000 {hour}.0 10.0" for hour in [1, 2, 3, 4]
        ]
        assert "--offset_angle -21" in next(
            cmd for cmd in sent.matching("slewStart") if cmd.startswith(KM)
        )

    async def test_goto_no_pa(
        self, telescopes: TelescopeSet, sent: SentCommands
    ) -> None:
        await telescopes.goto()
        assert sent.matching("goto") == []
        await telescopes.goto(sci=(15, 10))
        assert len(sent.matching("goto")) == 1

    async def test_goto_local(
        self, telescopes: TelescopeSet, lvm: SimulatedLVM
    ) -> None:
        lvm.safety.add("LOCAL")
        with pytest.raises(GortTelescopeError, match="cannot move telescopes in local"):
            await telescopes.goto(sci=(15, 10))

    @pytest.mark.parametrize("sci", [(15, 10), (15, 10, 20)])
    async def test_goto_force(
        self,
        telescopes: TelescopeSet,
        lvm: SimulatedLVM,
        sent: SentCommands,
        sci: tuple[float, float] | tuple[float, float, float],
    ) -> None:
        lvm.safety.add("LOCAL")
        await telescopes.goto(
            sci=sci, spec=(30, 10), skye=(45, 10), skyw=(60, 10), force=True
        )
        assert len(sent.matching("gotoRa")) == 4

    async def test_all(self, telescopes: TelescopeSet, sent: SentCommands) -> None:
        await telescopes.goto_coordinates_all(alt=60, az=90)
        assert len(sent.matching("gotoAltAzJ2000 60 90")) == 4
        await telescopes.stop()
        assert len(sent.matching("pwi stop")) == 4
        await telescopes.park()
        assert len(sent.matching("setEnabled 0")) == 4


class TestRestart:
    async def test_restart(
        self, telescopes: TelescopeSet, api: SimulatedAPI, lvm: SimulatedLVM
    ) -> None:
        await telescopes.restart()
        restarts = [name for name in api.requests if name.endswith("/restart")]
        assert len(restarts) == 5
        assert all(motor["homed"] == 1 for motor in lvm.motors.values())

    async def test_fails(
        self,
        telescopes: TelescopeSet,
        api: SimulatedAPI,
        sent: SentCommands,
        logs: LogRecorder,
    ) -> None:
        api.deployments.remove("lvmtan")
        await telescopes.restart()
        assert sent.matching("findHome", "moveToHome") == []
        assert "Some deployments failed to restart. Not homing devices." in logs

    async def test_tan(
        self, telescopes: TelescopeSet, api: SimulatedAPI, lvm: SimulatedLVM
    ) -> None:
        await telescopes.restart_lvmtan()
        assert api.requests == ["GET /kubernetes/deployments/lvmtan/restart"]
        assert lvm.motors["lvm.sci.foc"]["homed"] == 1
        # The position of the focuser is restored.
        assert lvm.motors["lvm.sci.foc"]["Position"] == 35


class TestMoTan:
    async def test_not_reachable(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        lvm.motors[KM]["Reachable"] = False
        assert sci.km is not None
        with pytest.raises(GortTelescopeError, match="is not reachable") as err:
            await sci.km.slew(1, 1)
        assert err.value.error_code == ErrorCode.MOTAN_DEVICE_NOT_REACHABLE
        assert err.value.payload == {"telescope": "sci", "device": "kmirror"}

    async def test_stop(
        self, sci: Telescope, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """Stops it if it is moving."""

        assert sci.km is not None
        await sci.km.stop()
        assert sent.matching("stop", "slewStop") == []

        lvm.motors[KM]["Moving"] = True
        await sci.km.stop()
        assert sent.matching("stop", "slewStop") == [f"{KM} slewStop", f"{KM} stop"]

        sent.clear()
        await sci.focuser.stop(force=True)
        assert sent.matching("stop", "slewStop") == ["lvm.sci.foc stop"]

    async def test_cannot_stop(
        self, sci: Telescope, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        assert sci.km is not None
        sent.reply(f"{KM} isMoving", {"Moving": True})
        with pytest.raises(GortTelescopeError, match="Failed to stop") as err:
            await sci.km.stop()
        assert err.value.error_code == ErrorCode.MOTAN_DEVICE_CANNOT_STOP
        assert len(sent.matching(f"{KM} stop")) == 3

    async def test_delay(
        self, sci: Telescope, clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for delay in [3, {"sci": 3}]:
            monkeypatch.setattr(type(sci.focuser), "SLEW_DELAY", delay)
            t0 = clock.elapsed
            await sci.focuser.slew_delay()
            assert clock.elapsed - t0 == pytest.approx(3)

    async def test_status(self, sci: Telescope) -> None:
        assert (await sci.focuser.status()).get("Position") == 35

    def test_invalid_type(self, sci: Telescope, gort_client: Gort) -> None:
        class Other(MoTanDevice):
            device_type = "other"

        with pytest.raises(GortTelescopeError, match="invalid device type"):
            Other(gort_client, sci)


class TestKMirror:
    @pytest.mark.parametrize(
        "angle,sent_angle", [(10, 10), (190, -170), (-190, 170), (370, 10), (180, 180)]
    )
    async def test_angle(
        self, sci: Telescope, sent: SentCommands, angle: float, sent_angle: float
    ) -> None:
        """The offset angle is converted to the range (-180, 180]."""

        assert sci.km is not None
        await sci.km.slew(15, 10, offset_angle=angle)
        command = sent.matching("slewStart")[0]
        assert f"--offset_angle {sent_angle}" in command

    @pytest.mark.parametrize(
        "field_angle,sent_angle", [(-10, "238.5"), (-90, "-121.5")]
    )
    async def test_limits(
        self,
        sci: Telescope,
        sent: SentCommands,
        logs: LogRecorder,
        monkeypatch: pytest.MonkeyPatch,
        field_angle: float,
        sent_angle: str,
    ) -> None:
        """Uses the equivalent angle, but only if the requested one is not reachable.

        The limits are checked after applying ``stop_degs_before``.

        """

        monkeypatch.setattr(
            "gort.transforms.calculate_field_angle", lambda *_, **__: field_angle
        )

        assert sci.km is not None
        await sci.km.slew(15, 10, offset_angle=-120, stop_degs_before=1.5)
        assert f"--offset_angle {sent_angle}" in sent.matching("slewStart")[0]
        assert ("outside the k-mirror limits" in logs) == (sent_angle == "238.5")

    async def test_limits_error(
        self,
        sci: Telescope,
        sent: SentCommands,
        logs: LogRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the position cannot be calculated, sends the requested angle."""

        def calculate_field_angle(*_: Any, **__: Any) -> float:
            raise ValueError("It failed.")

        monkeypatch.setattr(
            "gort.transforms.calculate_field_angle", calculate_field_angle
        )

        assert sci.km is not None
        await sci.km.slew(15, 10, offset_angle=-120)
        assert "--offset_angle -120" in sent.matching("slewStart")[0]
        assert "WARNING (sci.km) Cannot check the limits of the k-mirror" in logs

    async def test_not_track(
        self, sci: Telescope, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """Without coordinates uses the current ones of the telescope."""

        assert sci.km is not None
        lvm.mounts["sci"].update(ra_j2000_hours=3.0, dec_j2000_degs=-20.0)
        await sci.km.slew(track=False)
        assert sent.matching("slewStart")[0].endswith("3.0 -20.0")
        assert not lvm.motors[KM]["Moving"]

    async def test_move(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        assert sci.km is not None
        await sci.km.move(45)
        assert lvm.motors[KM]["Position"] == 45


class TestFocuser:
    async def test_home(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        """The previous position is restored."""

        await sci.focuser.move(40)
        await sci.focuser.home()
        assert lvm.motors["lvm.sci.foc"]["Position"] == 40

    async def test_home_nan(self, sci: Telescope, lvm: SimulatedLVM) -> None:
        lvm.motors["lvm.sci.foc"]["Position"] = float("nan")
        await sci.focuser.home()
        assert lvm.motors["lvm.sci.foc"]["Position"] == 0


class TestFibSel:
    async def test_position(self, fibsel: FibSel, lvm: SimulatedLVM) -> None:
        motor = lvm.motors["lvm.spec.fibsel"]
        await fibsel.move_to_position("P1-1")
        assert motor["Position"] == 1650
        await fibsel.move_to_position(100, rehome=True)
        assert motor["Position"] == 100
        assert motor["homed"] == 1
        await fibsel.move_relative(500)
        assert motor["Position"] == 600

    async def test_invalid(self, fibsel: FibSel) -> None:
        assert len(fibsel.list_positions()) == 24
        with pytest.raises(GortTelescopeError, match="Cannot find position 'P3-1'"):
            await fibsel.move_to_position("P3-1")

    async def test_rehomes(
        self,
        fibsel: FibSel,
        sent: SentCommands,
        lvm: SimulatedLVM,
        events: SimulatedEvents,
    ) -> None:
        """If the movement fails (three times) it homes and tries again."""

        sent.fail("lvm.spec.fibsel moveAbsolute", times=3)
        await fibsel.move_to_position("P1-1")
        assert lvm.motors["lvm.spec.fibsel"]["homed"] == 1
        assert lvm.motors["lvm.spec.fibsel"]["Position"] == 1650
        assert events.names == ["UNEXPECTED_FIBSEL_REHOME"]

    async def test_relative_after_homing(
        self, fibsel: FibSel, sent: SentCommands, lvm: SimulatedLVM
    ) -> None:
        """After homing, a relative movement starts from the home position."""

        await fibsel.move_to_position("P1-1")
        sent.fail("lvm.spec.fibsel moveRelative", times=3)
        await fibsel.move_relative(500)
        assert lvm.motors["lvm.spec.fibsel"]["Position"] == 500

    async def test_fails(self, fibsel: FibSel, sent: SentCommands) -> None:
        sent.fail("lvm.spec.fibsel moveAbsolute")
        with pytest.raises(RemoteCommandError):
            await fibsel.move_to_position("P1-1")
        assert len(sent.matching("moveToHome")) == 1

    async def test_home_after(
        self, fibsel: FibSel, lvm: SimulatedLVM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Optionally it homes when it has not been homed in some time."""

        monkeypatch.setattr(fibsel, "HOME_AFTER", 100)
        await fibsel.move_to_position("P1-1")
        await fibsel.move_to_position("P1-2")
        assert lvm.motors["lvm.spec.fibsel"]["homed"] == 1
        await asyncio.sleep(100)
        await fibsel.move_to_position("P1-3")
        assert lvm.motors["lvm.spec.fibsel"]["homed"] == 2
