"""The virtual camera's port follows the source camera: gone while that is unreachable.

A Reolink NVR takes a camera it can log in to as online. With the source camera gone it closed the
connection after 40 to 60 s without frames, logged straight in again and got no frames again, for as
long as the outage lasted (MountainView, 2026-12-19), and its screen kept repeating the last pictures
instead of showing the camera as disconnected. A real camera without power refuses the login, so here
the connections are closed and the port with them until the source camera answers again.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

log = logging.getLogger("uplink")

CHECK_EVERY = 3.0       # seconds between checks
PROBE_TIMEOUT = 4.0
VIDEO_FRESH = 5.0       # video that arrived within this many seconds: online, no need to ask
OFFLINE_AFTER = 15.0    # seconds without a sign of life, and at least OFFLINE_CHECKS failed checks:
OFFLINE_CHECKS = 3      # a short network dropout must not cost the NVR its connection
LOAD_WAIT = 35.0        # after an outage at our start: time for the camera's abilities to be read


def rtsp_address(url: str) -> tuple[str, int] | None:
    """Host and port of an RTSP URL, None for anything else (a local file in tests)."""
    m = re.match(r"rtsps?://(?:[^?]*@)?(\[[^\]]+\]|[^/:?]+)(?::(\d+))?", url or "", re.I)
    return (m[1].strip("[]"), int(m[2] or 554)) if m else None


async def rtsp_answers(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """OPTIONS needs no login (Hikvision answers 200, Dahua 401), so it opens no session and cannot
    lock an account. An answer is asked for, not just a connection: a hung camera still accepts those."""
    async def ask() -> bool:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            name = f"[{host}]" if ":" in host else host
            writer.write(f"OPTIONS rtsp://{name}:{port}/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            return (await reader.readexactly(5)) == b"RTSP/"
        finally:
            writer.close()
    try:
        return await asyncio.wait_for(ask(), timeout)
    except (OSError, EOFError, asyncio.TimeoutError):
        return False


class CameraPort:
    """Listens for one virtual camera, only while its source camera is there."""

    def __init__(self, cam, on_conn) -> None:
        self.cam, self.on_conn = cam, on_conn
        self.source = rtsp_address(cam.cfg.main_rtsp or cam.cfg.sub_rtsp)
        self.server: asyncio.base_events.Server | None = None
        self.writers: set[asyncio.StreamWriter] = set()
        self._closed = False

    async def alive(self) -> bool:
        if self.source is None:
            return True
        now = time.monotonic()
        if any(s and now - s.last_data < VIDEO_FRESH for s in (self.cam.main, self.cam.sub)):
            return True
        return await rtsp_answers(*self.source)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.server is None:         # accepted just before the port closed
            writer.close()
            return
        self.writers.add(writer)
        try:
            await self.on_conn(reader, writer)
        finally:
            self.writers.discard(writer)

    async def open(self) -> None:
        server = await asyncio.start_server(self._serve, self.cam.cfg.listen_host, self.cam.cfg.listen_port)
        if self._closed:
            server.close()
            return
        self.server = server
        self.cam.online = True

    def shut(self) -> None:
        self.cam.online = False
        if self.server:
            self.server.close()
            self.server = None
        for w in list(self.writers):    # their sessions end, and with them the ffmpeg processes
            w.close()

    def close(self) -> None:
        self._closed = True
        self.shut()

    async def watch(self) -> None:
        name = self.cam.cfg.name
        last_ok, failed, warned = time.monotonic(), 0, False
        while not self._closed:
            await asyncio.sleep(CHECK_EVERY)
            if not await self.alive():
                failed += 1
                gone = time.monotonic() - last_ok
                if self.server and failed >= OFFLINE_CHECKS and gone >= OFFLINE_AFTER:
                    log.warning("%s: source camera offline (no answer for %.0f s), closing %d connection(s) and "
                                "the port", name, gone, len(self.writers))
                    self.shut()
                continue
            last_ok, failed = time.monotonic(), 0
            if self.server or self._closed:
                continue
            await self.cam.wait_loaded(LOAD_WAIT)
            try:
                await self.open()
            except OSError as e:        # tried again on the next round
                if not warned:
                    log.error("%s: cannot listen on %s:%d: %s", name, self.cam.cfg.listen_host,
                              self.cam.cfg.listen_port, e)
                warned = True
                continue
            warned = False
            log.warning("%s: source camera online, port open", name)
