#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_transforms.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import astropy.coordinates
import astropy.time
import numpy
import pytest
import yaml

from gort import config
from gort.transforms import (
    HomTrans,
    Mirror,
    Siderostat,
    calculate_field_angle,
    calculate_position_angle,
    fibre_slew_coordinates,
    fibre_to_master_frame,
    km_angle_to_pa,
    offset_to_master_frame_pixel,
    radec_sexagesimal_to_decimal,
    read_fibermap,
    wrap_km_offset_angle,
    wrap_pa_hex,
    xy_to_radec_offset,
)


#: K-mirror angles calculated with ``lvmtipo`` for a position angle, at alt=40, az=270.
KM_ANGLES = [
    *[(-8.88, 134.58, 0), (-38.88, 134.58, 60), (81.12, 134.58, 180)],
    *[(-9.08, 134.3838, 0), (-8.87, 134.5934, 0)],
    # Half a turn from the ones for that position angle.
    *[(-128.88, 134.58, 240), (126.12, 134.58, 90)],
]

OBSTIME = "2026-01-15T03:00:00"
FIELD_ANGLES = [-73.0200, -78.6634, -67.7399]


@pytest.mark.parametrize("km_angle, home_offset, pa", KM_ANGLES)
def test_km_angle_to_pa(km_angle: float, home_offset: float, pa: float) -> None:
    time = astropy.time.Time("2026-12-28T23:55:00")
    site = astropy.coordinates.EarthLocation.from_geodetic(**config["site"])
    altaz = astropy.coordinates.SkyCoord(
        alt=40, az=270, unit="deg", frame="altaz", obstime=time, location=site
    )
    ra, dec = map(float, altaz.icrs.to_string("decimal", precision=6).split())  # ty: ignore

    result = km_angle_to_pa(km_angle, ra, dec, home_offset=home_offset, obstime=time)
    assert 0 <= result < 360
    assert (result - pa + 180) % 360 - 180 == pytest.approx(0, abs=0.1)


#: Slews in the logs. All the ones at -120 and -150 failed because of the limits.
KM_SLEWS = [
    *[("skyw", 87.485723, -26.969997, "2026-12-30T00:22:08", -120, 240)],
    *[("skyw", 213.3636, -26.837097, "2026-12-30T08:44:42", -120, 240)],
    *[("skyw", 86.452227, -26.972615, "2026-12-29T00:21:57", -90, -90)],
    *[("sci", 357.661119, -40.208153, "2026-11-10T00:01:32", -150, 210)],
    *[("sci", 52.163199, -40.150723, "2026-12-30T00:21:57", -120, -120)],
    *[("skye", 329.075362, -20.080792, "2026-12-30T00:22:03", -120, -120)],
]


class TestWrapKMOffsetAngle:
    @pytest.mark.parametrize("name, ra, dec, obstime, offset, expected", KM_SLEWS)
    def test_logs(
        self,
        name: str,
        ra: float,
        dec: float,
        obstime: str,
        offset: float,
        expected: float,
    ) -> None:
        """Only changes the offsets that the k-mirror could not reach."""

        km_config = config["telescopes"]["kmirror"]
        result = wrap_km_offset_angle(
            offset,
            ra,
            dec,
            limits=km_config["limits"],
            home_offset=km_config["home_offset"][name],
            margin=km_config["limits_margin"],
            obstime=obstime,
        )
        assert result == expected

    def test_position(self) -> None:
        """The position matches the one in the logs, minus 300 steps of backlash."""

        position = -180003 + 300

        def wrap(limits: tuple[float, float]) -> float:
            return wrap_km_offset_angle(
                -120,
                87.485723,
                -26.969997,
                limits=limits,
                home_offset=134.5934,
                obstime="2026-12-30T00:22:08",
            )

        assert wrap((position - 50, 4868000)) == -120
        assert wrap((position + 50, 4868000)) == 240

    @pytest.mark.parametrize(
        "field_angle, offset, expected",
        [(10, 60, 60), (10, 180, -180), (10, -180, -180), (-10, 180, 180)],
    )
    def test_upper_limit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        field_angle: float,
        offset: float,
        expected: float,
    ) -> None:
        """Without offset the k-mirror is at -85 or 85 degrees."""

        monkeypatch.setattr(
            "gort.transforms.calculate_field_angle", lambda *_, **__: field_angle
        )
        assert wrap_km_offset_angle(offset, 0, 0, limits=(0, 4868000)) == expected

    def test_unreachable(self) -> None:
        assert wrap_km_offset_angle(10, 90, -30, limits=(0, 0)) == 10


class TestFibermap:
    def test_read(self) -> None:
        fibermap = read_fibermap()

        assert "P1-1" in fibermap["fibername"]
        assert set(fibermap["telescope"]) <= {"sci", "spec", "skye", "skyw"}
        assert set(fibermap["targettype"]) <= {"standard", "science", "sky"}

    def test_cache(self) -> None:
        fibermap = read_fibermap()

        assert read_fibermap() is fibermap
        assert read_fibermap(force_cache=True) is not fibermap

    def test_missing(self) -> None:
        with pytest.raises(FileNotFoundError, match=r"nope.yaml does not exist"):
            read_fibermap("nope.yaml")

    def test_without_libyaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """This happens if there is no wheel for the platform or Python version."""

        expected = read_fibermap(force_cache=True)
        monkeypatch.delattr(yaml, "CFullLoader")
        assert read_fibermap(force_cache=True).equals(expected)


class TestMasterFrame:
    @pytest.mark.parametrize(
        "offset,pixel",
        [
            ({"xmm": 0, "ymm": 0}, (2500, 1000)),
            ({"xmm": 0.9, "ymm": 0.9}, (2600, 1100)),
            ({"ra": 0, "dec": 0}, (2500, 1000)),
            # One pixel per arcsec. RA increases with x and Dec decreases with z.
            ({"ra": 10, "dec": 20}, (2510, 980)),
        ],
    )
    def test_offset(self, offset: dict[str, float], pixel: tuple[float, float]) -> None:
        assert offset_to_master_frame_pixel(**offset) == pixel

    @pytest.mark.parametrize(
        "offset,error",
        [
            ({}, "Not enough inputs"),
            ({"ra": 1}, "Not enough inputs"),
            ({"xmm": 1, "ymm": 1, "ra": 1}, "cannot be set along"),
            ({"ra": 1, "dec": 1, "xmm": 1}, "cannot be set along"),
            ({"ra": 2501, "dec": 0}, "out of bounds"),
            ({"ra": 0, "dec": -1001}, "out of bounds"),
        ],
    )
    def test_invalid(self, offset: dict[str, float], error: str) -> None:
        with pytest.raises(ValueError, match=error):
            offset_to_master_frame_pixel(**offset)

    def test_xy_to_radec(self) -> None:
        assert xy_to_radec_offset(0.9, 0.9) == pytest.approx((100, -100))

    @pytest.mark.parametrize("fibre", ["P1-1", "P1-4", "P1-7", "P2-2", "P2-5"])
    def test_fibre(self, fibre: str) -> None:
        """The pixels are similar to the ones measured, in the configuration."""

        named_pixels = config["guiders"]["devices"]["spec"]["named_pixels"]
        assert fibre_to_master_frame(fibre) == pytest.approx(named_pixels[fibre], abs=3)

    def test_invalid_fibre(self) -> None:
        with pytest.raises(NameError, match="P9-1 not found"):
            fibre_to_master_frame("P9-1")


class TestSlewCoordinates:
    def test_derotated(self) -> None:
        """P1-1 is at (1.429, 5.115) mm, or (158.8, -568.3) arcsec."""

        ra, dec = fibre_slew_coordinates(100, -60, "P1-1")

        assert (ra - 100) * 3600 * 0.5 == pytest.approx(158.8, abs=0.1)
        assert (dec + 60) * 3600 == pytest.approx(-568.3, abs=0.1)

    def test_rotated(self) -> None:
        """The offset is rotated by the current field angle, and Dec is inverted."""

        ra, dec = fibre_slew_coordinates(100, -30, "P1-1", derotated=False)
        ra_off = (ra - 100) * 3600 * numpy.cos(numpy.radians(-30))
        dec_off = (dec + 30) * 3600

        angle = -numpy.radians(calculate_field_angle(100, -30))
        x, y = 1.429e3 / 9, -5.115e3 / 9
        assert ra_off == pytest.approx(x * numpy.cos(angle) - y * numpy.sin(angle))
        assert dec_off == pytest.approx(-(x * numpy.sin(angle) + y * numpy.cos(angle)))

    def test_invalid(self) -> None:
        with pytest.raises(NameError, match="not found"):
            fibre_slew_coordinates(100, -30, "P9-1")


class TestSexagesimal:
    @pytest.mark.parametrize(
        "ra,dec,expected",
        [
            ("01:30:00", "10:30:00", (22.5, 10.5)),
            ("01h30m00", "10d30m36", (22.5, 10.51)),
            ("01 30 00", "-10 30 00", (22.5, -10.5)),
        ],
    )
    def test_valid(self, ra: str, dec: str, expected: tuple[float, float]) -> None:
        assert radec_sexagesimal_to_decimal(ra, dec) == pytest.approx(expected)

    def test_degrees(self) -> None:
        coords = radec_sexagesimal_to_decimal("30:30:00", "0:0:0", ra_is_hours=False)
        assert coords == pytest.approx((30.5, 0))

    def test_negative_seconds(self) -> None:
        _, dec = radec_sexagesimal_to_decimal("0:0:0", "-10:30:36")
        assert dec == pytest.approx(-10.51)

    def test_negative_zero(self) -> None:
        _, dec = radec_sexagesimal_to_decimal("0:0:0", "-00:30:00")
        assert dec == pytest.approx(-0.5)

    @pytest.mark.parametrize("ra,dec", [("bad", "0:0:0"), ("0:0:0", "bad")])
    def test_invalid(self, ra: str, dec: str) -> None:
        with pytest.raises(ValueError, match="Invalid format"):
            radec_sexagesimal_to_decimal(ra, dec)


class TestAngles:
    @pytest.mark.parametrize(
        "pa,wrapped",
        [(0, 0), (30, 30), (31, -29), (60, 0), (89, 29), (359, -1), (-10, -10)],
    )
    def test_wrap_pa(self, pa: float, wrapped: float) -> None:
        assert wrap_pa_hex(pa) == wrapped

    def test_position_angle(self) -> None:
        """On the meridian, north of the zenith it is 180 and south of it 0."""

        obstime = astropy.time.Time(OBSTIME)
        lst = obstime.sidereal_time("mean", longitude=config["site"]["lon"])
        ra = float(lst.deg)  # ty: ignore[invalid-argument-type]

        north = calculate_position_angle(ra, 20, obstime)
        south = calculate_position_angle(ra, -70, obstime)
        assert abs(north) == pytest.approx(180, abs=0.1)
        assert south == pytest.approx(0, abs=0.1)

    def test_position_angle_string(self) -> None:
        angle = calculate_position_angle(100, -30, astropy.time.Time(OBSTIME))
        assert calculate_position_angle(100, -30, OBSTIME) == pytest.approx(angle)

    def test_field_angle(self) -> None:
        """Values calculated with this code. Only detects changes."""

        angles = [
            calculate_field_angle(ra, dec, OBSTIME)
            for ra, dec in [(100, -30), (60, -70), (120, 10)]
        ]
        assert angles == pytest.approx(FIELD_ANGLES, abs=1e-3)

    def test_field_angle_time(self) -> None:
        """By default uses the current (simulated) time."""

        angle = calculate_field_angle(100, -30, OBSTIME)
        obstime = astropy.time.Time(OBSTIME)
        target = astropy.coordinates.SkyCoord(100, -30, unit="deg")

        assert calculate_field_angle(100, -30) == pytest.approx(angle)
        assert calculate_field_angle(100, -30, obstime) == pytest.approx(angle)
        assert Siderostat().field_angle(target) == pytest.approx(angle)
        assert Siderostat().field_angle(target, OBSTIME) == pytest.approx(angle)


class TestSiderostat:
    @pytest.mark.parametrize(
        "kwargs,error",
        [
            ({"zenang": "90"}, TypeError),
            ({"medSign": 2}, ValueError),
            ({"medSign": 1.0}, TypeError),
        ],
    )
    def test_invalid(self, kwargs: dict, error: type[Exception]) -> None:
        with pytest.raises(error):
            Siderostat(**kwargs)

    def test_angles(self) -> None:
        """The offsets can also be ``Angle`` instances."""

        angle = astropy.coordinates.Angle("10d")
        siderostat = Siderostat(om1_off_ang=angle, om2_off_ang=angle)
        assert siderostat.pw_ax_off == [angle.radian, angle.radian]


class TestMirror:
    def test_reflection(self) -> None:
        """A mirror in the plane z=1."""

        trans = Mirror(numpy.array([0.0, 0.0, 2.0]), 1).to_hom_trans()
        assert trans.apply(numpy.array([1.0, 2.0, 3.0])) == pytest.approx([1, 2, -1])

        # Two reflections are the identity.
        assert trans.multiply(trans).matr == pytest.approx(numpy.eye(4))
        assert trans.multiply(trans.matr).matr == pytest.approx(numpy.eye(4))

    def test_homogeneous(self) -> None:
        trans = HomTrans([[1, 0, 0, 1], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])  # ty: ignore[invalid-argument-type]
        vector = numpy.array([2.0, 2.0, 2.0, 2.0])
        assert trans.apply(vector) == pytest.approx([2, 1, 1])

    @pytest.mark.parametrize("rhs", [[1, 2, 3], numpy.zeros(2), numpy.zeros((3, 3))])
    def test_apply_invalid(self, rhs: numpy.ndarray) -> None:
        with pytest.raises(TypeError):
            HomTrans(numpy.eye(4)).apply(rhs)

    def test_multiply_invalid(self) -> None:
        with pytest.raises(TypeError):
            HomTrans(numpy.eye(4)).multiply([1])  # ty: ignore[invalid-argument-type]

    @pytest.mark.parametrize("normal", [[1, 0, 0], numpy.zeros(4)])
    def test_invalid(self, normal: numpy.ndarray) -> None:
        with pytest.raises(TypeError):
            Mirror(normal, 0)
