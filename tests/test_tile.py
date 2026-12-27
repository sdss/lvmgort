#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_tile.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import Any

import numpy
import pytest
from astropy.coordinates import EarthLocation
from astropy.time import Time

from gort import config
from gort.exceptions import (
    ErrorCode,
    GortError,
    GortNotImplemented,
    GortWarning,
    TileError,
)
from gort.tile import (
    Coordinates,
    ScienceCoordinates,
    SkyCoordinates,
    StandardCoordinates,
    Tile,
)

from .services import SimulatedDatabase
from .simulation import Clock, SimulatedAPI


# In the simulation this field is close to the zenith, and the other below the horizon.
VISIBLE = (95.0, -30.0)
NOT_VISIBLE = (275.0, 30.0)


@pytest.fixture()
def skies(database: SimulatedDatabase) -> SimulatedDatabase:
    """Defines sky positions in the database. The second one is not visible."""

    database.insert(
        "lvmopsdb.sky",
        (1, 100.0, -35.0, "first"),
        (2, *NOT_VISIBLE, "not-visible"),
        (3, 90.0, -10.0, None),
        (4, 100.5, -35.0, "closest"),
    )
    return database


class TestCoordinates:
    def test_coordinates(self) -> None:
        coords = Coordinates(10, 20, pa=-30)

        assert coords.pa == 330
        assert coords.skycoord.frame.name == "fk5"
        assert repr(coords) == "<Coordinates (ra=10.000000, dec=20.000000, pa=330.000)>"
        assert str(coords) == "10.000000, 20.000000, 330.000"
        assert Coordinates(10, 20).pa == 0

    def test_altitude(self, clock: Clock) -> None:
        assert Coordinates(*VISIBLE).calculate_altitude() > 80
        assert Coordinates(*NOT_VISIBLE).calculate_altitude() < -80

        later = Time(clock.time() + 12 * 3600, format="unix")
        assert Coordinates(*VISIBLE).calculate_altitude(later) < 0

    def test_observable(self) -> None:
        """The limit is an altitude of 30 degrees."""

        site = EarthLocation.from_geodetic(**config["site"])
        sidereal_time = Time.now().sidereal_time("mean", longitude=site.lon)
        lst = float(sidereal_time.deg)  # ty: ignore[invalid-argument-type]

        assert Coordinates(lst, config["site"]["lat"] + 59).is_observable()
        assert not Coordinates(lst, config["site"]["lat"] + 61).is_observable()

    def test_mf_pixel(self) -> None:
        coords = Coordinates(10, 20, centre_on_fibre="P1-1")
        assert coords._mf_pixel == coords.set_mf_pixel("P1-1")
        assert coords.set_mf_pixel(xz=(1, 2)) == coords._mf_pixel == (1, 2)
        assert coords.set_mf_pixel() is coords._mf_pixel is None

    @pytest.mark.parametrize(
        "pa,offset",
        # Offset of dither position 1 in arcsec.
        [(0, (10.68, -18.5)), (180, (-10.68, 18.5)), (90, (-18.5, -10.68))],
    )
    def test_dither(self, pa: float, offset: tuple[float, float]) -> None:
        coords = ScienceCoordinates(100, -60, pa=pa)
        assert coords.get_dither_radec() == pytest.approx((100, -60))

        coords.dither_position = 1
        ra, dec = coords.get_dither_radec()
        measured = numpy.array([(ra - 100) * 0.5, dec + 60]) * 3600
        assert measured == pytest.approx(offset, abs=0.01)

        coords.dither_position = None  # ty: ignore[invalid-assignment]
        assert coords.get_dither_radec() == (100, -60)


class TestDatabaseCoordinates:
    def test_closest(self, skies: SimulatedDatabase) -> None:
        coords = SkyCoordinates.from_science_coordinates(ScienceCoordinates(101, -35))
        assert (coords.ra, coords.dec) == pytest.approx((100.5, -35))
        assert (coords.pk, coords.name) == (4, "closest")

    def test_standard(self, database: SimulatedDatabase) -> None:
        database.insert("lvmopsdb.standard", (7, *NOT_VISIBLE, 1), (8, *VISIBLE, 2))
        sci = ScienceCoordinates(*VISIBLE)
        coords = StandardCoordinates.from_science_coordinates(sci)
        assert (coords.pk, coords.source_id) == (8, 2)

    def test_exclude(self, skies: SimulatedDatabase) -> None:
        """The positions at less than one degree are excluded."""

        coords = SkyCoordinates.from_science_coordinates(
            ScienceCoordinates(101, -35),
            exclude_coordinates=[(100.0, -35.0)],
        )
        assert (coords.ra, coords.dec) == pytest.approx((90, -10))
        assert (coords.pk, coords.name) == (3, None)

    def test_not_visible(self, skies: SimulatedDatabase) -> None:
        sci = ScienceCoordinates(*NOT_VISIBLE)
        visible = SkyCoordinates.from_science_coordinates(sci)
        assert (visible.ra, visible.dec) != pytest.approx(NOT_VISIBLE)

        coords = SkyCoordinates.from_science_coordinates(sci, exclude_invisible=False)
        assert (coords.ra, coords.dec) == pytest.approx(NOT_VISIBLE)

    def test_none(self, skies: SimulatedDatabase) -> None:
        exclude = [(100.0, -35.0), (90.0, -10.0)]
        with pytest.raises(TileError, match="no sky coordinates"):
            SkyCoordinates.from_science_coordinates(
                ScienceCoordinates(101, -35), exclude_coordinates=exclude
            )

    def test_cache(self, skies: SimulatedDatabase) -> None:
        sci = ScienceCoordinates(101, -35)
        SkyCoordinates.from_science_coordinates(sci)
        skies.down = True
        SkyCoordinates.from_science_coordinates(sci)

    def test_verify(self, skies: SimulatedDatabase) -> None:
        coords = SkyCoordinates(*VISIBLE)
        coords.verify_and_replace()
        assert (coords.ra, coords.dec) == VISIBLE

        coords = SkyCoordinates(*NOT_VISIBLE)
        coords.verify_and_replace()
        assert coords.is_observable()

    def test_verify_name(self, skies: SimulatedDatabase) -> None:
        coords = SkyCoordinates(*NOT_VISIBLE, name="original")
        coords.pk = 2
        coords.verify_and_replace()
        assert coords.is_observable()
        assert (coords.pk, coords.name) in [(1, "first"), (3, None), (4, "closest")]


class TestStandards:
    def test_source_id(self, database: SimulatedDatabase) -> None:
        database.insert("catalogdb.gaia_dr3_source", (5, 10.0, 20.0, 9.0))
        coords = StandardCoordinates(source_id=5)
        assert (coords.ra, coords.dec) == (10, 20)

    def test_source_id_missing(self) -> None:
        with pytest.raises(TileError, match="cannot find Gaia data for source_id=5"):
            StandardCoordinates(source_id=5)

    def test_no_coordinates(self) -> None:
        with pytest.raises(TileError, match="must pass either"):
            StandardCoordinates(ra=1)


class TestTile:
    def test_complete(self) -> None:
        tile = Tile(
            ScienceCoordinates(*VISIBLE, pa=10),
            sky_coords={"skye": (90, -20), "skyw": (100, -20)},
            spec_coords=[(90, -25), VISIBLE],
            dither_positions=[1, 2],
            object="M42",
        )

        assert list(tile) == ["sci", "skye", "skyw", "spec"]
        assert tile.sci_coords.dither_position == 1
        assert tile.sci_coords._mf_pixel == (2489.3, 981.5)
        assert isinstance(tile.sky_coords["skye"], SkyCoordinates)
        assert [std.dec for std in tile.spec_coords] == [-25, -30]
        assert repr(tile) == (
            "<Tile (tile_id=None, science ra=95.000000, dec=-30.000000, pa=10.000; "
            "n_skies=2; n_standards=2; dither_positions=[1, 2])>"
        )

    def test_dither_positions(self) -> None:
        def create(positions: int | list[int]) -> Tile:
            return Tile(
                ScienceCoordinates(*VISIBLE),
                dither_positions=positions,
                allow_replacement=False,
            )

        assert create(3).dither_positions == [3]
        assert create([4, 5]).dither_positions == [4, 5]
        with pytest.raises(TileError, match="invalid dither_positions"):
            create([])

    def test_replace_skies(self, skies: SimulatedDatabase) -> None:
        """Missing or not visible skies are replaced, and both are different."""

        tile = Tile(ScienceCoordinates(101, -35))
        assert tile.sky_coords["skye"].ra == pytest.approx(100.5)
        assert tile.sky_coords["skyw"].ra == pytest.approx(90)

    def test_same_skies(self, skies: SimulatedDatabase) -> None:
        tile = Tile(
            ScienceCoordinates(101, -35),
            sky_coords={"skye": (90, -10), "skyw": (90, -10)},
        )
        assert tile.sky_coords["skye"].ra == 90
        assert tile.sky_coords["skyw"].ra == pytest.approx(100.5)

    def test_skies_not_found(self) -> None:
        """If the database is empty there are only warnings and no skies."""

        with pytest.warns(GortWarning, match="Failed getting sky coordinates"):
            tile = Tile(ScienceCoordinates(*VISIBLE))
        assert tile.sky_coords == {"skye": None, "skyw": None}

    def test_skies_not_verified(self) -> None:
        with pytest.warns(GortWarning, match="Failed verifying sky coordinates"):
            tile = Tile(
                ScienceCoordinates(*VISIBLE),
                sky_coords={"skye": NOT_VISIBLE, "skyw": VISIBLE},
            )
        assert tile.sky_coords["skye"] is None
        assert tile.sky_coords["skyw"].ra == VISIBLE[0]

    def test_no_replacement(self) -> None:
        tile = Tile(
            ScienceCoordinates(*VISIBLE),
            sky_coords={"skye": NOT_VISIBLE},
            spec_coords=[NOT_VISIBLE],
            allow_replacement=False,
        )
        assert tile.sky_coords["skye"].ra == NOT_VISIBLE[0]
        assert tile.sky_coords["skyw"] is None
        assert len(tile.spec_coords) == 1

    def test_standards(self, database: SimulatedDatabase) -> None:
        """All the formats that are accepted. The last one is not visible."""

        database.insert("catalogdb.gaia_dr3_source", (5, *VISIBLE, 9.0))
        tile = Tile(ScienceCoordinates(*VISIBLE), allow_replacement=False)
        # Coordinates is accepted, but it is not in the annotations.
        coords: Any = Coordinates(*VISIBLE)
        standards = tile.set_spec_coords(
            [
                StandardCoordinates(*VISIBLE, source_id=1),
                coords,
                VISIBLE,
                5,
                {"ra": 95, "dec": -30, "source_id": 2},
                NOT_VISIBLE,
            ]
        )

        assert [std.source_id for std in standards] == [1, None, None, 5, 2]
        assert tile.spec_coords == standards

        with pytest.raises(TypeError, match="Invalid spec coordinate"):
            tile.set_spec_coords(["star"])  # ty: ignore[invalid-argument-type]

    def test_setters(self) -> None:
        """The properties also accept tuples."""

        tile = Tile(ScienceCoordinates(*VISIBLE), allow_replacement=False)
        tile.sci_coords = (1, 2, 3)  # ty: ignore[invalid-assignment]
        tile.sky_coords = {"skye": (4, 5)}  # ty: ignore[invalid-assignment]
        tile.spec_coords = [(6, 7), StandardCoordinates(8, 9)]  # ty: ignore[invalid-assignment]

        assert tile.sci_coords.pa == 3
        assert tile.sky_coords["skye"].ra == 4
        assert [std.ra for std in tile.spec_coords] == [6, 8]
        assert tile.set_sci_coords((10, 11)).ra == 10

    async def test_disable(self, api: SimulatedAPI) -> None:
        tile = Tile(ScienceCoordinates(*VISIBLE), allow_replacement=False)
        with pytest.raises(TileError, match="cannot disable tile without"):
            await tile.disable()

        tile.tile_id = 5
        await tile.disable(note="Bad tile")
        params = api.params("PUT /tile_status")
        assert params == [{"tile_id": "5", "note": "Bad tile"}]


class TestFromScheduler:
    def test_next_tile(self, api: SimulatedAPI) -> None:
        api.tiles = [api.tile(55, [2, 3], reobserved=True)]
        tile = Tile.from_scheduler()

        assert tile.tile_id == 55
        assert tile.dither_positions == [2, 3]
        assert (tile.sci_coords.ra, tile.sci_coords.pa) == (100, 10)
        assert (tile.reobserved, tile.ancillary) == (True, False)
        assert tile.sky_coords["skye"].name == "sky-east"
        assert tile.sky_coords["skyw"].pk == 12
        assert [std.pk for std in tile.spec_coords] == [*range(100, 112)]
        assert tile.spec_coords[0].source_id == 5000
        assert api.params("GET /cals") == [{"tile_id": "55"}]

    @pytest.mark.parametrize("tile_id", [None, -1])
    def test_no_tiles(self, api: SimulatedAPI, tile_id: int | None) -> None:
        api.tiles = [api.tile(1) | {"tile_id": tile_id}]
        with pytest.raises(GortError, match="could not find a valid tile") as err:
            Tile.from_scheduler()
        assert err.value.error_code == ErrorCode.SCHEDULER_CANNOT_FIND_TILE

    def test_scheduler_fails(self, api: SimulatedAPI) -> None:
        """The error is the same as when there are no tiles."""

        api.fail("GET /next_tile")
        with pytest.raises(TileError, match="cannot retrieve tile_id") as err:
            Tile.from_scheduler()
        assert err.value.error_code == ErrorCode.SCHEDULER_CANNOT_FIND_TILE

    def test_coordinates(self, api: SimulatedAPI) -> None:
        """``observe_tile(ra, dec)`` uses it, since ``use_scheduler=True``."""

        tile = Tile.from_scheduler(ra=95, dec=-30, pa=5)
        assert (tile.sci_coords.ra, tile.sci_coords.pa) == (95, 5)
        assert tile.tile_id is None
        assert not tile.reobserved and not tile.ancillary
        assert len(tile.spec_coords) == 12
        assert api.params("GET /cals") == [{"ra": "95", "dec": "-30"}]

    def test_tile_id(self) -> None:
        with pytest.raises(GortNotImplemented):
            Tile.from_scheduler(tile_id=1)

    def test_invalid(self) -> None:
        with pytest.raises(TileError, match="invalid inputs"):
            Tile.from_scheduler(ra=1)


class TestFromCoordinates:
    def test_calibrators(self, api: SimulatedAPI) -> None:
        tile = Tile.from_coordinates(*VISIBLE, pa=5, object="M42")

        assert tile.object == "M42"
        assert tile.sci_coords.pa == 5
        assert tile.sky_coords["skyw"].pk == 12
        assert len(tile.spec_coords) == 12
        assert tile.spec_coords[1].source_id == 5001
        assert api.params("GET /cals") == [{"ra": "95.0", "dec": "-30.0"}]

    def test_no_calibrators(self, api: SimulatedAPI) -> None:
        skies = {"skye": VISIBLE, "skyw": VISIBLE}
        tile = Tile.from_coordinates(*VISIBLE, sky_coords=skies, spec_coords=[])
        assert tile.spec_coords == []
        assert api.requests == []

    @pytest.mark.parametrize("n_standards,expected", [(0, 0), (5, 5), (15, 12)])
    def test_few_standards(
        self, api: SimulatedAPI, n_standards: int, expected: int
    ) -> None:
        api.calibrators = api.get_calibrators(n_standards)
        assert len(Tile.from_coordinates(*VISIBLE).spec_coords) == expected
