#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2024-11-01
# @Filename: safety.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
from time import time

from typing import TYPE_CHECKING, ClassVar

from gort.exceptions import GortError
from gort.overwatcher.alerts import ActiveAlert
from gort.overwatcher.core import OverwatcherModule, OverwatcherModuleTask
from gort.overwatcher.helpers.dome import DomeStatus
from gort.tools import decap


if TYPE_CHECKING:
    from gort.overwatcher.overwatcher import NotificationLevel


__all__ = ["SafetyOverwatcher"]


class SafetyMonitorTask(OverwatcherModuleTask["SafetyOverwatcher"]):
    """Closes the dome if it remains open when it is not safe.

    This is a last resort. The task must not end, and it tries to close the dome
    until it is closed or the conditions are safe.

    """

    name = "safety_monitor"
    keep_alive = True
    restart_on_error = True

    INTERVAL: ClassVar[float] = 30

    # Time that we give to the main task to close the dome in unsafe conditions.
    UNSAFE_DELAY: ClassVar[float] = 300

    # If closing the dome fails, the first retries are quicker.
    N_QUICK_RETRIES: ClassVar[int] = 2
    QUICK_RETRY_DELAY: ClassVar[float] = 5

    def __init__(self):
        super().__init__()

        #: Times since the conditions are unsafe, and since there is no safety data.
        self.unsafe_since: float | None = None
        self.no_data_since: float | None = None

        #: Time since the dome is closing.
        self.closing_since: float | None = None

        #: Consecutive failures closing the dome, and when we last notified them.
        self.n_close_failures: int = 0
        self.last_failure_notification: float = 0

        #: The dome closed but its status has not been available since then.
        self.closed_without_status: bool = False

        self._no_data_notified: bool = False

    async def task(self):
        """Checks safety conditions and closes the dome after a delay."""

        while True:
            delay = self.INTERVAL

            try:
                delay = await self.check()
            except Exception as err:
                # This should not happen, but nothing can stop this task.
                self.log.critical(
                    f"Error in safety monitor task: {decap(err)}",
                    exc_info=err,
                )

            await asyncio.sleep(delay)

    async def check(self) -> float:
        """Checks the conditions once. Returns the time to wait until the next check."""

        config = self.config["overwatcher.safety"]
        start_time = time()

        is_safe, alerts = await self.get_alerts()
        dome_status = await self.get_dome_status()

        if dome_status is not None:
            self.closed_without_status = False

            if dome_status & DomeStatus.CLOSED:
                await self.reset()
                return self.INTERVAL

        # Keep track of how long the conditions have been unsafe or unknown. If the
        # alerts are not available, we do not know if they are still unsafe.
        if is_safe is True:
            self.unsafe_since = None
        elif is_safe is False and self.unsafe_since is None:
            self.unsafe_since = start_time

        if is_safe is not None and dome_status is not None:
            await self.reset_no_data()
        elif self.no_data_since is None:
            self.no_data_since = start_time

        now = time()
        unsafe = (
            self.unsafe_since is not None
            and now - self.unsafe_since > self.UNSAFE_DELAY
        )
        no_data = (
            self.no_data_since is not None
            and now - self.no_data_since > config["max_time_without_data"]
        )

        if no_data and not self._no_data_notified:
            self._no_data_notified = True
            await self.notify_safe(
                "The safety monitor task cannot determine whether the conditions are "
                "safe or the dome is open. Assuming that it is unsafe.",
                level="critical",
            )

        # Without data we cannot tell if the dome is open, so do not close it if the
        # last we knew is that the e-stops are in.
        if not unsafe and (not no_data or alerts & ActiveAlert.E_STOPS):
            self.n_close_failures = 0
            self.closing_since = None
            return self.INTERVAL

        if self.closed_without_status:
            return self.INTERVAL

        # If the dome is already closing give it time to finish.
        if dome_status is not None and dome_status & DomeStatus.CLOSING:
            if self.closing_since is None:
                self.closing_since = now
            if now - self.closing_since < config["close_timeout"]:
                return self.INTERVAL
        else:
            self.closing_since = None

        return await self.close_dome(
            "Safety alerts detected and the dome remains open. Closing the dome."
            if unsafe
            else "Safety data is not available. Closing the dome."
        )

    async def close_dome(self, message: str) -> float:
        """Tries to close the dome once. Returns the time to wait until the next check.

        Parameters
        ----------
        message
            The message to notify before the first attempt.

        """

        config = self.config["overwatcher.safety"]

        if self.n_close_failures == 0:
            await self.notify_safe(message, level="error")

        try:
            await asyncio.wait_for(self.module.close_dome(), config["close_timeout"])

            # The dome may not report its status, but we know that the command worked.
            dome_status = await self.get_dome_status()
            closed = DomeStatus.CLOSED | DomeStatus.CLOSING
            if dome_status is not None and not dome_status & closed:
                raise GortError("The dome is not closed after the command.")

        except Exception as err:
            self.n_close_failures += 1
            self.log.critical(
                f"Failed to close the dome (attempt {self.n_close_failures}): "
                f"{decap(err)}",
                exc_info=err,
            )

            # Do not rely on the notifier to limit the repeated notifications since
            # each one of them extends the time during which they are silenced.
            now = time()
            interval = config["failure_notification_interval"]
            if (
                self.n_close_failures == 1
                or now - self.last_failure_notification >= interval
            ):
                self.last_failure_notification = now
                await self.notify_safe(
                    "The safety monitor task has failed to close the dome. "
                    "Unsafe or unknown conditions have been detected. "
                    "Please close the dome immediately!!! Will keep trying.",
                    level="critical",
                )

            if self.n_close_failures <= self.N_QUICK_RETRIES:
                return self.QUICK_RETRY_DELAY
            return config["close_retry_interval"]

        self.closed_without_status = dome_status is None

        if self.n_close_failures > 0:
            self.n_close_failures = 0
            await self.notify_safe(
                "The safety monitor task has managed to close the dome.",
                level="info",
            )

        # Now run a shutdown. This should not try to close the dome since that's
        # already done, but it will stop the observe loop, clean-up, etc.
        try:
            await self.overwatcher.shutdown(
                reason="safety alerts detected",
                disable_overwatcher=True,
            )
        except Exception as err:
            # Make sure that the dome is not opened again.
            self.overwatcher.state.enabled = False

            self.log.error(f"Shutdown failed: {decap(err)}", exc_info=err)
            await self.notify_safe(
                "The dome is closed but the shutdown failed. "
                "The Overwatcher has been disabled.",
                level="error",
            )

        return self.INTERVAL

    async def reset(self):
        """Resets the state after the dome has been closed."""

        self.unsafe_since = None
        self.closing_since = None
        self.n_close_failures = 0

        await self.reset_no_data()

    async def reset_no_data(self):
        """Resets the time without safety data."""

        self.no_data_since = None

        if self._no_data_notified:
            self._no_data_notified = False
            await self.notify_safe("Safety data is available again.", level="info")

    async def notify_safe(self, message: str, level: NotificationLevel):
        """Emits a notification that is never silenced, and that cannot fail."""

        try:
            await self.notify(message, level=level, allow_repeat_notifications=True)
        except Exception as err:
            self.log.error(f"Failed to notify {message!r}: {decap(err)}")

    async def get_alerts(self) -> tuple[bool | None, ActiveAlert]:
        """Returns the active alerts and whether it is safe, or `None` if unknown."""

        try:
            is_safe, alerts = await self.overwatcher.alerts.is_safe()
        except Exception as err:
            self.log.error(f"Error getting the alerts: {decap(err)}", exc_info=err)
            return None, ActiveAlert(0)

        # If is_safe=False but the e-stops are in, we do not want to close the dome.
        if alerts & ActiveAlert.E_STOPS:
            is_safe = True

        # Do not close the dome on people working in the enclosure during daytime. If
        # this fails, the conditions are still unsafe.
        try:
            if self.overwatcher.alerts.is_daytime_door_alert(alerts):
                is_safe = True
        except Exception as err:
            self.log.error(f"Error checking the door alert: {decap(err)}", exc_info=err)

        return is_safe, alerts

    async def get_dome_status(self) -> DomeStatus | None:
        """Returns the status of the dome, or `None` if it is not available."""

        try:
            return await asyncio.wait_for(
                self.overwatcher.dome.status(force=True),
                timeout=60,
            )
        except Exception as err:
            self.log.error(f"Error getting the dome status: {decap(err)}", exc_info=err)
            return None


class SafetyOverwatcher(OverwatcherModule):
    """Monitors alerts."""

    name = "safety"
    tasks: ClassVar[list[OverwatcherModuleTask]] = [SafetyMonitorTask()]
    delay = 10

    async def close_dome(self):
        """Closes the dome. Bypasses all safety checks."""

        # Closes the dome at an extremely low level without parking the telescopes,
        # checking the local status, issuing notifications, etc. This is a last
        # resort to close the dome in case of an emergency and we want to avoid
        # as many steps that could fail as possible.

        await self.gort.enclosure.actor.commands.dome.commands.close(force=True)
