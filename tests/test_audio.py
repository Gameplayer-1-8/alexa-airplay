import asyncio
import shutil

import pytest

from echo_bridge.audio import AudioSession, Broadcast


async def test_broadcast_fanout_and_disconnect_do_not_block_producer():
    stream = Broadcast(max_bytes=12, listener_chunks=2)
    stream.publish(b"first")
    listener = stream.iterate()
    assert await anext(listener) == b"first"
    stream.publish(b"second")
    stream.publish(b"third")
    stream.publish(b"fourth")
    # A slow consumer skips the oldest data but stays connected at the live edge;
    # memory stays bounded and the producer never waits.
    assert await anext(listener) == b"third"
    assert await anext(listener) == b"fourth"
    assert stream.overflows == 1 and len(stream.listeners) == 1
    assert stream.size <= 12
    new_listener = stream.iterate()
    assert await anext(new_listener) == b"third"
    await new_listener.aclose()
    stream.close()


async def test_broadcast_close_releases_waiting_client():
    stream = Broadcast()
    listener = stream.iterate()
    task = asyncio.create_task(anext(listener))
    await asyncio.sleep(0)
    stream.close()
    with pytest.raises(StopAsyncIteration):
        await task


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires installed FFmpeg")
async def test_real_encoder_produces_mp3_and_releases_process():
    session = AudioSession("test")
    await session.start()
    process = session.encoder
    try:
        # One second is intentionally short: the live encoder must not wait for
        # FFmpeg's normal multi-second stream probing window.
        for _ in range(10):
            await session.feed(bytes(17640))
        await asyncio.wait_for(session.broadcast.ready.wait(), 5)
        data = b"".join(session.broadcast.window)
        assert data
        assert b"\xff\xfb" in data or b"\xff\xfa" in data
    finally:
        await session.close()
    assert process.returncode is not None
    assert session.broadcast.closed


async def test_feed_after_encoder_stop_does_not_raise():
    from types import SimpleNamespace
    from echo_bridge.audio import AudioSession

    async def broken_drain():
        session.state = "closed"  # close() ran concurrently and stopped the encoder
        raise ConnectionResetError("Connection lost")

    session = AudioSession("room")
    session.state = "playing"
    session.encoder = SimpleNamespace(stdin=SimpleNamespace(write=lambda data: None, drain=broken_drain))
    await session.feed(b"pcm")
    assert session.state == "closed" and not session.error
