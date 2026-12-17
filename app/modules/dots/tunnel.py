"""Built-in Quick HTTPS Tunnel manager using cloudflared (no terminal or account required)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from typing import Any

logger = logging.getLogger("app.modules.dots.tunnel")

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class QuickTunnelManager:
    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._public_url: str | None = None
        self._error: str | None = None
        self._starting = False
        self._url_ready = asyncio.Event()

    def status(self) -> dict[str, Any]:
        running = self._proc is not None and self._proc.returncode is None
        return {
            "available": shutil.which("cloudflared") is not None,
            "running": running,
            "starting": self._starting,
            "publicUrl": self._public_url if running else None,
            "error": self._error,
        }

    async def start(self, local_url: str = "http://127.0.0.1:2455", timeout: float = 25.0) -> str:
        if self._proc is not None and self._proc.returncode is None and self._public_url:
            return self._public_url

        binary = shutil.which("cloudflared")
        if not binary:
            raise RuntimeError("cloudflared no está instalado en el contenedor")

        await self.stop()
        self._error = None
        self._public_url = None
        self._starting = True
        self._url_ready = asyncio.Event()

        try:
            self._proc = await asyncio.create_subprocess_exec(
                binary,
                "tunnel",
                "--no-autoupdate",
                "--url",
                local_url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._reader_task = asyncio.create_task(self._watch_stderr())
            try:
                await asyncio.wait_for(self._url_ready.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                await self.stop()
                self._error = "Tiempo agotado esperando la URL pública de Cloudflare Tunnel"
                raise RuntimeError(self._error) from None

            public_url: str | None = getattr(self, "_public_url", None)
            if not public_url:
                raise RuntimeError(self._error or "No se pudo obtener URL del túnel")
            return public_url
        finally:
            self._starting = False

    async def _watch_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line_bytes = await proc.stderr.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="ignore")
                match = _TRYCLOUDFLARE_RE.search(line)
                if match and not self._public_url:
                    self._public_url = match.group(0)
                    logger.info("Quick tunnel ready: %s", self._public_url)
                    self._url_ready.set()
        except Exception as exc:
            self._error = str(exc)
            self._url_ready.set()

    async def stop(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        if self._proc is not None:
            if self._proc.returncode is None:
                try:
                    self._proc.terminate()
                    await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None
        self._public_url = None
        self._starting = False


_tunnel_manager: QuickTunnelManager | None = None


def get_tunnel_manager() -> QuickTunnelManager:
    global _tunnel_manager
    if _tunnel_manager is None:
        _tunnel_manager = QuickTunnelManager()
    return _tunnel_manager
