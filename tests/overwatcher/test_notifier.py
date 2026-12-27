#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_notifier.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from gort.overwatcher.helpers.notifier import BasicNotifier


if TYPE_CHECKING:
    from gort import Gort
    from gort.overwatcher import Overwatcher

    from ..conftest import LogRecorder, Notifications
    from ..simulation import Clock, SimulatedAPI


async def test_notify(
    ready: Overwatcher, notifications: Notifications, logs: LogRecorder
) -> None:
    await ready.notify("Hello.", payload={"a": 1})

    assert notifications.payloads == [
        {
            "message": "Hello.",
            "level": "INFO",
            "payload": {"a": 1},
            "slack": True,
            "slack_channels": ["lvm-overwatcher"],
            "email_on_critical": False,
            "write_to_database": True,
            "slack_extra_params": {
                "username": "Overwatcher",
                "icon_url": notifications.payloads[0]["slack_extra_params"]["icon_url"],
            },
        }
    ]
    assert "INFO (Overwatcher) Hello." in logs


async def test_options(
    ready: Overwatcher, notifications: Notifications, logs: LogRecorder
) -> None:
    await ready.notify(
        "Hello.",
        level="critical",
        slack=False,
        slack_channels="other",
        database=False,
        log=False,
        as_overwatcher=False,
    )

    payload = notifications.payloads[0]
    assert payload["level"] == "CRITICAL"
    assert payload["slack"] is False
    assert payload["slack_channels"] == ["other"]
    assert payload["write_to_database"] is False
    assert payload["slack_extra_params"] == {"username": None, "icon_url": None}
    assert "Hello." not in logs

    await ready.notify("Hello.", slack_channels=("a", "b"))
    assert notifications.payloads[1]["slack_channels"] == ["a", "b"]


async def test_error(ready: Overwatcher, notifications: Notifications) -> None:
    """Errors include the traceback, except if they are a string."""

    error = ValueError("It failed.")

    await ready.notify(error=error)
    await ready.notify("Something happened.", error=error)
    await ready.notify("Something happened.", error=error, with_traceback=False)
    await ready.notify("Something happened.", error="It failed.")

    assert [payload["message"] for payload in notifications.payloads] == [
        " It failed.\nValueError: It failed.\n",
        "Something happened.\nValueError: It failed.\n",
        "Something happened.",
        "Something happened.",
    ]
    assert {payload["level"] for payload in notifications.payloads} == {"ERROR"}


async def test_repeated(
    ready: Overwatcher, notifications: Notifications, clock: Clock
) -> None:
    """Repeated notifications are sent, but not to Slack until after a minute."""

    async def slack(message="Hello.", **kwargs):
        await ready.notify(message, **kwargs)
        return notifications.payloads[-1]["slack"]

    assert await slack()
    assert not await slack()
    assert await slack(level="warning")
    assert await slack("Bye.")
    assert await slack(allow_repeat_notifications=True)

    await clock.advance(61)
    assert await slack(min_time_between_repeat_notifications=600)
    await clock.advance(599)
    assert not await slack()


async def test_repeated_notifications_extend_the_wait(
    ready: Overwatcher, notifications: Notifications, clock: Clock
) -> None:
    """If it is repeated more than once per minute, Slack only gets the first one."""

    for _ in range(10):
        await ready.notify("Hello.")
        await clock.advance(50)

    assert [pp["slack"] for pp in notifications.payloads] == [True] + [False] * 9


async def test_no_internet(ready: Overwatcher, notifications: Notifications) -> None:
    for _ in range(3):
        ready.alerts.connectivity.internet.set()

    await ready.notify("Hello.")

    assert notifications.payloads[0]["slack"] is False


async def test_api_fails(
    ready: Overwatcher, api: SimulatedAPI, logs: LogRecorder
) -> None:
    api.fail("POST /notifications/create")

    await ready.notify("Hello.")
    assert "ERROR (Overwatcher) Failed to create notification." in logs

    with pytest.raises(RuntimeError, match="Failed creating notification. Code 500."):
        await ready.notify("Hello.", raise_on_error=True)


async def test_basic_notifier_cannot_notify(gort_client: Gort) -> None:
    """It does not have the ``alerts`` that ``notify()`` needs."""

    with pytest.raises(AttributeError, match="alerts"):
        await BasicNotifier(gort_client).notify("Hello.")
