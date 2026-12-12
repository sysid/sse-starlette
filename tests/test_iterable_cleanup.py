"""Close the iterator returned by an AsyncIterable after an entered stream fails."""

import tempfile

import anyio
import pytest

from sse_starlette import EventSourceResponse

HTTP_SCOPE = {"type": "http", "method": "GET", "headers": []}


class EventFeed:
    def __init__(self, factory):
        self.factory = factory
        self.iterator_calls = 0
        self.iterator = None

    def __aiter__(self):
        self.iterator_calls += 1
        self.iterator = self.factory()
        return self.iterator


class ClosingEventFeed(EventFeed):
    def __init__(self, factory, events):
        super().__init__(factory)
        self.events = events

    async def aclose(self):
        self.events.append("outer close")
        await self.iterator.aclose()


async def receive():
    await anyio.sleep_forever()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["encoding", "send"])
async def test_iterable_failure_closes_the_iterator_it_started(failure):
    resource = None
    send_error = OSError("connection closed")

    async def publish():
        nonlocal resource
        with tempfile.TemporaryFile() as resource:
            yield {"bogus_field": 1} if failure == "encoding" else {"data": "first"}

    feed = EventFeed(publish)
    response = EventSourceResponse(feed, ping=0)

    async def send(message):
        if message["type"] == "http.response.body":
            raise send_error

    try:
        if failure == "send":
            with pytest.raises(OSError) as exc_info:
                await response(HTTP_SCOPE, receive, send)
            assert exc_info.value is send_error
        else:
            with pytest.raises(TypeError, match="bogus_field"):
                await response(HTTP_SCOPE, receive, send)
        assert feed.iterator_calls == 1
        assert resource is not None and resource.closed
        assert feed.iterator.ag_frame is None
    finally:
        if feed.iterator is not None:
            await feed.iterator.aclose()


@pytest.mark.anyio
async def test_iterable_keeps_its_own_close_handler():
    events = []
    send_error = OSError("connection closed")

    async def publish():
        try:
            yield {"data": "first"}
        finally:
            events.append("iterator closed")

    feed = ClosingEventFeed(publish, events)
    response = EventSourceResponse(feed, ping=0)

    async def send(message):
        if message["type"] == "http.response.body":
            raise send_error

    try:
        with pytest.raises(OSError) as exc_info:
            await response(HTTP_SCOPE, receive, send)
        assert exc_info.value is send_error
        assert feed.iterator_calls == 1
        assert events == ["outer close", "iterator closed"]
    finally:
        if feed.iterator is not None:
            await feed.iterator.aclose()


@pytest.mark.anyio
async def test_iterable_exhaustion_keeps_the_normal_closing_body():
    events = []
    messages = []

    async def publish():
        try:
            yield {"data": "first"}
        finally:
            events.append("iterator closed")

    feed = ClosingEventFeed(publish, events)
    response = EventSourceResponse(feed, ping=0)

    async def send(message):
        messages.append(message)

    await response(HTTP_SCOPE, receive, send)

    assert feed.iterator_calls == 1
    assert events == ["iterator closed"]
    assert messages[-1] == {
        "type": "http.response.body",
        "body": b"",
        "more_body": False,
    }


@pytest.mark.anyio
async def test_head_does_not_create_or_close_an_iterator():
    events = []
    messages = []

    async def publish():
        events.append("entered")
        yield {"data": "first"}

    feed = ClosingEventFeed(publish, events)
    response = EventSourceResponse(feed, ping=0)

    async def send(message):
        messages.append(message)

    await response({**HTTP_SCOPE, "method": "HEAD"}, receive, send)

    assert feed.iterator_calls == 0
    assert feed.iterator is None
    assert events == []
    assert messages[-1] == {
        "type": "http.response.body",
        "body": b"",
        "more_body": False,
    }


@pytest.mark.anyio
async def test_iterable_cleanup_keeps_the_deadline_and_original_send_error(caplog):
    events = []
    resource = None
    send_error = OSError("connection closed")

    async def publish():
        nonlocal resource
        with tempfile.TemporaryFile() as resource:
            try:
                yield {"data": "first"}
            finally:
                try:
                    # Finite so a broken shield deadline cannot hang the test suite.
                    await anyio.sleep(3)
                    events.append("cleanup completed")
                except anyio.get_cancelled_exc_class():
                    events.append("cleanup cancelled")
                    raise

    feed = EventFeed(publish)
    response = EventSourceResponse(feed, ping=0, cleanup_timeout=0.01)

    async def send(message):
        if message["type"] == "http.response.body":
            raise send_error

    try:
        with anyio.fail_after(1), pytest.raises(OSError) as exc_info:
            await response(HTTP_SCOPE, receive, send)
        assert exc_info.value is send_error
        assert feed.iterator_calls == 1
        assert events == ["cleanup cancelled"]
        assert resource is not None and resource.closed
        assert "Body iterator cleanup cancelled after 0.01 seconds" in caplog.text
    finally:
        if feed.iterator is not None:
            with anyio.move_on_after(0.1):
                await feed.iterator.aclose()
