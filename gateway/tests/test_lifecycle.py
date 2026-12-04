"""Shutdown, seen from HTTP clients: nothing hangs, everyone is told to go elsewhere."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import aiohttp
from aiohttp import web

from chrome_cell_gateway import server
from chrome_cell_gateway.app import create_app
from chrome_cell_gateway.config import Settings
from chrome_cell_gateway.store import StaticCellStore, StaticEndpoints
from chrome_cell_gateway.web.state import GATEWAY

from .conftest import SETTINGS, eventually
from .fake_cell import FakeCell


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


class KeepAlive:
    """One HTTP/1.1 connection reused for several requests, as pooling clients do."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def open(cls, port: int) -> KeepAlive:
        return cls(*await asyncio.open_connection("127.0.0.1", port))

    async def request(self, method: str, path: str, body: str = "") -> Answer:
        head = f"{method} {path} HTTP/1.1\r\nHost: gw\r\nContent-Length: {len(body)}\r\n"
        self.writer.write(f"{head}Content-Type: application/json\r\n\r\n{body}".encode())
        await self.writer.drain()
        status = await self.reader.readline()
        if not status:
            raise ConnectionResetError("closed without an answer")
        headers = {}
        while (line := await self.reader.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            headers[name.strip().lower()] = value.strip()
        body_bytes = await self.reader.readexactly(int(headers.get("content-length", "0")))
        return Answer(int(status.split()[1]), headers, body_bytes)

    async def closed(self) -> bool:
        return await self.reader.read(1) == b""

    def close(self) -> None:
        self.writer.close()


def _app(cell: FakeCell) -> web.Application:
    def store_factory(_: Settings, http: aiohttp.ClientSession) -> StaticCellStore:
        endpoints = StaticEndpoints(cell.address, cell.address)
        return StaticCellStore({"cell-0": endpoints}, http, probe_interval=0.05, recycle_poll=0.01)

    return create_app(replace(SETTINGS, cells=("cell-0",)), store_factory=store_factory)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass
class Serving:
    app: web.Application
    port: int
    signalled: bool = False

    def terminate(self) -> None:
        """What the kubelet or `docker stop` does."""
        self.signalled = True
        os.kill(os.getpid(), signal.SIGTERM)


@asynccontextmanager
async def serving(cell: FakeCell, *, lame_duck: float) -> AsyncIterator[Serving]:
    """The production serve loop, signals included, on a free port."""
    run = Serving(_app(cell), _free_port())
    task = asyncio.create_task(server.serve(run.app, "127.0.0.1", run.port, lame_duck=lame_duck))
    await eventually(
        lambda: GATEWAY in run.app and all(c.idle for c in run.app[GATEWAY].store.cells())
    )
    try:
        yield run
    finally:
        if not run.signalled:
            run.terminate()
        async with asyncio.timeout(15):
            await task


async def test_requests_after_shutdown_began_are_answered_503_and_closed(
    fake_cell: FakeCell,
) -> None:
    async with serving(fake_cell, lame_duck=0) as run:
        gateway, port = run.app[GATEWAY], run.port
        open_conn = await KeepAlive.open(port)
        assert (await open_conn.request("GET", "/v1/cells")).status == 200
        holder = await KeepAlive.open(port)
        assert (await holder.request("POST", "/v1/sessions", "{}")).status == 201
        waiter = await KeepAlive.open(port)
        waiting = asyncio.create_task(waiter.request("POST", "/v1/sessions", '{"wait": 30}'))
        await asyncio.sleep(0.2)

        async with asyncio.timeout(3):
            await gateway.shut_down()
            # A request on a connection opened before shutdown, while it runs.
            answer = await open_conn.request("GET", "/v1/cells")
            assert answer.status == 503
            assert answer.headers["connection"] == "close"
            assert answer.headers["retry-after"] == "1"
            assert b"shutting_down" in answer.body
            assert await open_conn.closed()
            # The acquire that was waiting for capacity ends the same way, not at its deadline.
            ended = await waiting
            assert ended.status == 503 and ended.headers["connection"] == "close"
        for conn in (open_conn, holder, waiter):
            conn.close()


async def test_idle_keepalive_connections_are_closed_promptly_on_sigterm(
    fake_cell: FakeCell,
) -> None:
    async with serving(fake_cell, lame_duck=0) as run:
        idle = await KeepAlive.open(run.port)
        assert (await idle.request("GET", "/healthz")).status == 200
        run.terminate()
        async with asyncio.timeout(3):
            assert await idle.closed()
        idle.close()


async def test_lame_duck_fails_readiness_first_then_refuses_never_hangs(
    fake_cell: FakeCell,
) -> None:
    async with serving(fake_cell, lame_duck=1.0) as run:
        app, port = run.app, run.port
        conn = await KeepAlive.open(port)
        assert (await conn.request("GET", "/readyz")).status == 200
        run.terminate()
        await asyncio.sleep(0.1)
        # Lame duck: readiness fails so the Service routes elsewhere, the rest still works.
        assert (await conn.request("GET", "/readyz")).status == 503
        assert (await conn.request("GET", "/v1/cells")).status == 200
        fresh = await KeepAlive.open(port)
        assert (await fresh.request("GET", "/v1/cells")).status == 200
        assert not app[GATEWAY].shutting_down
        await asyncio.sleep(1.2)
        # After it: an answer (503, close) or a closed connection, within the second.
        async with asyncio.timeout(1):
            try:
                answer = await conn.request("GET", "/v1/cells")
                assert answer.status == 503
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            try:
                await KeepAlive.open(port)
                raise AssertionError("still accepting connections after the lame duck")
            except ConnectionRefusedError:
                pass
        conn.close()
        fresh.close()
