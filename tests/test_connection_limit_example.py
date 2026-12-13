import importlib.util
from pathlib import Path

import anyio
import pytest

from tests.anyio_compat import collapse_excgroups

HTTP_SCOPE = {"type": "http", "method": "GET", "headers": []}


@pytest.fixture
def example():
    example_path = Path(__file__).parents[1] / "examples" / "08_connection_limit.py"
    spec = importlib.util.spec_from_file_location(
        "connection_limit_example", example_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def client_stays_connected():
    await anyio.sleep_forever()


async def discard(_message):
    pass


async def test_stream_whenLimitReached_thenNextStreamRejectedWith503(example):
    # The permit must be held for as long as the stream is open, not only until
    # the endpoint returns the response object.
    limiter = anyio.Semaphore(1)
    first_stream_open = anyio.Event()
    second_generator_started = False
    second_messages = []

    async def first_events():
        first_stream_open.set()
        await anyio.sleep_forever()
        yield {"data": "unreachable"}

    async def second_events():
        nonlocal second_generator_started
        second_generator_started = True
        yield {"data": "unreachable"}

    async def record(message):
        second_messages.append(message)

    async with anyio.create_task_group() as tg:
        first = example.LimitedEventSourceResponse(first_events(), limiter=limiter)
        tg.start_soon(first, HTTP_SCOPE, client_stays_connected, discard)
        await first_stream_open.wait()

        second = example.LimitedEventSourceResponse(second_events(), limiter=limiter)
        await second(HTTP_SCOPE, client_stays_connected, record)

        tg.cancel_scope.cancel()

    assert second_messages[0]["status"] == 503
    assert (b"retry-after", b"5") in second_messages[0]["headers"]
    assert not second_generator_started


async def test_stream_whenClientDisconnects_thenPermitFreedForNextStream(example):
    limiter = anyio.Semaphore(1)
    first_stream_open = anyio.Event()
    client_gone = anyio.Event()
    second_messages = []

    async def first_events():
        first_stream_open.set()
        await anyio.sleep_forever()
        yield {"data": "unreachable"}

    async def disconnect_when_client_gone():
        await client_gone.wait()
        return {"type": "http.disconnect"}

    async def second_events():
        yield {"data": "hello"}

    async def record(message):
        second_messages.append(message)

    async with anyio.create_task_group() as tg:
        first = example.LimitedEventSourceResponse(first_events(), limiter=limiter)
        tg.start_soon(first, HTTP_SCOPE, disconnect_when_client_gone, discard)
        await first_stream_open.wait()
        client_gone.set()

    second = example.LimitedEventSourceResponse(second_events(), limiter=limiter)
    await second(HTTP_SCOPE, client_stays_connected, record)

    assert second_messages[0]["status"] == 200
    assert b"data: hello" in second_messages[1]["body"]


async def test_stream_whenGeneratorRaises_thenPermitFreedForNextStream(example):
    # A failing stream must not leak its permit, or every error would shrink
    # the capacity until all clients are locked out.
    limiter = anyio.Semaphore(1)
    second_messages = []

    async def failing_events():
        raise RuntimeError("database gone")
        yield {"data": "unreachable"}

    async def second_events():
        yield {"data": "hello"}

    async def record(message):
        second_messages.append(message)

    first = example.LimitedEventSourceResponse(failing_events(), limiter=limiter)
    with pytest.raises(RuntimeError, match="database gone"):
        with collapse_excgroups():
            await first(HTTP_SCOPE, client_stays_connected, discard)

    second = example.LimitedEventSourceResponse(second_events(), limiter=limiter)
    await second(HTTP_SCOPE, client_stays_connected, record)

    assert second_messages[0]["status"] == 200
