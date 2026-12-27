#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2023-08-13
# @Filename: operations.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import json
import os
import pathlib
from collections.abc import Coroutine

from typing import TYPE_CHECKING, ClassVar

from rich.prompt import Confirm

from sdsstools.time import get_sjd

from gort.overwatcher.helpers import get_actor_ping, restart_actors
from gort.tools import (
    decap,
    get_exposure_list,
    get_lvmapi_route,
    overwatcher_is_running,
)

from .base import BaseRecipe


if TYPE_CHECKING:
    from gort.devices.spec import Spectrograph


__all__ = ["CleanupRecipe", "ShutdownRecipe", "StartupRecipe"]


OPEN_DOME_MESSAGE = """Do not open the dome if you have not checked the following:
* Humidity is below 80%
* Dew point is below the temperature by > 5 degrees (?)
* Wind is below 35 mph
* There is no-one inside the enclosure
* No rain/good conditions confirmed with the Du Pont observers

Du Pont control room:
   (US) +1 626-310-0436
   (Chile) +56 51-2203-609
Slack:
   #lvm-dupont-observing
"""

SHUTDOWN_MESSAGE = """The shutdown recipe has completed.

Please confirm that the dome is closed and the telescopes
are parked by turning on the dome lights with

await g.enclosure.lights.telescope_bright.on()

and checking webcam LVM-TEL06. Then turn off the lights with

await g.enclosure.lights.telescope_bright.off()

If the dome is not closed, please run

await g.enclosure.close(force=True)

If that does not work, please contact the Du Pont observers.

Du Pont control room:
   (US) +1 626-310-0436
   (Chile) +56 51-2203-609
Slack:
   #lvm-dupont-observing
"""


class StartupRecipe(BaseRecipe):
    """Starts the telescopes, runs the calibration sequence, and opens the enclosure."""

    name = "startup"

    async def recipe(
        self,
        open_enclosure: bool = True,
        confirm_open: bool = True,
        focus: bool = True,
    ):
        """Runs the startup sequence.

        Parameters
        ----------
        gort
            The `.Gort` instance to use.
        open_enclosure
            Whether to open the enclosure.
        confirm_open
            If :obj:`True`, asks the user to confirm opening the enclosure.
        focus
            Whether to focus after the enclosure has open.

        """

        self.gort.log.warning("Running the startup sequence.")

        await self.gort.telescopes.home(
            home_telescopes=True,
            home_kms=True,
            home_focusers=True,
            home_fibsel=True,
        )

        self.gort.log.info("Turning off all calibration lamps and dome lights.")
        await self.gort.nps.calib.all_off()
        await self.gort.enclosure.lights.dome_all_off()
        await self.gort.enclosure.lights.spectrograph_room.off()

        self.gort.log.info("Reconnecting AG cameras.")
        await self.gort.ags.reconnect()

        self.gort.log.info("Taking AG darks.")
        await self.gort.guiders.take_darks()

        if open_enclosure:
            if confirm_open:
                self.gort.log.warning(OPEN_DOME_MESSAGE)
                if not Confirm.ask(
                    "Open the dome?",
                    default=False,
                    console=self.gort._console,
                ):
                    return

            self.gort.log.info("Opening the dome ...")
            await self.gort.enclosure.open()

        if open_enclosure and focus:
            self.gort.log.info("Focusing telescopes.")
            await self.gort.guiders.focus()

        self.gort.log.info("The startup recipe has completed.")


class ShutdownRecipe(BaseRecipe):
    """Closes the telescope for the night."""

    name = "shutdown"

    async def recipe(
        self,
        park_telescopes: bool = True,
        additional_close: bool = False,
        disable_overwatcher: bool = False,
        show_message: bool = True,
    ):
        """Shutdown the telescope, closes the dome, etc.

        Parameters
        ----------
        park_telescopes
            Park telescopes (and disables axes). Set to :obj:`False` if only
            closing for a brief period of time. The telescopes are always moved to
            the park position before closing the dome but, if the dome fails to
            close, it will try again without moving them.
        additional_close
            Issues an additional ``close`` command after the dome is closed.
            This is a temporary solution to make sure the dome is closed
            while we investigate the issue with the dome not fully closing
            sometimes.
        disable_overwatcher
            If :obj:`True`, disables the Overwatcher.
        show_message
            If :obj:`True`, shows a message with instructions on how to confirm
            the dome is closed.

        """

        errored: bool = False

        self.gort.log.warning("Running the shutdown sequence.")

        tasks: list[asyncio.Task | Coroutine] = []

        self.gort.log.info("Turning off all lamps.")
        tasks.append(self.gort.nps.calib.all_off())

        self.gort.log.info("Making sure guiders are idle.")
        tasks.append(self.gort.guiders.stop())

        self.gort.log.info("Closing the dome.")
        tasks.append(self._close_dome())

        if disable_overwatcher:
            self.gort.log.info("Disabling the overwatcher.")
            tasks.append(self.gort.send_command("lvm.overwatcher", "disable --now"))

        for task in tasks:
            try:
                await task
            except Exception as err:
                self.gort.log.error(f"Error during shutdown: {decap(err)}")
                errored = True

        if park_telescopes:
            self.gort.log.info("Parking telescopes for the night.")
            try:
                await self.gort.telescopes.park()
            except Exception as err:
                self.gort.log.error(f"Error during shutdown: {decap(err)}")
                errored = True

        if additional_close:
            self.gort.log.info("Closing the dome again.")
            await asyncio.sleep(5)
            await self.gort.enclosure.close(force=True)

        if show_message:
            self.gort.log.warning(SHUTDOWN_MESSAGE)

        if errored:
            raise RuntimeError("There were errors during the shutdown recipe.")

    async def _close_dome(self):
        """Closes the dome. If it fails, tries again without parking the telescopes."""

        try:
            await self.gort.enclosure.close(mode="normal")
        except Exception as err:
            self.gort.log.error(f"Failed to close the dome: {decap(err)}")
            self.gort.log.warning("Closing the dome without parking the telescopes.")

            await asyncio.sleep(5)  # Wait a bit to give the PLC time to clear.
            await self.gort.enclosure.close(park_telescopes=False, mode="normal")


class CleanupRecipe(BaseRecipe):
    """Stops guiders, aborts exposures, and makes sure the system is ready to go."""

    name = "cleanup"

    async def recipe(
        self,
        readout: bool = True,
        turn_lamps_off: bool = True,
        home_telescopes: bool = False,
        reconnect_ags: bool = True,
    ):
        """Runs the cleanup recipe.

        Parameters
        ----------
        readout
            If the spectrographs are idle and with a readout pending,
            reads the spectrographs.
        turn_lamps_off
            If :obj:`True`, turns off the dome lights and calibration lamps.
        home_telescopes
            If :obj:`True`, homes the telescopes after stopping the guiders.
        reconnect_ags
            If :obj:`True`, checks the AG cameras, power cycles them if they are not
            responding, and reconnects them, which requires waiting until they finish
            exposing.

        """

        self.gort.log.info("Stopping the guiders.")
        await self.gort.guiders.stop()

        if not (await self.gort.specs.are_idle()):
            extra_sleep: float = 0
            cotasks = []

            for spec in self.gort.specs.values():
                status = await spec.status()
                names = status["status_names"]

                if await spec.is_reading():
                    self.gort.log.warning(f"{spec.name} is reading. Waiting.")
                    cotasks.append(self._wait_until_spec_is_idle(spec))
                    extra_sleep = 10
                elif await spec.is_exposing():
                    self.gort.log.warning(f"{spec.name} is exposing. Aborting.")
                    cotasks.append(spec.abort())
                elif "IDLE" in names and "READOUT_PENDING" in names:
                    msg = f"{spec.name} has a pending exposure."
                    if readout is False:
                        self.gort.log.warning(f"{msg} Aborting it.")
                        cotasks.append(spec.abort())
                    else:
                        self.gort.log.warning(f"{msg} Reading it.")
                        cotasks.append(spec.actor.commands.read())
                        cotasks.append(self._wait_until_spec_is_idle(spec))
                        extra_sleep = 10

            try:
                await asyncio.gather(*cotasks)

                # HACK: lvmscp says the controller is idle before it actually
                # writes the image to disk. If we reset too fast (as we are going
                # to do just after this) that will crash the exposures.
                # I'll fix that in lvmscp (promise) but for now we add a sleep here
                # to allows the images to post-process and write before resetting.
                await asyncio.sleep(extra_sleep)
            except Exception as ee:
                self.gort.log.error(f"Error during cleanup: {decap(ee)}")
                self.gort.log.warning("Resetting the spectrographs.")

        await self.gort.specs.reset(full=True)

        if turn_lamps_off:
            self.gort.log.info("Turning off all calibration lamps and dome lights.")
            await self.gort.nps.calib.all_off()
            await self.gort.enclosure.lights.dome_all_off()

        if home_telescopes:
            self.gort.log.info("Homing telescopes.")
            await self.gort.telescopes.home(
                home_telescopes=True,
                home_kms=True,
                home_fibsel=True,
            )

        # Turn off lights in the dome.
        await asyncio.gather(
            self.gort.enclosure.lights.telescope_red.off(),
            self.gort.enclosure.lights.telescope_bright.off(),
        )

        if reconnect_ags:
            await self._reconnect_ags()

        self.gort.log.info("Cleanup recipe has completed.")

    async def _reconnect_ags(self):
        """Checks and reconnects the AG cameras."""

        # Check AGs and power cycle if needed.
        try:
            await self.gort.ags.check_cameras(allow_power_cycle=True)
        except Exception as e:
            self.gort.log.error(f"Error checking AG cameras: {decap(e)}")
        else:
            # Reconnect AGs.
            try:
                await self.gort.ags.reconnect()
            except Exception as ee:
                # In some cases, if the cameras are reconnected while exposing, they
                # can go into locked mode. If that happens, we restart the actors.
                error = str(ee)
                if "arv-device-error-quark" in error or "locked mode" in error:
                    self.gort.log.error(
                        "Some cameras may be in locked mode. Restarting actors.",
                        exc_info=ee,
                    )
                    await self.gort.ags.restart()
                    await asyncio.sleep(10)
                    await self.gort.ags.reconnect()
                else:
                    raise

    async def _wait_until_spec_is_idle(self, spec: Spectrograph):
        """Waits until an spectrograph is idle."""

        while True:
            if await spec.is_idle():
                return

            await asyncio.sleep(3)


class PreObservingRecipe(BaseRecipe):
    """Prepares the system for observing."""

    name = "pre-observing"

    async def recipe(self, check_actors: bool = True, reboot_ags: bool = False):
        """Runs the pre-observing sequence."""

        if check_actors:
            self.gort.log.info("Checking actors.")
            actor_ping = await get_actor_ping(discard_disabled=True)
            failed_actors = [actor for actor, ping in actor_ping.items() if not ping]

            if len(failed_actors) > 0:
                self.gort.log.warning(f"Failed to ping actors: {failed_actors}.")
                self.gort.log.info("Restarting actors.")
                await restart_actors(list(failed_actors), self.gort)
                await asyncio.sleep(5)
                self.gort.log.info("Restart complete.")
            else:
                self.gort.log.info("All actors are pinging.")

        # Run a clean-up first in case there are any issues with the specs.
        await self.gort.cleanup(readout=False)

        tasks = []

        tasks.append(
            self.gort.telescopes.home(
                home_fibsel=True,
                home_focusers=True,
                home_kms=True,
                home_telescopes=True,
            )
        )
        tasks.append(self.gort.telescopes.park(disable=False, kmirror=False))
        tasks.append(self.gort.specs.expose(flavour="bias"))

        for task in tasks:
            await task

        cams_online = await self.gort.ags.reconnect()
        if len(cams_online) != self.gort.ags.n_cameras:
            self.gort.log.error("Not all AG cameras were successfully reconnected.")
            if not reboot_ags:
                self.gort.log.warning("Consider power cycling the AG cameras.")

        if reboot_ags:
            self.gort.log.info("Rebooting AG cameras.")
            await self.gort.ags.power_cycle()
            self.gort.log.info("AG cameras rebooted.")

        # Take a dark for the AG cameras here. This is not the ideal time to do it
        # because there's still light, but we want to be sure we have a dark in case
        # something weird happens and the startup recipe is not run before observing.
        # The telescopes are at park and guider.take_darks() uses that position.
        await self.gort.guiders.take_darks()

        # Create the night log if it doesn't exist.
        await get_lvmapi_route("/logs/night-logs/create")

        # Dump the current configuration to the log so that we know what we
        # were using at the start of the night.
        self.gort.log.info("Dumping current configuration to the log.")
        self.gort.log.info(json.dumps(dict(self.gort.config), indent=2))


class PostObservingRecipe(BaseRecipe):
    """Runs the post-observing tasks.

    These include:

    - Closing the dome.
    - Parking the telescopes.
    - Turning off all lamps.
    - Stopping the guiders.
    - Sending the night log email.

    """

    name = "post-observing"

    email_route: ClassVar[str] = "/logs/night-logs/0/email"

    async def recipe(self, send_email: bool = True, force_park: bool = False):
        """Runs the post-observing sequence."""

        tasks = []

        closed = await self.gort.enclosure.is_closed()
        if not closed:
            # Close here with overcurrent because at this point the dome should
            # be close, so this could indicate a problem with the original close.
            tasks.append(self.gort.enclosure.close(mode="overcurrent"))

        parked = [await tel.is_parked() for tel in self.gort.telescopes.values()]
        if force_park or not all(parked):
            tasks.append(self.gort.telescopes.park())

        tasks.append(self.gort.nps.calib.all_off())
        tasks.append(self.gort.guiders.stop())

        for task in tasks:
            try:
                await task
            except Exception as ee:
                self.gort.log.error(f"Error running post-observing task: {ee}")

        if send_email:
            self.gort.log.info("Sending night log email.")
            try:
                await get_lvmapi_route(
                    self.email_route,
                    params={"only_if_not_sent": True},
                    timeout=30,
                )
            except Exception as ee:
                self.gort.log.error(f"Error sending night log email: {ee}")
            else:
                self.gort.log.info(
                    "Night log email has been sent, unless it had been sent before."
                )

        # Disable the overwatcher.
        if await overwatcher_is_running():
            cmd = await self.gort.send_command("lvm.overwatcher", "disable")
            if cmd.status.did_fail:
                self.gort.log.error("Failed to disable the overwatcher.")
            else:
                self.gort.log.info("Overwatcher has been disabled.")

        # Add the list of exposures to lvmcore
        lvmcore_dir = os.environ.get("LVMCORE_DIR", None)
        if not lvmcore_dir:
            self.gort.log.warning("LVMCORE_DIR environment variable is not set.")
            return

        lvmcore_dir = pathlib.Path(lvmcore_dir)
        if not lvmcore_dir.exists():
            self.gort.log.warning(f"LVMCORE_DIR {lvmcore_dir} does not exist.")
            return

        exp_list_dir = lvmcore_dir / "exposure_list"
        exp_list_dir.mkdir(exist_ok=True)

        mjd = get_sjd("LCO")
        exp_list_file = exp_list_dir / f"exposure_list_{mjd}.parquet"

        try:
            df = await get_exposure_list(mjd)
            df.write_parquet(exp_list_file)
            self.gort.log.info(f"Exposure list written to {exp_list_file!s}.")
        except Exception as err:
            self.gort.log.warning(f"Failed to write exposure list: {err}")


class RebootAGsRecipe(BaseRecipe):
    """Reboots the AG cameras."""

    name = "reboot-ags"

    async def recipe(self):
        """Power-cycles and reboots the AG cameras."""

        self.gort.log.info("Rebooting AG cameras.")

        self.gort.log.debug("Stopping guiders and waiting for all cameras to be idle.")
        await self.gort.guiders.stop()
        await asyncio.sleep(10)

        if not await self.gort.ags.are_idle():
            self.gort.log.error(
                "Some cameras are not idle. Manually stop the guiders and "
                "ensure that the AG cameras are idle, then run this recipe again."
            )
            return

        self.gort.log.warning("Power-cycling all AG cameras.")
        try:
            await self.gort.ags.power_cycle()
        except Exception as ee:
            self.gort.log.error("Error power-cycling AG cameras", exc_info=ee)
            return

        self.gort.log.info("AG cameras have been power-cycled and are connected.")
