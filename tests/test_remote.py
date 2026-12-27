#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: test_remote.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from types import SimpleNamespace

from typing import TYPE_CHECKING, Any

import pytest
from aiormq import AMQPConnectionError

from gort import Gort
from gort.exceptions import (
    ErrorCode,
    GortTimeoutError,
    GortWarning,
    InvalidRemoteCommand,
    RemoteCommandError,
)
from gort.remote import ActorReply, RemoteActor

from .markers import bug
from .simulation import Clock, SentCommands, SimulatedLVM


if TYPE_CHECKING:
    from .conftest import LogRecorder


@pytest.fixture()
def pwi(gort_client: Gort) -> RemoteActor:
    return gort_client.actors["lvm.sci.pwi"]


class TestActor:
    def test_model(self, pwi: RemoteActor, gort_client: Gort) -> None:
        assert repr(pwi) == "<RemoteActor (name=lvm.sci.pwi)>"
        assert "gotoRaDecJ2000" in pwi.commands
        assert pwi.commands.status is pwi.commands["status"]
        assert not pwi.commands["status"].is_group
        with pytest.raises(AttributeError):
            _ = pwi.commands.nope

        # The actor is shared.
        assert gort_client.add_actor("lvm.sci.pwi") is pwi

    def test_names(self, gort_client: Gort) -> None:
        """Dashes are replaced with underscores."""

        assert "all_off" in gort_client.actors["lvmnps.calib"].commands
        ecp = gort_client.actors["lvmecp"]
        assert ecp.commands.dome.is_group
        assert ecp.commands.engineering_mode.commands.reset_e_stops

    async def test_model_fails(self, pwi: RemoteActor, lvm: SimulatedLVM) -> None:
        """It keeps the previous model."""

        lvm.errored.add("lvm.sci.pwi")
        with pytest.warns(GortWarning, match=r"Cannot get model for actor lvm.sci.pwi"):
            await pwi.refresh()
        assert "status" in pwi.commands

    async def test_not_connected(self, pwi: RemoteActor, gort_client: Gort) -> None:
        connection: Any = SimpleNamespace(is_closed=True)
        gort_client.connection.connection = connection
        with pytest.raises(RuntimeError, match="not connected"):
            await pwi.init()

    async def test_reconnects(
        self,
        pwi: RemoteActor,
        gort_client: Gort,
        logs: LogRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        send_command = gort_client.send_command
        errors = [AMQPConnectionError()]

        async def disconnected(*args: Any, **kwargs: Any) -> Any:
            if errors:
                raise errors.pop()
            return await send_command(*args, **kwargs)

        monkeypatch.setattr(gort_client, "send_command", disconnected)
        assert (await pwi.commands.status()).get("is_connected")
        assert "WARNING Client has disconnected. Reconnecting." in logs


class TestCommand:
    async def test_arguments(self, gort_client: Gort, sent: SentCommands) -> None:
        actors = gort_client.actors
        await actors["lvmecp"].commands.dome.commands.close(force=True)
        await actors["lvm.sci.km"].commands.moveAbsolute(10.5, "deg")
        await actors["lvmecp"].commands.lights("on", "telescope_red")

        assert sent == [
            "lvmecp dome close --force",
            'lvm.sci.km moveAbsolute 10.5 "deg"',
            'lvmecp lights on "telescope_red"',
        ]

    async def test_fails(
        self, pwi: RemoteActor, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sent.fail("lvm.sci.pwi status", "Bad thing.")
        with pytest.raises(RemoteCommandError) as err:
            await pwi.commands.status()

        error = err.value
        assert "actor 'lvm.sci.pwi' failed executing command 'status'." in str(error)
        assert error.error_code == ErrorCode.COMMAND_FAILED
        assert error.actor == "lvm.sci.pwi"
        assert error.reply is not None and error.reply.get("error") == "Bad thing."
        # The errors are output to the log of the device.
        assert "ERROR (sci) {'error': 'Bad thing.'}" in logs

    async def test_actor_down(self, pwi: RemoteActor, lvm: SimulatedLVM) -> None:
        lvm.down.add("lvm.sci.pwi")
        with pytest.raises(RemoteCommandError):
            await pwi.commands.status()

    async def test_retries(
        self, pwi: RemoteActor, sent: SentCommands, clock: Clock, logs: LogRecorder
    ) -> None:
        """Waits with an exponential backoff: 1, 2, 4 ... seconds."""

        t0 = clock.elapsed
        sent.fail("lvm.sci.pwi status", "Bad thing", times=2)
        await pwi.commands.status(n_retries=3)
        assert len(sent) == 3
        assert clock.elapsed - t0 == pytest.approx(3, abs=0.3)
        assert len(logs.matching("'status'. Bad thing")) == 2

    async def test_n_retries(self, pwi: RemoteActor, sent: SentCommands) -> None:
        """``n_retries`` is really the number of attempts."""

        sent.fail("lvm.sci.pwi status")
        for n_retries, n_attempts in [(0, 1), (1, 1), (2, 2), (3, 3)]:
            sent.clear()
            with pytest.raises(RemoteCommandError):
                await pwi.commands.status(n_retries=n_retries)
            assert len(sent) == n_attempts

    @bug("the message when a command is retried has two periods")
    async def test_retry_message(
        self, pwi: RemoteActor, sent: SentCommands, logs: LogRecorder
    ) -> None:
        sent.fail("lvm.sci.pwi status", "Bad thing.", times=1)
        await pwi.commands.status(n_retries=2)
        assert "'status'. Bad thing. Retrying." in logs

    async def test_no_retries(self, pwi: RemoteActor, sent: SentCommands) -> None:
        """Invalid commands and commands that time out are not retried."""

        sent.time_out("lvm.sci.pwi status")
        with pytest.raises(GortTimeoutError, match="timed out executing") as timeout:
            await pwi.commands.status(n_retries=3)
        assert timeout.value.error_code == ErrorCode.COMMAND_TIMEDOUT

        sent.fail(
            "lvm.sci.pwi stop", "Command 'stop' does not exist or cannot be parsed."
        )
        with pytest.raises(InvalidRemoteCommand, match="does not exist"):
            await pwi.commands.stop(n_retries=3)

        assert len(sent) == 2

    async def test_timeout(
        self, pwi: RemoteActor, sent: SentCommands, clock: Clock
    ) -> None:
        t0 = clock.elapsed
        sent.block("lvm.sci.pwi status")
        with pytest.raises(GortTimeoutError):
            await pwi.commands.status(timeout=5)
        assert clock.elapsed - t0 == pytest.approx(5, abs=0.1)

    async def test_callback(self, pwi: RemoteActor) -> None:
        replies: list[dict] = []
        await pwi.commands.status(reply_callback=lambda rr: replies.append(rr.body))
        assert any("is_connected" in reply for reply in replies)


def test_reply(pwi: RemoteActor) -> None:
    command: Any = None
    reply = ActorReply(pwi, command, [{"a": 1, "b": 2}, {"a": 3}])

    assert reply.flatten() == {"a": 3, "b": 2}
    # Contrary to flatten(), get() returns the first value.
    assert reply.get("a") == 1
    assert reply.get("c", None) is None
    with pytest.raises(KeyError, match="'c' not found"):
        reply.get("c")
