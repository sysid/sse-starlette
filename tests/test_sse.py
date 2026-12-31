import asyncio
import gc
import logging
import math
import threading
import weakref
from functools import partial

import anyio
import anyio.lowlevel
import pytest
from starlette.background import BackgroundTask
from starlette.testclient import TestClient

from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import AppStatus
from sse_starlette.sse import EventSourceResponse
from sse_starlette.sse import SendTimeoutError
from tests.anyio_compat import collapse_excgroups

_log = logging.getLogger(__name__)


# Test fixtures and helpers
@pytest.fixture
def mock_generator():
    async def numbers(minimum, maximum):
        for i in range(minimum, maximum + 1):
            await asyncio.sleep(0.1)
            yield i

    return numbers


@pytest.fixture
def mock_memory_channels():
    async def setup():
        send_chan, recv_chan = anyio.create_memory_object_stream(math.inf)
        return send_chan, recv_chan

    return setup


class TestEventSourceResponse:
    @pytest.mark.parametrize(
        "input_type,separator,expected_output",
        [
            ("integer", "\r\n", b"data: 1\r\n\r\n"),
            ("dict_simple", "\r\n", b"data: 1\r\n\r\n"),
            ("dict_with_event", "\r\n", b"event: message\r\ndata: 1\r\n\r\n"),
            ("dict_with_event", "\r", b"event: message\rdata: 1\r\r"),
        ],
    )
    async def test_response_send_whenValidInput_thenGeneratesExpectedOutput(
        self,
        mock_generator,
        input_type,
        separator,
        expected_output,
    ):
        # Arrange
        async def app(scope, receive, send):
            async def format_output(value):
                if input_type == "integer":
                    return value
                elif input_type == "dict_simple":
                    return dict(data=value)
                else:
                    return dict(data=value, event="message")

            async def generate():
                generator = mock_generator(1, 5)
                async for value in generator:
                    yield await format_output(value)

            # ping=0: keep serialization assertions independent of heartbeat timing
            response = EventSourceResponse(generate(), sep=separator, ping=0)
            await response(scope, receive, send)

        # Act
        client = TestClient(app)
        response = client.get("/")

        # Assert
        assert expected_output in response.content

    @pytest.mark.parametrize(
        "producer_output,expected_sse_response",
        [
            # Test raw integers being converted to SSE format
            ("raw_integer", b"data: 1\r\n\r\n"),
            # Test dict with just data field
            ("simple_dict", b"data: 1\r\n\r\n"),
            # Test dict with both event and data fields
            ("event_dict", b"event: message\r\ndata: 1\r\n\r\n"),
        ],
    )
    def test_eventSourceResponse_whenUsingMemoryChannel_thenHandlesAsyncQueueCorrectly(
        self, producer_output, expected_sse_response
    ):
        """Tests that EventSourceResponse can properly consume data from an async memory channel.

        This test verifies the producer-consumer pattern where:
        1. Producer (stream_numbers) puts data into a memory channel
        2. Consumer (EventSourceResponse) reads from that channel and formats as SSE

        This differs from direct generator tests by:
        - Using separate producer/consumer components
        - Testing async queue-based communication
        - Verifying SSE works with buffered async data sources
        """

        # Arrange
        async def app(scope, receive, send):
            # Create bounded memory channel for producer-consumer communication
            send_chan, recv_chan = anyio.create_memory_object_stream(
                max_buffer_size=math.inf
            )

            # Producer function that writes to the channel
            async def stream_numbers(producer_channel, start, end):
                async with producer_channel:
                    for i in range(start, end + 1):
                        await anyio.sleep(0.1)  # Simulate async data production

                        # Format data based on test case
                        if producer_output == "raw_integer":
                            data = i
                        elif producer_output == "simple_dict":
                            data = dict(data=i)
                        else:  # event_dict
                            data = dict(data=i, event="message")

                        # Send to channel for consumption
                        await producer_channel.send(data)

            # Create SSE response that consumes from channel
            response = EventSourceResponse(
                recv_chan,  # Consumer reads from receive channel
                data_sender_callable=partial(
                    stream_numbers, send_chan, 1, 5
                ),  # Producer writes to send channel
                ping=0,  # keep assertions independent of heartbeat timing
            )
            await response(scope, receive, send)

        # Act
        client = TestClient(app)
        response = client.get("/")

        # Assert
        assert expected_sse_response in response.content

    @pytest.mark.anyio
    async def test_disconnect_whenClientDisconnects_thenHandlesGracefully(
        self, httpx_client, caplog
    ):
        # Arrange
        caplog.set_level(logging.DEBUG)

        # Act & Assert
        with pytest.raises(TimeoutError):
            with anyio.fail_after(1) as scope:
                try:
                    async with anyio.create_task_group() as tg:
                        # https://www.python-httpx.org/async/#streaming-responses
                        tg.start_soon(httpx_client.get, "/endless")
                finally:
                    assert scope.cancel_called is True
                    assert "chunk: b'data: 4\\r\\n\\r\\n'" in caplog.text
                    assert "Disconnected from client" in caplog.text

    @pytest.mark.anyio
    async def test_send_whenTimeoutOccurs_thenRaisesSendTimeoutError(self):
        # Arrange
        # Send timeout is set to 0.5s, but sending an event takes 1s. The headers go
        # out at once: a generator that never started has no cleanup to run.
        cleanup_executed = False

        async def event_publisher():
            try:
                yield {"event": "test", "data": "data"}
                pytest.fail("Should not reach this point")
            finally:
                nonlocal cleanup_executed
                cleanup_executed = True

        async def mock_send(message):
            if message["type"] == "http.response.body":
                await anyio.sleep(1.0)

        async def mock_receive():
            await anyio.lowlevel.checkpoint()
            return {"type": "message"}

        response = EventSourceResponse(event_publisher(), send_timeout=0.5)

        # Act & Assert
        with pytest.raises(SendTimeoutError):
            with collapse_excgroups():
                await response(
                    {"type": "http", "method": "GET", "headers": []},
                    mock_receive,
                    mock_send,
                )

        assert cleanup_executed, "Cleanup should be executed on timeout"

    @pytest.mark.parametrize(
        "option",
        [
            "ping",
            "send_timeout",
            "shutdown_grace_period",
            "cleanup_timeout",
            "close_handler_timeout",
        ],
    )
    def test_streamTimer_whenNaN_thenFailsBeforeStreaming(self, option):
        with pytest.raises(ValueError, match=option):
            EventSourceResponse(iter(()), **{option: math.nan})

    @pytest.mark.parametrize("send_timeout", [0, -1])
    def test_sendTimeout_whenNotPositive_thenRaisesValueError(self, send_timeout):
        # A deadline that has already passed cancels every send, so the first
        # event would always fail with SendTimeoutError.
        with pytest.raises(ValueError, match=r"send_timeout must be > 0"):
            EventSourceResponse(iter(()), send_timeout=send_timeout)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "interruption", ["disconnect", "shutdown", "cancel", "send_error", "timeout"]
    )
    @pytest.mark.parametrize("cleanup_fails", [False, True])
    async def test_send_whenInterrupted_thenClosesSuspendedGenerator(
        self, interruption, cleanup_fails, monkeypatch, caplog
    ):
        send_started = anyio.Event()
        cleanup = []
        send_error = OSError("connection closed")
        cleanup_error = RuntimeError("generator cleanup failed")

        async def event_publisher():
            try:
                yield {"data": "first event"}
                pytest.fail("The interrupted send must not request another event")
            finally:
                # Resource release may itself require asynchronous I/O.
                await anyio.lowlevel.checkpoint()
                cleanup.append("closed")
                if cleanup_fails:
                    raise cleanup_error

        # Keep a reference so garbage collection cannot hide a missing close.
        publisher = event_publisher()
        response = EventSourceResponse(
            publisher,
            ping=0,
            send_timeout=0.01 if interruption == "timeout" else None,
            background=BackgroundTask(lambda: cleanup.append("background")),
        )
        outer_scope = anyio.CancelScope()

        async def send(message):
            if message["type"] == "http.response.body":
                send_started.set()
                if interruption == "send_error":
                    raise send_error
                await anyio.sleep_forever()

        async def receive():
            await send_started.wait()
            if interruption == "disconnect":
                return {"type": "http.disconnect"}
            if interruption == "cancel":
                outer_scope.cancel()
            await anyio.sleep_forever()

        async def wait_for_exit():
            await send_started.wait()
            if interruption != "shutdown":
                await anyio.sleep_forever()

        monkeypatch.setattr(response, "_listen_for_exit_signal", wait_for_exit)
        scope = {"type": "http", "method": "GET", "headers": []}

        try:
            with anyio.fail_after(1), outer_scope:
                if interruption == "send_error":
                    with pytest.raises(OSError) as exc_info:
                        await response(scope, receive, send)
                    assert exc_info.value is send_error
                elif interruption == "timeout":
                    with pytest.raises(SendTimeoutError):
                        await response(scope, receive, send)
                else:
                    await response(scope, receive, send)

            expected = ["closed"]
            if interruption in ("disconnect", "shutdown"):
                expected.append("background")
            assert cleanup == expected
            if interruption == "cancel":
                assert outer_scope.cancelled_caught

            errors = [
                record
                for record in caplog.records
                if record.name == "sse_starlette.sse"
                and record.levelno == logging.ERROR
            ]
            assert len(errors) == int(cleanup_fails)
            if cleanup_fails:
                assert errors[0].exc_info[1] is cleanup_error
        finally:
            await publisher.aclose()

    @pytest.mark.anyio
    @pytest.mark.parametrize("encoding_error", ["unknown_field", "retry", "string"])
    @pytest.mark.parametrize("cleanup_fails", [False, True])
    async def test_stream_whenEncodingFails_thenClosesSuspendedGenerator(
        self, encoding_error, cleanup_fails, caplog
    ):
        cleanup = []
        sent = []
        string_error = ValueError("cannot stringify event")
        cleanup_error = RuntimeError("generator cleanup failed")

        class BadString:
            def __str__(self):
                raise string_error

        invalid_data, error_type, error_message = {
            "unknown_field": ({"bogus_field": 1}, TypeError, "bogus_field"),
            "retry": ({"retry": "invalid"}, TypeError, "retry argument must be int"),
            "string": (BadString(), ValueError, "cannot stringify event"),
        }[encoding_error]

        async def event_publisher():
            try:
                yield {"data": "first event"}
                yield invalid_data
                pytest.fail("Encoding failure must not request another event")
            finally:
                await anyio.lowlevel.checkpoint()
                cleanup.append("closed")
                if cleanup_fails:
                    raise cleanup_error

        # Keep a reference so garbage collection cannot hide a missing close.
        publisher = event_publisher()
        response = EventSourceResponse(
            publisher,
            ping=0,
            background=BackgroundTask(lambda: cleanup.append("background")),
        )

        async def send(message):
            sent.append(message)

        async def receive():
            await anyio.sleep_forever()

        try:
            with anyio.fail_after(1):
                with pytest.raises(error_type, match=error_message) as exc_info:
                    await response(
                        {"type": "http", "method": "GET", "headers": []}, receive, send
                    )

            if encoding_error == "string":
                assert exc_info.value is string_error
            assert cleanup == ["closed"]
            assert [
                message for message in sent if message["type"] == "http.response.body"
            ] == [
                {
                    "type": "http.response.body",
                    "body": b"data: first event\r\n\r\n",
                    "more_body": True,
                }
            ]
            errors = [
                record
                for record in caplog.records
                if record.name == "sse_starlette.sse"
                and record.levelno == logging.ERROR
            ]
            assert len(errors) == int(cleanup_fails)
            if cleanup_fails:
                assert errors[0].exc_info[1] is cleanup_error
        finally:
            try:
                await publisher.aclose()
            except RuntimeError as exc:
                # Clean up a failing baseline without masking the assertion.
                if exc is not cleanup_error:
                    raise

    @pytest.mark.anyio
    @pytest.mark.parametrize("buffer_size", [0, 10])
    @pytest.mark.parametrize("event_sent_first", [False, True])
    async def test_stream_whenDisconnectedWhileWaitingForChannel_thenClosesReceiveStream(
        self, buffer_size, event_sent_first
    ):
        # Cancellation finalizes an async generator, but only stops receive() on an
        # AnyIO memory stream: the stream stays open, and its producer would block or
        # fill a buffer that nobody reads any more.
        send_channel, receive_channel = anyio.create_memory_object_stream(buffer_size)
        sent = []

        async def producer():
            if event_sent_first:
                await send_channel.send({"data": "first event"})
            await anyio.sleep_forever()

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])

        async def receive():
            # Disconnect while the response waits for the next event, not while it sends.
            while receive_channel.statistics().tasks_waiting_receive == 0 or (
                event_sent_first and not sent
            ):
                await anyio.lowlevel.checkpoint()
            return {"type": "http.disconnect"}

        response = EventSourceResponse(
            receive_channel, ping=0, data_sender_callable=producer
        )

        try:
            with anyio.fail_after(1):
                await response(
                    {"type": "http", "method": "GET", "headers": []}, receive, send
                )

            assert sent == ([b"data: first event\r\n\r\n"] if event_sent_first else [])
            assert receive_channel.statistics().open_receive_streams == 0
            with pytest.raises(anyio.BrokenResourceError):
                send_channel.send_nowait({"data": "after disconnect"})
        finally:
            send_channel.close()
            receive_channel.close()

    @pytest.mark.anyio
    @pytest.mark.parametrize("wrap_iterable", [False, True])
    @pytest.mark.parametrize("cleanup_timeout", [None, 0])
    async def test_stream_whenSyncWriteFails_thenClosesProducer(
        self, wrap_iterable, cleanup_timeout
    ):
        cleanup = []

        def event_publisher():
            try:
                yield {"data": "first"}
            finally:
                cleanup.append("closed")

        class EventFeed:
            publisher = None

            def __iter__(self):
                self.publisher = event_publisher()
                return self.publisher

        feed = EventFeed()
        content = feed if wrap_iterable else iter(feed)
        response = EventSourceResponse(content, ping=0, cleanup_timeout=cleanup_timeout)
        write_error = OSError("application write failed")

        async def send(message):
            if message["type"] == "http.response.body":
                raise write_error

        async def receive():
            await anyio.sleep_forever()

        try:
            with anyio.fail_after(1), pytest.raises(OSError) as exc:
                await response(
                    {"type": "http", "method": "GET", "headers": []}, receive, send
                )

            assert exc.value is write_error
            assert cleanup == ["closed"]
        finally:
            if feed.publisher is not None:
                feed.publisher.close()

    @pytest.mark.anyio
    @pytest.mark.parametrize("headers_fail", [False, True])
    async def test_stream_whenSyncIterableHasClose_thenClosesItEvenBeforeIteration(
        self, headers_fail
    ):
        class Feed:
            def __init__(self):
                self.iterations = 0
                self.close_threads = []

            def __iter__(self):
                self.iterations += 1
                return (item for item in ["first"])

            def close(self):
                self.close_threads.append(threading.get_ident())

        feed = Feed()
        response = EventSourceResponse(feed, ping=0)
        error = OSError("headers not sent")

        async def send(message):
            if headers_fail and message["type"] == "http.response.start":
                raise error

        async def receive():
            await anyio.sleep_forever()

        scope = {"type": "http", "method": "GET", "headers": []}
        with anyio.fail_after(1):
            if headers_fail:
                with pytest.raises(OSError) as exc:
                    await response(scope, receive, send)
                assert exc.value is error
            else:
                await response(scope, receive, send)

        assert feed.iterations == int(not headers_fail)
        assert len(feed.close_threads) == 1
        assert feed.close_threads[0] != threading.get_ident()

    @pytest.mark.anyio
    async def test_stream_whenNoDefaultWorkerTokens_thenClosesSyncIterator(self):
        limiter = anyio.to_thread.current_default_thread_limiter()
        old_total = limiter.total_tokens
        limiter.total_tokens = 1
        borrower = object()
        held = False
        cleanup = []
        error = OSError("body not sent")

        def producer():
            try:
                yield "first"
            finally:
                cleanup.append(threading.get_ident())

        content = producer()
        response = EventSourceResponse(content, ping=0, cleanup_timeout=0.05)

        async def send(message):
            nonlocal held
            if message["type"] == "http.response.body":
                # Iteration used the shared pool. Occupy its only token before cleanup.
                limiter.acquire_on_behalf_of_nowait(borrower)
                held = True
                raise error

        async def receive():
            await anyio.sleep_forever()

        async def release_if_stuck():
            # A shielded implementation that waits on the shared limiter must
            # fail the assertion rather than hang the whole suite.
            nonlocal held
            await anyio.sleep(1)
            if held:
                limiter.release_on_behalf_of(borrower)
                held = False

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(release_if_stuck)
                with pytest.raises(OSError) as exc:
                    await response(
                        {"type": "http", "method": "GET", "headers": []}, receive, send
                    )
                group.cancel_scope.cancel()
            assert exc.value is error
            assert held
            assert len(cleanup) == 1
            assert cleanup[0] != threading.get_ident()
        finally:
            if held:
                limiter.release_on_behalf_of(borrower)
            limiter.total_tokens = old_total
            content.close()

    @pytest.mark.anyio
    @pytest.mark.parametrize("failure", ["send", "encoding"])
    async def test_stream_whenIterableReturnsSeparateIterator_thenClosesThatIterator(
        self, failure
    ):
        cleanup = []

        async def event_publisher():
            try:
                yield {"bogus_field": 1} if failure == "encoding" else {"data": "first"}
                pytest.fail("A failed event must not request another one")
            finally:
                await anyio.lowlevel.checkpoint()
                cleanup.append("closed")

        class EventFeed:
            # No aclose() of its own: only the generator that __aiter__ returns
            # holds resources, so that generator is what must be closed.
            def __init__(self):
                self.publisher = None

            def __aiter__(self):
                self.publisher = event_publisher()
                return self.publisher

        feed = EventFeed()
        response = EventSourceResponse(feed, ping=0)

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("connection closed")

        async def receive():
            await anyio.sleep_forever()

        try:
            with anyio.fail_after(1):
                with pytest.raises(TypeError if failure == "encoding" else OSError):
                    await response(
                        {"type": "http", "method": "GET", "headers": []}, receive, send
                    )

            assert cleanup == ["closed"]
        finally:
            if feed.publisher is not None:
                await feed.publisher.aclose()

    @pytest.mark.anyio
    async def test_stream_whenIteratorLacksAiter_thenStreamsAllEvents(self):
        sent = []

        class Cursor:
            # Only __anext__: `async for` over the iterable accepts it, a second
            # `async for` over the cursor itself would raise TypeError.
            def __init__(self):
                self.events = [{"data": "first"}, {"data": "second"}]

            async def __anext__(self):
                if not self.events:
                    raise StopAsyncIteration
                return self.events.pop(0)

        class EventFeed:
            def __aiter__(self):
                return Cursor()

        response = EventSourceResponse(EventFeed(), ping=0)

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])

        async def receive():
            await anyio.sleep_forever()

        with anyio.fail_after(1):
            await response(
                {"type": "http", "method": "GET", "headers": []}, receive, send
            )

        assert sent == [b"data: first\r\n\r\n", b"data: second\r\n\r\n", b""]

    @pytest.mark.anyio
    async def test_stream_whenIterableDefinesAclose_thenClosesTheIterable(self):
        cleanup = []

        async def event_publisher():
            try:
                yield {"data": "first"}
            finally:
                cleanup.append("generator closed")

        class Subscription:
            # Its aclose() releases more than the generator, so it keeps priority
            # over the iterator that __aiter__ returns.
            def __init__(self):
                self.publisher = event_publisher()

            def __aiter__(self):
                return self.publisher

            async def aclose(self):
                cleanup.append("subscription closed")
                await self.publisher.aclose()

        subscription = Subscription()
        response = EventSourceResponse(subscription, ping=0)

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("connection closed")

        async def receive():
            await anyio.sleep_forever()

        try:
            with anyio.fail_after(1):
                with pytest.raises(OSError):
                    await response(
                        {"type": "http", "method": "GET", "headers": []}, receive, send
                    )

            assert cleanup == ["subscription closed", "generator closed"]
        finally:
            await subscription.publisher.aclose()

    @pytest.mark.anyio
    async def test_stream_whenWaitingForNextEvent_thenReleasesSentEvent(self):
        async def events():
            first = ServerSentEvent("first")
            ref = weakref.ref(first)
            yield first
            del first
            # The stream may wait here indefinitely for the next update.
            gc.collect()
            assert ref() is None
            yield "second"

        sent = []

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])

        response = EventSourceResponse(events(), ping=0)
        await response(
            {"type": "http", "method": "GET", "headers": []}, anyio.sleep_forever, send
        )
        assert sent == [b"data: first\r\n\r\n", b"data: second\r\n\r\n", b""]

    @pytest.mark.anyio
    async def test_stream_whenIterableEndsNormally_thenClosesItOnce(self):
        # A class-based iterable may hold a connection or cursor beyond its last
        # item, so the response releases it on every end of stream, not only on
        # errors.
        closed = []
        sent = []

        class Cursor:
            def __init__(self):
                self.events = [{"data": "first"}, {"data": "second"}]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.events:
                    raise StopAsyncIteration
                return self.events.pop(0)

            async def aclose(self):
                closed.append("cursor closed")

        response = EventSourceResponse(Cursor(), ping=0)

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])

        async def receive():
            await anyio.sleep_forever()

        with anyio.fail_after(1):
            await response(
                {"type": "http", "method": "GET", "headers": []}, receive, send
            )

        assert sent == [b"data: first\r\n\r\n", b"data: second\r\n\r\n", b""]
        assert closed == ["cursor closed"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("interruption", ["client_disconnects", "caller_cancels"])
    async def test_stream_whenInterruptedDuringResponseStart_thenClosesReceiveStream(
        self, interruption
    ):
        # Behind BaseHTTPMiddleware the start message travels through a memory
        # channel and can block, so an interruption may land before the first event
        # is requested. The receive stream must be closed all the same, or an
        # external producer never learns that the response is gone.
        send_channel, receive_channel = anyio.create_memory_object_stream(10)
        start_blocked = anyio.Event()

        async def send(message):
            if message["type"] == "http.response.start":
                start_blocked.set()
                await anyio.sleep_forever()

        async def receive():
            if interruption == "client_disconnects":
                await start_blocked.wait()
                return {"type": "http.disconnect"}
            await anyio.sleep_forever()

        response = EventSourceResponse(receive_channel, ping=0)

        try:
            with anyio.fail_after(1):
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(
                        response,
                        {"type": "http", "method": "GET", "headers": []},
                        receive,
                        send,
                    )
                    if interruption == "caller_cancels":
                        await start_blocked.wait()
                        task_group.cancel_scope.cancel()

            assert receive_channel.statistics().open_receive_streams == 0
            with pytest.raises(anyio.BrokenResourceError):
                send_channel.send_nowait({"data": "after interruption"})
        finally:
            send_channel.close()
            receive_channel.close()

    @pytest.mark.anyio
    @pytest.mark.parametrize("disconnect_while", ["waiting_for_event", "sending_event"])
    async def test_stream_whenProducerSendsAfterCancellation_thenResponseEndsWithoutError(
        self, disconnect_while
    ):
        # The response closes the receive stream only after its task group has
        # finished, so the producer's cancel handler still finds the stream open. A
        # farewell event lands in the buffer and is dropped: it can never reach the
        # client, but it must not surface as BrokenResourceError either.
        send_channel, receive_channel = anyio.create_memory_object_stream(10)
        producer_exits = []
        client_stopped_reading = anyio.Event()

        async def producer():
            try:
                if disconnect_while == "sending_event":
                    await send_channel.send({"data": "first"})
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class() as exc:
                # The shielded await lets the response's own task handle the
                # cancellation first, which is where an early close would happen.
                with anyio.CancelScope(shield=True):
                    await anyio.sleep(0.01)
                send_channel.send_nowait({"event": "bye"})
                producer_exits.append(type(exc))
                raise

        async def send(message):
            if (
                message["type"] == "http.response.body"
                and disconnect_while == "sending_event"
            ):
                client_stopped_reading.set()
                await anyio.sleep_forever()

        async def receive():
            if disconnect_while == "waiting_for_event":
                while receive_channel.statistics().tasks_waiting_receive == 0:
                    await anyio.lowlevel.checkpoint()
            else:
                await client_stopped_reading.wait()
            return {"type": "http.disconnect"}

        response = EventSourceResponse(
            receive_channel, ping=0, data_sender_callable=producer
        )

        try:
            with anyio.fail_after(1):
                await response(
                    {"type": "http", "method": "GET", "headers": []}, receive, send
                )

            assert producer_exits == [anyio.get_cancelled_exc_class()]
            assert receive_channel.statistics().open_receive_streams == 0
        finally:
            send_channel.close()
            receive_channel.close()

    @pytest.mark.anyio
    @pytest.mark.parametrize("buffer_size", [0, 1, 10])
    async def test_send_whenClientDisconnectsWithMemoryChannel_thenProducerIsCancelledCleanly(
        self, buffer_size
    ):
        """Closing the receive stream on an interrupted send must not break the producer.

        Since #215 an interrupted send calls ``aclose()`` on the body iterator. For a
        memory channel that closes the receive stream while the producer may still be
        blocked in ``send_chan.send()``:

            producer --send()--> [channel, buffer N] --> _stream_response --send()--> client
                                                                |              (blocks)
                                                       client disconnects
                                                                v
                                        task group cancelled -> shielded recv_chan.aclose()
                                                                ▼
                         Question: does the producer exit with CancelledError (fine)
                                   or BrokenResourceError (ExceptionGroup → regression)?

        The producer must exit with the cancellation exception. If it saw
        ``BrokenResourceError`` instead, that error would escape the response's task
        group as an ExceptionGroup and break the documented memory-channel pattern.
        """
        producer_exits = []
        send_chan, recv_chan = anyio.create_memory_object_stream(buffer_size)

        async def producer(chan):
            try:
                async with chan:
                    for i in range(100):
                        await chan.send({"data": str(i)})
            except BaseException as exc:
                producer_exits.append(type(exc))
                raise

        response = EventSourceResponse(
            recv_chan, ping=0, data_sender_callable=partial(producer, send_chan)
        )
        send_started = anyio.Event()

        async def send(message):
            # Client stops reading: the first body send never completes.
            if message["type"] == "http.response.body":
                send_started.set()
                await anyio.sleep_forever()

        async def receive():
            # Disconnect only once the producer is blocked on a full channel.
            await send_started.wait()
            while send_chan.statistics().tasks_waiting_send == 0:
                await anyio.lowlevel.checkpoint()
            return {"type": "http.disconnect"}

        with anyio.fail_after(1):
            await response(
                {"type": "http", "method": "GET", "headers": []}, receive, send
            )

        assert producer_exits == [anyio.get_cancelled_exc_class()]
        with pytest.raises(anyio.ClosedResourceError):
            recv_chan.receive_nowait()

    def test_headers_whenCustomHeadersProvided_thenMergesCorrectly(self):
        # Arrange
        custom_headers = {
            "cache-control": "no-cache",
            "x-accel-buffering": "yes",  # Should not override
            "connection": "close",  # Should not override
            "x-custom-header": "custom-value",
        }

        # Act
        response = EventSourceResponse(range(1, 5), headers=custom_headers, ping=0.2)
        headers = dict((h.decode(), v.decode()) for h, v in response.raw_headers)

        # Assert
        assert headers["cache-control"] == "no-cache"
        assert headers["x-accel-buffering"] == "no"  # Should keep default
        assert headers["connection"] == "keep-alive"  # Should keep default
        assert headers["x-custom-header"] == "custom-value"
        assert headers["content-type"] == "text/event-stream; charset=utf-8"

    def test_headers_whenCreated_thenHasCorrectCharset(self, mock_generator):
        # Arrange
        generator = mock_generator(1, 5)

        # Act
        response = EventSourceResponse(generator, ping=0.2)
        content_type_headers = [
            (h.decode(), v.decode())
            for h, v in response.raw_headers
            if h.decode() == "content-type"
        ]

        # Assert
        assert len(content_type_headers) == 1
        header_name, header_value = content_type_headers[0]
        assert header_value == "text/event-stream; charset=utf-8"

    def test_media_type_whenReadFromClass_thenIsEventStream(self):
        """FastAPI documents a response_class with the media type of the class."""
        assert EventSourceResponse.media_type == "text/event-stream"

    @pytest.mark.parametrize(
        "media_type, expected",
        [
            (None, "text/event-stream; charset=utf-8"),
            ("text/x-custom", "text/x-custom; charset=utf-8"),
        ],
    )
    def test_media_type_whenPassedToConstructor_thenOnlyStringOverridesClass(
        self, media_type, expected
    ):
        response = EventSourceResponse([], media_type=media_type)

        assert response.headers.get("content-type") == expected

    @pytest.mark.anyio
    async def test_ping_whenStartSendIsPending_thenHeadersPrecedeHeartbeats(
        self, monkeypatch
    ):
        """Middleware can suspend before forwarding http.response.start."""
        ticks = 0
        headers_sent = anyio.Event()
        release_start = anyio.Event()
        ping_sent = anyio.Event()
        sent = []

        async def events():
            await ping_sent.wait()
            yield "token"

        async def send(message):
            if message["type"] == "http.response.start":
                await release_start.wait()
                headers_sent.set()
            elif message["body"].startswith(b": ping"):
                ping_sent.set()
            sent.append(message)

        async def tick(interval):
            nonlocal ticks
            if interval != 10 or ticks >= 2:
                await anyio.sleep_forever()
            ticks += 1
            # Let one heartbeat tick while the start send is still pending.
            if ticks == 2:
                release_start.set()
                await headers_sent.wait()

        monkeypatch.setattr("sse_starlette.sse.anyio.sleep", tick)
        response = EventSourceResponse(events(), ping=10)
        with anyio.fail_after(5):
            await response({"type": "http", "method": "GET"}, anyio.sleep_forever, send)

        assert sent[0]["type"] == "http.response.start"
        assert sent[1]["body"].startswith(b": ping")
        assert sent[2]["body"] == b"data: token\r\n\r\n"

    @pytest.mark.anyio
    @pytest.mark.parametrize("ending", ["disconnect", "shutdown"])
    async def test_ping_whenStreamEndsDuringStartSend_thenSendsNothing(
        self, monkeypatch, ending
    ):
        """Headers that never go out must not be followed by any body message."""
        ping_interval = 10
        ticks = 0
        factory_calls = 0
        disconnected = anyio.Event()
        sent = []
        real_sleep = anyio.sleep

        async def tick(interval):
            nonlocal ticks
            if interval != ping_interval:
                await real_sleep(interval)
                return
            ticks += 1
            # Two heartbeats have come due while the start send is pending.
            if ticks == 3:
                if ending == "disconnect":
                    disconnected.set()
                else:
                    AppStatus.should_exit = True
                await anyio.sleep_forever()
            await anyio.lowlevel.checkpoint()

        def ping_message():
            nonlocal factory_calls
            factory_calls += 1
            return ServerSentEvent(comment="ping")

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                await anyio.sleep_forever()
            sent.append(message)

        monkeypatch.setattr("sse_starlette.sse.anyio.sleep", tick)
        response = EventSourceResponse(
            iter(()), ping=ping_interval, ping_message_factory=ping_message
        )
        with anyio.fail_after(5):
            await response({"type": "http", "method": "GET"}, receive, send)

        assert ticks == 3
        assert sent == []
        assert factory_calls == 0

    @pytest.mark.anyio
    async def test_startSend_whenPeerStalls_thenRaisesSendTimeoutError(self):
        """No heartbeat goes out before the headers, so none can time out for them."""

        async def stalled_send(_message):
            await anyio.sleep_forever()

        response = EventSourceResponse(iter(()), send_timeout=0.05)

        with anyio.fail_after(5):
            with pytest.raises(SendTimeoutError):
                await response(
                    {"type": "http", "method": "GET"},
                    anyio.sleep_forever,
                    stalled_send,
                )

    @pytest.mark.anyio
    async def test_ping_whenTimerTicks_thenSendsOneMessagePerTick(self, monkeypatch):
        """Test ping cadence with logical ticks instead of elapsed wall time.

        The fake sleep records every requested interval and yields at a
        cooperative checkpoint so cancellation and task scheduling semantics are
        preserved without making the assertion depend on machine load. Two ticks
        verify that ping delivery is periodic rather than a one-shot operation.
        """

        # Arrange
        ping_interval = 0.2
        expected_ping_count = 2
        sleep_intervals = []
        sent_messages = []

        async def counted_sleep(interval):
            sleep_intervals.append(interval)
            assert len(sleep_intervals) <= expected_ping_count
            await anyio.lowlevel.checkpoint()

        response = EventSourceResponse(
            [],
            ping=ping_interval,
            ping_message_factory=lambda: ServerSentEvent(comment="ping"),
        )

        async def send(message):
            sent_messages.append(message)
            if len(sent_messages) == expected_ping_count:
                response.active = False

        monkeypatch.setattr("sse_starlette.sse.anyio.sleep", counted_sleep)

        response._response_started = True  # Drive _ping without _stream_response.

        # Act
        await response._ping(send)

        # Assert
        assert sleep_intervals == [ping_interval] * expected_ping_count
        expected_ping_message = {
            "type": "http.response.body",
            "body": b": ping\r\n\r\n",
            "more_body": True,
        }
        assert sent_messages == [expected_ping_message] * expected_ping_count

    @pytest.mark.anyio
    async def test_ping_whenSendTimesOut_thenRaisesSendTimeoutError(self, monkeypatch):
        """Heartbeats must honor the response's per-send timeout.

        The ping interval is advanced by a logical tick, following
        test_ping_whenTimerTicks_thenSendsOneMessagePerTick, so send_timeout is
        the only real timer in play and the result does not depend on machine
        load. fail_after is a hang watchdog, not an assertion, so it is set
        generously.
        """

        # Arrange
        send_timeout = 0.05

        async def instant_sleep(_interval):
            await anyio.lowlevel.checkpoint()

        monkeypatch.setattr("sse_starlette.sse.anyio.sleep", instant_sleep)

        response = EventSourceResponse([], ping=10, send_timeout=send_timeout)

        async def blocked_send(_message):
            await anyio.sleep_forever()

        response._response_started = True  # Drive _ping without _stream_response.

        # Act & Assert
        with anyio.fail_after(5):
            with pytest.raises(SendTimeoutError):
                await response._ping(blocked_send)

    @pytest.mark.anyio
    async def test_ping_whenSendTimesOut_thenTearsDownResponseAndRunsCleanup(self):
        """A heartbeat timeout must tear down the whole response, not just _ping.

        This is the frozen-client case the send timeout exists for: the peer keeps
        the socket open but stops reading, so no http.disconnect ever arrives and
        the heartbeat is the only traffic. Unlike the unit test above, this drives
        the full ASGI entrypoint and asserts the generator's cleanup still runs.
        """

        # Arrange
        cleanup_executed = False

        async def event_publisher():
            try:
                await anyio.sleep_forever()
                yield {"event": "test", "data": "data"}
            finally:
                nonlocal cleanup_executed
                cleanup_executed = True

        async def mock_send(message):
            if message["type"] == "http.response.start":
                return
            await anyio.sleep_forever()

        async def mock_receive():
            await anyio.sleep_forever()

        response = EventSourceResponse(event_publisher(), ping=0.05, send_timeout=0.05)

        # Act & Assert
        with anyio.fail_after(5):
            with pytest.raises(SendTimeoutError):
                with collapse_excgroups():
                    await response(
                        {"type": "http", "method": "GET", "headers": []},
                        mock_receive,
                        mock_send,
                    )

        assert cleanup_executed, "Generator cleanup must run when a heartbeat times out"

    @pytest.mark.anyio
    async def test_ping_whenConcurrentWithEvents_thenRespectsLocking(self):
        # Sequencing here is as follows to reproduce race condition:
        # t=0.5s - event_publisher sends the first response item,
        #          claiming the lock and going to sleep for 1 second so until t=1.5s.
        # t=1.0s - ping task wakes up and tries to call send while we know
        #          that event_publisher is still blocked inside it and holding the lock
        # Arrange
        lock = anyio.Lock()

        async def event_publisher():
            for i in range(2):
                await anyio.sleep(0.5)
                yield i

        async def send(*args, **kwargs):
            # Raises WouldBlock if called while someone else already holds the lock
            lock.acquire_nowait()
            await anyio.sleep(1.0)
            lock.release()

        async def receive():
            await anyio.lowlevel.checkpoint()
            return {"type": "message"}

        response = EventSourceResponse(event_publisher(), ping=1)

        # Act & Assert
        with pytest.raises(anyio.WouldBlock):
            with collapse_excgroups():
                await response(
                    {"type": "http", "method": "GET", "headers": []}, receive, send
                )

    def test_pingInterval_whenCreated_thenUsesDefaultValue(self):
        # Arrange & Act
        response = EventSourceResponse(0)

        # Assert
        assert response.ping_interval == response.DEFAULT_PING_INTERVAL

    def test_pingInterval_whenValidValueSet_thenUpdatesInterval(self):
        # Arrange
        response = EventSourceResponse(0)
        new_interval = 25

        # Act
        response.ping_interval = new_interval

        # Assert
        assert response.ping_interval == new_interval

    def test_pingInterval_whenStringProvided_thenRaisesTypeError(self):
        # Arrange
        response = EventSourceResponse(0)
        invalid_interval = "ten"

        # Act & Assert
        with pytest.raises(TypeError, match="ping interval must be int"):
            response.ping_interval = invalid_interval

    def test_pingInterval_whenNegativeValue_thenRaisesValueError(self):
        # Arrange
        response = EventSourceResponse(0)
        negative_interval = -42

        # Act & Assert
        with pytest.raises(ValueError, match=r"ping interval must be >= 0"):
            response.ping_interval = negative_interval

    def test_pingInterval_whenZero_thenAcceptedAsDisabled(self):
        # Arrange
        response = EventSourceResponse(0)

        # Act
        response.ping_interval = 0

        # Assert
        assert response.ping_interval == 0

    @pytest.mark.anyio
    async def test_ping_whenIntervalIsZero_thenNoPingTaskIsStarted(self):
        """Issue #206: ping=0 must disable pings, not busy-spin on sleep(0).

        Before the fix, ``_ping`` looped on ``anyio.sleep(0)`` — a bare
        checkpoint — emitting tens of thousands of pings per second and
        contending for ``_send_lock`` with the data stream.
        """

        # Arrange
        async def gen():
            for i in range(3):
                await anyio.sleep(0.01)
                yield {"data": i}

        response = EventSourceResponse(gen(), ping=0)
        bodies = []

        async def send(message):
            if message["type"] == "http.response.body":
                bodies.append(message["body"])

        async def receive():
            await anyio.sleep(math.inf)
            return {"type": "http.disconnect"}  # pragma: no cover

        # Act
        await response({"type": "http", "method": "GET", "headers": []}, receive, send)

        # Assert
        assert not any(b": ping" in body for body in bodies)
        assert [b for b in bodies if b] == [
            b"data: 0\r\n\r\n",
            b"data: 1\r\n\r\n",
            b"data: 2\r\n\r\n",
        ]

    def test_compression_whenEnabled_thenRaisesNotImplemented(self):
        # Arrange
        response = EventSourceResponse(range(1, 5))

        # Act & Assert
        with pytest.raises(NotImplementedError):
            response.enable_compression()

    @pytest.mark.anyio
    async def test_backgroundTask_whenProvided_thenExecutesAfterResponse(self):
        # Arrange
        task_executed = False

        async def background_task():
            nonlocal task_executed
            task_executed = True

        async def mock_send(*args, **kwargs):
            pass

        async def mock_receive():
            await anyio.lowlevel.checkpoint()
            return {"type": "http.disconnect"}

        response = EventSourceResponse([], background=BackgroundTask(background_task))

        # Act
        await response(
            {"type": "http", "method": "GET", "headers": []}, mock_receive, mock_send
        )

        # Assert
        assert task_executed, "Background task should be executed"
