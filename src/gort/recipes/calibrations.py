#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2023-08-13
# @Filename: calibrations.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import random
import warnings
from collections.abc import Sequence

from typing import Literal

import numpy
from astropy.time import Time

from sdsstools.time import get_sjd

from gort.enums import ErrorCode, Event
from gort.exceptions import GortError
from gort.tools import (
    decap,
    get_ephemeris_summary,
    redis_client_sync,
    run_in_executor,
)
from gort.transforms import km_angle_to_pa

from .base import BaseRecipe


__all__ = ["BiasSequence", "LongTermCalibrations", "QuickCals", "TwilightFlats"]


#: Redis key with the list of k-mirror angles for which flats have been taken.
KM_ANGLES_KEY = "gort:calibrations:km_angles"


class ExposureTimeTooLong(GortError):
    """Raised when the exposure time is too long to continue twilight flats."""


def get_pa_position(offset: float = 30.0) -> float:
    """Returns the position angle at which to take the calibrations.

    Rationale: we want to take calibrations at an approximately uniform range of PA
    to understand the contribution of the sky gradient during twilight to flat fielding.
    That requires remembering the PA at which the last calibrations were taken, and
    then taking the next with a certain offset.

    Parameters
    ----------
    offset
        The offset in degrees to add to the last PA. Defaults to 30 degrees.

    """

    # Get the current value of the PA from Redis. The value must be a tuple of
    # (MJD, PA) indicating the PA at which the last calibrations were successfully
    # taken.

    key = "gort:calibrations:pa"

    try:
        with redis_client_sync() as redis:
            # Check that the key exists. If it does not, default to PA=0.
            mjd_pa = redis.json().get(key)
    except Exception as err:
        warnings.warn(
            f"Failed retrieving {key!r} from Redis: {err}. Defaulting to PA=0."
        )
        return 0.0

    if mjd_pa is None:
        return 0.0

    assert isinstance(mjd_pa, (tuple, list))

    mjd, pa = mjd_pa
    assert isinstance(mjd, int)
    assert isinstance(pa, (int, float))

    current_mjd = get_sjd("LCO")

    if current_mjd > mjd:
        return pa + offset

    return pa


def set_pa_position(pa: float):
    """Sets the position angle in Redis.

    Parameters
    ----------
    pa
        The position angle in degrees.

    """

    key = "gort:calibrations:pa"

    try:
        with redis_client_sync() as redis:
            current_mjd = get_sjd("LCO")
            redis.json().set(key, "$", [current_mjd, pa])
    except Exception as err:
        warnings.warn(f"Failed setting {key!r} in Redis: {err}.")


def get_next_km_angle(km_angles: Sequence[float]) -> float | None:
    """Returns the first k-mirror angle for which twilight flats have not been taken.

    Parameters
    ----------
    km_angles
        The list of mechanical angles of the k-mirror, in degrees.

    Returns
    -------
    km_angle
        The next angle, or :obj:`None` if all of them have been taken or if it is not
        possible to know which ones have been.

    """

    try:
        with redis_client_sync() as redis:
            done = redis.json().get(KM_ANGLES_KEY) or []
            assert isinstance(done, list)
    except Exception as err:
        warnings.warn(
            f"Failed retrieving {KM_ANGLES_KEY!r} from Redis: {err}. "
            "Ignoring the k-mirror angles."
        )
        return None

    return next((float(angle) for angle in km_angles if angle not in done), None)


def set_km_angle_done(km_angle: float):
    """Records in Redis that the twilight flats for a k-mirror angle have been taken.

    Parameters
    ----------
    km_angle
        The mechanical angle of the k-mirror, in degrees.

    """

    try:
        with redis_client_sync() as redis:
            done = redis.json().get(KM_ANGLES_KEY) or []
            assert isinstance(done, list)

            if km_angle not in done:
                redis.json().set(KM_ANGLES_KEY, "$", [*done, km_angle])
    except Exception as err:
        warnings.warn(f"Failed setting {KM_ANGLES_KEY!r} in Redis: {err}.")


class QuickCals(BaseRecipe):
    """Runs a quick calibration sequence."""

    name = "quick_cals"

    async def recipe(self, pa: float | Literal["auto"] | None = None):
        """Runs the calibration sequence."""

        specs_idle = await self.gort.specs.are_idle()
        if not specs_idle:
            raise RuntimeError("Spectrographs are not idle.")

        await self.gort.cleanup()

        self.gort.log.info("Pointing telescopes to the calibration screen.")
        await self.gort.telescopes.goto_named_position("calibration")

        # Move the k-mirrors to the specified position angle if provided.
        if pa is not None:
            if pa == "auto":
                pa = get_pa_position(offset=30.0)

            self.gort.log.info(f"Setting k-mirrors to position angle {pa:.1f} deg.")
            await self.gort.telescopes.sci.km.slew(offset_angle=-pa, track=False)
            await self.gort.telescopes.skye.km.slew(offset_angle=-pa, track=False)
            await self.gort.telescopes.skyw.km.slew(offset_angle=-pa, track=False)

        ########################
        # Arcs
        ########################

        self.gort.log.info("Turning on the HgNe lamp.")
        await self.gort.nps.calib.on("HgNe")

        self.gort.log.info("Turning on the Ne lamp.")
        await self.gort.nps.calib.on("Neon")

        self.gort.log.info("Turning on the Argon lamp.")
        await self.gort.nps.calib.on("Argon")

        self.gort.log.info("Turning on the Xenon lamp.")
        await self.gort.nps.calib.on("Xenon")

        self.gort.log.info("Waiting 180 seconds for the lamps to warm up.")
        await asyncio.sleep(180)

        fiber = random.randint(1, 12)  # select random fibre on std telescope
        fiber_str = f"P1-{fiber}"
        self.gort.log.info(f"Taking {fiber_str} exposure.")
        await self.gort.telescopes.spec.fibsel.move_to_position(fiber_str)

        # Add position headers. Mostly we care about the position angle.
        tel_headers = {}
        for telescope in self.gort.telescopes.values():
            tel_name = telescope.name.upper()
            tel_status = await telescope.status()
            ra = tel_status["ra_j2000_hours"] * 15.0
            dec = tel_status["dec_j2000_degs"]
            if tel_name != "SPEC":
                tel_headers.update(
                    {
                        f"PO{tel_name}RA": round(ra, 6),
                        f"PO{tel_name}DE": round(dec, 6),
                        f"PO{tel_name}PA": round(pa, 4) if pa is not None else None,
                    }
                )

        for exp_time in [10, 50]:
            await self.gort.specs.expose(
                exp_time,
                flavour="arc",
                header={"CALIBFIB": f"P1-{fiber}"} | tel_headers,
            )

        self.gort.log.info("Turning off all lamps.")
        await self.gort.nps.calib.all_off()

        ########################
        # Flats
        ########################

        self.gort.log.info("Turning on the Quartz lamp.")
        await self.gort.nps.calib.on("Quartz")

        self.gort.log.info("Waiting 120 seconds for the lamp to warm up.")
        await asyncio.sleep(120)

        exp_quartz = 20
        await self.gort.specs.expose(
            exp_quartz,
            flavour="flat",
            header={"CALIBFIB": f"P1-{fiber}"} | tel_headers,
        )

        self.gort.log.info("Turning off the Quartz lamp.")
        await self.gort.nps.calib.all_off()

        self.gort.log.info("Turning on the LDLS lamp.")
        await self.gort.nps.calib.on("LDLS")

        self.gort.log.info("Waiting 300 seconds for the lamp to warm up.")
        await asyncio.sleep(300)

        exp_LDLS = 150

        await self.gort.specs.expose(
            exp_LDLS,
            flavour="flat",
            header={"CALIBFIB": f"P1-{fiber}"} | tel_headers,
        )

        self.gort.log.info("Turning off the LDLS lamp.")
        await self.gort.nps.calib.all_off()


class BiasSequence(BaseRecipe):
    """Takes a sequence of bias frames."""

    name = "bias_sequence"

    async def recipe(self, count: int = 7):
        """Takes a sequence of bias frames.

        Parameters
        ----------
        count
            The number of bias frames to take.

        """

        specs_idle = await self.gort.specs.are_idle()
        if not specs_idle:
            raise RuntimeError("Spectrographs are not idle.")

        self.gort.log.info("Pointing telescopes to the selfie position.")
        await self.gort.telescopes.goto_named_position("selfie")

        await self.gort.nps.calib.all_off()
        await self.gort.cleanup()

        for _ in range(count):
            await self.gort.specs.expose(flavour="bias")


class TwilightFlats(BaseRecipe):
    """Takes a sequence of twilight flats."""

    name = "twilight_flats"

    async def recipe(
        self,
        wait: bool = True,
        start_fibre: int | None = None,
        secondary: bool = False,
        pa: float | Literal["auto"] | None = None,
        km_angles: Sequence[float] | None = None,
    ):
        """Takes a sequence of twilight flats.

        Finishes when the 12 fibres have been observed, although at sunset it may take
        some extra flats. At sunrise it also finishes when it is too bright to continue.
        If the exposure of a fibre fails it is repeated once, before moving to the next.

        Based on K. Kreckel's code.

        Parameters
        ----------
        wait
            Whether to wait until it is possible to take the flats.
        start_fibre
            The first fibre to observe. By default, a random one.
        secondary
            Use the secondary mask positions.
        pa
            The position angle at which to set the k-mirrors. With ``auto``, uses the
            last one plus 30 degrees. If :obj:`None`, does not move the k-mirrors.
        km_angles
            A list of mechanical angles of the k-mirrors, in degrees. Each time the
            recipe runs it uses the first one that has not been completed, instead of
            ``pa``. An angle is completed when the 12 fibres have been observed. After
            all the angles have been completed, ``pa`` is used. This allows to reach
            angles that are not accessible with ``pa``, which only covers half a turn.

        """

        config = self.gort.config["recipes"][self.name]

        # Exposure time model
        popt: numpy.ndarray = numpy.array(config["popt"])

        # Start sunset flats two minutes after sunset.
        # Positive numbers means "into" the twilight.
        sunset_start: float = config.get("sunset_start", 2)

        # Start sunrise flats 15 minutes before sunrise
        sunrise_start: float = config.get("sunrise_start", 15)

        # Fudge factor for the exposure time, in minutes.
        fudge_factor: float = config.get("fudge_factor", 0)

        # Minimum exposure time for normal flats.
        min_exp_time: float = config.get("min_exp_time", 1)

        # Maximum exposure time for normal flats.
        max_exp_time: float = config.get("max_exp_time", 300)

        # Maximum exposure time for extra flats.
        max_exp_time_extra: float = config.get("max_exp_time_extra", 100)

        # Whether to clip the exposure time to the maximum.
        clip_to_max_exposure_time: bool = config.get("clip_to_max_exposure_time", True)

        await self.gort.cleanup()

        if not (await self.gort.enclosure.is_open()):
            raise RuntimeError("Dome must be open to take twilight flats.")

        specs_idle = await self.gort.specs.are_idle()
        if not specs_idle:
            raise RuntimeError("Spectrographs are not idle.")

        eph = await get_ephemeris_summary()

        is_sunset: bool = False
        is_sunrise: bool = False

        if abs(eph["time_to_sunset"]) < abs(eph["time_to_sunrise"]):
            is_sunset = True
            riseset = Time(eph["sunset"], format="jd", scale="utc")
            alt = 40.0
            az = 270.0
        else:
            is_sunrise = True
            riseset = Time(eph["sunrise"], format="jd", scale="utc")
            alt = 40.0
            az = 90.0

        self.gort.log.info("Moving telescopes to point to the twilight sky.")
        await self.gort.telescopes.goto_coordinates_all(
            alt=alt,
            az=az,
            altaz_tracking=False,
        )

        # Move the k-mirrors to the specified mechanical or position angle if provided.
        save_pa = False
        km_angle = get_next_km_angle(km_angles) if km_angles else None
        km_pas: dict[str, float | None] = {}
        if km_angle is not None:
            pa = None

            self.gort.log.info(f"Moving k-mirrors to {km_angle:.1f} deg (mechanical).")
            await asyncio.gather(
                self.gort.telescopes.sci.km.move(km_angle),
                self.gort.telescopes.skye.km.move(km_angle),
                self.gort.telescopes.skyw.km.move(km_angle),
            )
            km_pas = await self.get_equivalent_pas(km_angle)
        elif pa is not None:
            if pa == "auto":
                pa = get_pa_position(offset=30.0)
                save_pa = True

            self.gort.log.info(f"Setting k-mirrors to position angle {pa:.1f} deg.")
            await self.gort.telescopes.sci.km.slew(offset_angle=-pa, track=False)
            await self.gort.telescopes.skye.km.slew(offset_angle=-pa, track=False)
            await self.gort.telescopes.skyw.km.slew(offset_angle=-pa, track=False)

        n_fibre = start_fibre or random.randint(1, 12)
        await self.goto_fibre_position(n_fibre, secondary=secondary)

        n_observed: int = 0  # Successful exposures.
        fibres_observed: set[int] = set()
        n_finished: int = 0  # Fibres observed or that failed twice.
        is_retry: bool = False
        total_fibres: int = 12
        all_done: bool = False

        while True:
            # Calculate the number of minutes into the twilight. Positive values
            # mean minutes into daytime (before sunset or after sunrise).
            now = Time.now()
            time_diff_sun = (now - riseset).sec / 60.0  # Minutes  # ty: ignore
            if is_sunset:
                time_diff_sun = -time_diff_sun

            # Calculate exposure time.
            aa, bb, cc = popt
            exp_time = aa * numpy.exp(-(time_diff_sun + fudge_factor) / bb) + cc

            if is_sunset:
                time_to_flat_twilighs = sunset_start + time_diff_sun
            else:
                time_to_flat_twilighs = -(sunrise_start + time_diff_sun)

            if time_to_flat_twilighs > 0:
                if wait:
                    self.gort.log.info(
                        "Waiting for twilight. Time to twilight flats: "
                        f"{time_to_flat_twilighs:.1f} minutes."
                    )
                    await asyncio.sleep(time_to_flat_twilighs * 60)
                    continue
                else:
                    raise RuntimeError("Too early to take twilight flats.")

            if not all_done and exp_time < max_exp_time:
                # We allow negative times, which will be rounded to 1 s
                pass
            elif is_sunrise and exp_time > 400 and wait:
                self.gort.log.info(f"Exposure time is too long ({exp_time:.1f} s).")
                self.gort.log.info("Waiting 10 seconds ...")
                await asyncio.sleep(10)
                continue
            elif is_sunset and not all_done and exp_time > max_exp_time:
                if clip_to_max_exposure_time:
                    self.gort.log.info(
                        f"Exposure time is too long ({exp_time:.1f} s). "
                        f"Clipping to {max_exp_time} seconds."
                    )
                    exp_time = max_exp_time
                else:
                    # We have not yet taken all 12 fibres but the
                    # exposure time  is just too long.
                    raise ExposureTimeTooLong(
                        f"Exposure time is now too long to continue taking flats. "
                        f"Took flats for {n_observed}/{total_fibres} fibres."
                    )
            elif is_sunset and all_done and exp_time > max_exp_time_extra:
                # We have taken all 12 fibres and some extra ones, but the
                # exposure time is now too long. Exit.
                self.gort.log.debug("Exposure time is too long to take more flats.")
                break
            elif is_sunset and all_done and exp_time <= max_exp_time_extra:
                # Continue taking exposures for extra flats.
                pass
            else:
                raise RuntimeError("Too early/late to take twilight flats.")

            # Round to the nearest second.
            exp_time = numpy.round(exp_time, 1)
            if exp_time < 0:
                exp_time = 0.0

            # Require a minimum exposure time.
            if exp_time < min_exp_time and is_sunrise:
                # The sky only gets brighter, so there is no point in waiting.
                if n_observed == 0:
                    raise RuntimeError("Too late to take twilight flats.")

                self.gort.log.warning(
                    "It is now too bright to continue taking flats. "
                    f"Took flats for {n_observed}/{total_fibres} fibres."
                )
                break

            elif exp_time < min_exp_time:
                self.gort.log.debug(
                    f"Exposure time is too short ({exp_time:.1f} s). "
                    "Waiting 2 seconds ..."
                )
                await asyncio.sleep(2)
                continue

            if exp_time < 1:
                exp_time = 1.0

            fibre_str = await self.goto_fibre_position(n_fibre, secondary=secondary)
            self.gort.log.info(f"Exposing {fibre_str} with exp_time={exp_time:.2f}.")

            try:
                # Add position headers. Mostly we care about the position angle.
                tel_headers = {}
                for telescope in self.gort.telescopes.values():
                    tel_name = telescope.name.upper()
                    tel_status = await telescope.status()
                    ra = tel_status["ra_j2000_hours"] * 15.0
                    dec = tel_status["dec_j2000_degs"]
                    tel_pa = km_pas.get(telescope.name, pa)
                    tel_headers.update(
                        {
                            f"PO{tel_name}RA": round(ra, 6),
                            f"PO{tel_name}DE": round(dec, 6),
                            f"PO{tel_name}PA": round(tel_pa, 4)
                            if tel_pa is not None and tel_name != "SPEC"
                            else None,
                        }
                    )

                await self.gort.specs.expose(
                    float(exp_time),
                    flavour="flat",
                    header={"CALIBFIB": fibre_str} | tel_headers,
                )
            except Exception as err:
                next_step = "Skipping this fibre" if is_retry else "Will try once more"
                self.gort.log.error(
                    f"Error taking twilight flat exposure on {fibre_str}. {next_step} "
                    f"since we are on a schedule here. Error is: {decap(err)}"
                )
                await self.gort.notify_event(
                    Event.ERROR,
                    payload={
                        "error": str(err),
                        "error_code": ErrorCode.CALIBRATION_ERROR.value,
                        "ignore": True,
                    },
                )

                if not is_retry:
                    is_retry = True

                    # The spectrographs may not be idle after the error.
                    try:
                        await self.gort.specs.reset()
                    except Exception as reset_err:
                        self.gort.log.error(
                            f"Error resetting the spectrographs: {decap(reset_err)}"
                        )

                    continue

            else:
                n_observed += 1
                fibres_observed.add(n_fibre)

            is_retry = False

            n_finished += 1
            if n_finished == total_fibres:
                all_done = True

                if (all_done and is_sunrise) or exp_time >= max_exp_time_extra:
                    break

                # During sunset, after taking all 12 fibres we continue taking
                # flats until the exposure time reaches MAX_EXP_TIME_EXTRA seconds.
                self.gort.log.info(
                    f"Observed {n_observed}/{total_fibres} fibres. "
                    "Taking extra flats until the "
                    f"exposure time reaches {max_exp_time_extra} seconds."
                )

            n_fibre = n_fibre + 1
            if n_fibre > 12:
                n_fibre -= 12

        if save_pa and pa is not None:
            set_pa_position(pa)

        if km_angle is not None:
            if len(fibres_observed) == total_fibres:
                set_km_angle_done(km_angle)
            else:
                self.gort.log.warning(
                    f"Only {len(fibres_observed)}/{total_fibres} fibres were observed. "
                    f"The k-mirror angle {km_angle:.1f} deg will be repeated."
                )

    async def get_equivalent_pas(self, km_angle: float) -> dict[str, float | None]:
        """Returns the position angle of each telescope for a k-mirror angle.

        These are only used for the headers, so an error does not stop the flats.

        """

        home_offsets = self.gort.config["telescopes"]["kmirror"].get("home_offset", {})

        pas: dict[str, float | None] = {}
        for name in ["sci", "skye", "skyw"]:
            try:
                status = await self.gort.telescopes[name].status()
                pas[name] = await run_in_executor(
                    km_angle_to_pa,
                    km_angle,
                    status["ra_j2000_hours"] * 15.0,
                    status["dec_j2000_degs"],
                    home_offset=home_offsets.get(name, 135.0),
                )
            except Exception as err:
                pas[name] = None
                self.gort.log.warning(
                    f"Cannot calculate the position angle of {name}: {decap(err)}"
                )

        return pas

    async def goto_fibre_position(self, n_fibre: int, secondary: bool = False):
        """Moves the mask to a fibre position."""

        fibre_str = f"P1-{n_fibre}"
        if secondary:
            fibre_str = f"P2-{n_fibre}"
        await self.gort.telescopes.spec.fibsel.move_to_position(fibre_str)

        return fibre_str


class LongTermCalibrations(BaseRecipe):
    """Runs the long-term calibration sequence."""

    name = "long_term_calibrations"

    async def recipe(self):
        """Runs the calibration sequence."""

        config = self.gort.config["recipes"][self.name]

        n_biases: int = config.get("n_biases", 7)
        quartz_exp_time: float = config.get("quartz_exp_time", 20)
        ldls_exp_time: float = config.get("ldls_exp_time", 150)

        arc_exp_times: Sequence[float] = config.get("arc_exp_times", [10, 50])
        if not isinstance(arc_exp_times, Sequence):
            arc_exp_times = [arc_exp_times]

        self.gort.log.info("Moving telescopes to point to the calibration screen.")
        await self.gort.telescopes.goto_named_position("calibration")

        # Quart flats

        self.gort.log.info("Turning on the Quartz lamp.")
        await self.gort.nps.calib.on("Quartz")

        self.gort.log.info("Waiting 120 seconds for the lamp to warm up.")
        await asyncio.sleep(120)

        for fibre in range(12):
            fibre_str = f"P1-{fibre + 1}"
            self.gort.log.info(f"Taking fibre {fibre_str} exposure.")

            await self.gort.telescopes.spec.fibsel.move_to_position(fibre_str)
            await self.gort.specs.expose(
                quartz_exp_time,
                flavour="flat",
                header={"CALIBFIB": fibre_str},
            )

        self.gort.log.debug("Turning off the Quartz lamp.")
        await self.gort.nps.calib.all_off()

        # LDLS flats

        self.gort.log.info("Turning on the LDLS lamp.")
        await self.gort.nps.calib.on("LDLS")

        self.gort.log.info("Waiting 300 seconds for the lamp to warm up.")
        await asyncio.sleep(300)

        for fibre in range(12):
            fibre_str = f"P1-{fibre + 1}"
            self.gort.log.info(f"Taking fibre {fibre_str} exposure.")

            await self.gort.telescopes.spec.fibsel.move_to_position(fibre_str)
            await self.gort.specs.expose(
                ldls_exp_time,
                flavour="flat",
                header={"CALIBFIB": fibre_str},
            )

        self.gort.log.debug("Turning off the LDLS lamp.")
        await self.gort.nps.calib.all_off()

        # Arcs
        self.gort.log.info("Turning on arc lamps.")

        await self.gort.nps.calib.on("HgNe")
        await self.gort.nps.calib.on("Neon")
        await self.gort.nps.calib.on("Argon")
        await self.gort.nps.calib.on("Xenon")

        self.gort.log.info("Waiting 180 seconds for the lamps to warm up.")
        await asyncio.sleep(180)

        for fibre in range(12):
            fibre_str = f"P1-{fibre + 1}"
            self.gort.log.info(f"Taking fibre {fibre_str} exposures.")

            await self.gort.telescopes.spec.fibsel.move_to_position(fibre_str)
            for arc_exp_time in arc_exp_times:
                await self.gort.specs.expose(
                    arc_exp_time,
                    flavour="arc",
                    header={"CALIBFIB": fibre_str},
                )

        self.gort.log.debug("Turning off all lamps.")
        await self.gort.nps.calib.all_off()

        # Biases
        await self.gort.execute_recipe("bias_sequence", count=n_biases)

        # Park the telescopes after the calibrations.
        await self.gort.telescopes.park(disable=False)

        self.gort.log.info("Long-term calibrations completed successfully.")
