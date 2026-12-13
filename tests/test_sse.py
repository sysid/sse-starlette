import asyncio
import logging
import math
from functools import partial

import anyio
import anyio.lowlevel
import pytest
from starlette.background import BackgroundTask
from starlette.testclient import TestClient

from sse_starlette.event import ServerSentEvent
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
        # Send timeout is set to 0.5s, but `send` will take 1s. Expect SendTimeoutError.
        cleanup_executed = False

        async def event_publisher():
            try:
                yield {"event": "test", "data": "data"}
                pytest.fail("Should not reach this point")
            finally:
                nonlocal cleanup_executed
                cleanup_executed = True

        async def mock_send(*args, **kwargs):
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
