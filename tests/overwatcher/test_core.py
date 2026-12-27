#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_core.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING

import pytest

from gort.exceptions import GortError
from gort.overwatcher.core import (
    OverwatcherBaseTask,
    OverwatcherModule,
    OverwatcherModuleTask,
)


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..simulation import Clock


class Task(OverwatcherBaseTask):
    """A task that finishes, fails, or runs until it is cancelled."""

    name = "test"

    def __init__(self, error: Exception | None = None, duration: float = 5):
        super().__init__()

        self.error = error
        self.duration = duration
        self.n_runs = 0

    async def task(self):
        self.n_runs += 1
        await asyncio.sleep(self.duration)
        if self.error:
            raise self.error


def make_task(keep_alive: bool, restart_on_error: bool, **kwargs) -> Task:
    attrs = {"keep_alive": keep_alive, "restart_on_error": restart_on_error}
    return type("Task", (Task,), attrs)(**kwargs)


@pytest.mark.parametrize(
    "keep_alive,restart_on_error,fails,restarts",
    [
        (True, True, False, True),
        (True, True, True, True),
        (True, False, True, True),
        (False, True, True, True),
        (False, True, False, False),
        (False, False, True, False),
    ],
)
async def test_restart(
    clock: Clock, keep_alive: bool, restart_on_error: bool, fails: bool, restarts: bool
) -> None:
    error = ValueError("It failed.") if fails else None
    task = make_task(keep_alive, restart_on_error, error=error)

    await task.run()
    await clock.advance(20)
    await task.cancel()

    assert task.n_runs == (4 if restarts else 1)


async def test_cancel(clock: Clock) -> None:
    task = make_task(True, True)
    await task.run()
    await clock.advance(1)
    await task.cancel()
    await clock.advance(20)

    assert task.n_runs == 1
    assert task._task_runner is None


async def test_restart_method(clock: Clock) -> None:
    task = make_task(True, True, duration=100)
    await task.run()
    await clock.advance(1)
    await task.restart()
    await clock.advance(1)

    assert task.n_runs == 2
    await task.cancel()


async def test_cancelled_task_is_restarted(clock: Clock) -> None:
    task = make_task(True, True, duration=100)
    await task.run()
    await clock.advance(1)
    assert task._task_runner is not None
    task._task_runner.cancel()
    await clock.advance(5)

    assert task.n_runs == 2
    await task.cancel()


async def test_cancelled_task_is_restarted_twice(clock: Clock) -> None:
    task = make_task(True, True, duration=100)
    await task.run()
    for _ in range(2):
        await clock.advance(5)
        assert task._task_runner is not None
        task._task_runner.cancel()
    await clock.advance(5)

    n_runs = task.n_runs
    await task.cancel()
    assert n_runs == 3


async def test_cancelled_task_is_not_restarted(clock: Clock) -> None:
    task = make_task(False, True, duration=100)
    await task.run()
    await clock.advance(1)
    assert task._task_runner is not None
    task._task_runner.cancel()
    await clock.advance(5)

    assert task.n_runs == 1
    await task.cancel()


class SlowTask(Task):
    """A task that needs some time to stop, and that may fail while stopping."""

    async def task(self):
        try:
            await super().task()
        finally:
            await asyncio.sleep(3)
            if self.error:
                raise self.error


@pytest.mark.parametrize("error", [None, ValueError("It failed.")])
async def test_cancel_slow_task(clock: Clock, error: Exception | None) -> None:
    """The monitoring does not restart a task that is being cancelled."""

    task = SlowTask(error=error, duration=100)
    await task.run()
    await clock.advance(1)
    heartbeat = task._heartbeat_task
    assert heartbeat is not None

    cancelling = asyncio.create_task(task.cancel())
    await clock.advance(1)
    assert heartbeat.cancelled()

    await clock.advance(20)
    await cancelling
    assert task.n_runs == 1
    assert task._task_runner is None


async def test_restart_method_fails_cancelling(clock: Clock) -> None:
    """The task starts again even if the previous one fails while stopping."""

    task = SlowTask(error=ValueError("It failed."), duration=100)
    await task.run()
    await clock.advance(1)
    restarting = asyncio.create_task(task.restart())
    await clock.advance(10)
    await restarting

    assert task.n_runs == 2
    assert task._task_runner is not None and not task._task_runner.done()

    task.error = None
    cancelling = asyncio.create_task(task.cancel())
    await clock.advance(10)
    await cancelling


async def test_base_task_not_implemented() -> None:
    with pytest.raises(NotImplementedError):
        await OverwatcherBaseTask().task()


async def test_module_task(ready: Overwatcher) -> None:
    task = ready.safety.tasks[0]

    assert task.module is ready.safety
    assert task.overwatcher is ready
    assert task.gort is ready.gort
    assert task.config is ready.gort.config
    assert task.log is ready.safety.log
    assert task.notify == ready.notify


async def test_module_task_without_module() -> None:
    with pytest.raises(GortError, match="not been associated with a module"):
        _ = OverwatcherModuleTask().module


async def test_module_task_restart(ready: Overwatcher, clock: Clock) -> None:
    await ready.safety.run()
    task = ready.safety.tasks[0]
    previous = task._task_runner

    await task.restart()
    assert task.module is ready.safety
    assert previous is not None and previous.cancelled()

    # The new task is also monitored.
    assert task._task_runner is not None and task._task_runner is not previous
    restarted = task._task_runner
    await clock.advance(1)
    restarted.cancel()
    await clock.advance(3)
    assert task._task_runner is not restarted
    assert not task._task_runner.done()

    await ready.safety.cancel()


async def test_module_task_restart_without_module() -> None:
    with pytest.raises(GortError, match="not been associated with a module"):
        await OverwatcherModuleTask().restart()


async def test_module(ready: Overwatcher, clock: Clock) -> None:
    module = ready.safety

    await module.run()
    assert clock.elapsed == module.delay
    assert module.is_running

    with pytest.raises(GortError, match="already running"):
        await module.run()

    await module.cancel()
    assert not module.is_running
    await module.reset()


def test_module_without_tasks() -> None:
    class Module(OverwatcherModule):
        pass

    with pytest.raises(RuntimeError, match="must define a `tasks` attribute"):
        Module(None)  # ty: ignore[invalid-argument-type]
