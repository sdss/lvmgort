#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_overwatcher.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort import Gort
from gort.exceptions import GortError
from gort.overwatcher import Overwatcher

from ..simulation import SimulatedLoop


if TYPE_CHECKING:
    from ..conftest import LogRecorder, Notifications
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture()
async def running(ready: Overwatcher, clock: Clock) -> Overwatcher:
    """An enabled Overwatcher that is running at night, but that is not observing."""

    async def do_nothing():
        pass

    ready.observer.start_observing = do_nothing

    await ready.run()
    await clock.advance(20)

    ready.state.enabled = True

    return ready


@pytest.fixture()
def shutdowns(
    ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[Any, dict[str, Any]]]:
    """Records the calls to shutdown(), without running it."""

    calls = []

    async def shutdown(reason=None, **kwargs):
        calls.append((reason, kwargs))

    monkeypatch.setattr(ready, "shutdown", shutdown)

    return calls


class TestInit:
    def test_singleton(self, overwatcher: Overwatcher) -> None:
        assert Overwatcher() is overwatcher

    async def test_creates_gort(self, notifications: Notifications) -> None:
        overwatcher = Overwatcher(dry_run=True, log_file_path=False)

        assert isinstance(overwatcher.gort, Gort)
        assert overwatcher.state.dry_run

    async def test_run(
        self, overwatcher: Overwatcher, notifications: Notifications
    ) -> None:
        await overwatcher.run()

        assert overwatcher.state.running
        assert not overwatcher.state.enabled
        assert notifications[0].startswith("INFO Overwatcher is now running with")

        with pytest.raises(GortError, match="verwatcher is already running"):
            await overwatcher.run()

    async def test_run_connects(
        self, notifications: Notifications, logs: LogRecorder
    ) -> None:
        client = Gort(log_file_path=False)
        overwatcher = Overwatcher(client, dry_run=True)
        client.is_connected = lambda: False

        await overwatcher.run()

        assert client.connected

    async def test_cancel(self, overwatcher: Overwatcher) -> None:
        await overwatcher.run()
        await overwatcher.cancel()

        assert not overwatcher.state.running
        for module in (overwatcher.observer, overwatcher.calibrations):
            assert not module.is_running
            assert module.tasks[0]._task_runner is None

    async def test_cancel_while_observing(
        self, ready: Overwatcher, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        """The observing loop is also stopped, and it does not start again."""

        monkeypatch.setattr(
            ready.observer, "observe_loop", asyncio.create_task(asyncio.sleep(1000))
        )
        await ready.cancel()
        await clock.advance(60)

        assert not ready.observer.is_observing


class TestMainTask:
    async def test_night(
        self, running: Overwatcher, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
    ) -> None:
        """With good conditions it does not do anything."""

        sent.clear()
        await clock.advance(120)

        assert running.state.night
        assert running.state.safe
        assert running.state.alerts == []
        assert running.state.enabled
        assert not running.state.idle
        assert sent.matching("dome", "pwi", "guider") == []

    async def test_idle(
        self, running: Overwatcher, dome_open: None, clock: Clock
    ) -> None:
        await running.gort.enclosure.status()
        await clock.advance(10)

        assert running.state.idle

    @pytest.mark.parametrize("alert", ["wind_alert", "humidity_alert"])
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_unsafe(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        sent: SentCommands,
        clock: Clock,
        alert: str,
        enabled: bool,
    ) -> None:
        """The dome is closed even if disabled, but the state does not change."""

        await running.gort.enclosure.status()
        running.state.enabled = enabled
        api.alerts[alert] = True

        await clock.advance(120)

        assert "CLOSED" in lvm.dome
        assert running.state.alerts == [alert.removesuffix("_alert").upper()]
        assert running.state.enabled is enabled

    async def test_rain(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """With rain the dome is closed first, and the Overwatcher is disabled."""

        await running.gort.enclosure.status()
        api.alerts["rain"] = True

        await clock.advance(120)

        assert "CLOSED" in lvm.dome
        assert "CRITICAL Rain detected. Closing the dome." in notifications
        assert not running.state.enabled

    async def test_door_open(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
    ) -> None:
        """The dome stays open with the door open, even if there are other alerts.

        Only the rain closes it, or the safety module after five minutes.

        """

        await running.gort.enclosure.status()
        api.alerts.update(door_alert=True, wind_alert=True)

        await clock.advance(240)
        assert "OPEN" in lvm.dome
        assert running.state.alerts == ["WIND", "DOOR"]

        await clock.advance(400)
        assert "CLOSED" in lvm.dome

    async def test_door_open_daytime(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        sent: SentCommands,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """If disabled during the day, the door notifies once but does not shut down."""

        await running.gort.enclosure.status()
        running.state.enabled = False
        api.set_night(12)
        await running.ephemeris.update_ephemeris()
        await clock.advance(10)

        sent.clear()
        api.alerts.update(door_alert=True, engineering_override=True)
        # Longer than the time after which the safety module closes the dome.
        await clock.advance(600)

        assert running.state.alerts == ["DOOR", "ENGINEERING_OVERRIDE"]
        assert notifications.matching("Triggering shutdown") == []
        assert sent.matching("guider stop", "pwi", "dome close") == []
        assert len(notifications.matching("door is open during daytime")) == 1

        # It notifies again if the door is closed and opened.
        api.alerts["door_alert"] = False
        await clock.advance(60)
        api.alerts["door_alert"] = True
        await clock.advance(60)
        assert len(notifications.matching("door is open during daytime")) == 2

        # Any other alert is handled as usual.
        api.alerts["rain"] = True
        await clock.advance(120)
        assert "CLOSED" in lvm.dome

    @pytest.mark.parametrize(
        "case", ["night", "enabled", "no_ephemeris", "old_ephemeris", "observing"]
    )
    async def test_door_open_shutdown(
        self,
        ready: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        shutdowns: list[tuple[Any, dict[str, Any]]],
        monkeypatch: pytest.MonkeyPatch,
        case: str,
    ) -> None:
        """In any other case the door causes a shutdown that does not move the dome."""

        await ready.gort.enclosure.status()
        ready.state.enabled = case == "enabled"
        if case != "night":
            api.set_night(12)
        ephemeris = await ready.ephemeris.update_ephemeris()
        if case == "no_ephemeris":
            ready.ephemeris.ephemeris = None
        elif case == "old_ephemeris":
            ephemeris.SJD -= 1
        elif case == "observing":
            monkeypatch.setattr(ready.observer, "observe_loop", asyncio.Future())

        api.alerts["door_alert"] = True
        await ready.alerts.update_status()

        main: Any = ready.tasks[0]
        await main.handle_unsafe()

        assert len(shutdowns) == 1
        assert shutdowns[0][1]["close_dome"] is False

    async def test_e_stops(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
    ) -> None:
        """With the emergency stops the dome is not moved, not even with rain."""

        await running.gort.enclosure.status()
        api.alerts.update(e_stops=True, rain=True)

        await clock.advance(1200)

        assert "OPEN" in lvm.dome
        assert not running.state.enabled

    @pytest.mark.parametrize("alert", ["rain", "wind_alert"])
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_engineering_mode(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
        alert: str,
        enabled: bool,
    ) -> None:
        """The dome is closed in unsafe conditions even in engineering mode."""

        await running.gort.enclosure.status()
        running.state.enabled = enabled

        api.alerts["engineering_override"] = True
        await clock.advance(120)
        assert "OPEN" in lvm.dome

        # The safety module would take at least five minutes.
        api.alerts[alert] = True
        await clock.advance(240)
        assert not running.state.safe
        assert "CLOSED" in lvm.dome

    @pytest.mark.parametrize("alert,level", [(None, "WARNING"), ("rain", "CRITICAL")])
    async def test_dome_locked(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
        notifications: Notifications,
        alert: str | None,
        level: str,
    ) -> None:
        """If the dome is locked it only notifies."""

        await running.gort.enclosure.status()
        running.dome.locked = True
        if alert:
            api.alerts[alert] = True

        await clock.advance(60)

        assert "OPEN" in lvm.dome
        expected = f"{level} Dome is locked and cannot be closed."
        assert notifications.matching(expected)

    async def test_daytime(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """The dome is closed 10 minutes before the morning twilight."""

        await running.gort.enclosure.status()
        api.set_night(7.7)
        await running.ephemeris.update_ephemeris()

        await clock.advance(300)
        assert "OPEN" in lvm.dome

        await clock.advance(400)
        assert "CLOSED" in lvm.dome
        assert (
            "INFO Triggering shutdown. Reason: daytime conditions detected."
            in notifications
        )
        # It is still enabled.
        assert running.state.enabled

    async def test_daytime_disabled(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
    ) -> None:
        """If the Overwatcher is not enabled the dome can be open during the day."""

        await running.gort.enclosure.status()
        running.state.enabled = False
        api.set_night(12)
        await running.ephemeris.update_ephemeris()

        await clock.advance(1200)
        assert "OPEN" in lvm.dome

    async def test_schedule_shutdown(self, ready: Overwatcher) -> None:
        """A pending shutdown that closes the dome is not overridden."""

        ready.schedule_shutdown(close_dome=False)
        assert ready.state.shutdown_pending
        assert not ready.state.shutdown_close_dome

        ready.schedule_shutdown()
        assert ready.state.shutdown_close_dome

        ready.schedule_shutdown(close_dome=False)
        assert ready.state.shutdown_close_dome

    async def test_shutdown_pending(
        self, running: Overwatcher, dome_open: None, lvm: SimulatedLVM, clock: Clock
    ) -> None:
        await running.gort.enclosure.status()
        running.state.shutdown_pending = True

        await clock.advance(120)

        assert "CLOSED" in lvm.dome
        assert not running.state.enabled
        assert not running.state.shutdown_pending

    async def test_error(
        self,
        running: Overwatcher,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        def fail():
            raise ValueError("It failed.")

        with monkeypatch.context() as context:
            context.setattr(running.ephemeris, "is_night", fail)
            await clock.advance(10)
        assert "ERROR Error in main overwatcher task: it failed." in notifications

        # The task continues.
        main: Any = running.tasks[0]
        last_loop_time = main.last_loop_time
        await clock.advance(40)
        assert main.last_loop_time > last_loop_time

    async def test_timeout(
        self,
        running: Overwatcher,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        async def run_all():
            await asyncio.sleep(1000)

        monkeypatch.setattr(running.daily_tasks, "run_all", run_all)
        await clock.advance(620)
        assert notifications.matching("WARNING The main overwatcher task has timed out")

    async def test_unsafe_fails(
        self,
        running: Overwatcher,
        dome_open: None,
        api: SimulatedAPI,
        lvm: SimulatedLVM,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        """If something fails handling the alerts, the dome is closed anyway."""

        async def fail():
            raise ValueError("It failed.")

        await running.gort.enclosure.status()
        api.alerts["wind_alert"] = True
        monkeypatch.setattr(running.tasks[0], "handle_unsafe", fail)
        await clock.advance(120)

        assert "CLOSED" in lvm.dome
        assert notifications.matching(
            "ERROR Error handling unsafe conditions: it failed. "
            "Closing the dome as a last resort."
        )


class TestHandlers:
    """The handlers of the main task, when it is observing."""

    @pytest.fixture()
    def main(self, ready: Overwatcher) -> Any:
        return ready.tasks[0]

    @pytest.fixture()
    def stops(
        self, ready: Overwatcher, monkeypatch: pytest.MonkeyPatch
    ) -> list[dict[str, Any]]:
        """Simulates observations and records the calls to stop them."""

        calls = []

        async def stop_observing(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(ready.observer, "observe_loop", asyncio.Future())
        monkeypatch.setattr(ready.observer, "stop_observing", stop_observing)

        return calls

    async def test_disabled(
        self, ready: Overwatcher, main: Any, stops: list[dict[str, Any]]
    ) -> None:
        await main.handle_disabled()
        assert stops == [{"immediate": False, "reason": "overwatcher was disabled"}]

        ready.observer._cancelling = True
        await main.handle_disabled()
        assert len(stops) == 1

    @pytest.mark.parametrize(
        "hours,expected",
        [
            (7.9, {"immediate": False, "reason": "morning twilight reached"}),
            (8.1, {"immediate": False, "reason": "morning twilight reached"}),
            (8.2, {"immediate": True, "block": True}),
        ],
    )
    async def test_daytime(
        self,
        ready: Overwatcher,
        api: SimulatedAPI,
        main: Any,
        stops: list[dict[str, Any]],
        shutdowns: list[tuple[Any, dict[str, Any]]],
        hours: float,
        expected,
    ) -> None:
        api.set_night(hours)
        await ready.ephemeris.update_ephemeris()

        await main.handle_daytime()

        assert stops == [expected]
        assert len(shutdowns) == (1 if expected["immediate"] else 0)

    async def test_daytime_waits_for_the_exposure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        ready: Overwatcher,
        main: Any,
        stops: list[dict[str, Any]],
        shutdowns: list[tuple[Any, dict[str, Any]]],
    ) -> None:
        ready.observer._cancelling = True
        monkeypatch.setattr(ready.ephemeris, "time_to_morning_twilight", lambda: 100)

        await main.handle_daytime()
        assert stops == shutdowns == []

    async def test_daytime_calibrating(
        self,
        ready: Overwatcher,
        main: Any,
        monkeypatch: pytest.MonkeyPatch,
        shutdowns: list[tuple[Any, dict[str, Any]]],
    ) -> None:
        monkeypatch.setattr(ready.calibrations, "is_calibrating", lambda: True)
        await main.handle_daytime()
        assert shutdowns == []

    async def test_dome_closing(
        self,
        ready: Overwatcher,
        main: Any,
        stops: list[dict[str, Any]],
        shutdowns: list[tuple[Any, dict[str, Any]]],
    ) -> None:
        """If something else closes the dome it stops and disables, without parking."""

        await main.handle_dome_closing()
        assert shutdowns == [
            (
                "dome is closing",
                {
                    "level": "warning",
                    "close_dome": False,
                    "park": False,
                    "disable_overwatcher": True,
                },
            )
        ]

        ready.observer._starting_observations = True
        await main.handle_dome_closing()
        assert len(shutdowns) == 1


class TestShutdown:
    @pytest.fixture(autouse=True)
    async def status(
        self, ready: Overwatcher, dome_open: None, lvm: SimulatedLVM
    ) -> None:
        for mount in lvm.mounts.values():
            mount["altitude_degs"] = 60
        await ready.gort.enclosure.status()

    async def test_shutdown(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        lvm.outlets["calib"]["Neon"] = True

        await ready.shutdown("Something happened")

        assert "CLOSED" in lvm.dome
        assert not lvm.outlets["calib"]["Neon"]
        assert not any(mount["is_enabled"] for mount in lvm.mounts.values())
        assert len(sent.matching("guider stop")) == 4
        assert not ready.state.enabled
        assert notifications == [
            "INFO The Overwatcher has been disabled.",
            "INFO Triggering shutdown. Reason: something happened.",
            "INFO The dome has been closed.",
            "INFO Shutdown complete.",
        ]

    async def test_already_shut_down(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        await ready.shutdown()
        sent.clear()
        notifications.clear()

        await ready.shutdown()
        assert sent.matching("pwi", "guider") == notifications == []

        await ready.shutdown(force=True)
        assert len(sent.matching("guider stop")) == 4

    async def test_options(
        self, ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        await ready.shutdown(close_dome=False, park=False, disable_overwatcher=False)

        assert "OPEN" in lvm.dome
        assert sent.matching("pwi goto") == []
        assert ready.state.enabled

    async def test_dry_run(
        self, ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
    ) -> None:
        """The Overwatcher is disabled but nothing else is done."""

        sent.clear()
        ready.state.dry_run = True
        await ready.shutdown()

        assert "OPEN" in lvm.dome
        assert not ready.state.enabled
        assert sent.matching("pwi", "guider") == []

    async def test_local_mode(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        lvm.safety.add("LOCAL")
        await ready.shutdown()

        assert "OPEN" in lvm.dome
        assert sent.matching("pwi goto") == []
        assert notifications[-1] == (
            "WARNING Enclosure is in local mode. Dome will not be closed."
        )

    async def test_dome_fails(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        """The dome is locked, with a critical alert."""

        sent.fail("lvmecp dome close")
        await ready.shutdown()

        assert "OPEN" in lvm.dome
        assert ready.dome.locked
        assert notifications[-1].startswith(
            "CRITICAL Error closing the dome during shutdown"
        )
        assert notifications.matching("CRITICAL The dome has failed to open/close.")

    async def test_dome_locked_after_failing(
        self, ready: Overwatcher, sent: SentCommands, notifications: Notifications
    ) -> None:
        """If the dome is locked it does not retry, and notifies the actual error."""

        sent.fail("lvmecp dome close")
        await ready.shutdown()

        # The second one is in overcurrent mode.
        assert len(sent.matching("dome close")) == 2
        assert "dome is not closed after a move command" in notifications[-1]
        assert len(notifications.matching("CRITICAL The dome has failed")) == 1

    async def test_dome_retry(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        """If it fails before moving the dome, for example getting the status."""

        close = ready.dome.close
        calls: list[dict[str, Any]] = []

        async def close_dome(**kwargs: Any) -> None:
            calls.append(kwargs)
            if len(calls) == 1:
                raise ValueError("Cannot get the status.")
            await close(**kwargs)

        monkeypatch.setattr(ready.dome, "close", close_dome)
        await ready.shutdown()

        assert calls == [{"retry": True, "park": True}] * 2
        assert "CLOSED" in lvm.dome
        assert "INFO The dome has been closed." in notifications

    async def test_park_retry(
        self,
        ready: Overwatcher,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        park = ready.gort.telescopes.park
        calls: list[dict[str, Any]] = []

        async def park_telescopes(**kwargs: Any) -> None:
            calls.append(kwargs)
            if len(calls) == 1:
                raise ValueError("It failed.")
            await park(**kwargs)

        monkeypatch.setattr(ready.gort.telescopes, "park", park_telescopes)
        await ready.shutdown(close_dome=False)

        assert calls == [{"disable": True}] * 2
        assert notifications.matching("Error parking") == []

    async def test_other_steps_fail(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        sent: SentCommands,
        notifications: Notifications,
    ) -> None:
        """The dome is closed even if the previous steps fail."""

        sent.fail("lvm.sci.guider stop")
        await ready.shutdown()

        assert "CLOSED" in lvm.dome
        assert notifications.matching("ERROR Error running shutdown tasks")

    async def test_stop_observing_times_out(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        clock: Clock,
        sent: SentCommands,
        monkeypatch: pytest.MonkeyPatch,
        logs: LogRecorder,
    ) -> None:
        """The dome is closed after 30 seconds, and then it tries again."""

        calls = []

        async def stop_observing(**kwargs):
            calls.append(clock.elapsed)
            if len(calls) == 1:
                await asyncio.sleep(1000)

        monkeypatch.setattr(ready.observer, "stop_observing", stop_observing)
        await ready.shutdown()

        assert "CLOSED" in lvm.dome
        assert len(calls) == 2
        assert "Timed out while cancelling observations during shutdown" in logs
        assert "INFO Cleanup recipe has completed." in logs

    async def test_calibrating_with_the_dome_closed(
        self,
        ready: Overwatcher,
        lvm: SimulatedLVM,
        monkeypatch: pytest.MonkeyPatch,
        notifications: Notifications,
    ) -> None:
        """The calibrations continue, but the Overwatcher is disabled."""

        lvm.dome = {"CLOSED"}
        await ready.gort.enclosure.status()
        monkeypatch.setattr(ready.calibrations, "is_calibrating", lambda: True)

        await ready.shutdown()
        assert notifications == ["INFO The Overwatcher has been disabled."]


def test_shutdown_camera_exposing(
    dome_open: None, lvm: SimulatedLVM, sent: SentCommands, clock: Clock
) -> None:
    """A camera that is exposing does not delay closing the dome."""

    closed: list[float] = []

    async def shutdown() -> None:
        client = Gort(log_file_path=False, use_rich_output=False)
        overwatcher = Overwatcher(await client.init())
        await overwatcher.ephemeris.update_ephemeris()

        observer = overwatcher.observer
        observer.mjd_focus = True
        observer.observe_loop = asyncio.create_task(observer.observe_loop_task())

        while client.observer.get_running_stage() != "acquire":
            await asyncio.sleep(1)
        await asyncio.sleep(5)

        lvm.ag_cameras["sci"]["east"] = "exposing"
        sent.clear()
        sent.on("lvmecp dome close", lambda: closed.append(clock.elapsed))

        t0 = clock.elapsed
        await overwatcher.shutdown()

        assert "CLOSED" in lvm.dome
        # Parking the telescopes takes 10 seconds.
        assert closed[0] - t0 < 12
        assert sent.matching("agcam reconnect") == []

    loop = SimulatedLoop()
    try:
        loop.run_until_complete(shutdown())
    finally:
        loop.close()


@pytest.mark.parametrize("stop_first", [True, False])
def test_shutdown_and_stop(
    dome_open: None, lvm: SimulatedLVM, sent: SentCommands, stop_first: bool
) -> None:
    """The dome closes if somebody else stops the observations at the same time.

    Uses its own event loop because this used to stop it. See `.test_immediate_stops`.

    """

    sent.take("lvm.sci.guider stop", 1)

    async def shutdown() -> None:
        client = Gort(log_file_path=False, use_rich_output=False)
        overwatcher = Overwatcher(await client.init())
        await overwatcher.ephemeris.update_ephemeris()

        observer = overwatcher.observer
        observer.mjd_focus = True
        observer.observe_loop = asyncio.create_task(observer.observe_loop_task())

        while client.observer.get_running_stage() != "acquire":
            await asyncio.sleep(1)
        await asyncio.sleep(5)

        coros = [observer.stop_observing(immediate=True), overwatcher.shutdown("Rain")]
        tasks: list[asyncio.Task] = []
        for coro in coros if stop_first else reversed(coros):
            tasks.append(asyncio.create_task(coro))
            await asyncio.sleep(0.5)
        await asyncio.gather(*tasks)

        assert not observer.is_observing
        assert "CLOSED" in lvm.dome

    loop = SimulatedLoop()
    try:
        loop.run_until_complete(shutdown())
    finally:
        loop.close()


async def test_startup(
    ready: Overwatcher, lvm: SimulatedLVM, sent: SentCommands
) -> None:
    await ready.startup(focus=True)

    assert "OPEN" in lvm.dome
    assert len(sent.matching("guider focus")) == 4


class TestPingTask:
    """The task that checks that the main task is alive."""

    @pytest.fixture()
    def ping(self, ready: Overwatcher) -> Any:
        return ready.tasks[1]

    async def test_ok(self, ready: Overwatcher, ping: Any, clock: Clock) -> None:
        main: Any = ready.tasks[0]
        main.last_loop_time = clock.time() - 600
        assert await ping.check_main_task()

    async def test_no_main_task(self, ready: Overwatcher, ping: Any) -> None:
        ready.tasks.pop(0)
        assert not await ping.check_main_task()

    @pytest.mark.parametrize("recovers", [True, False])
    async def test_stalled(
        self,
        ready: Overwatcher,
        ping: Any,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        shutdowns: list[tuple[Any, dict[str, Any]]],
        notifications: Notifications,
        recovers: bool,
    ) -> None:
        main: Any = ready.tasks[0]

        async def restart():
            if recovers:
                main.last_loop_time = clock.time()

        monkeypatch.setattr(main, "restart", restart)
        assert await ping.check_main_task() is recovers

        assert notifications[0].startswith("WARNING The main overwatcher task appears")
        assert len(shutdowns) == (0 if recovers else 1)
        assert len(notifications.matching("CRITICAL")) == (0 if recovers else 1)

    async def test_task(
        self, running: Overwatcher, clock: Clock, logs: LogRecorder
    ) -> None:
        await clock.advance(1210)
        assert len(logs.matching("I am alive!")) == 2
