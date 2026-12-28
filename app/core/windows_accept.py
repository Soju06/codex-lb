from __future__ import annotations

import asyncio
import logging
import socket
import sys
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# The connecting client went away; the listening socket is still good.
_ERROR_NETNAME_DELETED = 64

type _Accept = Callable[[Any, socket.socket], asyncio.Future[Any]]


def keep_listening_after_aborted_accept() -> None:
    """Keep the Windows listener open when a client resets before it is accepted.

    The proactor loop of CPython 3.13 closes the listening socket on any accept
    error, so one aborted client stops the server from accepting anyone else
    while connections that are already open keep working. CPython fixed this on
    3.14 and later only (python/cpython#93821); drop this module with 3.13.
    """
    if sys.platform != "win32":
        return
    from asyncio.windows_events import IocpProactor

    if getattr(IocpProactor.accept, "_keeps_listening", False):
        return
    accept = _retry_aborted_accept(IocpProactor.accept)
    setattr(accept, "_keeps_listening", True)
    setattr(IocpProactor, "accept", accept)


def _retry_aborted_accept(original: _Accept) -> _Accept:
    def accept(proactor: Any, listener: socket.socket) -> asyncio.Future[Any]:
        accepted: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        pending: asyncio.Future[Any] | None = None

        def start() -> None:
            nonlocal pending
            pending = original(proactor, listener)
            pending.add_done_callback(finish)

        def finish(attempt: asyncio.Future[Any]) -> None:
            if attempt.cancelled():
                accepted.cancel()
                return
            error = attempt.exception()
            if accepted.done():
                if error is None:
                    attempt.result()[0].close()
                return
            if error is None:
                accepted.set_result(attempt.result())
                return
            if getattr(error, "winerror", None) == _ERROR_NETNAME_DELETED and listener.fileno() != -1:
                logger.warning("Client reset its connection before accept; still listening")
                try:
                    start()
                except OSError as exc:
                    accepted.set_exception(exc)
                return
            accepted.set_exception(error)

        def cancel_pending(future: asyncio.Future[Any]) -> None:
            if future.cancelled() and pending is not None and not pending.done():
                pending.cancel()

        start()
        accepted.add_done_callback(cancel_pending)
        return accepted

    return accept
