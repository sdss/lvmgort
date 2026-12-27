#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-26
# @Filename: services.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""In-memory or temporary replacements for Redis, the database, and the events."""

from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import sqlite3
from types import SimpleNamespace

from typing import Any, ClassVar

import peewee

from gort.enums import Event


class SimulatedRedis:
    """The JSON store in Redis. Also acts as the (sync and async) client."""

    def __init__(self):
        self.data: dict[str, Any] = {}

        #: If :obj:`True`, creating a client fails.
        self.down: bool = False
        self.n_open: int = 0

    def client(self, *_, **__):
        """Replaces ``redis.from_url()``."""

        if self.down:
            raise ConnectionError("Redis is down.")

        self.n_open += 1
        return self

    def close(self):
        self.n_open -= 1

    async def aclose(self):
        self.n_open -= 1

    def json(self):
        return self

    def exists(self, key: str):
        return int(key in self.data)

    def get(self, key: str, path: str | None = None):
        if key not in self.data:
            return None

        value = self.data[key]
        for part in self._parts(path or "."):
            value = value[part]

        # Redis returns a new object every time.
        return copy.deepcopy(value)

    def set(self, key: str, path: str, value: Any):
        value = json.loads(json.dumps(value))

        parts = self._parts(path)
        if len(parts) == 0:
            self.data[key] = value
            return

        parent = self.data[key]
        for part in parts[:-1]:
            parent = parent[part]
        parent[parts[-1]] = value

    def objkeys(self, key: str, path: str):
        assert path == "$"
        return [list(self.data[key])] if key in self.data else None

    @staticmethod
    def _parts(path: str) -> list[str]:
        return [part for part in path.removeprefix("$").split(".") if part]


class SimulatedDatabase:
    """The tables used by ``gort``, as SQLite files."""

    TABLES: ClassVar[dict[str, str]] = {
        "gortdb.overhead": "observer_id, tile_id, dither_position, stage, "
        "start_time, end_time, duration",
        "gortdb.exposure": "exposure_no, image_type, exposure_time, spec, ccd, mjd, "
        "start_time, tile_id, header, reobserved, ancillary",
        "gortdb.event": "date, event, payload",
        "lvmopsdb.dither": "pk, tile_id, position",
        "lvmopsdb.completion_status": "pk, dither_pk, done",
        "lvmopsdb.sky": "pk, ra, dec, name",
        "lvmopsdb.standard": "pk, ra, dec, source_id",
        "catalogdb.gaia_dr3_source": "source_id, ra, dec, phot_g_mean_mag",
    }

    def __init__(self, path: pathlib.Path):
        self.path = path

        #: If :obj:`True`, connecting to the database fails.
        self.down: bool = False

        self.schemas = {name.split(".")[0] for name in self.TABLES}
        self._created: bool = False

    def create(self):
        """Creates the tables, the first time that they are needed."""

        if self._created:
            return

        self._created = True
        with sqlite3.connect(self.path / "main.db") as conn:
            self._attach(conn.execute)
            for name, columns in self.TABLES.items():
                conn.execute(f"CREATE TABLE {name} ({columns})")
        conn.close()

    def _attach(self, execute):
        for schema in self.schemas:
            execute(f"ATTACH DATABASE '{self.path / schema}.db' AS {schema}")

    def connect(self, **_):
        """Replaces ``peewee.PostgresqlDatabase``."""

        if self.down:
            raise peewee.OperationalError("The database is down.")

        self.create()

        database = peewee.SqliteDatabase(str(self.path / "main.db"))
        for schema in self.schemas:
            database.attach(str(self.path / f"{schema}.db"), schema)

        return database

    def execute(self, sql: str, *values):
        """Runs a query and returns the rows as dictionaries."""

        self.create()

        conn = sqlite3.connect(self.path / "main.db")
        conn.row_factory = sqlite3.Row
        try:
            self._attach(conn.execute)
            rows = [dict(row) for row in conn.execute(sql, values).fetchall()]
            conn.commit()
        finally:
            conn.close()

        return rows

    def rows(self, table: str) -> list[dict[str, Any]]:
        """Returns the contents of a table."""

        return self.execute(f"SELECT * FROM {table} ORDER BY rowid")

    def insert(self, table: str, *rows: tuple):
        """Adds rows to a table."""

        for row in rows:
            marks = ", ".join("?" * len(row))
            self.execute(f"INSERT INTO {table} VALUES ({marks})", *row)


class SimulatedEvents:
    """The exchange to which the events are published."""

    def __init__(self):
        #: Events emitted by ``gort``.
        self.sent: list[tuple[Event, dict[str, Any]]] = []
        self.queues: list[asyncio.Queue] = []

    async def send(self, event: Event, payload: dict[str, Any] | None = None):
        """Replaces ``lvmopstools.pubsub.send_event()``."""

        payload = json.loads(json.dumps(payload or {}))
        self.sent.append((event, payload))
        self.publish(event, payload)

    def publish(self, event: Any, payload: Any = None, message_type: str = "event"):
        """Sends a message to the subscribers."""

        for queue in self.queues:
            queue.put_nowait(
                SimpleNamespace(
                    message_type=message_type,
                    event=event,
                    payload=payload or {},
                )
            )

    def subscriber(self):
        """Replaces ``lvmopstools.pubsub.Subscriber``."""

        return self

    async def iterator(self, decode: bool = True):
        queue: asyncio.Queue = asyncio.Queue()
        self.queues.append(queue)

        while True:
            yield await queue.get()

    @property
    def names(self) -> list[str]:
        """Returns the names of the events that have been sent."""

        return [event.name for event, _ in self.sent]

    def payloads(self, event: Event) -> list[dict[str, Any]]:
        """Returns the payloads of the events of a given type."""

        return [payload for name, payload in self.sent if name == event]
