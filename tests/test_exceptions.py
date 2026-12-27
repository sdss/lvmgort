#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_exceptions.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pytest

from gort.enums import GuiderStatus
from gort.exceptions import (
    ErrorCode,
    GortError,
    GortNotImplemented,
    GortSpecError,
    GortTimeoutError,
    TileError,
    TroubleshooterCriticalError,
)


class TestErrors:
    def test_message(self) -> None:
        """The message includes the code, and is not capitalised."""

        error = GortError("Something failed.", error_code=ErrorCode.TELESCOPE_ERROR)

        assert str(error) == "Error 100 (TELESCOPE_ERROR): something failed."
        assert error.raw_message == "Something failed."
        assert error.payload == {}

    @pytest.mark.parametrize("message", [None, ""])
    def test_no_message(self, message: str | None) -> None:
        assert str(GortError(message)) == "Error 0 (UNCATEGORISED_ERROR)"

    @pytest.mark.parametrize(
        "error_code,expected",
        [
            (None, ErrorCode.UNCATEGORISED_ERROR),
            (100, ErrorCode.TELESCOPE_ERROR),
            (ErrorCode.AG_ERROR, ErrorCode.AG_ERROR),
            (12345, ErrorCode.UNKNOWN_ERROR),
        ],
    )
    def test_code(
        self, error_code: int | ErrorCode | None, expected: ErrorCode
    ) -> None:
        assert GortError("Error", error_code=error_code).error_code == expected

    def test_defaults(self) -> None:
        assert TileError("Error").error_code == ErrorCode.SCHEDULER_TILE_ERROR
        assert GortTimeoutError("Error").error_code == ErrorCode.TIMEOUT
        assert TroubleshooterCriticalError("Error").close_dome is False

    def test_not_implemented(self) -> None:
        error = GortNotImplemented()
        assert "not implemented yet" in str(error)
        assert error.error_code == ErrorCode.NOT_IMPLEMENTED

    def test_device(self) -> None:
        """Outside a device, the message does not change."""

        error = GortSpecError("Failed.")
        assert str(error) == "Error 300 (SPECTROGRAPH_ERROR): failed."


@pytest.mark.parametrize(
    "error_code,types",
    [
        (ErrorCode.COMMAND_FAILED, []),
        (ErrorCode.MOTAN_DEVICE_CANNOT_STOP, ["telescope"]),
        (ErrorCode.AG_ERROR, ["ag"]),
        (ErrorCode.SECTROGRAPH_NOT_IDLE, ["spectrograph"]),
        (ErrorCode.NPS_ERROR, ["nps"]),
        (ErrorCode.ENCLOSURE_IN_LOCAL, ["enclosure"]),
        (ErrorCode.INVALID_PIXEL_NAME, ["guiding"]),
        (ErrorCode.SCHEDULER_CANNOT_FIND_TILE, ["scheduler"]),
        (ErrorCode.ACQUISITION_FAILED, ["observer"]),
        (ErrorCode.UNKNOWN_ERROR, []),
    ],
)
def test_error_type(error_code: ErrorCode, types: list[str]) -> None:
    all_types = [
        *["telescope", "ag", "spectrograph", "nps", "enclosure", "guiding"],
        *["scheduler", "observer"],
    ]
    matching = [tt for tt in all_types if getattr(error_code, f"is_{tt}_error")()]
    assert matching == types


def test_guider_status() -> None:
    status = GuiderStatus.GUIDING | GuiderStatus.PROCESSING

    assert status & GuiderStatus.NON_IDLE
    assert not GuiderStatus.IDLE & GuiderStatus.NON_IDLE
    assert not GuiderStatus.FAILED & GuiderStatus.NON_IDLE
    assert set(status.get_names()) >= {"GUIDING", "PROCESSING"}
    assert "GUIDING" in repr(status)
