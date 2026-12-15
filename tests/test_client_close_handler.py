"""
``client_close_handler_callable`` must run to completion after a client disconnect.

The handler used to be awaited unprotected inside ``_listen_for_disconnect``, a task of
the response's task group. That group is a race: the first task that returns or raises
cancels the others, so any sibling could cut the handler short. ``_ping`` and the
shutdown grace loop did it by returning once they saw ``active == False``; a generator
that ended, a send that failed or a producer that raised did it too.

On a disconnect the response now cancels the stream at once and starts the handler as a
task of its own, outside that race and in a shielded scope. No sibling, shutdown signal
or outside cancellation can cut it short; only ``close_handler_timeout`` bounds it.

The handler and the teardown of the stream run side by side, and neither waits for the
other. The handler does not wait for the teardown: a sync iterator blocked in its
worker thread cannot be cancelled, and the handler may be what wakes it. The teardown
does not wait for the handler: closing the body iterator may be what releases a
producer the handler waits for.
"""

import inspect
import queue
import threading
import time

import anyio
import pytest
from starlette.types import Message

from sse_starlette.sse import AppStatus, EventSourceResponse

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


async def _idle_events():
    await anyio.sleep_forever()
    yield {"data": "never"}  # pragma: no cover


def _slow_handler(duration, outcome):
    async def handler(_message):
        outcome["started"] = True
        try:
            await anyio.sleep(duration)
        except anyio.get_cancelled_exc_class():
            outcome["cancelled"] = True
            raise
        outcome["finished"] = True

    return handler


@pytest.mark.anyio
async def test_closeHandler_whenSlowerThanPingInterval_thenRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0.1,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenSlowerThanGraceLoopPoll_thenRunsToCompletion():
    AppStatus.should_exit = True  # shutdown already under way: grace period running
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0,
        shutdown_event=anyio.Event(),
        shutdown_grace_period=10,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # Far below the grace period: the disconnect still cuts the grace period short.
    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenStuck_thenCloseHandlerTimeoutEndsIt(caplog):
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0,
        close_handler_timeout=0.2,
        client_close_handler_callable=_slow_handler(60, outcome),
    )

    # The response ends by itself: a handler that never returns must not hold it,
    # and with it the server's shutdown, forever.
    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": False, "cancelled": True}
    assert "client_close_handler_callable cancelled after 0.2 seconds" in caplog.text


@pytest.mark.anyio
async def test_closeHandler_whenCleanupTimeoutIsZero_thenStillRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0,
        # Released since 3.7.0 as "do not wait for a slow aclose()". It is the budget
        # of the iterator close only and must not reach the handler.
        cleanup_timeout=0,
        client_close_handler_callable=_slow_handler(0.2, outcome),
    )

    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenCloseHandlerTimeoutIsNone_thenRunsWithoutDeadline():
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0,
        close_handler_timeout=None,
        client_close_handler_callable=_slow_handler(0.3, outcome),
    )

    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


def test_closeHandlerTimeout_whenOmitted_thenDefaultsToFiveSeconds():
    default = inspect.signature(EventSourceResponse).parameters["close_handler_timeout"]

    assert default.default == EventSourceResponse.DEFAULT_CLOSE_HANDLER_TIMEOUT
    assert EventSourceResponse.DEFAULT_CLOSE_HANDLER_TIMEOUT == 5.0


def test_closeHandlerTimeout_whenNegative_thenRaisesValueError():
    with pytest.raises(ValueError, match=r"close_handler_timeout must be >= 0"):
        EventSourceResponse(_idle_events(), close_handler_timeout=-1)


@pytest.mark.anyio
async def test_closeHandler_whenItWaitsForProducerBlockedInSend_thenIteratorCloseReleasesIt():
    send_stream, receive_stream = anyio.create_memory_object_stream[dict](
        max_buffer_size=0
    )
    stop = anyio.Event()
    producer_done = anyio.Event()
    handler_finished = False

    async def producer():
        try:
            while not stop.is_set():
                # Rendezvous channel: returns only once the response takes the item.
                await send_stream.send({"data": "tick"})
        except anyio.BrokenResourceError:
            pass  # the response closed its end of the channel: the client is gone
        finally:
            producer_done.set()

    async def handler(_message):
        nonlocal handler_finished
        stop.set()
        await producer_done.wait()
        handler_finished = True

    async def slow_client(_message):
        # Slower than the producer, so the producer is always blocked in send().
        await anyio.sleep(0.02)

    response = EventSourceResponse(
        receive_stream,
        ping=0,
        # A regression fails after 1s instead of holding the test run for the default.
        close_handler_timeout=1,
        client_close_handler_callable=handler,
    )

    # The cancelled stream no longer takes items, so only closing the body iterator
    # releases the producer's send(). That close must not wait for the handler,
    # which in turn waits for the producer.
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(producer)
        with anyio.fail_after(3):
            await response(SCOPE, _disconnect_after(0.1), slow_client)
        task_group.cancel_scope.cancel()

    assert handler_finished


@pytest.mark.anyio
async def test_closeHandler_whenCancelledFromOutside_thenStillRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    response = EventSourceResponse(
        _idle_events(),
        ping=0,
        client_close_handler_callable=_slow_handler(0.4, outcome),
    )

    # Stands in for the ASGI server cancelling the request task while the handler
    # runs, as uvicorn does once timeout_graceful_shutdown has passed.
    with anyio.fail_after(2):
        with anyio.move_on_after(0.2) as server_timeout:
            await response(SCOPE, _disconnect_after(0.05), _discard)

    assert server_timeout.cancelled_caught
    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenSyncProducerIsBlocked_thenStartsAtOnceAndCanWakeIt():
    events_queue: queue.Queue = queue.Queue()
    woken_by = []

    def sync_events():
        while True:
            # Blocks its worker thread. Nothing can cancel that wait, so the stream
            # cannot be torn down until somebody puts an item.
            item = events_queue.get()
            if item is None:
                return
            yield {"data": item}

    async def handler(_message):
        woken_by.append("handler")
        events_queue.put(None)

    def rescue():
        # Keeps a regression from hanging the test run: the handler waited for the
        # stream to be torn down, and the stream waited for the handler.
        woken_by.append("rescue")
        events_queue.put(None)

    rescue_timer = threading.Timer(1.0, rescue)
    rescue_timer.start()
    response = EventSourceResponse(
        sync_events(), ping=0, client_close_handler_callable=handler
    )

    try:
        await response(SCOPE, _disconnect_after(0.05), _discard)
    finally:
        rescue_timer.cancel()

    assert woken_by == ["handler"]


@pytest.mark.anyio
async def test_closeHandler_whenGeneratorWouldEndDuringIt_thenRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    generator = {"cancelled": False, "pulled_after_disconnect": False}

    async def events():
        try:
            await anyio.sleep(0.1)  # the disconnect arrives at 0.05s
            generator["pulled_after_disconnect"] = True
            yield {"data": "late"}
            # a finite generator would end here, while the handler still runs
        except anyio.get_cancelled_exc_class():
            generator["cancelled"] = True
            raise

    response = EventSourceResponse(
        events(),
        ping=0,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    with anyio.fail_after(2):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}
    assert generator == {"cancelled": True, "pulled_after_disconnect": False}


@pytest.mark.anyio
async def test_closeHandler_whenSendAfterDisconnectWouldRaiseOSError_thenRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    client_gone = False
    receive_disconnect = _disconnect_after(0.05)

    async def receive() -> Message:
        nonlocal client_gone
        message = await receive_disconnect()
        client_gone = True
        return message

    async def send(message):
        # ASGI 2.4 servers raise OSError on a send after the client has gone.
        if client_gone:
            raise OSError("peer gone")

    async def events():
        await anyio.sleep(0.1)
        yield {"data": "late"}
        await anyio.sleep_forever()

    response = EventSourceResponse(
        events(),
        ping=0,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # No OSError may escape: the client is gone, nothing is sent to it.
    with anyio.fail_after(2):
        await response(SCOPE, receive, send)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenSyncIteratorYieldsAfterDisconnect_thenNothingIsSent():
    outcome = {"started": False, "finished": False, "cancelled": False}
    client_gone = False
    receive_disconnect = _disconnect_after(0.05)

    async def receive() -> Message:
        nonlocal client_gone
        message = await receive_disconnect()
        client_gone = True
        return message

    async def send(message):
        # ASGI 2.4 servers raise OSError on a send after the client has gone.
        if client_gone:
            raise OSError("peer gone")

    def sync_events():
        # Runs in a worker thread whose wait is shielded: the item still comes back
        # from anext() after the disconnect at 0.05s has cancelled the stream.
        time.sleep(0.15)
        yield {"data": "late"}

    response = EventSourceResponse(
        sync_events(),
        ping=0,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # No OSError may escape: a cancelled stream does not start another send.
    with anyio.fail_after(3):
        await response(SCOPE, receive, send)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenPingSendIsBlockedAtDisconnect_thenRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}

    async def send(message):
        # Backpressure: the peer stopped reading, so the ping send never returns.
        if b"ping" in message.get("body", b""):
            await anyio.sleep_forever()

    response = EventSourceResponse(
        _idle_events(),
        ping=0.05,  # the ping send blocks from 0.05s on
        send_timeout=0.2,  # and would time out at 0.25s, while the handler runs
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # No SendTimeoutError either: the disconnect at 0.1s cancels the blocked send.
    with anyio.fail_after(3):
        await response(SCOPE, _disconnect_after(0.1), send)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenGeneratorCleanupRaises_thenRunsToCompletionAndErrorPropagates():
    outcome = {"started": False, "finished": False, "cancelled": False}

    async def events():
        try:
            await anyio.sleep_forever()
            yield {"data": "never"}  # pragma: no cover
        finally:
            raise RuntimeError("cleanup failed")

    response = EventSourceResponse(
        events(),
        ping=0,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # The client did go away, so the handler still runs; the failure is not hidden.
    with anyio.fail_after(3):
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}


@pytest.mark.anyio
async def test_closeHandler_whenItRaisesAndGeneratorCleanupRaises_thenBothErrorsAreReported():
    async def events():
        try:
            await anyio.sleep_forever()
            yield {"data": "never"}  # pragma: no cover
        finally:
            raise RuntimeError("cleanup failed")

    async def handler(_message):
        raise ValueError("handler failed")

    response = EventSourceResponse(
        events(), ping=0, client_close_handler_callable=handler
    )

    # Neither error hides the other: both leave __call__ in one group.
    with anyio.fail_after(2):
        with pytest.raises(ExceptionGroup) as raised:
            await response(SCOPE, _disconnect_after(0.05), _discard)

    assert sorted(type(error).__name__ for error in raised.value.exceptions) == [
        "RuntimeError",
        "ValueError",
    ]


@pytest.mark.anyio
async def test_closeHandler_whenDataSenderWouldOverflowDuringIt_thenRunsToCompletion():
    outcome = {"started": False, "finished": False, "cancelled": False}
    send_stream, receive_stream = anyio.create_memory_object_stream[dict](
        max_buffer_size=5
    )

    async def producer():
        async with send_stream:
            while True:
                # Raises WouldBlock once nobody drains the buffer any more.
                send_stream.send_nowait({"data": "tick"})
                await anyio.sleep(0.01)

    response = EventSourceResponse(
        receive_stream,
        ping=0,
        data_sender_callable=producer,
        client_close_handler_callable=_slow_handler(0.5, outcome),
    )

    # The producer is cancelled with the stream, as the handler starts.
    with anyio.fail_after(3):
        await response(SCOPE, _disconnect_after(0.05), _discard)

    assert outcome == {"started": True, "finished": True, "cancelled": False}
