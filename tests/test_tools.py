#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_tools.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import logging
import pathlib
import signal
import warnings

from typing import TYPE_CHECKING, Any

import httpx
import polars
import pytest

from gort import Gort, tools
from gort.exceptions import ErrorCode, GortError

from .services import SimulatedDatabase, SimulatedRedis
from .simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


if TYPE_CHECKING:
    from .conftest import LogRecorder


class TestStrings:
    @pytest.mark.parametrize(
        "string,expected",
        [
            ("Hello World", "hello World"),
            ("CCD failed", "CCD failed"),
            ("A star", "a star"),
            ("", ""),
            (ValueError("Failed"), "failed"),
        ],
    )
    def test_decap(self, string: Any, expected: str) -> None:
        assert tools.decap(string) == expected

    def test_period(self) -> None:
        assert tools.decap("Hello", add_period=True) == "hello."
        assert tools.ensure_period("Hello") == "Hello."
        assert tools.ensure_period("Hello.") == "Hello."

    @pytest.mark.parametrize(
        "name,expected",
        [("get-model", "get_model"), ("1st", "_1st"), ("ok", "ok")],
    )
    def test_variable_name(self, name: str, expected: str) -> None:
        assert tools.get_valid_variable_name(name) == expected


class TestLogNamespace:
    def test_levels(self, caplog: pytest.LogCaptureFixture) -> None:
        logger = logging.getLogger("test-log-namespace")
        log = tools.LogNamespace(logger, header="(test) ")

        with caplog.at_level(logging.DEBUG, logger=logger.name):
            for level in ["debug", "info", "warning", "error", "critical"]:
                getattr(log, level)("Hello %s", level)
            log.exception("Exception")

        levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "ERROR"]
        assert [record.levelname for record in caplog.records] == levels
        assert caplog.messages[0] == "(test) Hello debug"
        # This one does not have the header.
        assert caplog.messages[-1] == "Exception"


class TestScheduler:
    async def test_next_tile(self, api: SimulatedAPI) -> None:
        assert (await tools.get_next_tile_id())["tile_id"] == 1234
        assert tools.get_next_tile_id_sync()["tile_id"] == 1234

        api.fail("GET /next_tile")
        with pytest.raises(httpx.RequestError):
            await tools.get_next_tile_id()
        with pytest.raises(httpx.RequestError):
            tools.get_next_tile_id_sync()

    async def test_calibrators(self, api: SimulatedAPI) -> None:
        for kwargs in [{"tile_id": 1}, {"ra": 0, "dec": 0}]:
            assert await tools.get_calibrators(**kwargs) == api.calibrators
            assert tools.get_calibrators_sync(**kwargs) == api.calibrators

        with pytest.raises(ValueError, match="ra and dec are required"):
            await tools.get_calibrators(ra=1)
        with pytest.raises(ValueError, match="ra and dec are required"):
            tools.get_calibrators_sync()

        api.fail("GET /cals")
        with pytest.raises(httpx.RequestError):
            await tools.get_calibrators(1)
        with pytest.raises(httpx.RequestError):
            tools.get_calibrators_sync(1)

    async def test_register(self, api: SimulatedAPI) -> None:
        await tools.register_observation({"tile_id": 1})
        assert api.payloads("PUT /register_observation") == [{"tile_id": 1}]

        api.set("PUT /register_observation", {"success": False})
        with pytest.raises(RuntimeError, match="Failed registering observation"):
            await tools.register_observation({})

    async def test_tile_status(self, api: SimulatedAPI) -> None:
        api.fail("PUT /tile_status")
        with pytest.raises(RuntimeError, match="Failed setting tile status"):
            await tools.set_tile_status(1)


class TestAPI:
    async def test_ephemeris(self, api: SimulatedAPI) -> None:
        assert await tools.get_ephemeris_summary() == api.ephemeris
        assert tools.get_ephemeris_summary_sync(61000) == api.ephemeris
        requests = api.params("GET /ephemeris/summary")
        assert requests == [{"sjd": "61055"}, {"sjd": "61000"}]

        api.fail("GET /ephemeris/summary")
        with pytest.raises(httpx.RequestError):
            await tools.get_ephemeris_summary()
        with pytest.raises(httpx.RequestError):
            tools.get_ephemeris_summary_sync()

    async def test_route(self, api: SimulatedAPI) -> None:
        api.set("GET /some/route", [1])
        assert await tools.get_lvmapi_route("some/route", {"a": 1}, b=2) == [1]
        assert api.params("GET /some/route") == [{"a": "1", "b": "2"}]

    async def test_route_invalid(self, api: SimulatedAPI) -> None:
        with pytest.raises(ValueError, match="passed as a dictionary"):
            await tools.get_lvmapi_route("/route?a=1")

        api.fail("GET /route", 404)
        with pytest.raises(ValueError, match="Route /route failed with error 404"):
            await tools.get_lvmapi_route("/route")

    async def test_base_route(self, api: SimulatedAPI, config: Any) -> None:
        """The host can include a path, which for the URL goes after the port."""

        config["services"]["lvmapi"]["host"] = "host/api"
        api.set("GET /api/route", True)
        assert await tools.get_lvmapi_route("/route")

    async def test_params_not_modified(self, api: SimulatedAPI) -> None:
        api.set("GET /route", True)
        params = {"a": 1}
        await tools.get_lvmapi_route("/route", params, b=2)
        assert params == {"a": 1}
        assert api.params("GET /route") == [{"a": "1", "b": "2"}]

    async def test_task(self, api: SimulatedAPI, clock: Clock) -> None:
        api.tasks("GET /macros/task", "result")
        assert await tools.run_lvmapi_task("/macros/task") == "result"
        assert clock.elapsed == 3
        assert await tools.run_lvmapi_task("/macros/task", wait=False) == "task"

    async def test_task_timeout(self, api: SimulatedAPI, clock: Clock) -> None:
        api.tasks("GET /macros/task")
        api.set("GET /tasks/task/ready", False)
        with pytest.raises(TimeoutError, match="Task task did not complete"):
            await tools.run_lvmapi_task("/macros/task", timeout=10)
        assert clock.elapsed == 12

    async def test_kubernetes(self, api: SimulatedAPI) -> None:
        assert "lvmecp" in await tools.kubernetes_list_deployments()
        await tools.kubernetes_restart_deployment("lvmecp")
        assert api.requests[-1] == "GET /kubernetes/deployments/lvmecp/restart"

    async def test_night_log(self, api: SimulatedAPI) -> None:
        route = "POST /logs/night-logs/comments/add"
        api.set(route, True)
        await tools.add_night_log_comment("Hello", category="weather")
        payload = {"mjd": 61055, "category": "weather", "comment": "Hello"}
        assert api.payloads(route) == [payload]

        api.fail(route)
        with pytest.raises(ValueError, match="Code 500"):
            await tools.add_night_log_comment("Hello")

    async def test_exposures(self, api: SimulatedAPI) -> None:
        lamps = dict.fromkeys(["Argon", "Neon", "LDLS", "Quartz", "HgNe", "Xenon"])
        exposure = {"exposure_no": 5, "object": "M42", "lamps": lamps | {"Neon": True}}
        api.set("GET /logs/exposures/data/61055", {"5": exposure})
        api.set("GET /logs/exposures/data/61000", {})

        data: Any = await tools.get_exposure_list(as_dataframe=False)
        assert data["5"]["lamps"]["Neon"]

        df = await tools.get_exposure_list()
        assert isinstance(df, polars.DataFrame)
        assert df["exposure_no"].to_list() == [5]
        assert df["Neon"].to_list() == [True]

        empty = await tools.get_exposure_list(61000)
        assert empty.schema == df.schema
        assert len(empty) == 0


class TestDatabase:
    def test_mark_exposure_bad(self, database: SimulatedDatabase) -> None:
        database.insert("lvmopsdb.dither", (1, 1234, 0))
        database.insert("lvmopsdb.completion_status", (1, 1, True))
        tools.mark_exposure_bad(1234)
        assert not database.rows("lvmopsdb.completion_status")[0]["done"]

        with pytest.raises(ValueError, match="No matching"):
            tools.mark_exposure_bad(1234, 5)

    def test_mark_exposure_bad_pk(self, database: SimulatedDatabase) -> None:
        """The completion status of other dithers does not change."""

        database.insert("lvmopsdb.dither", (1, 1234, 0))
        database.insert("lvmopsdb.completion_status", (1, 7, True), (7, 1, True))
        tools.mark_exposure_bad(1234)
        done = [row["done"] for row in database.rows("lvmopsdb.completion_status")]
        assert done == [1, 0]

    def test_insert(self, database: SimulatedDatabase) -> None:
        tools.insert_to_database("gortdb.event", [])
        tools.insert_to_database("gortdb.event", [{"event": "a", "payload": "b"}])
        rows = database.rows("gortdb.event")
        assert rows == [{"date": None, "event": "a", "payload": "b"}]

    def test_overheads(self, database: SimulatedDatabase) -> None:
        overhead: tools.OverheadDict = {
            "observer_id": 1,
            "tile_id": 2,
            "dither_position": 0,
            "stage": "slew",
            "start_time": 1.0,
            "end_time": 3.0,
            "duration": 2.0,
        }
        tools.record_overheads(overhead)
        tools.record_overheads([overhead, overhead])
        assert database.rows("gortdb.overhead") == [overhead] * 3

    def test_source_id(self, database: SimulatedDatabase) -> None:
        database.insert("catalogdb.gaia_dr3_source", (5, 10.0, 20.0, 9.0))
        assert (tools.get_by_source_id(5) or {})["ra"] == 10
        assert tools.get_by_source_id(6) is None


class TestRedis:
    async def test_closed(self, redis_db: SimulatedRedis) -> None:
        with tools.redis_client_sync():
            assert redis_db.n_open == 1
        async with tools.redis_client_async():
            assert redis_db.n_open == 1
        assert redis_db.n_open == 0

    async def test_closed_on_error(self, redis_db: SimulatedRedis) -> None:
        with pytest.raises(ValueError), tools.redis_client_sync():
            raise ValueError
        with pytest.raises(ValueError):
            async with tools.redis_client_async():
                raise ValueError
        assert redis_db.n_open == 0


class TestFiles:
    @pytest.fixture()
    def frames(self, tmp_path: pathlib.Path) -> str:
        for sjd, frame_id in [(61054, 100), (61055, 101)]:
            (tmp_path / str(sjd)).mkdir()
            for ccd in ["b1", "z3"]:
                file = tmp_path / str(sjd) / f"sdR-s-{ccd}-{frame_id:08d}.fits.gz"
                file.write_text(ccd)

        return str(tmp_path)

    def test_frames(self, frames: str) -> None:
        assert len(tools.get_ccd_frame_path(100, spectro_path=frames)) == 2
        assert tools.get_ccd_frame_path(100, sjd=61055, spectro_path=frames) == []

        paths = tools.get_ccd_frame_path(
            101, sjd=61055, cameras="b1", spectro_path=frames
        )
        assert [pathlib.Path(path).name for path in paths] == [
            "sdR-s-b1-00000101.fits.gz"
        ]

    def test_frames_suffix(self, frames: str) -> None:
        assert tools.get_ccd_frame_path(1, spectro_path=frames) == []

        path = pathlib.Path(frames) / "61055" / "sdR-s-b1-00010101.fits.gz"
        path.write_text("b1")
        assert len(tools.get_ccd_frame_path(101, spectro_path=frames)) == 2
        assert tools.get_ccd_frame_path(10101, spectro_path=frames) == [str(path)]

    def test_md5sum(self, frames: str) -> None:
        path = pathlib.Path(frames) / "61054"
        file = path / "sdR-s-b1-00000100.fits.gz"

        assert tools.get_md5sum_from_spectro(file) is None

        md5sum = tools.get_md5sum(file)
        (path / "61054.md5sum").write_text(f"{md5sum}  {file.name}\n")
        assert tools.get_md5sum_from_spectro(file) == md5sum
        assert tools.get_md5sum_from_spectro(path / "other.fits") is None

    def test_temporary(self) -> None:
        path = tools.get_temporary_file_path(prefix="gort-", suffix=".log")
        assert path.name.startswith("gort-")
        assert not path.exists()


class TestTasks:
    async def test_executor(self) -> None:
        def func(value: int, *, warn: bool = False) -> int:
            if warn:
                warnings.warn("Careful!")
            return value + 1

        assert await tools.run_in_executor(func, 1) == 2
        with pytest.warns(UserWarning, match="Careful"):
            assert await tools.run_in_executor(func, 1, warn=True, catch_warnings=True)
        with pytest.raises(ValueError, match="Invalid executor"):
            await tools.run_in_executor(func, 1, executor="other")

    async def test_cancel(self) -> None:
        task = asyncio.create_task(asyncio.sleep(10))
        await tools.cancel_task(task)
        assert task.cancelled()
        await tools.cancel_task(task)
        await tools.cancel_task(None)

    async def test_try_or_pass(self) -> None:
        async def coro(fail: bool) -> int:
            if fail:
                raise ValueError
            return 1

        assert await tools.try_or_pass(coro(False)) == 1
        assert await tools.try_or_pass(coro(True)) is None
        assert await tools.async_noop(1, a=2) is None

    @pytest.mark.parametrize("cancel", [True, False])
    async def test_signals(self, cancel: bool) -> None:
        """If it is cancelled by a signal, it raises ``KeyboardInterrupt``."""

        called = []

        @tools.handle_signals([signal.SIGUSR1], lambda: called.append(1), cancel=cancel)
        async def coro() -> str:
            signal.raise_signal(signal.SIGUSR1)
            await asyncio.sleep(1)
            return "done"

        if cancel:
            with pytest.raises(KeyboardInterrupt):
                await coro()
        else:
            assert await coro() == "done"

        await asyncio.sleep(0)
        assert called == [1]
        assert not asyncio.get_running_loop().remove_signal_handler(signal.SIGUSR1)

    async def test_handle_signals_cancelled(self) -> None:
        """If it is cancelled without a signal it is not a ``KeyboardInterrupt``."""

        @tools.handle_signals([signal.SIGUSR1])
        async def coro() -> None:
            await asyncio.sleep(1)

        task = asyncio.create_task(coro())
        await asyncio.sleep(0.1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert not asyncio.get_running_loop().remove_signal_handler(signal.SIGUSR1)

    async def test_ping_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        commands = []

        class Process:
            async def wait(self) -> int:
                return 0 if commands[-1][-1] == "good" else 2

        async def create(*args: str, **_: Any) -> Process:
            commands.append(args)
            return Process()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        assert await tools.ping_host("good")
        assert not await tools.ping_host("bad")
        assert commands[0][0] == "ping"


class TestInteractive:
    def test_notebook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert not tools.is_notebook()

        for name, expected in [
            ("ZMQInteractiveShell", True),
            ("TerminalInteractiveShell", False),
            ("Other", False),
        ]:
            shell = type(name, (), {})()
            monkeypatch.setattr(
                tools, "get_ipython", lambda ss=shell: ss, raising=False
            )
            assert tools.is_notebook() is expected

    def test_interactive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import __main__ as main

        monkeypatch.setattr(main, "__file__", "file.py", raising=False)
        assert not tools.is_interactive()
        monkeypatch.delattr(main, "__file__")
        assert tools.is_interactive()


class TestOverwatcher:
    """Checks whether the Overwatcher is running."""

    async def test_not_running(self, gort_client: Gort) -> None:
        assert not await tools.overwatcher_is_running(gort_client)
        assert not await tools.overwatcher_is_enabled(gort_client)

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_running(self, lvm: SimulatedLVM, enabled: bool) -> None:
        """Creates a temporary client."""

        lvm.overwatcher_status = {"enabled": enabled}
        assert await tools.overwatcher_is_running()
        assert await tools.overwatcher_is_enabled() is enabled
        assert lvm.clients == []

    async def test_status_fails(self, lvm: SimulatedLVM, sent: SentCommands) -> None:
        lvm.overwatcher_status = {"enabled": True}
        sent.fail("lvm.overwatcher status")
        with pytest.raises(GortError, match="cannot determine if the Overwatcher"):
            await tools.overwatcher_is_enabled()

    async def test_client_stopped(self, lvm: SimulatedLVM) -> None:
        assert not await tools.overwatcher_is_enabled()
        assert lvm.clients == []

    async def test_client_not_stopped(
        self, gort_client: Gort, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """The client passed by the user is never stopped."""

        assert not await tools.overwatcher_is_enabled(gort_client)
        assert gort_client.connected

        lvm.overwatcher_status = {"enabled": True}
        assert await tools.overwatcher_is_enabled(gort_client)
        sent.fail("lvm.overwatcher status")
        with pytest.raises(GortError):
            await tools.overwatcher_is_enabled(gort_client)
        assert gort_client.connected

    async def test_decorator(self, lvm: SimulatedLVM) -> None:
        @tools.check_overwatcher_not_running
        async def coro() -> int:
            return 1

        assert await coro() == 1

        lvm.overwatcher_status = {"enabled": False}
        with pytest.raises(GortError, match="Cannot execute coro") as err:
            await coro()
        assert err.value.error_code == ErrorCode.OVERATCHER_RUNNING


class TestClient:
    async def test_client(self, lvm: SimulatedLVM) -> None:
        async with tools.get_gort_client() as gort:
            assert gort.connected
        assert lvm.clients == []

    async def test_override(
        self, lvm: SimulatedLVM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lvm.overwatcher_status = {"enabled": True}
        with pytest.raises(GortError, match="overwatcher is running"):
            async with tools.get_gort_client():
                pass

        monkeypatch.setenv("GORT_OVERRIDE_OVERWATCHER", "1")
        async with tools.get_gort_client() as gort:
            assert gort.connected

    async def test_error(self, lvm: SimulatedLVM) -> None:
        with pytest.raises(ValueError):
            async with tools.get_gort_client():
                raise ValueError
        assert lvm.clients == []


class TestMoveMask:
    async def test_total_time(self, gort_client: Gort, sent: SentCommands) -> None:
        positions: list[str] = []
        await tools.move_mask_interval(
            gort_client, "P1-1$|P1-2$", total_time=20, notifier=positions.append
        )
        assert positions == ["P1-1", "P1-2"]
        moves = [cmd for cmd in sent.to("lvm.spec.fibsel") if "moveAbsolute" in cmd]
        assert moves == ["moveAbsolute 1650", "moveAbsolute 215"]

    async def test_order(self, gort_client: Gort, clock: Clock) -> None:
        positions: list[str] = []

        async def notifier(position: str) -> None:
            positions.append(position)

        t0 = clock.elapsed
        await tools.move_mask_interval(
            gort_client,
            "P1-[1-3]$",
            order_by_steps=True,
            time_per_position=5,
            notifier=notifier,
        )
        assert positions == ["P1-2", "P1-1", "P1-3"]
        # It takes two seconds to move.
        assert clock.elapsed - t0 == pytest.approx(21, abs=0.1)

    async def test_invalid(self, gort_client: Gort) -> None:
        with pytest.raises(ValueError, match="Only one of"):
            await tools.move_mask_interval(
                gort_client, total_time=1, time_per_position=1
            )
        with pytest.raises(ValueError, match="needs to be passed"):
            await tools.move_mask_interval(gort_client)


class TestGuiderMonitor:
    @pytest.fixture()
    def monitor(self, gort_client: Gort) -> tools.GuiderMonitor:
        monitor = tools.GuiderMonitor(gort_client)
        monitor.start_monitoring()
        return monitor

    async def test_dataframe(
        self, monitor: tools.GuiderMonitor, lvm: SimulatedLVM
    ) -> None:
        assert monitor.get_dataframe() is None

        await lvm.guider_frame("sci", 1.5)
        await lvm.guider_frame("spec", 2)
        await lvm.guider_frame("sci", 0.5)
        await lvm.broadcast("lvm.sci.agcam", {"frame": {"seqno": 10}})

        await asyncio.sleep(0.1)
        df = monitor.get_dataframe()
        assert df is not None
        assert df["frameno"].to_list() == [1, 1, 2]
        assert df["telescope"].to_list() == ["sci", "spec", "sci"]
        assert df["separation"].to_list() == [1.5, 2, 0.5]
        assert df["fwhm"].to_list() == [1.5, 1.5, 1.5]
        assert df["ax1_applied"].to_list() == pytest.approx([0.2] * 3)

    async def test_stop(self, monitor: tools.GuiderMonitor, lvm: SimulatedLVM) -> None:
        monitor.stop_monitoring()
        await lvm.guider_frame("sci", 1)
        await asyncio.sleep(0.1)
        assert monitor.get_dataframe() is None

    async def test_actor(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        monitor = tools.GuiderMonitor(gort_client, "lvm.sci.guider")
        monitor.start_monitoring()
        for _ in range(2):
            await lvm.guider_frame("sci", 1)
            await lvm.guider_frame("spec", 1)

        await asyncio.sleep(0.1)
        df = monitor.get_dataframe()
        assert df is not None and set(df["telescope"]) == {"sci"}
        assert list(monitor.to_header()) == ["GSCIFR0", "GSCIFRN"]

    async def test_guider_header(self, gort_client: Gort, lvm: SimulatedLVM) -> None:
        """The monitors of the guiders use the short name of the telescope."""

        monitor = gort_client.guiders.sci.guider_monitor
        assert monitor.to_header() == {}

        monitor.start_monitoring()
        for _ in range(2):
            await lvm.guider_frame("sci", 1)
            await lvm.guider_frame("spec", 1)
        await asyncio.sleep(0.1)
        header = monitor.to_header()
        assert list(header) == ["GSCIFR0", "GSCIFRN"]
        assert (header["GSCIFR0"][0], header["GSCIFRN"][0]) == (1, 2)

    async def test_header(
        self, monitor: tools.GuiderMonitor, lvm: SimulatedLVM
    ) -> None:
        """The frame numbers need at least two frames."""

        assert monitor.to_header() == {}

        for _ in range(3):
            await lvm.guider_frame("sci", 1)
        await lvm.guider_frame("spec", 1)

        await asyncio.sleep(0.1)
        header = monitor.to_header()
        assert header["GSCIFR0"][0] == 1
        assert header["GSCIFRN"][0] == 3
        assert header["GSPECFR0"][0] is None
        assert header["GSKYEFR0"][0] is None

    async def test_bad_reply(
        self, monitor: tools.GuiderMonitor, lvm: SimulatedLVM, logs: LogRecorder
    ) -> None:
        await lvm.broadcast("lvm.sci.guider", {"frame": {}})
        await asyncio.sleep(0.1)
        assert "WARNING Error processing guider reply: 'seqno'" in logs


def test_angular_separation() -> None:
    assert tools.angular_separation(10, 0, 12, 0) == pytest.approx(2)
    assert tools.angular_separation(359, 0, 1, 0) == pytest.approx(2)
