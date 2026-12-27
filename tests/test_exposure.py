#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_exposure.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import pathlib

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.enums import Event
from gort.exceptions import GortSpecError
from gort.exposure import Exposure

from .markers import bug
from .services import SimulatedDatabase, SimulatedEvents
from .simulation import Clock, SentCommands, SimulatedLVM


if TYPE_CHECKING:
    from .conftest import LogRecorder


@pytest.fixture()
def exposure(gort_client: Gort) -> Exposure:
    return Exposure(gort_client, object="M42")


class TestExposure:
    async def test_expose(
        self,
        exposure: Exposure,
        lvm: SimulatedLVM,
        clock: Clock,
        gort_client: Gort,
    ) -> None:
        t0 = clock.elapsed
        assert await exposure.expose(100) is exposure

        assert exposure.done() and exposure.result() is exposure
        assert not exposure.error and not exposure.reading
        assert clock.elapsed - t0 == pytest.approx(155, abs=2)
        assert lvm.exposures[0]["seqno"] == 100
        assert lvm.exposures[0]["header"] == {"OBJECT": "M42"}
        assert gort_client.specs.last_exposure is exposure
        assert len(exposure.get_files()) == 9
        assert repr(exposure) == (
            "<Exposure (exp_no=100, flavour=object, object='M42' error=False, "
            "reading=False, done=True)>"
        )

    async def test_async_readout(self, exposure: Exposure, clock: Clock) -> None:
        t0 = clock.elapsed
        await exposure.expose(100, async_readout=True)
        assert clock.elapsed - t0 == pytest.approx(100, abs=2)
        assert exposure.reading and not exposure.done()
        await exposure
        assert not exposure.reading

    @pytest.mark.parametrize(
        "flavour,init_object,header,expected",
        [
            ("object", None, None, ""),
            ("arc", None, None, "arc"),
            ("arc", "Lamp", None, "Lamp"),
            ("arc", "Lamp", {"OBJECT": "Header"}, "Header"),
        ],
    )
    async def test_object(
        self,
        gort_client: Gort,
        lvm: SimulatedLVM,
        flavour: str,
        init_object: str | None,
        header: dict | None,
        expected: str,
    ) -> None:
        exposure = Exposure(gort_client, flavour=flavour, object=init_object)
        await exposure.expose(1, header=header)
        assert lvm.exposures[0]["header"]["OBJECT"] == expected

    async def test_header_not_modified(self, exposure: Exposure) -> None:
        header: dict[str, Any] = {"A": 1}
        await exposure.expose(1, header=header, object="Name")
        assert header == {"A": 1}

    async def test_object_not_reused(
        self, gort_client: Gort, lvm: SimulatedLVM
    ) -> None:
        """The same header can be used in exposures of different objects."""

        header: dict[str, Any] = {"A": 1}
        for name in ["M42", "M43"]:
            await gort_client.specs.expose(1, header=header, object=name)

        objects = [exp["header"]["OBJECT"] for exp in lvm.exposures]
        assert objects == ["M42"] * 3 + ["M43"] * 3

    async def test_devices(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        """Only exposes some of the spectrographs."""

        lvm.spec_status["sp3"] = {"ERROR"}
        exposure = Exposure(gort_client, exp_no=10, specs=["sp1"])
        task = asyncio.create_task(exposure.expose(1))
        await asyncio.sleep(2)
        lvm.spec_status["sp3"] = {"IDLE"}
        await task
        assert [exp["spec"] for exp in lvm.exposures] == ["sp1"]
        assert len(exposure.get_files()) == 3

    async def test_invalid(self, gort_client: Gort, exposure: Exposure) -> None:
        with pytest.raises(GortSpecError, match="invalid flavour"):
            Exposure(gort_client, flavour="science")
        with pytest.raises(GortSpecError, match="exposure time required"):
            await exposure.expose()

    @pytest.mark.parametrize(
        "labels,error", [({"READING"}, "not IDLE"), ({"IDLE", "ERROR"}, "ERROR status")]
    )
    async def test_not_idle(
        self, exposure: Exposure, lvm: SimulatedLVM, labels: set[str], error: str
    ) -> None:
        lvm.spec_status["sp2"] = labels
        with pytest.raises(GortSpecError, match=error):
            await exposure.expose(1)

    async def test_waits(self, gort_client: Gort, exposure: Exposure) -> None:
        await exposure.expose(1, async_readout=True)
        await Exposure(gort_client).expose(1)
        assert exposure.done()

    async def test_progress(self, exposure: Exposure) -> None:
        """The timer is stopped when the exposure ends."""

        task = asyncio.create_task(exposure.expose(5, show_progress=True))
        await asyncio.sleep(3)
        assert exposure._progress is not None
        assert exposure._progress.tasks[0].completed == 3
        await asyncio.sleep(10)
        assert exposure._progress.tasks[1].visible
        await task
        assert exposure._progress is None and exposure._timer_task is None


class TestHooks:
    async def test_order(self, exposure: Exposure, lvm: SimulatedLVM) -> None:
        called = []

        async def starts() -> None:
            called.append(("starts", len(lvm.exposures)))

        async def pre_readout(header: dict) -> None:
            called.append(("pre-readout", len(lvm.exposures)))
            header["KEY"] = 1

        async def post_readout(exp: Exposure) -> None:
            called.append(("post-readout", exp.exp_no))

        exposure.hooks["exposure-starts"].append(starts)  # ty: ignore[invalid-argument-type]
        exposure.hooks["pre-readout"].append(pre_readout)
        exposure.hooks["post-readout"].append(post_readout)
        await exposure.expose(1)
        await asyncio.sleep(0.1)

        assert called == [("starts", 0), ("pre-readout", 3), ("post-readout", 100)]
        assert lvm.exposures[0]["header"]["KEY"] == 1

    async def test_function(self, exposure: Exposure) -> None:
        """A coroutine instead of a list of them is also accepted."""

        called = []

        async def starts() -> None:
            called.append(1)

        exposure.hooks["exposure-starts"] = starts  # ty: ignore[invalid-assignment]
        await exposure._call_hook("exposure-starts")
        assert called == [1]

        exposure.hooks["exposure-starts"] = 1  # ty: ignore[invalid-assignment]
        with pytest.raises(ValueError, match="Invalid hook functions"):
            await exposure._call_hook("exposure-starts")
        with pytest.raises(ValueError, match="Invalid hook 'nope'"):
            await exposure._call_hook("nope")

    async def test_pre_readout_fails(
        self, exposure: Exposure, lvm: SimulatedLVM
    ) -> None:
        """If the hook fails, the exposure is never read."""

        async def pre_readout(_: dict) -> None:
            raise ValueError("Hook failed")

        exposure.hooks["pre-readout"].append(pre_readout)
        with pytest.raises(GortSpecError, match="Hook failed"):
            await exposure.expose(1)
        assert lvm.spec_status["sp1"] == {"READOUT_PENDING"}


class TestErrors:
    async def test_expose_fails(self, exposure: Exposure, sent: SentCommands) -> None:
        sent.fail("lvmscp.sp2 expose")
        with pytest.raises(GortSpecError, match="exposure failed with error"):
            await exposure.expose(1)
        assert exposure.error and exposure.done()

    async def test_does_not_raise(
        self, exposure: Exposure, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sent.fail("lvmscp.sp2 expose")
        assert (await exposure.expose(1, raise_on_error=False)).error
        assert "WARNING (SpectrographSet) Exposure failed with error" in logs

    async def test_timeout(self, exposure: Exposure, sent: SentCommands) -> None:
        sent.block("lvmscp.sp2 expose")
        with pytest.raises(GortSpecError, match="timed out"):
            await exposure.expose(10)

    async def test_read_fails(self, exposure: Exposure, sent: SentCommands) -> None:
        sent.fail("lvmscp.sp2 read")
        with pytest.raises(GortSpecError, match="failed executing command 'read'"):
            await exposure.expose(1)

    async def test_async_read_fails(
        self,
        exposure: Exposure,
        sent: SentCommands,
        lvm: SimulatedLVM,
        logs: LogRecorder,
        events: SimulatedEvents,
    ) -> None:
        """The spectrograph still has the readout pending, so it never is idle."""

        sent.fail("lvmscp.sp2 read")
        await exposure.expose(1, async_readout=True)
        await asyncio.wait_for(asyncio.shield(exposure), 600)
        await asyncio.sleep(1)

        assert exposure.error and not exposure.reading
        assert "ERROR (SpectrographSet) Exposure 100 (M42) failed" in logs

        # It waits until the others have been read.
        assert lvm.spec_status["sp1"] == lvm.spec_status["sp3"] == {"IDLE"}
        assert len(exposure.get_files()) == 6

        assert [payload["error_code"] for payload in events.payloads(Event.ERROR)] == [
            301
        ]

    async def test_async_read_fails_others_keep_reading(
        self,
        exposure: Exposure,
        sent: SentCommands,
        clock: Clock,
        gort_client: Gort,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """It completes even if the other spectrographs do not finish reading."""

        async def are_reading() -> bool:
            return True

        monkeypatch.setattr(gort_client.specs, "are_reading", are_reading)
        sent.fail("lvmscp.sp2 read")
        await exposure.expose(1, async_readout=True)
        t0 = clock.elapsed
        await asyncio.wait_for(asyncio.shield(exposure), 600)

        assert exposure.error
        assert clock.elapsed - t0 == pytest.approx(90, abs=5)

    async def test_async_cancelled(self, exposure: Exposure) -> None:
        """The readout finishes even if someone cancelled the exposure."""

        await exposure.expose(1, async_readout=True)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(exposure, 5)
        assert exposure._readout_task is not None
        await exposure._readout_task
        assert not exposure.error and len(exposure.get_files()) == 9

    async def test_error_status(self, exposure: Exposure, lvm: SimulatedLVM) -> None:
        """If a spectrograph ends in ERROR, only the attribute changes."""

        await exposure.expose(1, async_readout=True)
        lvm.spec_status["sp1"].add("ERROR")
        await exposure
        assert exposure.error


class TestFiles:
    """Verification of the files written."""

    @pytest.fixture()
    async def files(self, exposure: Exposure) -> list[pathlib.Path]:
        """The files of an exposure that has finished."""

        await exposure.expose(1)
        return exposure.get_files()

    async def test_verify(
        self, exposure: Exposure, files: list[pathlib.Path], logs: LogRecorder
    ) -> None:
        assert await exposure.verify_files() == files
        assert len(logs.matching("Files saved to")) == 1

    async def test_missing(
        self, exposure: Exposure, files: list[pathlib.Path], clock: Clock
    ) -> None:
        """Tries three times. If some are still missing it is not an error."""

        t0 = clock.elapsed
        files[0].unlink()
        assert len(await exposure.verify_files()) == 8
        assert clock.elapsed - t0 == pytest.approx(6)

    @bug("the message when there are missing files is not a warning")
    async def test_missing_message(
        self, exposure: Exposure, files: list[pathlib.Path], logs: LogRecorder
    ) -> None:
        files[0].unlink()
        await exposure.verify_files()
        assert "WARNING (SpectrographSet) Expected 9 files but found 8." in logs

    async def test_keywords(
        self,
        exposure: Exposure,
        files: list[pathlib.Path],
        gort_client: Gort,
        logs: LogRecorder,
    ) -> None:
        headers = gort_client.config["specs"]["verification"]["headers"]
        headers["warning"] = ["NOPE"]
        await exposure.verify_files()
        assert len(logs.matching("WARNING (SpectrographSet) Keyword NOPE")) == 9

        headers["critical"] = ["NOPE"]
        with pytest.raises(RuntimeError, match="Keyword NOPE not present"):
            await exposure.verify_files()

    async def test_checksum(
        self, exposure: Exposure, files: list[pathlib.Path]
    ) -> None:
        (files[0].parent / "61055.md5sum").write_text("")
        with pytest.raises(RuntimeError, match="checksum validation failed"):
            await exposure.verify_files()

    async def test_async_fails(self, exposure: Exposure, gort_client: Gort) -> None:
        headers = gort_client.config["specs"]["verification"]["headers"]
        headers["critical"] = ["NOPE"]
        await exposure.expose(1, async_readout=True)
        await asyncio.wait_for(asyncio.shield(exposure), 600)
        assert exposure.error


class TestDatabase:
    async def test_rows(self, exposure: Exposure, database: SimulatedDatabase) -> None:
        await exposure.expose(1, header={"TILE_ID": 1234, "REOBS": True})
        rows = database.rows("gortdb.exposure")
        assert len(rows) == 9
        assert {row["exposure_no"] for row in rows} == {100}
        assert {row["ccd"] for row in rows} == {
            f"{cc}{ii}" for cc in "brz" for ii in (1, 2, 3)
        }
        assert rows[0]["mjd"] == 61055
        assert rows[0]["tile_id"] == 1234
        assert rows[0]["reobserved"] and not rows[0]["ancillary"]
        assert rows[0]["start_time"].startswith("2026-01-01 00:00:00")

    async def test_down(
        self, exposure: Exposure, database: SimulatedDatabase, logs: LogRecorder
    ) -> None:
        """The exposure completes."""

        database.down = True
        await exposure.expose(1)
        assert exposure.done() and not exposure.error
        assert "Error writing to database: the database is down." in logs

    async def test_timeout(
        self, exposure: Exposure, monkeypatch: pytest.MonkeyPatch, logs: LogRecorder
    ) -> None:
        async def write_to_db(*_: Any) -> None:
            await asyncio.sleep(100)

        monkeypatch.setattr(exposure, "write_to_db", write_to_db)
        await exposure.expose(1)
        assert exposure.done()
        assert "WARNING (SpectrographSet) Timeout writing to database." in logs
