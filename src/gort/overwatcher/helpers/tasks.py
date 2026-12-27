#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2024-10-31
# @Filename: tasks.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import abc
import asyncio
import time

import typing
from typing import TYPE_CHECKING, ClassVar, Literal, TypedDict, cast

from astropy.time import Time

from sdsstools import get_sjd

from gort.overwatcher.calibrations import CalibrationState
from gort.tools import (
    add_night_log_comment,
    cancel_task,
    decap,
    redis_client_sync,
)


if TYPE_CHECKING:
    from gort.overwatcher.calibrations import Calibration
    from gort.overwatcher.overwatcher import Overwatcher

# This is only necessary for correct typing but not for runtime.
VALID_TASKS = Literal["pre_observing", "post_observing", "ags_power_cycle"]


class TaskStatus(TypedDict):
    name: str
    mjd: float | None
    done: bool


class DailyTasks(dict[Literal[VALID_TASKS], "DailyTaskBase"]):
    def __init__(self, overwatcher: Overwatcher):
        tasks = {
            DailyTaskClass.name: DailyTaskClass(overwatcher)
            for DailyTaskClass in DailyTaskBase.__subclasses__()
            if DailyTaskClass.name in typing.get_args(VALID_TASKS)
        }
        self.tasks = [task.name for task in tasks.values()]

        tasks = cast(dict[Literal[VALID_TASKS], "DailyTaskBase"], tasks)
        super().__init__(tasks)

    async def run_all(self):
        """Run all the tasks."""

        for task in self.values():
            await task.run()


class DailyTaskBase(metaclass=abc.ABCMeta):
    """A class to handle a daily task."""

    name: ClassVar[str]
    disabled: ClassVar[bool] = False

    def __init__(self, overwatcher: Overwatcher):
        self.overwatcher = overwatcher
        self.notify = overwatcher.notify

        self.gort = overwatcher.gort
        self.config = overwatcher.config

        self._status: TaskStatus = {
            "name": self.name,
            "mjd": get_sjd("LCO"),
            "done": False,
        }

        self.update_status(initial=True)

    def update_status(self, initial: bool = False):
        """Records the status in Redis."""

        current_mjd = get_sjd("LCO")
        key = f"overwatcher:daily_tasks:{self.name}"

        # Get current Redis status.
        with redis_client_sync() as redis:
            redis_status = cast(TaskStatus | None, redis.json().get(key))

        # If the MJD has changed, ignore the Redis status.
        if redis_status is not None and redis_status["mjd"] != current_mjd:
            self._status["done"] = False

        # If we are instantiating the class and the Redis value is valid, use it.
        if initial and redis_status is not None:
            self._status = redis_status
            if redis_status["mjd"] != current_mjd:
                self._status["done"] = False

        # Now ensure the correct MJD and write the status to Redis.
        self._status["mjd"] = current_mjd

        with redis_client_sync() as redis:
            status_payload: dict = dict(self._status)
            redis.json().set(key, "$", status_payload)

    async def run(self):
        """Runs the task."""

        # Check if the MJD has changed. If so, update the status.
        current_mjd = get_sjd("LCO")
        if current_mjd != self._status["mjd"]:
            self.update_status()

        if self.done:
            return

        config_disabled = self.config[f"overwatcher.tasks.{self.name}.disabled"]
        if self.disabled or config_disabled or not await self._should_run():
            return

        await self.overwatcher.notify(f"Running daily task {self.name}.")
        try:
            self.done = await self._run_internal()
        except Exception as err:
            await self.overwatcher.notify(
                f"Error running daily task {self.name}: {decap(err)}",
                level="error",
            )
            self.done = True
            return

        if self.done:
            await self.overwatcher.notify(f"Task {self.name} has been completed.")
        else:
            await self.overwatcher.notify(f"Task {self.name} has failed.")

    async def cancel(self):
        """Cancels anything that the task is running in the background."""

    @abc.abstractmethod
    async def _should_run(self) -> bool:
        """Returns True if the task should run."""

        raise NotImplementedError

    @abc.abstractmethod
    async def _run_internal(self) -> bool:
        """Runs the internal task."""

        raise NotImplementedError

    @property
    def mjd(self):
        """Returns the MJD."""

        return self._status["mjd"]

    @property
    def done(self):
        """Returns True if the task is done."""

        return self._status["done"]

    @done.setter
    def done(self, value: bool):
        """Sets the task as done."""

        assert isinstance(value, bool)

        self._status["done"] = value
        self.update_status()

    def mark_done(self):
        """Marks the task as done."""

        self.done = True


class PreObservingTask(DailyTaskBase):
    """Run the pre-observing tasks.

    This task is run between 30 and 10 minutes before sunset if no calibration is
    ongoing and will take a bias and make sure the telescopes are connected and homed.

    """

    name = "pre_observing"

    async def _should_run(self) -> bool:
        """Returns True if the task should run."""

        if self.overwatcher.ephemeris.ephemeris is None:
            return False

        try:
            specs_idle = await self.gort.specs.are_idle()
        except Exception:
            self.overwatcher.log.error(
                "Task pre_observing: error checking if specs are idle"
            )
            specs_idle = False

        if not specs_idle:
            return False

        # Run this task 30 minutes before sunset.
        now = time.time()

        sunset = Time(self.overwatcher.ephemeris.ephemeris.sunset, format="jd").unix
        assert isinstance(sunset, float)

        return not (
            sunset - now < 0
            or sunset - now > 1800
            or sunset - now < 600
            or self.overwatcher.state.calibrating
            or self.overwatcher.state.observing
        )

    async def _run_internal(self) -> bool:
        """Runs the pre-observing tasks."""

        try:
            await self.overwatcher.gort.execute_recipe(
                "pre-observing",
                reboot_ags=True,
            )
        except Exception as err:
            await self.overwatcher.notify(
                f"Error running pre-observing task: {decap(err)}",
                level="critical",
            )

        # Always mark the task complete, even if it failed.
        return True


class PowerCycleAGsTask(DailyTaskBase):
    """Power cycles all AG cameras 60 minutes before sunset."""

    name = "ags_power_cycle"

    async def _should_run(self) -> bool:
        """Returns True if the task should run."""

        if self.overwatcher.ephemeris.ephemeris is None:
            return False

        # Run this task 30 minutes before sunset.
        now = time.time()

        sunset = Time(self.overwatcher.ephemeris.ephemeris.sunset, format="jd").unix
        assert isinstance(sunset, float)

        key = f"overwatcher.tasks.{self.name}"
        min_time = self.config.get(f"{key}.min_time", 3600)
        max_time = self.config.get(f"{key}.max_time", 3000)

        return not (
            sunset - now < 0
            or sunset - now > min_time
            or sunset - now < max_time
            or self.overwatcher.state.calibrating
            or self.overwatcher.state.observing
        )

    async def _run_internal(self) -> bool:
        """Runs the pre-observing tasks."""

        try:
            # This will power cycle the cameras, restart the actors, and reconnect.
            await self.gort.ags.power_cycle()

            cameras = await self.gort.ags.list_alive_cameras()
            if len(cameras) != self.gort.ags.n_cameras:
                await self.overwatcher.notify(
                    "Some AG cameras failed to reconnect and may not be working.",
                    level="critical",
                )
            else:
                await self.overwatcher.notify("AG cameras have been power cycled.")

        except Exception as err:
            await self.overwatcher.notify(
                f"Error running pre-observing task: {decap(err)}",
                level="critical",
            )

        # Always mark the task complete, even if it failed.
        return True


class PostObservingTask(DailyTaskBase):
    """Run the post-observing tasks.

    This task is run 15 minutes after morning twilight. It runs the post-observing
    recipe but does not send the email (that is done by a cronjob for redundancy).

    The recipe checks that the dome is closed, the telescope is parked, guiders
    are off, etc. It also goes over the calibrations and if a calibration is missing
    and has ``allow_post_observing_recovery=true`` it will try to obtain it. This
    happens in the background, after the task has been marked as done.

    """

    name = "post_observing"

    def __init__(self, overwatcher: Overwatcher):
        super().__init__(overwatcher)

        self._recovery_task: asyncio.Task | None = None

    async def _should_run(self) -> bool:
        """Returns True if the task should run."""

        if self.overwatcher.ephemeris.ephemeris is None:
            return False

        # Time to twilight. This is negative after the twilight has started.
        time_to_twilight = self.overwatcher.ephemeris.time_to_morning_twilight()

        # Run this task 15 minutes after the morning twilight.
        if (
            time_to_twilight is None
            or time_to_twilight > 0
            or time_to_twilight > -900
            or time_to_twilight < -1800
            or self.overwatcher.state.calibrating
            or self.overwatcher.state.observing
        ):
            return False

        try:
            specs_idle = await self.gort.specs.are_idle()
        except Exception:
            self.overwatcher.log.error(
                "Task post_observing: error checking if specs are idle"
            )
            specs_idle = False

        return specs_idle

    async def _run_internal(self) -> bool:
        """Runs the post-observing tasks."""

        notify = self.overwatcher.notify

        try:
            dome_closed = await self.overwatcher.dome.is_closing()
            if not dome_closed:
                await notify("Dome was found open. Closing now.")
                await self.overwatcher.dome.close()
        except Exception as err:
            await notify(f"Error closing the dome: {decap(err)}", level="critical")

        try:
            await self.gort.execute_recipe("post-observing", send_email=True)
        except Exception as err:
            await self.overwatcher.notify(
                f"Error running post-observing task: {decap(err)}",
                level="critical",
            )
            return True

        # The calibrations can take longer than the time that the main task allows for
        # the daily tasks, so run them in the background.
        self._recovery_task = asyncio.create_task(self._recover_calibrations())

        # Always mark the task complete, even if it failed.
        return True

    async def cancel(self):
        """Cancels the recovery of the calibrations."""

        await cancel_task(self._recovery_task)
        self._recovery_task = None

    async def _can_recover(self, calibration: Calibration) -> bool:
        """Returns whether we should try to recover a calibration."""

        model = calibration.model

        # Calibration must not be done (any other state is valid)
        if calibration.state == CalibrationState.DONE:
            return False

        if model.disabled or not model.allow_post_observing_recovery:
            return False

        if not self.overwatcher.state.allow_calibrations:
            return False

        # Calibration must not require moving the dome (model.dome = None)
        # or asks for the dome to be closed and it actually is.
        if model.dome is None:
            return True

        return model.dome == "closed" and await self.overwatcher.dome.is_closed()

    async def _recover_calibrations(self):
        """Tries to take the calibrations that are missing."""

        notify = self.overwatcher.notify

        calibrations_attempted: bool = False

        for calibration in list(self.overwatcher.calibrations.schedule.calibrations):
            name = calibration.name

            try:
                if not await self._can_recover(calibration):
                    continue

                await notify(f"Retrying calibration {name}.")

                calibrations_attempted = True
                calibrations = self.overwatcher.calibrations
                recovered = await calibrations.recover_calibration(calibration)

                if calibration.state == CalibrationState.CANCELLED:
                    # Something else needs to stop the calibrations.
                    await notify("Recovery of the calibrations has been cancelled.")
                    break

                if not recovered:
                    await notify(f"Failed to recover calibration {name}.")
                    continue

                await notify(f"Calibration {name} recovered.")

                # Automatically add a comment to the night log.
                await add_night_log_comment(
                    f"Calibration {name} initially failed and was retaken "
                    "after observations had been completed. Review the "
                    "data quality since the exposures were taken after "
                    "sunrise.",
                    category="overwatcher",
                )

            except Exception as err:
                await notify(f"Error recovering calibration {name}: {decap(err)}")

        # If we have tried a calibration we may have rehomed the telescopes and
        # left them not parked, or the lamps on if it failed.
        if calibrations_attempted:
            self.overwatcher.log.info("Parking telescopes after post-observing cals.")
            for action in (self.gort.nps.calib.all_off, self.gort.telescopes.park):
                try:
                    await action()
                except Exception as err:
                    await notify(
                        f"Error cleaning up after post-observing cals: {decap(err)}",
                        level="error",
                    )
