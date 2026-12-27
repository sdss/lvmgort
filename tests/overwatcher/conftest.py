#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: conftest.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from gort.overwatcher import Overwatcher

    from ..simulation import SimulatedLVM


@pytest.fixture()
async def ready(overwatcher: Overwatcher):
    """An Overwatcher that is not running, but that has all the data that it needs.

    It is night, the conditions are safe, and the dome is closed.

    """

    await overwatcher.ephemeris.update_ephemeris()
    await overwatcher.alerts.update_status()
    overwatcher.alerts.last_updated = overwatcher.ephemeris.last_updated
    await overwatcher.calibrations.reset()

    overwatcher.state.night = True
    overwatcher.state.safe = True
    overwatcher.state.enabled = True

    for module in [
        overwatcher.safety,
        overwatcher.ephemeris,
        overwatcher.calibrations,
        overwatcher.observer,
        overwatcher.alerts,
        overwatcher.transparency,
        overwatcher.events,
        overwatcher.health,
    ]:
        for task in module.tasks:
            task._module = module

    overwatcher.gort.log.debug("The test starts here.")

    return overwatcher


@pytest.fixture()
def dome_open(lvm: SimulatedLVM):
    """Opens the dome before the test."""

    lvm.dome = {"OPEN", "DRIVE_AVAILABLE", "DRIVE_ENABLED"}
