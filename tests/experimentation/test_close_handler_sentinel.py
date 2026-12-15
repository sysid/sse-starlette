"""
Example: a close handler that stops the generator with a sentinel.

Not a regression test and not run in CI (``make test-experimentation``). It documents a
handler pattern that worked up to 3.8.0 and stalls since, and what to write instead.

Use case
--------
The generator reads its events from a channel. ``client_close_handler_callable`` wants
to stop it once the client is gone, so it sends a sentinel through the same channel::

    async def events():
        async for item in receive_stream:
            if item is None:          # sentinel: stop
                return
            yield item

    async def on_close(message):
        await send_stream.send(None)  # tell the generator to stop
        await release_resources()

Up to 3.8.0 the stream kept running while the handler ran, so the generator took the
sentinel and ended.

Risk
----
A disconnect now cancels the stream before the handler starts: the generator is
finalised and nobody reads the channel any more. Closing the body iterator does not
help either. It closes the generator, not the channel the generator read from.

When ``send()`` has to wait for a receiver, it now waits for nothing. That is the case
for a rendezvous channel (``max_buffer_size=0``) and for a bounded channel that is full.
The handler then hangs in ``send()`` until ``close_handler_timeout`` (default 5s)
cancels it. A warning is logged, everything after the ``send()`` is skipped, so
``release_resources()`` never runs, and the response and its connection stay open for
that long.

A channel with a free buffer slot or an unbounded queue is not affected: ``send()``
returns at once, and the sentinel is simply never read.

Mitigation
----------
1. Drop the sentinel. The library stops the generator itself on a disconnect: the
   generator sees ``CancelledError`` at its ``await``, and its ``finally`` runs. The
   handler only does its own cleanup. This is the recommended form.
2. If the handler has to put something into a channel, use ``send_nowait()`` and accept
   ``WouldBlock``. A close handler must not wait for the stream it was called to
   clean up after.
3. Lower ``close_handler_timeout`` to bound the damage of a handler that can block.

See "The Close Handler" in ``ARCHITECTURE.md``.
"""

import logging
import time

import anyio
import pytest
from starlette.types import Message

from sse_starlette.sse import EventSourceResponse

SCOPE = {"type": "http", "method": "GET", "headers": []}


async def _discard(_message):
    pass


def _disconnect_after(delay):
    calls = 0

    async def receive() -> Message:
        nonlocal calls
        calls += 1
        if calls > 1:
            await anyio.sleep_forever()
        await anyio.sleep(delay)
        return {"type": "http.disconnect"}

    return receive


@pytest.mark.experimentation
@pytest.mark.anyio
async def test_sentinel_whenSendWaitsForReceiver_thenHandlerStallsUntilCloseHandlerTimeout(
    caplog,
):
    """The risk: the handler waits for a generator that is already gone."""
    send_stream, receive_stream = anyio.create_memory_object_stream(max_buffer_size=0)
    timeline = []

    async def events():
        try:
            async for item in receive_stream:
                if item is None:
                    timeline.append("generator took the sentinel")
                    return
                yield item
        finally:
            timeline.append("generator finalised")

    async def on_close(_message):
        timeline.append("handler started")
        await send_stream.send(None)
        timeline.append("handler released its resources")

    response = EventSourceResponse(
        events(),
        ping=0,
        close_handler_timeout=0.3,  # 5s by default
        client_close_handler_callable=on_close,
    )

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="sse_starlette.sse"):
        with anyio.fail_after(3):
            await response(SCOPE, _disconnect_after(0.05), _discard)
    elapsed = time.monotonic() - started

    # The sentinel is never taken and the handler never gets past its send().
    assert timeline == ["handler started", "generator finalised"]
    # The response was held for the whole close_handler_timeout.
    assert elapsed >= 0.3
    assert "client_close_handler_callable cancelled after 0.3 seconds" in caplog.text


@pytest.mark.experimentation
@pytest.mark.anyio
async def test_sentinel_whenDropped_thenLibraryStopsGeneratorAndHandlerFinishes():
    """Mitigation 1, recommended: no sentinel, the library stops the generator."""
    _send_stream, receive_stream = anyio.create_memory_object_stream(max_buffer_size=0)
    timeline = []

    async def events():
        try:
            async for item in receive_stream:
                yield item
        finally:
            # Runs on the disconnect, without any signal from the handler.
            timeline.append("generator finalised")

    async def on_close(_message):
        timeline.append("handler started")
        await anyio.sleep(0.05)  # stands in for await release_resources()
        timeline.append("handler released its resources")

    response = EventSourceResponse(
        events(), ping=0, client_close_handler_callable=on_close
    )

    started = time.monotonic()
    with anyio.fail_after(3):
        await response(SCOPE, _disconnect_after(0.05), _discard)
    elapsed = time.monotonic() - started

    assert timeline == [
        "handler started",
        "generator finalised",
        "handler released its resources",
    ]
    assert elapsed < 0.3


@pytest.mark.experimentation
@pytest.mark.anyio
async def test_sentinel_whenSentWithSendNowait_thenHandlerFinishes():
    """Mitigation 2: the handler never waits for the stream."""
    send_stream, receive_stream = anyio.create_memory_object_stream(max_buffer_size=0)
    timeline = []

    async def events():
        try:
            async for item in receive_stream:
                if item is None:
                    return
                yield item
        finally:
            timeline.append("generator finalised")

    async def on_close(_message):
        timeline.append("handler started")
        try:
            send_stream.send_nowait(None)
        except anyio.WouldBlock:
            # Nobody reads the channel any more: the generator is already stopped.
            timeline.append("sentinel not needed")
        timeline.append("handler released its resources")

    response = EventSourceResponse(
        events(), ping=0, client_close_handler_callable=on_close
    )

    started = time.monotonic()
    with anyio.fail_after(3):
        await response(SCOPE, _disconnect_after(0.05), _discard)
    elapsed = time.monotonic() - started

    assert timeline == [
        "handler started",
        "sentinel not needed",
        "handler released its resources",
        "generator finalised",
    ]
    assert elapsed < 0.3
