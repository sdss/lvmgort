#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_health.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any

import pytest

from gort.overwatcher.helpers.health import (
    get_actor_ping,
    restart_actors,
    run_post_restart_actions,
)

from ..markers import bug


if TYPE_CHECKING:
    from gort import Gort
    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..simulation import Clock, SentCommands, SimulatedAPI, SimulatedLVM


@pytest.fixture()
def deployments(api: SimulatedAPI) -> None:
    """The mapping of actors to deployments."""

    actors = {
        "lvm.sci.agcam": "lvmagcam",
        "lvm.spec.agcam": "lvmagcam",
        "lvm.sci.foc": "lvmtan",
        "lvm.new": "lvmnew",
        "lvmecp": "lvmecp",
    }
    api.deployments.append("lvmnew")

    deployments: dict[str, list[str]] = {}
    for actor, deployment in actors.items():
        deployments.setdefault(deployment, []).append(actor)

    api.set("GET /actors/actor-to-deployment", actors)
    api.set("GET /actors/deployment-to-actors", deployments)


def restarted(api):
    return [
        request.split("/")[-2]
        for request in api.requests
        if request.endswith("/restart")
    ]


async def test_get_actor_ping(api: SimulatedAPI, config: Any) -> None:
    api.actors = {"lvmecp": False, "lvm.overwatcher": True, "lvm.sci.pwi": True}

    assert await get_actor_ping() == api.actors
    assert list(await get_actor_ping(discard_overwatcher=True)) == [
        "lvmecp",
        "lvm.sci.pwi",
    ]

    config["overwatcher"]["disabled_actors"] = ["lvmecp"]
    assert "lvmecp" in await get_actor_ping()
    assert "lvmecp" not in await get_actor_ping(discard_disabled=True)


async def test_ping_is_retried(api: SimulatedAPI, clock: Clock) -> None:
    api.fail("GET /actors/ping")

    with pytest.raises(ValueError):
        await get_actor_ping()

    assert api.requests == ["GET /actors/ping"] * 3


async def test_restart_actors(
    gort_client: Gort,
    api: SimulatedAPI,
    deployments: None,
    sent: SentCommands,
    clock: Clock,
) -> None:
    """The deployments are restarted once, and waits until all their actors ping."""

    await restart_actors(["lvm.sci.agcam", "lvm.spec.agcam"], gort_client)

    assert restarted(api) == ["lvmagcam"]
    assert sent[:2] == ["lvm.sci.agcam ping", "lvm.spec.agcam ping"]
    assert len(sent.matching("agcam reconnect")) == 4
    assert clock.elapsed >= 5


async def test_restart_one_actor(
    gort_client: Gort, api: SimulatedAPI, deployments: None, sent: SentCommands
) -> None:
    await restart_actors("lvm.sci.foc", gort_client)

    assert restarted(api) == ["lvmtan"]
    assert "moveToHome" in sent.to("lvm.sci.foc")


async def test_restart_new_actor(
    gort_client: Gort,
    lvm: SimulatedLVM,
    api: SimulatedAPI,
    deployments: None,
    logs: LogRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(lvm.KINDS, "new", "tan")

    await restart_actors("lvm.new", gort_client, post_restart_actions=False)

    assert "lvm.new" in gort_client.actors
    assert "WARNING Actor 'lvm.new' not found in Gort. Adding it." in logs


async def test_restart_without_mapping(gort_client: Gort, api: SimulatedAPI) -> None:
    api.fail("GET /actors/actor-to-deployment")

    with pytest.raises(RuntimeError, match="Unable to retrieve actor-deployment"):
        await restart_actors("lvmecp", gort_client)


async def test_restart_unknown_actor(
    gort_client: Gort, api: SimulatedAPI, deployments: None
) -> None:
    with pytest.raises(ValueError, match="Actor lvmbad not found"):
        await restart_actors("lvmbad", gort_client)

    api.set("GET /actors/deployment-to-actors", {})
    with pytest.raises(ValueError, match="Actors for deployment 'lvmecp'"):
        await restart_actors("lvmecp", gort_client)


async def test_restart_deployment_times_out(
    gort_client: Gort, api: SimulatedAPI, deployments: None, clock: Clock
) -> None:
    api.deployments.remove("lvmecp")

    with pytest.raises(RuntimeError, match="waiting for deployment 'lvmecp'"):
        await restart_actors("lvmecp", gort_client)

    assert clock.elapsed == pytest.approx(61, abs=2)


async def test_restart_ping_times_out(
    gort_client: Gort, deployments: None, sent: SentCommands, clock: Clock
) -> None:
    sent.fail("lvmecp ping")
    sent.take("lvmecp ping", 1)

    with pytest.raises(RuntimeError, match="actors in deployment 'lvmecp' to ping"):
        await restart_actors("lvmecp", gort_client)

    assert clock.elapsed == pytest.approx(61, abs=2)


async def test_post_restart_actions(
    gort_client: Gort, sent: SentCommands, logs: LogRecorder
) -> None:
    sent.fail("lvm.spec.fibsel moveToHome")

    actors = ["lvmscp.sp1", "lvm.spec.fibsel", "lvm.sci.km", "lvm.spec.km"]
    await run_post_restart_actions(gort_client, actors)

    assert len(sent.matching("lvmscp", "abort")) >= 3
    assert "moveToHome" in sent.to("lvm.sci.km")
    assert "WARNING Failed to home 'fibsel' on telescope spec." in logs


class TestHeartbeat:
    @pytest.fixture(autouse=True)
    async def monitor(self, ready: Overwatcher) -> None:
        await ready.health.run()

    async def test_heartbeat(self, lvm: SimulatedLVM, clock: Clock) -> None:
        await clock.advance(21)
        assert lvm.heartbeats == ["overwatcher"] * 5

    @pytest.mark.parametrize("failure", ["fail", "time_out"])
    async def test_fails(
        self, sent: SentCommands, clock: Clock, logs: LogRecorder, failure: str
    ) -> None:
        getattr(sent, failure)("lvmbeat set")
        await clock.advance(40)

        assert "Failed to set overwatcher heartbeat" in logs

        sent.succeed("lvmbeat set")
        sent.clear()
        await clock.advance(10)
        assert "lvmbeat set overwatcher" in sent


class TestActorHealth:
    """The task that restarts the actors that do not ping."""

    @pytest.fixture(autouse=True)
    async def monitor(self, ready: Overwatcher, deployments: None) -> None:
        await ready.health.run()

    async def test_restart(
        self,
        ready: Overwatcher,
        api: SimulatedAPI,
        clock: Clock,
        notifications: Notifications,
    ) -> None:
        """An actor is restarted the second time in a row that it does not ping."""

        api.actors["lvmecp"] = False
        await clock.advance(40)
        assert restarted(api) == []

        await clock.advance(40)
        assert restarted(api) == ["lvmecp"]
        assert notifications == [
            "INFO Found unresponsible actors: lvmecp.",
            "INFO Restarting actors.",
            "INFO Actor restart complete. Resuming normal operations.",
        ]
        assert not ready.health.troubleshooting
        assert not ready.is_troubleshooting()

    async def test_one_failure_is_ignored(
        self, api: SimulatedAPI, clock: Clock
    ) -> None:
        for _ in range(4):
            api.actors["lvmecp"] = not api.actors["lvmecp"]
            await clock.advance(30)

        assert restarted(api) == []

    async def test_disabled(
        self, ready: Overwatcher, api: SimulatedAPI, clock: Clock, logs: LogRecorder
    ) -> None:
        ready.state.enabled = False
        api.actors["lvmecp"] = False
        await clock.advance(100)

        assert restarted(api) == []
        assert "Not restarting because the Overwatcher is disabled." in logs

    async def test_cannot_restart(
        self,
        ready: Overwatcher,
        api: SimulatedAPI,
        clock: Clock,
        dome_open: None,
        lvm: SimulatedLVM,
        sent: SentCommands,
    ) -> None:
        """If the actors cannot be restarted the Overwatcher shuts down."""

        api.fail("GET /actors/actor-to-deployment")
        api.actors["lvmecp"] = False
        await clock.advance(200)

        assert not ready.state.enabled
        assert "CLOSED" in lvm.dome

    async def test_stops_observing(
        self,
        ready: Overwatcher,
        api: SimulatedAPI,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The observations and calibrations are cancelled before the restart."""

        calls = []

        async def stop_observing(**kwargs):
            calls.append(("observing", kwargs["immediate"]))

        async def cancel():
            calls.append(("calibrating",))

        monkeypatch.setattr(ready.observer, "observe_loop", asyncio.Future())
        monkeypatch.setattr(ready.observer, "stop_observing", stop_observing)
        monkeypatch.setattr(ready.calibrations, "is_calibrating", lambda: True)
        monkeypatch.setattr(ready.calibrations, "cancel", cancel)

        api.actors["lvmecp"] = False
        await clock.advance(80)

        assert calls == [("observing", True), ("calibrating",)]
        assert restarted(api) == ["lvmecp"]


@bug("'failed' is not defined if the first ping fails, and the task ends with an error")
async def test_ping_fails(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, logs: LogRecorder
) -> None:
    api.fail("GET /actors/ping")
    await ready.health.run()
    await clock.advance(20)

    assert "Task 'actor_health_monitor_task' failed" not in logs


@bug("the error handler uses the actors that failed before, and shuts down")
async def test_ping_fails_after_restart(
    ready: Overwatcher, api: SimulatedAPI, clock: Clock, deployments: None
) -> None:
    """The API failing should not matter if the actors have already been restarted."""

    await ready.health.run()
    api.actors["lvmecp"] = False
    await clock.advance(50)
    assert restarted(api) == ["lvmecp"]
    api.actors["lvmecp"] = True
    api.fail("GET /actors/ping")
    await clock.advance(60)

    assert ready.state.enabled
