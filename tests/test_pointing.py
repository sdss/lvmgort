#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_pointing.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pathlib

from typing import Any

import polars
import pytest
from astropy import units as uu
from astropy.coordinates import EarthLocation

from gort import Gort
from gort.pointing import get_offset, get_random_sample, pointing_model

from .simulation import SentCommands


@pytest.fixture(autouse=True)
def location(monkeypatch: pytest.MonkeyPatch) -> None:
    """The coordinates of LCO. ``astropy`` may download the list of observatories."""

    lco = EarthLocation.from_geodetic(-70.692 * uu.deg, -29.015 * uu.deg, 2380 * uu.m)
    monkeypatch.setattr(EarthLocation, "of_site", lambda _: lco)


class TestRandomSample:
    def test_limits(self) -> None:
        points = get_random_sample(50, alt_range=(40, 60), az_range=(100, 200))
        assert points.shape == (50, 2)
        assert points[:, 0].min() > 40 and points[:, 0].max() < 60
        assert points[:, 1].min() > 100 and points[:, 1].max() < 200

    def test_low_altitude(self) -> None:
        """The altitude is always above 30 degrees, also if the range is lower."""

        assert get_random_sample(50, alt_range=(20, 40))[:, 0].min() > 30
        assert get_random_sample(50)[:, 0].min() > 30


class TestOffset:
    @pytest.fixture(autouse=True)
    def homed(self, gort_client: Gort) -> None:
        gort_client.telescopes.sci.is_homed = True

    async def test_offset(self, gort_client: Gort, sent: SentCommands) -> None:
        offset = await get_offset(gort_client, "sci", 90.0, -30.0)
        assert offset is not None
        assert offset["commanded_ra"] == offset["measured_ra"] == 90
        assert offset["commanded_dec"] == offset["measured_dec"] == -30
        assert offset["telescope"] == "sci"
        assert offset["separation"] == offset["offset_ra"] == offset["offset_ax1"]
        assert len(sent.matching("guider guide")) == 1
        assert sent.matching("model") == ["lvm.sci.pwi modelAddPoint 6.0 -30.0"]

    async def test_options(self, gort_client: Gort, sent: SentCommands) -> None:
        await get_offset(gort_client, "sci", 90.0, -30.0, add_point=False)
        assert sent.matching("model") == []

        # The points in the model start at zero.
        await get_offset(gort_client, "sci", 90.0, -30.0, disable_on_addition=True)
        assert sent.matching("model")[-1] == "lvm.sci.pwi modelDisablePoint 11"

    async def test_not_measured(self, gort_client: Gort, sent: SentCommands) -> None:
        sent.reply("lvm.sci.guider guide", {"frame": {"seqno": 1}})
        assert await get_offset(gort_client, "sci", 90.0, -30.0) is None


class TestPointingModel:
    ARGS: tuple[Any, ...] = (2, (50, 80), (10, 350))

    async def test_model(self, sent: SentCommands, tmp_path: pathlib.Path) -> None:
        file = tmp_path / "outputs" / "model.parquet"
        data = await pointing_model(file, *self.ARGS)
        assert data is not None
        assert data["telescope"].to_list() == ["sci", "spec", "skye", "skyw"] * 2
        assert polars.read_parquet(file).equals(data)
        assert len(sent.matching("findHome")) == 4

        # The new data is added to the file.
        data = await pointing_model(file, *self.ARGS, telescopes=["sci"], home=False)
        assert data is not None
        assert len(data) == 10
        assert len(sent.matching("findHome")) == 4

    async def test_only_slew(self, sent: SentCommands) -> None:
        data = await pointing_model(None, *self.ARGS, calculate_offset=False)
        assert data is None
        assert sent.matching("guider guide") == []
        assert len(sent.matching("gotoRaDecJ2000")) == 8

    async def test_failures(self, sent: SentCommands) -> None:
        """The telescopes that fail are ignored."""

        sent.fail("lvm.sci.guider guide")
        sent.reply("lvm.spec.guider guide", {"frame": {"seqno": 1}})
        data = await pointing_model(None, *self.ARGS)
        assert data is not None
        assert data["telescope"].to_list() == ["skye", "skyw"] * 2

        assert await pointing_model(None, *self.ARGS, telescopes=["sci"]) is None
