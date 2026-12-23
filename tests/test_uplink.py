"""A source camera that goes away takes its virtual camera's port with it."""
import asyncio
import time

import pytest

from bcproxy import discovery, uplink
from bcproxy.__main__ import start_camera
from bcproxy.camera import VirtualCamera
from bcproxy.config import CameraConfig


@pytest.mark.parametrize("url, want", [
    ("rtsp://admin:p@h/x@10.0.0.5:8554/Streaming/Channels/101", ("10.0.0.5", 8554)),
    ("rtsp://10.0.0.5/cam/realmonitor?channel=1&x=a@b:1", ("10.0.0.5", 554)),
    ("rtsp://u:p@[fe80::1]:554/x", ("fe80::1", 554)),
    ("/tmp/test.mp4", None), ("", None)])
def test_rtsp_address(url, want):
    assert uplink.rtsp_address(url) == want


class Source:
    """An RTSP port that can go away, or hang: accept and never answer."""

    def __init__(self):
        self.server, self.port, self.hung, self.asked = None, 0, False, 0

    async def up(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, r, w):
        self.asked += 1
        await r.readline()
        if not self.hung:
            w.write(b"RTSP/1.0 401 Unauthorized\r\n\r\n")
        else:
            await asyncio.sleep(1)
        w.close()

    def down(self):
        self.server.close()


class Cam(VirtualCamera):
    async def start(self):
        pass


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name, value in (("CHECK_EVERY", 0.02), ("OFFLINE_AFTER", 0.2)):
        monkeypatch.setattr(uplink, name, value)
    real = uplink.rtsp_answers
    monkeypatch.setattr(uplink, "rtsp_answers", lambda h, p: real(h, p, 0.1))


async def until(cond, timeout=8):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def free_port():
    s = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = s.sockets[0].getsockname()[1]
    s.close()
    return port


async def refused(port):
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    except (OSError, asyncio.TimeoutError):
        return True
    w.close()
    return False


def scenario(body, up=True):
    async def main():
        src, servers = Source(), []
        await src.up()
        if not up:
            src.down()
        cam = Cam(CameraConfig(name="c", listen_host="127.0.0.1", listen_port=await free_port(),
                               main_rtsp=f"rtsp://u:p@127.0.0.1:{src.port}/101"))
        await start_camera(cam, False, servers)
        try:
            await body(src, cam, cam.cfg.listen_port)
            assert not cam.failed_tasks()
        finally:
            for s in servers:
                s.close()
            await cam.stop()
            src.down()
    asyncio.run(main())


@pytest.mark.parametrize("hang", [False, True])
def test_port_closes_with_the_source_and_comes_back(hang):
    async def body(src, cam, port):
        assert cam.online
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        if hang:
            src.hung = True
        else:
            src.down()
        assert await asyncio.wait_for(reader.read(), 8) == b""      # the client is disconnected
        writer.close()
        assert not cam.online and await refused(port)
        if hang:
            src.hung = False
        else:
            await src.up()
        await until(lambda: cam.online)
        assert not await refused(port)
    scenario(body)


def test_offline_at_our_start_opens_later():
    async def body(src, cam, port):
        assert not cam.online and await refused(port)
        await src.up()
        await until(lambda: cam.online)
        assert not await refused(port)
    scenario(body, up=False)


def test_flowing_video_is_enough():
    async def body(src, cam, port):
        cam.main.last_data = time.monotonic()
        src.down()
        asked = src.asked
        await asyncio.sleep(0.6)            # three times OFFLINE_AFTER
        assert cam.online and src.asked == asked
    scenario(body)


def test_short_dropout_keeps_the_connection(monkeypatch):
    monkeypatch.setattr(uplink, "OFFLINE_AFTER", 60)

    async def body(src, cam, port):
        src.down()
        await asyncio.sleep(0.5)
        assert cam.online and not await refused(port)
    scenario(body)


def test_search_leaves_out_an_offline_camera():
    sent = []
    cams = [VirtualCamera(CameraConfig(name=n, listen_host="127.0.0.1")) for n in "ab"]
    cams[0].online = False
    p = discovery._Protocol(cams, 3000)
    p.connection_made(type("T", (), {"sendto": lambda self, d, a: sent.append(discovery.parse_reply(d)["name"])})())
    p.datagram_received(discovery.REQUEST, ("127.0.0.1", 3000))
    assert sent == ["b"]
