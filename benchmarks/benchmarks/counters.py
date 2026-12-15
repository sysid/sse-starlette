"""What one SSE connection costs, as counts, for the release log. See TESTING.md.

The same four numbers that `tests/perf/test_budgets.py` gates. They are measured a second
time here because asv runs this file against old releases, where that test file does not
exist. `tests/perf/test_release_log.py` fails when the two disagree.

Counts do not depend on the machine or its load, so they are comparable across the whole
log. As in response.py, only what old releases also have is used.
"""

import asyncio
import gc
import tracemalloc

from sse_starlette.sse import EventSourceResponse

SCOPE = {
    "type": "http",
    "method": "GET",
    "path": "/",
    "headers": [],
    "query_string": b"",
    "http_version": "1.1",
    "asgi": {"version": "3.0", "spec_version": "2.3"},
}
NO_PING = 3600
CONNECTIONS = 1_000


async def noop_send(message):
    pass


async def yielding_send(message):
    # A send that reaches the transport gives control to the loop: one step.
    await asyncio.sleep(0)


async def never_receive():
    await asyncio.Event().wait()


async def complete_one_response():
    """Also starts what a release starts once per event loop, such as a shutdown watcher."""

    async def one_event():
        yield {"data": "x"}

    await EventSourceResponse(one_event(), ping=NO_PING)(
        SCOPE, never_receive, noop_send
    )


async def loop_steps_of_stream(event_count, send):
    """Callbacks the event loop runs for one response that streams `event_count` events.

    Background tasks of the library on the same loop can only add steps, so the minimum of
    several runs is the response alone.
    """

    async def events():
        for _ in range(event_count):
            yield {"data": "x"}

    original = asyncio.Handle._run
    counts = []
    for _ in range(20):
        count = 0

        def counting_run(handle):
            nonlocal count
            count += 1
            return original(handle)

        asyncio.Handle._run = counting_run
        try:
            await EventSourceResponse(events(), ping=NO_PING)(
                SCOPE, never_receive, send
            )
        finally:
            asyncio.Handle._run = original
        counts.append(count)
    return min(counts)


async def open_idle_connections():
    """Opens connections that have sent one event and now wait for the next."""
    release = asyncio.Event()
    all_streaming = asyncio.Event()
    streaming = 0

    async def send(message):
        nonlocal streaming
        if message["type"] == "http.response.body":
            streaming += 1
            if streaming == CONNECTIONS:
                all_streaming.set()

    async def idle_after_first_event():
        yield {"data": "x"}
        await release.wait()

    connections = [
        asyncio.ensure_future(
            EventSourceResponse(idle_after_first_event(), ping=NO_PING)(
                SCOPE, never_receive, send
            )
        )
        for _ in range(CONNECTIONS)
    ]
    await all_streaming.wait()
    await asyncio.sleep(0)
    return connections, release


async def close(connections, release):
    release.set()
    await asyncio.gather(*connections)


async def loop_steps_per_event():
    steps_of_1_event = await loop_steps_of_stream(1, yielding_send)
    steps_of_101_events = await loop_steps_of_stream(101, yielding_send)
    return (steps_of_101_events - steps_of_1_event) / 100


async def tasks_per_idle_connection():
    await complete_one_response()
    tasks_before = len(asyncio.all_tasks())
    connections, release = await open_idle_connections()
    tasks = len(asyncio.all_tasks()) - tasks_before
    await close(connections, release)
    return tasks / CONNECTIONS


async def bytes_per_idle_connection():
    await complete_one_response()
    gc.collect()
    tracemalloc.start()
    bytes_before = tracemalloc.get_traced_memory()[0]
    connections, release = await open_idle_connections()
    gc.collect()
    allocated = tracemalloc.get_traced_memory()[0] - bytes_before
    tracemalloc.stop()
    await close(connections, release)
    return allocated / CONNECTIONS


def track_loop_steps_per_response():
    return asyncio.run(loop_steps_of_stream(1, noop_send))


def track_loop_steps_per_event():
    return asyncio.run(loop_steps_per_event())


def track_tasks_per_idle_connection():
    """The task that calls the response, plus the tasks the response starts."""
    return asyncio.run(tasks_per_idle_connection())


def track_bytes_per_idle_connection():
    return asyncio.run(bytes_per_idle_connection())


track_loop_steps_per_response.unit = "steps"
track_loop_steps_per_event.unit = "steps"
track_tasks_per_idle_connection.unit = "tasks"
track_bytes_per_idle_connection.unit = "bytes"
