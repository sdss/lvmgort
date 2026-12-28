#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2024-03-27
# @Filename: calibration.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import enum
import pathlib
import time

from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast

from astropy import time as ap_time
from pydantic import BaseModel, Field, model_validator

from sdsstools import read_yaml_file

from gort.exceptions import OverwatcherError
from gort.overwatcher.core import OverwatcherModule, OverwatcherModuleTask
from gort.recipes.calibrations import ExposureTimeTooLong
from gort.tools import (
    add_night_log_comment,
    cancel_task,
    decap,
    redis_client_sync,
    try_or_pass,
)


if TYPE_CHECKING:
    from gort.overwatcher.ephemeris import EphemerisModel
    from gort.overwatcher.helpers.notifier import NotificationLevel
    from gort.overwatcher.overwatcher import Overwatcher


__all__ = ["CalibrationsOverwatcher"]


ETC_DIR = pathlib.Path(__file__).parent / "../etc/"

PathType = str | pathlib.Path
TimeModeType = Literal["secs_after_sunset", "secs_before_sunrise", "jd", "utc"]
CalsDataType = PathType | list["CalibrationModel"] | list[dict[str, Any]]


class CalibrationModel(BaseModel):
    """Calibration model."""

    name: str = Field(
        ...,
        title="The name of the calibration.",
    )
    recipe: str = Field(
        ...,
        title="The recipe to use.",
    )
    min_start_time: float | None = Field(
        default=None,
        title="The minimum start time. The format depends on time_mode.",
    )
    max_start_time: float | None = Field(
        default=None,
        title="The maximum start time. The format depends on time_mode.",
    )
    time_mode: TimeModeType | None = Field(
        default=None,
        title="The time mode for the calibration.",
    )
    after: str | None = Field(
        default=None,
        title="Run after this calibration.",
    )
    required: bool = Field(
        default=True,
        title="Whether the calibration is required. Currently not used.",
    )
    dome: Literal["open", "closed"] | None = Field(
        default=None,
        title="Whether the dome should be open during the calibration. A null value "
        "will keep the dome in the current position.",
    )
    close_dome_after: bool = Field(
        default=False,
        title="Whether the dome should be closed after the calibration.",
    )
    abort_observing: bool = Field(
        default=False,
        title="Whether observing should be immediately aborted to "
        "allow the calibration to start.",
    )
    priority: int = Field(
        default=5,
        title="The priority of the calibration. Currently not used.",
    )
    max_try_time: float = Field(
        default=300,
        title="The maximum time in seconds to attempt the calibration if it fails. "
        "If max_start_time is reached during this period, the calibrations fails.",
    )
    allow_post_observing_recovery: bool = Field(
        default=True,
        title="Whether the calibration can be run after observing has finished "
        "if it initially failed.",
    )
    disabled: bool = Field(
        default=False,
        title="Whether the calibration is disabled.",
    )
    extra_args: dict[str, Any] = Field(
        default_factory=dict,
        title="Extra arguments to pass to the recipe.",
    )

    @model_validator(mode="after")
    def validate_start_time(self) -> Self:
        """Ensure that ``after`` or ``min_start_time`` are defined."""

        if not self.after and self.min_start_time is None:
            raise OverwatcherError("min_start_time or after are required.")

        return self


class CalibrationState(enum.StrEnum):
    """The state of a calibration."""

    WAITING = "waiting"
    RUNNING = "running"
    RETRYING = "retrying"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DONE = "done"


class Calibration:
    """Keeps track of the state of a calibration."""

    def __init__(
        self,
        schedule: CalibrationSchedule,
        calibration: CalibrationModel | dict[str, Any],
    ):
        self.schedule = schedule
        self.ephemeris = self.schedule.ephemeris

        self.model = (
            calibration
            if isinstance(calibration, CalibrationModel)
            else CalibrationModel(**calibration)
        )

        self.name = self.model.name
        self.start_time, self.max_start_time = self.get_start_time()

        self.state = CalibrationState.WAITING
        self._start_time_actual: float | None = None

    def get_start_time(self) -> tuple[float | None, float | None]:
        """Determines the actual time at which the calibration will start.

        Also returns the latest time at which the calibration can start (which
        could be ``None`` if there is no limit). All times are returned as UNIX
        timestamps.

        """

        cal = self.model

        if cal.min_start_time is None and cal.max_start_time is None:
            return None, None

        sunrise = self.ephemeris.sunrise
        sunset = self.ephemeris.sunset

        min_start_time: float | None = None
        max_start_time: float | None = None

        # Convert everything to JD for now.
        if cal.time_mode == "secs_after_sunset":
            if cal.min_start_time is not None:
                min_start_time = sunset + cal.min_start_time / 86400
            if cal.max_start_time is not None:
                max_start_time = sunset + cal.max_start_time / 86400

        elif cal.time_mode == "secs_before_sunrise":
            if cal.min_start_time is not None:
                min_start_time = sunrise - cal.min_start_time / 86400
            if cal.max_start_time is not None:
                max_start_time = sunrise - cal.max_start_time / 86400

        elif cal.time_mode == "jd":
            if cal.min_start_time is not None:
                min_start_time = cal.min_start_time
            if cal.max_start_time is not None:
                max_start_time = cal.max_start_time

        elif cal.time_mode == "utc":
            # SJD at the time of observation is always the following midnight.
            # In this case we want to refer times from the previous midnight.
            base_date = ap_time.Time(self.ephemeris.SJD - 1, format="mjd")

            if cal.min_start_time is not None:
                min_time_d = ap_time.TimeDelta(cal.min_start_time * 3600, format="sec")
                min_start_time = (base_date + min_time_d).jd  # ty: ignore

            if cal.max_start_time is not None:
                max_start_time_c = cal.max_start_time
                if cal.min_start_time and max_start_time_c < cal.min_start_time:
                    max_start_time_c += 24
                max_time_d = ap_time.TimeDelta(max_start_time_c * 3600, format="sec")
                max_start_time = (base_date + max_time_d).jd  # ty: ignore

        # Now convert JD to UNIX ap_time.
        min_start_time_unix: float | None = None
        max_start_time_unix: float | None = None

        if min_start_time is not None:
            min_start_time_unix = ap_time.Time(min_start_time, format="jd").unix  # ty: ignore

        if max_start_time is not None:
            max_start_time_unix = ap_time.Time(max_start_time, format="jd").unix  # ty: ignore

        return min_start_time_unix, max_start_time_unix

    def to_dict(self) -> dict[str, Any]:
        """Returns the calibration as a dictionary."""

        return {
            "name": self.name,
            "state": self.state.name.lower(),
        }

    def is_finished(self) -> bool:
        """Returns ``True`` if the calibration is done or has failed."""

        return self.state in (
            CalibrationState.DONE,
            CalibrationState.FAILED,
            CalibrationState.CANCELLED,
        )

    async def record_state(
        self,
        state: CalibrationState | None = None,
        fail_reason: str = "unespecified reason",
        add_to_night_log: bool = True,
    ) -> None:
        """Records the state of the calibration in Redis."""

        if state is not None:
            self.state = state

        if state == CalibrationState.RUNNING:
            self._start_time_actual = time.time()

        with redis_client_sync() as redis:
            key = f"overwatcher:calibrations:{self.schedule.sjd}"

            # Check that the key exists. If it does not, it means that update_schedule()
            # has not been called yet.
            if redis.json().get(key) is None:
                cals_file = self.schedule.cals_overwatcher.cals_file
                await self.schedule.cals_overwatcher.reset(cals_file)

            redis.json().set(key, f".{self.name}.state", self.state.name.lower())

        # Add a comment to the night log section for issues indicating the calibration
        # has failed and the reason for it.
        if state == CalibrationState.FAILED and add_to_night_log:
            if not fail_reason.endswith("."):
                fail_reason += "."

            await add_night_log_comment(
                f"Calibration {self.name} failed. Reason: {decap(fail_reason)}"
                " See log for more details.",
                category="overwatcher",
            )


class CalibrationSchedule:
    """A class to handle how to schedule calibrations.

    Parameters
    ----------
    cals_overwatcher
        The calibrations overwatcher instance that will monitor the schedule.
    cals_data
        The calibration data to use to generate the schedule. Either a YAML file
        with the calibrations to be taken, or a list of ``CalibrationModel`` instances.
    update
        Update the schedule on init.

    """

    def __init__(
        self,
        cals_overwatcher: CalibrationsOverwatcher,
        cals_data: CalsDataType,
        update: bool = True,
    ):
        self.cals_overwatcher = cals_overwatcher
        self.log = self.cals_overwatcher.log

        self.calibrations: list[Calibration] = []

        # These are set by .refresh()
        self.sjd: int = 0
        self.ephemeris: EphemerisModel

        if update:
            self.update_schedule(cals_data=cals_data)

    def get_calibration(self, name: str):
        """Returns a calibration by name."""

        for cal in self.calibrations:
            if cal.name == name:
                return cal

        return None

    def update_schedule(
        self,
        cals_data: CalsDataType | None = None,
        reset: bool = False,
    ):
        """Generates a schedule of calibrations for the night."""

        if not self.cals_overwatcher.overwatcher.ephemeris.ephemeris:
            self.log.error("Ephemeris are not available. Not updating schedule.")
            return

        self.ephemeris = self.cals_overwatcher.overwatcher.ephemeris.ephemeris
        self.sjd = self.cals_overwatcher.overwatcher.ephemeris.sjd

        # Update the calibration models.
        if cals_data is not None:
            if isinstance(cals_data, (list, tuple)):
                cals_data = [
                    CalibrationModel(**cal) if isinstance(cal, dict) else cal
                    for cal in cals_data
                ]
            else:
                cals_data = self.read_file(cals_data)

            self.calibrations = [Calibration(self, cal) for cal in cals_data]

        else:
            pass

        if len(self.calibrations) == 0:
            self.log.warning("No calibrations found.")
            return

        self.log.info(f"Updating calibrations schedule for SJD {self.sjd}.")

        # Get the state of the calibrations from Redis. This is important if for
        # example the overwatcher is restarted after some calibrations have already
        # been taken. We use sync Redis because this should be fast and allows
        # update_schedule() to be called by __init__().
        with redis_client_sync() as redis:
            # The key we use to store the information for this SJD.
            key = f"overwatcher:calibrations:{self.sjd}"

            # Check if the key exists. If it does not, it means we haven't done
            # anything yet for this SJD.
            if not redis.exists(key):
                # Purge all existing data.
                data = {cal.name: cal.to_dict() for cal in self.calibrations}
                redis.json().set(key, "$", data)
            else:
                # Get calibration data from Redis and update the object.
                redis_cal_keys = redis.json().objkeys(key, "$")
                if redis_cal_keys is not None:
                    redis_cal_keys = redis_cal_keys[0]

                for cal in self.calibrations:
                    if not reset and redis_cal_keys and cal.name in redis_cal_keys:
                        state = cast(str, redis.json().get(key, f".{cal.name}.state"))
                        cal.state = CalibrationState(state.lower())
                    else:
                        redis.json().set(key, f".{cal.name}", cal.to_dict())

    def read_file(self, filename: PathType) -> list[CalibrationModel]:
        """Loads calibrations from a file."""

        cal_data = read_yaml_file(filename)
        if not isinstance(cal_data, (list, tuple)):
            raise TypeError("Calibrations file is badly formatted.")

        return [CalibrationModel(**cal) for cal in cal_data]

    async def get_next(self) -> Calibration | None:
        """Returns the next calibration or ``None`` if no calibration is due.

        Takes into account open dome buffer time.

        """

        # First check if any calibration is running. If that's the case,
        # return it immediately.
        for cal in self.calibrations:
            if cal.state == CalibrationState.RUNNING:
                return cal

        overwatcher = self.cals_overwatcher.overwatcher
        open_dome_buffer = overwatcher.config["overwatcher.schedule.open_dome_buffer"]

        # Do not allow calibrations if the Overwatcher is troubleshooting.
        if overwatcher.state.troubleshooting:
            return None

        now: float = time.time()
        done_cals: set[str] = set()

        for cal in sorted(
            self.calibrations,
            key=lambda x: x.model.priority,
            reverse=True,
        ):
            if cal.name in done_cals or cal.is_finished():
                done_cals.add(cal.name)
                continue

            if cal.state == CalibrationState.RETRYING:
                return cal

            if cal.model.disabled:
                continue

            # If it's too late to start the calibration, skip it.
            if cal.max_start_time is not None and now > cal.max_start_time:
                await overwatcher.notify(
                    f"Skipping calibration {cal.name} as it's too late to start it.",
                    level="error",
                )
                await cal.record_state(
                    CalibrationState.FAILED,
                    fail_reason="too late to start the calibration.",
                )
                continue

            if cal.model.after is not None and cal.model.after not in done_cals:
                continue

            if cal.start_time is None:
                if cal.model.after is not None:
                    return cal

                self.log.warning(
                    f"Calibration {cal.name} has no start time and after is null. "
                    "This should not happen."
                )
                await cal.record_state(CalibrationState.FAILED, add_to_night_log=False)
                continue

            # If the calibration start time is too fast in the future even considering
            # that we may need to move the dome, continue. This is mostly to avoid
            # too many calls to gort.enclosure.is_open() which are kind of slow.
            if now < cal.start_time - open_dome_buffer:
                continue

            # If the calibration requires a specific position for the dome,
            # check the current dome position and adjust the start time if needed.
            min_start_time_dome: float = cal.start_time
            if (dome_requested := cal.model.dome) is not None:
                dome_open = await overwatcher.dome.is_opening()
                dome_requested_bool = dome_requested == "open"

                if dome_requested_bool is not dome_open:
                    min_start_time_dome = cal.start_time - open_dome_buffer

            if now >= min_start_time_dome:
                return cal

        return None


class CalibrationsMonitor(OverwatcherModuleTask["CalibrationsOverwatcher"]):
    """Monitors the calibrations schedule."""

    name = "calibrations_monitor"
    keep_alive = True
    restart_on_error = True

    async def task(self):
        """Runs the calibration monitor."""

        notify = self.overwatcher.notify

        while True:
            await asyncio.sleep(10)

            # Do not interfere with a calibration that is being recovered.
            if self.module.is_task_running():
                continue

            next_calibration = await self.module.schedule.get_next()
            allow_calibrations = self.module.overwatcher.state.allow_calibrations

            # The recovery may have started while we were waiting.
            if self.module.is_task_running():
                continue

            if next_calibration is not None and allow_calibrations:
                name = next_calibration.name
                try:
                    self.module._calibration_task = asyncio.create_task(
                        self.module.run_calibration(next_calibration)
                    )
                    await self.module._calibration_task

                except asyncio.CancelledError:
                    if not next_calibration.is_finished():
                        await notify(
                            f"Calibration {name} has been cancelled.",
                            level="warning",
                        )
                        await next_calibration.record_state(CalibrationState.CANCELLED)

                    # If it is the monitor that is being cancelled, let it finish.
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling() > 0:
                        raise

                except ExposureTimeTooLong as ee:
                    # This is a particular case when the exposure time for a twilight
                    # flat is too long. This is not exactly an error, since we now it
                    # often happens and that point we should have exposed most fibres,
                    # so we just mark the calibration as done and issue a notification,
                    # but not an error.
                    if not next_calibration.is_finished():
                        await notify(str(ee.raw_message), level="warning")
                        await notify(f"Calibration {name} is done.")

                except Exception as ee:
                    if not next_calibration.is_finished():
                        await notify(
                            f"Error running calibration {name}: {decap(ee)}",
                            level="error",
                        )
                        await next_calibration.record_state(
                            CalibrationState.FAILED,
                            fail_reason=str(ee),
                        )

                finally:
                    close_dome_after = next_calibration.model.close_dome_after
                    dome_closed = await self.module.overwatcher.dome.is_closing()
                    dome_locked = self.overwatcher.dome.locked

                    if next_calibration.state == CalibrationState.RETRYING:
                        # If the calibration is retrying, we do not close the dome
                        # or mark it as done. Move to the next iteration of the loop.
                        pass

                    else:
                        if close_dome_after and not dome_closed:
                            if not dome_locked:
                                await notify(f"Closing dome after calibration {name}.")
                                await try_or_pass(self.overwatcher.dome.close())
                            else:
                                await notify(
                                    "Dome is locked. Not closing it after calibration.",
                                    level="warning",
                                )

                        if not next_calibration.is_finished():
                            await next_calibration.record_state(CalibrationState.DONE)


class CalibrationsOverwatcher(OverwatcherModule):
    """Calibrations overwatcher module."""

    name = "calibration"
    delay = 3

    tasks: ClassVar[list[OverwatcherModuleTask]] = [CalibrationsMonitor()]

    def __init__(
        self,
        overwatcher: Overwatcher,
        cals_file: str | pathlib.Path | None = None,
    ):
        super().__init__(overwatcher)

        self._default_cals_file = ETC_DIR / "calibrations.yaml"

        # The file passed takes precedence over the one in the configuration.
        cals_file = cals_file or overwatcher.config["overwatcher.calibrations_file"]
        self.cals_file = pathlib.Path(cals_file or self._default_cals_file).expanduser()

        self.schedule = CalibrationSchedule(self, self.cals_file, update=False)

        self._calibration_task: asyncio.Task | None = None

    async def reset(self, cals_file: str | pathlib.Path | None = None):
        """Resets the list of calibrations for a new SJD.

        This method is usually called by the ephemeris overwatcher when a new SJD
        is detected.

        """

        while self.overwatcher.ephemeris.ephemeris is None:
            self.log.error("Ephemeris is not available. Cannot reset calibrations.")
            await asyncio.sleep(5)

        if cals_file is not None:
            self.cals_file = cals_file

        try:
            self.schedule.update_schedule(self.cals_file)
        except Exception as ee:
            self.log.error(
                f"Error updating calibrations schedule: {decap(ee)}",
                exc_info=ee,
            )

    def get_running_calibration(self):
        """Returns the calibration currently running."""

        for cal in self.schedule.calibrations:
            if cal.state == CalibrationState.RUNNING:
                return cal

    def is_calibrating(self):
        """Returns True if a calibration is currently running."""

        return self.get_running_calibration() is not None

    def is_task_running(self):
        """Returns True if the task that runs a calibration has not finished."""

        return self._calibration_task is not None and not self._calibration_task.done()

    async def recover_calibration(self, calibration: Calibration) -> bool:
        """Runs a calibration that failed or was not taken at its scheduled time.

        Parameters
        ----------
        calibration
            The calibration to run. It can be already finished, and its maximum start
            time is ignored.

        Returns
        -------
        recovered
            Whether the calibration was completed. The final state of the calibration
            is always recorded.

        """

        if self.is_task_running() or self.is_calibrating():
            raise OverwatcherError("Another calibration is running.")

        # Use the same attribute as the monitor so that cancel() works.
        task = asyncio.create_task(self.run_calibration(calibration, recovery=True))
        self._calibration_task = task

        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            await cancel_task(task)
            await calibration.record_state(CalibrationState.CANCELLED)
            raise

        if task.cancelled():
            await calibration.record_state(CalibrationState.CANCELLED)
            return False

        if error := task.exception():
            await calibration.record_state(
                CalibrationState.FAILED,
                fail_reason=str(error),
            )
            raise error

        if calibration.state == CalibrationState.RETRYING:
            # Do not let the monitor retry it.
            await calibration.record_state(
                CalibrationState.FAILED,
                fail_reason="the calibration could not be recovered.",
            )

        if calibration.state == CalibrationState.FAILED:
            return False

        await calibration.record_state(CalibrationState.DONE)
        return True

    async def run_calibration(self, calibration: Calibration, recovery: bool = False):
        """Runs a calibration.

        Parameters
        ----------
        calibration
            The calibration to run.
        recovery
            If :obj:`True`, runs the calibration even if it has already finished or
            it is too late to start it. Use `.recover_calibration` instead of setting
            this directly.

        """

        notify = self.overwatcher.notify

        name = calibration.name
        max_start_time = calibration.max_start_time
        dome = calibration.model.dome

        recipe = calibration.model.recipe
        extra_args = calibration.model.extra_args

        if calibration.is_finished() and not recovery:
            self.log.warning(f"Calibration {name} is already finished. Skipping.")
            return

        if self.overwatcher.state.dry_run:
            self.log.warning(f"Dry-run mode. Marking calibration {name} done.")
            await calibration.record_state(CalibrationState.DONE)
            return

        running_cal = self.get_running_calibration()
        if running_cal is not None:
            await self._fail_calibration(
                calibration,
                f"Cannot run {name}. A calibration is already running!",
                level="warning",
            )
            return

        if calibration.state == CalibrationState.RUNNING:
            self.log.warning(
                f"Calibration {name} is recorded as running but it is not. "
                "Setting its status to WAITING."
            )
            await calibration.record_state(CalibrationState.WAITING)

        if not self.overwatcher.state.allow_calibrations:
            await self._fail_calibration(
                calibration,
                f"Cannot run {name}. Calibrations are disabled.",
                level="error",
            )
            return

        if calibration.state != CalibrationState.RETRYING:
            await notify(f"Running calibration {name}.")

        await calibration.record_state(CalibrationState.RUNNING)

        now = time.time()
        if not recovery and max_start_time is not None and now > max_start_time:
            await notify(
                f"Skipping calibration {name} as it's too late to start it.",
                level="warning",
            )
            await calibration.record_state(
                CalibrationState.FAILED,
                fail_reason="too late to start the calibration.",
            )
            return

        if self.overwatcher.state.observing:
            immediate = calibration.model.abort_observing

            await notify(f"Aborting observations to run calibration {name}.")
            await self.overwatcher.observer.stop_observing(
                reason="Scheduled calibration",
                immediate=immediate,
                block=True,
            )

        if dome is not None:
            dome_new = dome == "open"
            dome_current = await self.overwatcher.dome.is_opening()
            needs_dome_change = dome_new != dome_current

            if needs_dome_change:
                if await self.overwatcher.dome.is_moving():
                    try:
                        await notify("The dome is moving. Waiting for it to stop.")
                        await asyncio.wait_for(
                            self.overwatcher.dome.wait_until_idle(),
                            timeout=180,
                        )
                    except TimeoutError:
                        await self._fail_calibration(
                            calibration,
                            f"Cannot move dome for calibration {name}. "
                            "Dome is still moving after 3 minutes.",
                            level="error",
                            fail_now=True,
                        )
                        return

                if not self.overwatcher.state.safe:
                    # Fail immediately if the weather is not safe. There is little
                    # chance that conditions will improve in the next few minutes.
                    await self._fail_calibration(
                        calibration,
                        f"Cannot move dome for {name}. Weather is not safe.",
                        level="error",
                        fail_now=True,
                    )
                    return

                if not self.overwatcher.state.enabled:
                    await self._fail_calibration(
                        calibration,
                        f"Cannot move dome for {name}. Overwatcher is disabled.",
                        level="error",
                    )
                    return

                if dome == "open" and not dome_current:
                    await notify(f"Opening the dome for calibration {name}.")
                    await self.overwatcher.dome.open()
                elif dome == "closed" and dome_current:
                    await notify(f"Closing the dome for calibration {name}.")
                    await self.overwatcher.dome.close()

        await notify(f"Running recipe {recipe!r} for calibration {name}.")
        await self.overwatcher.gort.execute_recipe(recipe, **extra_args)

        await notify(f"Calibration {name} is done.")
        # We do not set the state to DONE here. That is done in the monitor task
        # after closing the dome. That prevents collisions with the main task that
        # is monitoring for daytime conditions.

    async def cancel(self):
        """Cancel the running calibration."""

        notify = self.overwatcher.notify

        running_calibration = self.get_running_calibration()

        if (
            self._calibration_task is not None
            and not self._calibration_task.done()
            and running_calibration
        ):
            name = running_calibration.name

            await notify(f"Cancelling calibration {name}.", level="warning")
            self._calibration_task = await cancel_task(self._calibration_task)

            await running_calibration.record_state(CalibrationState.CANCELLED)

            # Ensure we close the dome. This is allowed even
            # if the overwatcher is disabled.
            if running_calibration.model.close_dome_after:
                try:
                    await notify(f"Closing the dome after calibration {name}.")
                    await self.overwatcher.dome.close()
                except Exception as ee:
                    await notify(
                        f"Error closing the dome after calibration {name}: {decap(ee)}",
                        level="error",
                    )

    async def stop(self):
        """Cancels the running calibration and stops the tasks of the module."""

        await self.cancel()
        await super().stop()

    async def _fail_calibration(
        self,
        calibration: Calibration,
        message: str,
        level: NotificationLevel = "error",
        repeat_notifications: bool = False,
        fail_now: bool = False,
    ):
        """Decides whether to fail a calibration or continue trying."""

        name = calibration.name
        max_try_time = calibration.model.max_try_time

        was_already_retrying = calibration.state == CalibrationState.RETRYING
        start_time = calibration._start_time_actual

        if max_try_time <= 0 or fail_now:
            await self.overwatcher.notify(message, level=level)
            await calibration.record_state(CalibrationState.FAILED, fail_reason=message)
            return

        await calibration.record_state(CalibrationState.RETRYING)

        if not was_already_retrying:
            await self.overwatcher.notify(message, level=level)
            return

        if start_time and time.time() - start_time > max_try_time:
            await self.overwatcher.notify(
                f"Maximum try time reached for calibration {name}. "
                "Failing the calibration now.",
                level=level,
            )
            await calibration.record_state(
                CalibrationState.FAILED,
                fail_reason="maximum time reached trying to run the calibration. "
                f"Original error: {decap(message)}",
            )
            return

        if repeat_notifications:
            await self.overwatcher.notify(message, level=level)

        return
