#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: simulation.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Simulation of the systems with which ``gort`` communicates.

The tests run the real ``gort`` and ``clu`` code. Only the edges are replaced: the
RabbitMQ exchange (:obj:`.SimulatedLVM`), the HTTP APIs (:obj:`.SimulatedAPI`), and
the passage of time (:obj:`.SimulatedLoop`).

"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import pathlib
import selectors
import shlex
from collections import defaultdict
from types import SimpleNamespace

from typing import TYPE_CHECKING, Any, ClassVar

import httpx
from astropy.io import fits

from clu import CommandStatus
from sdsstools.time import get_sjd

from gort import config
from gort.enums import GuiderStatus
from gort.tools import get_md5sum


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime as dt

    from clu import AMQPClient


DATA_PATH = pathlib.Path(__file__).parent / "data"
MODELS: dict[str, Any] = json.loads((DATA_PATH / "command_models.json").read_text())

TELESCOPES = ["sci", "spec", "skye", "skyw"]
SPECS = ["sp1", "sp2", "sp3"]


class SimulatedSelector(selectors.DefaultSelector):
    """A selector that advances a simulated clock instead of waiting."""

    def __init__(self):
        super().__init__()

        self.now: float = 0.0
        self.n_jobs: int = 0

    def select(self, timeout: float | None = None):
        if timeout == 0 and self.n_jobs == 0:
            # Other tasks are ready. Avoid the system call.
            return []

        events = super().select(0)
        if events or (timeout is not None and timeout <= 0):
            return events

        if self.n_jobs > 0:
            # Something is running in an executor, in real time.
            return super().select(0.01)

        if timeout is None:
            if not (events := super().select(5)):
                raise RuntimeError("Deadlock: the loop is waiting but nothing is due.")
            return events

        self.now += timeout
        return []


class SimulatedLoop(asyncio.SelectorEventLoop):
    """An event loop in which waiting takes no real time."""

    _selector: SimulatedSelector

    def __init__(self):
        super().__init__(SimulatedSelector())

    def time(self):
        return self._selector.now

    def call_later(self, delay, callback, *args, context=None):
        # The UNIX time does not have enough precision for shorter times. If it did not
        # advance, a loop that waits until a given time would never end.
        if 0 < delay < 1e-4:
            delay = 1e-4

        return super().call_later(delay, callback, *args, context=context)

    def run_in_executor(self, executor, func, *args):
        future = super().run_in_executor(executor, func, *args)

        self._selector.n_jobs += 1
        future.add_done_callback(self._job_done)

        return future

    def _job_done(self, _):
        self._selector.n_jobs -= 1


class Clock:
    """The simulated time. ``time.time()`` advances with the event loop."""

    #: Time at which all the tests start. At LCO it is midnight and RA=90 transits.
    START = datetime.datetime(2026, 1, 15, 3, tzinfo=datetime.UTC)

    def __init__(self):
        #: UNIX time that corresponds to the start of the test.
        self.start = self.START.timestamp()

        self._last: float = 0.0

    def _loop_time(self) -> float:
        # In the threads there is no loop. Use the last time in the main one.
        with contextlib.suppress(RuntimeError):
            self._last = asyncio.get_running_loop().time()
        return self._last

    def datetime(self) -> type[dt]:
        """Returns a replacement for ``datetime.datetime``."""

        clock = self

        class SimulatedDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.fromtimestamp(clock.time(), tz)

        return SimulatedDatetime

    def time(self) -> float:
        """Replacement for ``time.time()``."""

        return self.start + self._loop_time()

    @property
    def elapsed(self) -> float:
        """Simulated seconds since the test started, without rounding errors."""

        return round(self._loop_time(), 3)

    async def advance(self, seconds: float):
        """Lets the other tasks run for some (simulated) time."""

        await asyncio.sleep(seconds)

    async def settle(self):
        """Lets the other tasks run without advancing the time."""

        for _ in range(50):
            await asyncio.sleep(0)


class CommandFailed(Exception):
    """Raised by the simulated actors to fail a command."""


def parse_command(commands: dict[str, Any], words: list[str]):
    """Parses a command string as ``click`` would do.

    Returns a tuple with the full name of the command and its parameters.

    """

    names: list[str] = []
    model: dict[str, Any] = {"commands": commands}
    while model.get("commands") and words:
        if words[0] not in model["commands"]:
            raise CommandFailed(
                f"Command {words[0]!r} does not exist or cannot be parsed."
            )
        model = model["commands"][words[0]]
        names.append(words.pop(0))

    arguments = [p for p in model["params"] if p["param_type_name"] == "argument"]
    options = [p for p in model["params"] if p["param_type_name"] == "option"]

    params: dict[str, Any] = {}

    def convert(value: str, param_type: str) -> Any:
        converters = {"Float": float, "Int": int, "Bool": lambda x: bool(int(x))}
        return converters.get(param_type, str)(value)

    values: list[str] = []
    while words:
        word = words.pop(0)
        is_number = word.lstrip("-").replace(".", "", 1).replace("e-", "", 1).isdigit()
        if not word.startswith("-") or is_number:
            values.append(word)
            continue

        for option in options:
            name = option["name"]
            if word in option["secondary_opts"]:
                params[name] = False
            elif word not in option["opts"]:
                continue
            elif option["is_flag"]:
                params[name] = option["flag_value"]
            elif option["nargs"] == 2:
                params[name] = [float(words.pop(0)), float(words.pop(0))]
            else:
                params[name] = convert(words.pop(0), option["type"]["param_type"])
            break
        else:
            raise CommandFailed(f"Option {word!r} does not exist or cannot be parsed.")

    for argument in arguments:
        param_type = argument["type"]["param_type"]
        if argument["nargs"] == -1:
            # Leave the values for the arguments that follow.
            n_after = len(arguments) - arguments.index(argument) - 1
            n_values = max(0, len(values) - n_after)
            params[argument["name"]] = values[:n_values]
            values = values[n_values:]
        elif values:
            params[argument["name"]] = convert(values.pop(0), param_type)

    return " ".join(names), params


class SentCommands(list[str]):
    """Records the commands sent to the actors, as ``<actor> <command string>``."""

    def __init__(self):
        #: Commands that are not recorded, because they are sent by gort.init().
        self.ignore: list[str] = ["get-command-model", "get_schema", "version"]

        self._failures: dict[str, tuple[dict[str, Any], CommandStatus]] = {}
        self._n_failures: dict[str, int] = {}
        self._replies: dict[str, list[dict[str, Any]]] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._callbacks: dict[str, Callable[[], Any]] = {}
        self._durations: dict[str, float] = {}

    def fail(self, prefix: str, error: str = "It failed.", times: int | None = None):
        """Fails the commands that start with ``prefix``, optionally only N times."""

        self._failures[prefix] = ({"error": error}, CommandStatus.FAILED)
        if times is not None:
            self._n_failures[prefix] = times

    def time_out(self, prefix: str):
        """Times out the commands that start with ``prefix``."""

        self._failures[prefix] = ({}, CommandStatus.TIMEDOUT)

    def succeed(self, prefix: str):
        """Reverts :obj:`.fail`, :obj:`.time_out`, and :obj:`.reply`."""

        self._failures.pop(prefix, None)
        self._n_failures.pop(prefix, None)
        self._replies.pop(prefix, None)

    def reply(self, prefix: str, *replies: dict[str, Any]):
        """Sets the replies to the commands that start with ``prefix``.

        The command succeeds but the simulated actor does not process it.

        """

        self._replies[prefix] = list(replies)

    def block(self, prefix: str):
        """Blocks the commands that start with ``prefix`` until the event is set."""

        self._events[prefix] = asyncio.Event()
        return self._events[prefix]

    def on(self, prefix: str, callback: Callable[[], Any]):
        """Calls a function when a command that starts with ``prefix`` is sent."""

        self._callbacks[prefix] = callback

    def take(self, prefix: str, seconds: float):
        """Sets the time that it takes to run the commands with ``prefix``."""

        self._durations[prefix] = seconds

    def to(self, actor: str) -> list[str]:
        """Returns the command strings sent to an actor."""

        return [cmd.split(" ", 1)[1] for cmd in self if cmd.split()[0] == actor]

    def matching(self, *texts: str) -> list[str]:
        """Returns the commands that include any of the texts, in order."""

        return [cmd for cmd in self if any(text in cmd for text in texts)]

    @staticmethod
    def _match[T](values: dict[str, T], command: str) -> tuple[str, T] | None:
        for prefix, value in values.items():
            if command.startswith(prefix):
                return prefix, value
        return None

    async def before(self, command: str) -> list[dict[str, Any]] | None:
        """Called before the simulated actor processes the command.

        Returns the replies to the command if they have been defined.

        """

        if match := self._match(self._callbacks, command):
            match[1]()

        if match := self._match(self._events, command):
            await match[1].wait()

        if match := self._match(self._durations, command):
            await asyncio.sleep(match[1])

        if match := self._match(self._replies, command):
            return match[1]

        return None

    def failure(self, command: str):
        """Returns the failure defined for this command."""

        if not (match := self._match(self._failures, command)):
            return None

        prefix, failure = match
        if prefix in self._n_failures:
            if self._n_failures[prefix] == 0:
                return None
            self._n_failures[prefix] -= 1

        return failure


class SimulatedMessage:
    """A message received from the exchange."""

    def __init__(self, body: dict[str, Any], headers: dict[str, Any]):
        self.body = json.dumps(body).encode()
        self.correlation_id = headers["command_id"]
        self._headers = headers

    def info(self):
        return {"headers": self._headers}

    async def ack(self):
        pass


class SimulatedLVM:
    """The actors, with their state.

    The clients connect to it with :obj:`.start` and send commands with
    :obj:`.publish`, which replace the ``clu`` methods that use RabbitMQ.

    """

    #: Actors, as regular expressions of sort, and the type of actor.
    KINDS: ClassVar[dict[str, str]] = {
        "pwi": "pwi",
        "km": "tan",
        "foc": "tan",
        "fibsel": "tan",
        "guider": "guider",
        "agcam": "agcam",
        "telemetry": "telemetry",
        "lvmecp": "ecp",
        "lvmnps": "nps",
        "lvmscp": "scp",
        "lvmieb": "ieb",
        "lvmbeat": "beat",
    }

    def __init__(self, sent: SentCommands, data_path: pathlib.Path):
        self.sent = sent
        self.data_path = data_path

        self.clients: list[AMQPClient] = []
        self.tasks: set[asyncio.Task] = set()

        #: Actors that are not running, and to which commands cannot be routed.
        self.down: set[str] = set()
        #: Actors that run but whose command model or ping fail.
        self.errored: set[str] = set()

        # Overwatcher. By default it is not running.
        self.overwatcher_status: dict[str, Any] | None = None

        # Enclosure
        self.dome = {"CLOSED", "DRIVE_AVAILABLE", "DRIVE_ENABLED"}
        self.dome_time: float = 60
        self.safety = {"DOOR_CLOSED", "DOOR_LOCKED"}
        self.lights: set[str] = set()
        self.engineering_mode: dict[str, Any] = {"enabled": False}
        self._dome_task: asyncio.Task | None = None

        # Telescopes. They start parked.
        self.mounts: dict[str, dict[str, Any]] = {
            tel: {
                "is_connected": True,
                "is_enabled": False,
                "is_tracking": False,
                "is_slewing": False,
                "altitude_degs": -60.0,
                "azimuth_degs": 90.0,
                "ra_j2000_hours": 0.0,
                "dec_j2000_degs": 0.0,
            }
            for tel in TELESCOPES
        }
        #: Error in degrees, added to the position reached by the mount.
        self.mount_error: dict[str, float] = dict.fromkeys(TELESCOPES, 0.0)
        self.slew_time: float = 10
        self.offsets: dict[str, dict[str, float]] = {}

        # Twice-As-Nice devices.
        self.motors: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"Reachable": True, "Moving": False, "Position": 35.0, "homed": 0}
        )

        # Guiders
        self.guider_status = dict.fromkeys(TELESCOPES, GuiderStatus.IDLE)
        #: Separations measured by the guiders. The last one is repeated.
        self.separations = {tel: [30.0, 5.0, 0.5] for tel in TELESCOPES}
        self.zero_points = dict.fromkeys(TELESCOPES, -23.0)
        self.best_focus: dict[str, dict[str, Any]] = {
            tel: {"focus": 35.1, "fwhm": 1.4, "r2": 0.98} for tel in TELESCOPES
        }
        #: Arguments of the last guide command.
        self.guiding: dict[str, dict[str, Any]] = {}
        self.guider_pixels: dict[str, list[float] | None] = {}
        self.corrections = dict.fromkeys(TELESCOPES, True)
        self._guider_stop: dict[str, asyncio.Event] = {}
        self._guider_frame = dict.fromkeys(TELESCOPES, 0)

        # AG cameras
        self.ag_cameras = {
            tel: {"east": "idle", "west": "idle"} if tel != "spec" else {"east": "idle"}
            for tel in TELESCOPES
        }

        # Spectrographs
        self.spec_status: dict[str, set[str]] = {sp: {"IDLE"} for sp in SPECS}
        self.readout_time: float = 55
        self.exposures: list[dict[str, Any]] = []
        self.write_files: bool = True
        self.mechanics: dict[str, dict[str, bool]] = {
            sp: {"shutter": False, "hartmann_left": True, "hartmann_right": True}
            for sp in SPECS
        }
        self.relays: dict[str, dict[str, bool]] = {
            sp: {"shutter": True, "hartmann_left": True, "hartmann_right": True}
            for sp in SPECS
        }

        # Power switches. Only the lamps are relevant.
        self.outlets: dict[str, dict[str, bool]] = defaultdict(
            dict,
            calib=dict.fromkeys(
                ["Argon", "Neon", "LDLS", "Quartz", "HgNe", "Xenon"], False
            ),
        )

        self.heartbeats: list[str] = []

    # Exchange

    async def start(self, client: AMQPClient, *_, **__):
        """Replaces ``AMQPClient.start()``."""

        client.connection.connection = SimpleNamespace(  # ty: ignore[invalid-assignment]
            is_closed=False,
            url="amqp://simulation",
        )

        if client not in self.clients:
            self.clients.append(client)

        await client.models.load_schemas()

        return client

    async def stop(self, client: AMQPClient):
        """Replaces ``AMQPClient.stop()``."""

        client.connection.connection = None
        if client in self.clients:
            self.clients.remove(client)

    async def publish(
        self,
        client: AMQPClient,
        consumer: str,
        headers: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ):
        """Replaces ``AMQPClient._publish_message()``."""

        self.create_task(self._process(client, consumer, headers or {}, body or {}))

    def create_task(self, coro):
        """Runs something in the background."""

        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

        return task

    async def broadcast(
        self,
        sender: str,
        body: dict[str, Any],
        message_code: str = "i",
        command_id: str = "unknown",
        commander_id: str = "unknown",
    ):
        """Sends a message from an actor. All the clients receive it."""

        for client in [*self.clients]:
            message: Any = SimulatedMessage(
                body,
                {
                    "command_id": command_id,
                    "commander_id": commander_id,
                    "message_code": message_code,
                    "sender": sender,
                },
            )
            await client.handle_reply(message)

    def kind(self, actor: str):
        """Returns the type of an actor."""

        name = actor.split(".")[
            0 if actor.startswith("lvm") and actor[3] != "." else -1
        ]
        return self.KINDS[name]

    async def _process(
        self,
        client: AMQPClient,
        actor: str,
        headers: dict[str, Any],
        body: dict[str, Any],
    ):
        command_string = body["command_string"]
        full_command = f"{actor} {command_string}"
        command_id = headers["command_id"]

        words = shlex.split(command_string)

        if words[0] not in self.sent.ignore:
            self.sent.append(full_command)

        async def reply(message_code: str = "i", **message):
            await self.broadcast(
                actor,
                message,
                message_code,
                command_id,
                headers["commander_id"],
            )

        await reply(">")

        try:
            if actor in self.down:
                raise CommandFailed(f"Failed routing message to consumer {actor!r}.")
            if actor in self.errored and words[0] in ["ping", "get-command-model"]:
                raise CommandFailed("The actor is not responding.")

            replies = await self.sent.before(full_command)

            if failure := self.sent.failure(full_command):
                message, status = failure
                if status == CommandStatus.TIMEDOUT:
                    client.running_commands[command_id].set_status(status)
                    return
                await reply("f", **message)
                return

            if replies is not None:
                for message in replies:
                    await reply(**message)
            elif actor == config["overwatcher.actor.name"]:
                await self._overwatcher(words, reply)
            else:
                kind = self.kind(actor)
                if words[0] == "get-command-model":
                    await reply(command_model=MODELS[kind])
                elif words[0] == "get_schema":
                    schema = {"type": "object", "properties": {}}
                    await reply(schema=json.dumps(schema))
                elif words[0] == "version":
                    await reply(version="1.2.3")
                elif words[0] == "ping":
                    await reply(text="Pong.")
                else:
                    name, params = parse_command(MODELS[kind]["commands"], words)
                    await getattr(self, f"_{kind}")(actor, name, params, reply)

        except CommandFailed as err:
            await reply("f", error=str(err))
        except asyncio.CancelledError:
            raise
        except Exception as err:
            await reply("f", error=f"Error in the simulation: {err!r}")
            raise
        else:
            await reply(":")

    # Actors

    async def _overwatcher(self, words: list[str], reply: Callable[..., Any]):
        if self.overwatcher_status is None:
            raise CommandFailed("Failed routing message to consumer.")
        if words[0] == "status":
            await reply(status=self.overwatcher_status)

    async def _telemetry(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        await reply(sensor1={"temperature": 10.0, "humidity": 50.0})
        await reply(sensor2={"temperature": 11.0, "humidity": 51.0})

    async def _beat(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        self.heartbeats.append(params["heartbeat"])

    async def _nps(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        outlets = self.outlets[actor.split(".")[1]]

        def info(outlet: str):
            return {"name": outlet, "state": bool(outlets[outlet])}

        if name in ["on", "off"]:
            outlets.update(dict.fromkeys(params["outlets"], name == "on"))
        elif name == "all-off":
            outlets.update(dict.fromkeys(outlets, False))
        elif "outlet" in params:
            await reply(outlet_info=info(params["outlet"]))
            return

        await reply(outlets=[info(outlet) for outlet in outlets])

    async def dome_status(self, reply: Callable[..., Any] | None = None):
        """Outputs the status of the dome."""

        body = {"dome_status_labels": ",".join(sorted(self.dome))}
        if reply:
            await reply(**body)
        else:
            await self.broadcast("lvmecp", body)

    async def move_dome(self, action: str, reply: Callable[..., Any] | None = None):
        """Moves the dome."""

        final = "OPEN" if action == "open" else "CLOSED"
        moving = "MOTOR_OPENING" if action == "open" else "MOTOR_CLOSING"

        if final in self.dome:
            return

        self.dome -= {"OPEN", "CLOSED", "POSITION_UNKNOWN"}
        self.dome |= {"MOVING", moving, "POSITION_UNKNOWN"}
        await self.dome_status(reply)

        self._dome_task = asyncio.create_task(asyncio.sleep(self.dome_time))
        try:
            await self._dome_task
        except asyncio.CancelledError:
            raise CommandFailed("The dome was stopped.")
        else:
            self.dome -= {"POSITION_UNKNOWN"}
            self.dome |= {final}
        finally:
            self.dome -= {"MOVING", moving}
            await self.dome_status(reply)

    async def _ecp(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        if name in ["dome open", "dome close"]:
            await self.move_dome(name.split()[1], reply)
        elif name == "dome stop":
            if self._dome_task and not self._dome_task.done():
                self._dome_task.cancel()
        elif name == "emergency-stop":
            self.safety.add("E_STOP")
        elif name == "engineering-mode reset-e-stops":
            self.safety.discard("E_STOP")
        elif name == "engineering-mode enable":
            self.engineering_mode["enabled"] = True
        elif name == "engineering-mode disable":
            self.engineering_mode["enabled"] = False
        elif name == "lights" and params["action"] != "status":
            light = {params["light"].upper()}
            if params["action"] == "on":
                self.lights |= light
            elif params["action"] == "off":
                self.lights -= light
            else:
                self.lights ^= light

        if name in ["status", "dome status"]:
            await self.dome_status(reply)
        if name == "status":
            await reply(safety_status_labels=",".join(sorted(self.safety)))
            await reply(engineering_mode=self.engineering_mode)
        if name in ["status", "lights"]:
            await reply(lights_labels=",".join(sorted(self.lights)))

    async def _pwi(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        telescope = actor.split(".")[1]
        mount = self.mounts[telescope]
        error = self.mount_error[telescope]

        if name == "setConnected":
            mount["is_connected"] = params["enable"]
        elif name == "setEnabled":
            mount["is_enabled"] = params["enable"]
            if not params["enable"]:
                mount["is_tracking"] = False
        elif name == "setTracking":
            mount["is_tracking"] = params["enable"]
        elif name in ["gotoRaDecJ2000", "gotoAltAzJ2000", "park"]:
            if not mount["is_enabled"]:
                raise CommandFailed("The axes are not enabled.")

            mount["is_slewing"] = True
            await asyncio.sleep(self.slew_time)
            mount["is_slewing"] = False

            if name == "gotoRaDecJ2000":
                mount["ra_j2000_hours"] = params["ra_h"]
                mount["dec_j2000_degs"] = params["deg_d"] + error
                mount["is_tracking"] = True
            elif name == "gotoAltAzJ2000":
                mount["altitude_degs"] = params["alt_d"] + error
                mount["azimuth_degs"] = params["az_d"]
                mount["is_tracking"] = False
        elif name == "offset":
            self.offsets[telescope] = params
        elif name == "stop":
            mount["is_slewing"] = mount["is_tracking"] = False
        elif name == "modelAddPoint":
            await reply(model={"num_points_total": 12})

        if name == "status":
            await reply(**mount)

    async def _tan(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        motor = self.motors[actor]

        if name == "status":
            await reply(**{key: motor[key] for key in ["Position", "Moving"]})
        elif name == "isReachable":
            await reply(Reachable=motor["Reachable"])
        elif name == "isMoving":
            await reply(Moving=motor["Moving"])
        elif name in ["stop", "slewStop"]:
            motor["Moving"] = False
        elif name == "moveToHome":
            await asyncio.sleep(5)
            motor["Position"] = 0.0
            motor["homed"] += 1
        elif name == "moveAbsolute":
            await asyncio.sleep(2)
            motor["Position"] = params["POSITION"]
        elif name == "moveRelative":
            await asyncio.sleep(1)
            motor["Position"] += params["POSITION"]
        elif name == "slewStart":
            await asyncio.sleep(2)
            motor["Moving"] = True
            motor["slew"] = params

    async def set_guider_status(
        self,
        telescope: str,
        status: GuiderStatus,
        reply: Callable[..., Any] | None = None,
    ):
        """Changes and reports the status of a guider."""

        self.guider_status[telescope] = status

        body = {"status": f"0x{status.value:x}"}
        if reply:
            await reply(**body)
        else:
            await self.broadcast(f"lvm.{telescope}.guider", body)

    async def guider_frame(
        self, telescope: str, separation: float, reply: Callable[..., Any] | None = None
    ):
        """Outputs the keywords of a guider frame."""

        self._guider_frame[telescope] += 1
        frameno = self._guider_frame[telescope]
        is_guiding = bool(self.guider_status[telescope] & GuiderStatus.GUIDING)
        guiding = self.guiding.get(telescope, {})

        frame = {"seqno": frameno, "n_sources": 20, "focus_position": 35.0, "fwhm": 1.5}
        measured_pointing = {
            "frameno": frameno,
            "ra": guiding.get("ra", 0.0),
            "dec": guiding.get("dec", 0.0),
            "radec_offset": [separation, 0.0],
            "motax_offset": [0.0, separation],
            "separation": separation,
            "pa": 0.0,
            "pa_offset": 0.0,
            "zero_point": self.zero_points[telescope],
            "mode": "guide" if is_guiding else "acquisition",
        }
        correction = {
            "frameno": frameno,
            "motax_applied": [0.1, 0.2],
            "rot_applied": 0.0,
        }

        for body in [
            {"frame": frame},
            {"measured_pointing": measured_pointing},
            {"correction_applied": correction},
        ]:
            if reply:
                await reply(**body)
            else:
                await self.broadcast(f"lvm.{telescope}.guider", body)

    async def _guide(
        self, telescope: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        if self.guider_status[telescope] & GuiderStatus.NON_IDLE:
            return

        self.guiding[telescope] = params
        self.guider_pixels[telescope] = params.get("reference_pixel")

        stop = self._guider_stop[telescope] = asyncio.Event()
        await self.set_guider_status(telescope, GuiderStatus.ACQUIRING, reply)

        separations = [*self.separations[telescope]]
        while True:
            exposure_time = params.get("exposure_time", 5.0)
            try:
                await asyncio.wait_for(stop.wait(), exposure_time)
                break
            except TimeoutError:
                pass

            separation = separations.pop(0) if len(separations) > 1 else separations[0]
            await self.guider_frame(telescope, separation, reply)

            tolerance = params.get("guide_tolerance", 3.0)
            guiding = separation < tolerance
            status = GuiderStatus.GUIDING if guiding else GuiderStatus.ACQUIRING
            if status not in self.guider_status[telescope]:
                await self.set_guider_status(telescope, status, reply)

            if params.get("one"):
                break

            if sleep := params.get("sleep"):
                try:
                    await asyncio.wait_for(stop.wait(), sleep)
                    break
                except TimeoutError:
                    pass

        await self.set_guider_status(telescope, GuiderStatus.IDLE, reply)

    async def _guider(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        telescope = actor.split(".")[1]

        if name == "status":
            await self.set_guider_status(
                telescope, self.guider_status[telescope], reply
            )
        elif name == "guide":
            await self._guide(telescope, params, reply)
        elif name == "stop":
            if telescope in self._guider_stop:
                self._guider_stop[telescope].set()
            await self.set_guider_status(telescope, GuiderStatus.IDLE, reply)
        elif name == "focus":
            await asyncio.sleep(60)
            await reply(best_focus=self.best_focus[telescope])
        elif name == "set-pixel":
            self.guider_pixels[telescope] = [params["pixel_x"], params["pixel_z"]]
        elif name == "reset-pixel":
            self.guider_pixels[telescope] = None
        elif name == "corrections":
            self.corrections[telescope] = params["mode"] == "enable"
        elif name == "expose":
            await asyncio.sleep(params.get("exposure_time", 5.0))
        elif name == "focus-info":
            await reply(
                reference_focus={"focus": 35.0, "timestamp": "2026-01-01T02:00:00"},
                current_focus={"focus": 35.2, "timestamp": "2026-01-01T03:00:00"},
            )

    async def _agcam(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        cameras = self.ag_cameras[actor.split(".")[1]]

        if name == "expose":
            await asyncio.sleep(params["exptime"])
        elif name == "status":
            for camera, state in cameras.items():
                await reply(status={"camera": camera, "camera_state": state})

    async def _ieb(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        spec = actor.split(".")[1]
        mechanics = self.mechanics[spec]
        relays = self.relays[spec]

        group, action = name.split()

        if name == "transducer status":
            await reply(transducer={"b1_pressure": 1e-6})
        elif name == "wago status":
            await reply(**{f"{spec}_sensors": {"rtd1": 10.0}})
        elif name == "wago getpower":
            await reply(**{f"{spec}_relays": relays})
        elif name == "wago setpower":
            relays[params["device"]] = params["action"] == "ON"
        elif action == "status":
            for device in mechanics:
                if device.startswith(group):
                    key = f"{spec}_{device}"
                    await reply(**{key: {"open": mechanics[device], "invalid": False}})
        elif action in ["open", "close"]:
            device = group
            if group == "hartmann":
                device = f"hartmann_{params['side']}"
            if not relays[device]:
                raise CommandFailed(f"Device {device} is powered off.")
            mechanics[device] = action == "open"

    async def _scp(
        self, actor: str, name: str, params: dict[str, Any], reply: Callable[..., Any]
    ):
        spec = actor.split(".")[1]
        status = self.spec_status[spec]

        if name == "status":
            await reply(status={"controller": spec, "status_names": sorted(status)})

        elif name == "expose":
            if "IDLE" not in status:
                raise CommandFailed("The controller is not idle.")

            self.exposures.append({"spec": spec, **params})

            status -= {"IDLE"}
            status |= {"EXPOSING"}
            await asyncio.sleep(params.get("exposure_time", 0.0))
            if "EXPOSING" not in status:
                raise CommandFailed("The exposure was aborted.")

            status -= {"EXPOSING"}
            status |= {"READOUT_PENDING"}

            next_exposure = self.data_path / "nextExposureNumber"
            next_exposure.write_text(str(params["seqno"] + 1))

        elif name == "read":
            if "READOUT_PENDING" not in status:
                raise CommandFailed("There is nothing to read.")

            status -= {"READOUT_PENDING"}
            status |= {"READING"}
            await asyncio.sleep(self.readout_time)
            if "READING" not in status:
                raise CommandFailed("The readout was aborted.")

            exposure = [exp for exp in self.exposures if exp["spec"] == spec][-1]
            exposure["header"] = json.loads(params["header"])
            if self.write_files:
                self.write_exposure(exposure)

            status -= {"READING"}
            status |= {"IDLE"}

        elif name == "wait-until-idle":
            while "IDLE" not in status:
                await asyncio.sleep(0.5)

        elif name in ["abort", "reset"]:
            status.clear()
            status |= {"IDLE"}

    def write_exposure(self, exposure: dict[str, Any]):
        """Writes the files of an exposure and their checksums."""

        sjd = get_sjd("LCO")
        path = self.data_path / str(sjd)
        path.mkdir(exist_ok=True)

        header = fits.Header()
        for key in config["specs.verification.headers.critical"]:
            header[key] = "OFF"
        for key, value in exposure["header"].items():
            header[key] = tuple(value) if isinstance(value, list) else value

        header["EXPOSURE"] = exposure["seqno"]
        header["IMAGETYP"] = exposure.get("flavour", "object")
        header["EXPTIME"] = exposure.get("exposure_time", 0.0)
        header["SPEC"] = exposure["spec"]
        header["SMJD"] = sjd
        header["INTSTART"] = "2026-01-01T00:00:00.000"

        for channel in "brz":
            ccd = f"{channel}{exposure['spec'][-1]}"
            header["CCD"] = ccd

            file = path / f"sdR-s-{ccd}-{exposure['seqno']:08d}.fits.gz"
            fits.PrimaryHDU(header=header).writeto(file, overwrite=True)
            with open(path / f"{sjd}.md5sum", "a") as fd:
                fd.write(f"{get_md5sum(file)}  {file.name}\n")


class SimulatedAPI:
    """The LVM API and the scheduler.

    Any request that has not been defined fails the test.

    """

    def __init__(self, clock: Clock):
        self.clock = clock

        #: The requests received, as ``<method> <path>``.
        self.requests: list[str] = []
        #: The requests received, with their parameters.
        self.calls: list[tuple[str, dict[str, Any], Any]] = []

        self.routes: dict[str, Any] = {}

        #: Night of the test, with respect to the current (simulated) time.
        self.ephemeris: dict[str, Any] = {}
        self.set_night()

        self.alerts: dict[str, Any] = dict.fromkeys(
            [
                "humidity_alert",
                "dew_point_alert",
                "wind_alert",
                "rain",
                "door_alert",
                "camera_temperature_alert",
                "o2_alert",
                "heater_alert",
                "engineering_override",
            ],
            False,
        )
        self.alerts.update(camera_alerts={}, heater_camera_alerts={}, o2_room_alerts={})

        #: The tiles that the scheduler returns, in order. The last one is repeated.
        self.tiles: list[dict[str, Any]] = [self.tile(1234)]
        self.calibrators = self.get_calibrators()
        self.deployments = [
            *[
                "lvmagcam",
                "lvmecp",
                "lvmguider",
                "lvmieb",
                "lvmnps",
                "lvmscp",
                "lvmtan",
            ],
            *[f"lvmpwi-{tel}" for tel in TELESCOPES],
            "lvmtelemetry",
        ]

        self.set("GET /ephemeris/summary", lambda _: self.ephemeris)
        self.set("GET /alerts/summary", lambda _: self.alerts)
        self.set("GET /alerts/connectivity", {"lco": True, "internet": True})
        self.set("GET /next_tile", lambda _: self.next_tile())
        self.set("GET /cals", lambda _: self.calibrators)
        self.set("PUT /register_observation", {"success": True})
        self.set("PUT /tile_status", {"success": True})
        self.set("GET /kubernetes/deployments/list", lambda _: self.deployments)

        #: Actors, and whether they ping.
        self.actors: dict[str, bool] = {"lvmecp": True, "lvm.overwatcher": True}
        self.set("GET /actors/ping", lambda _: self.actors)

        #: Zero points measured during the last hour, once per minute.
        self.zero_points: dict[str, float | list[float]] = {"sci": -23.0}
        self.set("GET /transparency", lambda _: self.transparency())

    def set(self, request: str, response: Any = None, status: int = 200):
        """Defines the response to a request.

        ``response`` may be the content, an exception to raise, or a function that
        receives the request and returns the content.

        """

        self.routes[request] = (response, status)

    def fail(self, request: str, status: int = 500):
        """Makes a request fail."""

        self.set(request, {"detail": "It failed."}, status)

    def tasks(self, request: str, result: Any = True):
        """Defines a request that starts a task, which finishes immediately."""

        task_id = request.split("/")[-1]
        self.set(request, task_id)
        self.set(f"GET /tasks/{task_id}/ready", True)
        self.set(f"GET /tasks/{task_id}/result", result)

    def params(self, request: str) -> list[dict[str, Any]]:
        """Returns the query parameters with which a request was made."""

        return [params for name, params, _ in self.calls if name == request]

    def payloads(self, request: str) -> list[Any]:
        """Returns the JSON body with which a request was made."""

        return [payload for name, _, payload in self.calls if name == request]

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Replaces ``httpx.HTTPTransport.handle_request()``."""

        name = f"{request.method} {request.url.path}"
        content = request.read()

        self.requests.append(name)
        self.calls.append(
            (
                name,
                dict(request.url.params),
                json.loads(content) if content else None,
            )
        )

        if name not in self.routes:
            restart = "GET /kubernetes/deployments/"
            if not name.startswith(restart) or not name.endswith("/restart"):
                raise AssertionError(f"Request {name!r} is not defined.")
            return httpx.Response(200, json=True)

        response, status = self.routes[name]
        if callable(response):
            response = response(request)
        if isinstance(response, Exception):
            raise response

        return httpx.Response(status, content=json.dumps(response).encode())

    def set_night(self, hours_since_twilight: float = 2, length: float = 8):
        """Sets the ephemeris so that the evening twilight was some hours ago."""

        twilight_end = self.clock.time() / 86400 + 2440587.5 - hours_since_twilight / 24
        twilight_start = twilight_end + length / 24

        self.ephemeris = {
            "SJD": get_sjd("LCO"),
            "request_jd": twilight_end + hours_since_twilight / 24,
            "date": "2026-01-15",
            "sunset": twilight_end - 1.2 / 24,
            "twilight_end": twilight_end,
            "twilight_start": twilight_start,
            "sunrise": twilight_start + 1.2 / 24,
            "is_night": 0 <= hours_since_twilight < length,
            "is_twilight": False,
            "time_to_sunset": -(hours_since_twilight + 1.2),
            "time_to_sunrise": length - hours_since_twilight + 1.2,
            "moon_illumination": 0.1,
            "from_file": True,
        }

    def transparency(self):
        """Returns the zero points."""

        now = self.clock.time()
        data = []
        for telescope, zero_points in self.zero_points.items():
            if not isinstance(zero_points, list):
                zero_points = [zero_points] * 60
            for ii, zero_point in enumerate(reversed(zero_points)):
                timestamp = now - 60 * ii - 1
                date = datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
                date_str = date.strftime("%Y-%m-%dT%H:%M:%S.%f")
                data.append([date_str, timestamp, telescope, zero_point])

        return {"start_time": now - 3600, "end_time": now, "data": data}

    @staticmethod
    def tile(tile_id: int, dither_positions: list[int] | None = None, **kwargs):
        """Returns the information of a tile, as the scheduler does."""

        return {
            "tile_id": tile_id,
            "tile_pos": [100.0, -30.0, 10.0],
            "dither_pos": dither_positions or [0],
            **kwargs,
        }

    def next_tile(self):
        """Returns the next tile."""

        return self.tiles.pop(0) if len(self.tiles) > 1 else self.tiles[0]

    @staticmethod
    def get_calibrators(n_standards: int = 12):
        """Returns the calibrators, as the scheduler does."""

        return {
            "sky_pks": [11, 12],
            "sky_names": ["sky-east", "sky-west"],
            "sky_pos": [[101.0, -20.0], [102.0, -40.0]],
            "standard_pks": [100 + ii for ii in range(n_standards)],
            "standard_ids": [5000 + ii for ii in range(n_standards)],
            "standard_pos": [[100.0 + ii, -30.0 - ii] for ii in range(n_standards)],
        }
