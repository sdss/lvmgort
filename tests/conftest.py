#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2023-01-17
# @Filename: conftest.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import copy
import gc
import logging
import os
import socket
import ssl
import subprocess
import sys
import time

from typing import TYPE_CHECKING, Any, ClassVar, cast

import astropy.time
import httpx
import peewee
import pytest
import redis
import yaml
from redis import asyncio as aioredis

from clu import AMQPClient
from clu.testing import setup_test_actor


# The configuration is loaded when gort is imported. Ignore the one from the user.
os.environ.pop("GORT_CONFIG_FILE", None)

import sdsstools.time

import gort.devices.ag
import gort.devices.guider
import gort.devices.telescope
import gort.gort
import gort.observer
import gort.overwatcher
import gort.overwatcher.actor
import gort.overwatcher.helpers.notifier
import gort.overwatcher.troubleshooter.recipes
import gort.overwatcher.troubleshooter.troubleshooter
import gort.pointing
import gort.tile
import gort.tools
import gort.transforms
from gort import config as gort_config
from gort.overwatcher.core import OverwatcherModule

from .services import SimulatedDatabase, SimulatedEvents, SimulatedRedis
from .simulation import (
    DATA_PATH,
    Clock,
    SentCommands,
    SimulatedAPI,
    SimulatedLoop,
    SimulatedLVM,
)


if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator, Generator

    from gort import Gort
    from gort.overwatcher import Overwatcher
    from gort.overwatcher.actor import OverwatcherActor


# Without libyaml only the Python loader is available. See test_without_libyaml.
if not hasattr(yaml, "CFullLoader"):
    yaml.CFullLoader = yaml.FullLoader  # ty: ignore[invalid-assignment]

SSL_CONTEXT = ssl.create_default_context()
DEFAULT_CONFIG = copy.deepcopy(gort_config._BASE)
MODULE_TASKS = [
    task for cls in OverwatcherModule.__subclasses__() for task in cls.tasks
]
MODULE_TASKS_STATE = [copy.copy(task.__dict__) for task in MODULE_TASKS]


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item):
    """Runs all the tests in an event loop with simulated time."""

    return {"simulated": SimulatedLoop}


@pytest.fixture(autouse=True)
def config(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Any]:
    """The default configuration, with the paths in a temporary directory."""

    monkeypatch.setenv("OBSERVATORY", "LCO")
    monkeypatch.delenv("GORT_OVERRIDE_OVERWATCHER", raising=False)
    monkeypatch.delenv("LVMCORE_DIR", raising=False)

    base = copy.deepcopy(DEFAULT_CONFIG)
    base["logging"]["path"] = str(tmp_path / "gort-{SJD}.log")
    base["specs"]["data_path"] = str(tmp_path / "{SJD}")
    base["specs"]["nextExposureNumber"] = str(tmp_path / "nextExposureNumber")
    base["services"]["lvmcore"] = {"path": str(DATA_PATH), "fibermap": "fibermap.yaml"}

    (tmp_path / "nextExposureNumber").write_text("100")

    monkeypatch.setattr(gort_config, "_BASE", base)
    gort_config.load()

    yield gort_config


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The simulated time."""

    clock = Clock()

    monkeypatch.setattr(time, "time", clock.time)
    for module in [
        gort.observer,
        gort.devices.telescope,
        gort.overwatcher.alerts,
        gort.overwatcher.ephemeris,
        gort.overwatcher.observer,
        gort.overwatcher.safety,
        gort.overwatcher.transparency,
        gort.overwatcher.troubleshooter.troubleshooter,
        gort.overwatcher.helpers.notifier,
    ]:
        monkeypatch.setattr(module, "time", clock.time)

    simulated_datetime = clock.datetime()
    for module in [gort.devices.guider, gort.overwatcher.events]:
        monkeypatch.setattr(module, "datetime", simulated_datetime)
    for module in [sdsstools.time, gort.tools]:
        monkeypatch.setattr(module, "datetime", DatetimeModule(simulated_datetime))

    monkeypatch.setattr(
        astropy.time.Time,
        "now",
        lambda: astropy.time.Time(clock.time(), format="unix", scale="utc"),
    )

    return clock


class DatetimeModule:
    """The ``datetime`` module with a different ``datetime`` class."""

    def __init__(self, simulated_datetime):
        self.datetime = simulated_datetime

    def __getattr__(self, name: str):
        import datetime

        return getattr(datetime, name)


@pytest.fixture(autouse=True)
def isolation(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Makes sure that nothing leaves the test and that the tests are independent."""

    def not_allowed(*args, **_):
        raise AssertionError(f"The tests cannot do this: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", not_allowed)
    monkeypatch.setattr(subprocess, "run", not_allowed)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", not_allowed)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", not_allowed)

    # Global state.
    monkeypatch.setattr(gort.transforms, "_FIBERMAP_CACHE", None)
    monkeypatch.setattr(gort.tile.SkyCoordinates, "targets", None)
    monkeypatch.setattr(gort.tile.StandardCoordinates, "targets", None)
    monkeypatch.setattr(gort.overwatcher.Overwatcher, "instance", None)
    monkeypatch.setattr(gort.overwatcher.Overwatcher, "notification_history", {})
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)

    OverwatcherModule.instances.clear()
    for task, state in zip(MODULE_TASKS, MODULE_TASKS_STATE, strict=True):
        task.__dict__.clear()
        task.__dict__.update(copy.deepcopy(state))

    yield

    # Close the log files.
    for name in [*logging.root.manager.loggerDict]:
        if name.startswith("lvmgort-"):
            logger = logging.getLogger(name)
            for handler in [*logger.handlers]:
                handler.close()
                logger.removeHandler(handler)
            del logging.root.manager.loggerDict[name]


@pytest.fixture(autouse=True)
def redis_db(monkeypatch: pytest.MonkeyPatch) -> SimulatedRedis:
    """The simulated Redis."""

    simulated = SimulatedRedis()
    monkeypatch.setattr(redis, "from_url", simulated.client)
    monkeypatch.setattr(aioredis, "from_url", simulated.client)

    return simulated


@pytest.fixture(autouse=True)
def database(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> SimulatedDatabase:
    """The simulated database."""

    path = tmp_path / "database"
    path.mkdir()

    simulated = SimulatedDatabase(path)
    monkeypatch.setattr(peewee, "PostgresqlDatabase", simulated.connect)

    return simulated


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch) -> SimulatedEvents:
    """The simulated exchange of events."""

    simulated = SimulatedEvents()
    monkeypatch.setattr(gort.gort, "send_event", simulated.send)
    monkeypatch.setattr(gort.overwatcher.events, "Subscriber", simulated.subscriber)

    return simulated


@pytest.fixture(autouse=True)
def api(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> SimulatedAPI:
    """The simulated LVM API and scheduler."""

    simulated = SimulatedAPI(clock)

    async def handle_async(_, request: httpx.Request):
        return simulated.handle(request)

    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _, request: simulated.handle(request),
    )
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)

    # Loading the certificates for each client takes most of the time of the tests.
    monkeypatch.setattr(
        "httpx._transports.default.create_ssl_context",
        lambda **_: SSL_CONTEXT,
    )

    return simulated


@pytest.fixture()
def sent() -> SentCommands:
    """The commands sent to the actors."""

    return SentCommands()


@pytest.fixture(autouse=True)
def pings(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Hosts that do not reply to pings."""

    hosts_down: set[str] = set()

    async def ping(host: str):
        await asyncio.sleep(0.1)
        return host not in hosts_down

    monkeypatch.setattr(gort.devices.ag, "ping_host", ping)
    monkeypatch.setattr(gort.overwatcher.troubleshooter.recipes, "is_host_up", ping)

    return hosts_down


@pytest.fixture(autouse=True)
def lvm(
    sent: SentCommands, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> SimulatedLVM:
    """The simulated actors."""

    simulated = SimulatedLVM(sent, tmp_path)

    async def start(client, *args, **kwargs):
        return await simulated.start(client, *args, **kwargs)

    async def stop(client):
        await simulated.stop(client)

    async def publish(client, *args, **kwargs):
        await simulated.publish(client, *args, **kwargs)

    monkeypatch.setattr(AMQPClient, "start", start)
    monkeypatch.setattr(AMQPClient, "stop", stop)
    monkeypatch.setattr(AMQPClient, "_publish_message", publish)

    return simulated


@pytest.fixture()
async def gort_client(lvm: SimulatedLVM) -> AsyncGenerator[Gort]:
    """A :obj:`.Gort` instance connected to the simulated actors."""

    from gort import Gort

    client = Gort(verbosity="debug", log_file_path=False, use_rich_output=False)
    await client.init()

    lvm.sent.clear()

    yield client

    await client.stop()


@pytest.fixture()
def logs(gort_client: Gort) -> LogRecorder:
    """The messages in the GORT log."""

    return LogRecorder(gort_client)


class LogRecorder(logging.Handler):
    """Records the messages in the GORT log, as ``<LEVEL> <message>``."""

    def __init__(self, client: Gort):
        super().__init__(logging.DEBUG)

        self.messages: list[str] = []
        client.log.addHandler(self)

    def emit(self, record: logging.LogRecord):
        self.messages.append(f"{record.levelname} {record.getMessage()}")

    def __contains__(self, text: str):
        return any(text in message for message in self.messages)

    def matching(self, text: str):
        """Returns the messages that include a text."""

        return [message for message in self.messages if text in message]


class Notifications(list[str]):
    """The Overwatcher notifications, as ``<LEVEL> <message>``."""

    REQUEST: ClassVar[str] = "POST /notifications/create"

    def __init__(self, api: SimulatedAPI):
        self.api = api
        api.set(self.REQUEST, self._create)

    def _create(self, request: httpx.Request):
        payload = self.payloads[-1]
        message = payload["message"].split("\n")[0]
        self.append(f"{payload['level']} {message}")

    @property
    def payloads(self) -> list[dict[str, Any]]:
        """Returns the payloads sent to the API."""

        return self.api.payloads(self.REQUEST)

    def matching(self, text: str):
        """Returns the notifications that include a text."""

        return [message for message in self if text in message]


@pytest.fixture()
def notifications(api: SimulatedAPI) -> Notifications:
    """The notifications emitted by the Overwatcher."""

    api.set("POST /logs/night-logs/comments/add", True)

    return Notifications(api)


@pytest.fixture()
async def overwatcher(
    gort_client: Gort, notifications: Notifications
) -> AsyncGenerator[Overwatcher]:
    """An Overwatcher connected to the simulated actors, but not running."""

    from gort.overwatcher import Overwatcher

    overwatcher = Overwatcher(gort_client)

    yield overwatcher

    # Do not use Overwatcher.cancel() since a test may have left it in a bad state.
    for task in asyncio.all_tasks():
        if task is not asyncio.current_task():
            task.cancel()
    await asyncio.sleep(0)


@pytest.fixture()
async def running_overwatcher(overwatcher: Overwatcher) -> Overwatcher:
    """An Overwatcher that is running, but not enabled."""

    await overwatcher.run()
    await asyncio.sleep(20)

    return overwatcher


@pytest.fixture()
async def overwatcher_actor(
    overwatcher: Overwatcher,
) -> AsyncGenerator[OverwatcherActor]:
    """The Overwatcher actor. The Overwatcher is not running."""

    from gort.overwatcher.actor import OverwatcherActor

    actor = await setup_test_actor(cast("Any", OverwatcherActor("lvm.overwatcher")))

    yield cast("OverwatcherActor", actor)

    gc.collect()
