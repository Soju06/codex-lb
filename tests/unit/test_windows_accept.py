from __future__ import annotations

import asyncio
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
import uvicorn

from app.core import shutdown as shutdown_state
from app.core.server import GracefulDrainServer
from app.core.windows_accept import _retry_aborted_accept

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_shutdown_state() -> None:
    shutdown_state.reset()


class _WindowsError(OSError):
    def __init__(self, winerror: int) -> None:
        super().__init__(22, "accept failed")
        self.winerror = winerror


class _Attempts:
    """Stands in for IocpProactor.accept: every call hands out one pending future."""

    def __init__(self) -> None:
        self.futures: list[asyncio.Future[Any]] = []
        self.accept: Callable[[Any, socket.socket], asyncio.Future[Any]] = _retry_aborted_accept(self._original)

    def _original(self, _proactor: Any, _listener: socket.socket) -> asyncio.Future[Any]:
        self.futures.append(asyncio.get_running_loop().create_future())
        return self.futures[-1]


async def test_aborted_client_starts_the_next_accept() -> None:
    attempts = _Attempts()
    with socket.socket() as listener:
        accepted = attempts.accept(None, listener)
        attempts.futures[0].set_exception(_WindowsError(64))
        await asyncio.sleep(0)
        assert not accepted.done()

        attempts.futures[1].set_result(("connection", "address"))
        assert await accepted == ("connection", "address")


async def test_other_accept_errors_reach_asyncio() -> None:
    attempts = _Attempts()
    with socket.socket() as listener:
        accepted = attempts.accept(None, listener)
        attempts.futures[0].set_exception(_WindowsError(10024))
        with pytest.raises(_WindowsError):
            await accepted
    assert len(attempts.futures) == 1


async def test_closed_listener_is_not_accepted_on_again() -> None:
    attempts = _Attempts()
    listener = socket.socket()
    accepted = attempts.accept(None, listener)
    listener.close()
    attempts.futures[0].set_exception(_WindowsError(64))
    with pytest.raises(_WindowsError):
        await accepted
    assert len(attempts.futures) == 1


async def test_cancel_reaches_the_pending_accept() -> None:
    attempts = _Attempts()
    with socket.socket() as listener:
        accepted = attempts.accept(None, listener)
        attempts.futures[0].set_exception(_WindowsError(64))
        await asyncio.sleep(0)
        accepted.cancel()
        await asyncio.sleep(0)
        assert attempts.futures[1].cancelled()


@pytest.mark.skipif(sys.platform != "win32", reason="the proactor listener exists only on Windows")
def test_server_accepts_new_clients_after_aborted_ones() -> None:
    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body"})

    def abort(port: int) -> None:
        for _ in range(5):
            with socket.socket() as client:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
                client.connect(("127.0.0.1", port))

    async def request(port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n")
        try:
            return await reader.readline()
        finally:
            writer.close()

    async def scenario() -> None:
        config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="critical")
        server = GracefulDrainServer(config, drain_timeout_seconds=1)
        serving = asyncio.create_task(server.serve())
        try:
            while not server.started:
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            aborting = threading.Thread(target=abort, args=(port,))
            aborting.start()
            time.sleep(0.2)  # hold the loop so the resets arrive before the accept completes
            aborting.join()
            await asyncio.sleep(0.1)
            assert await asyncio.wait_for(request(port), 5) == b"HTTP/1.1 204 No Content\r\n"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)

    with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
        runner.run(scenario())
