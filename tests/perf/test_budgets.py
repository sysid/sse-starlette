"""Performance budgets: what one SSE connection costs, as exact counts.

Wall-clock timings change with the machine and its load, so they cannot gate a pull request.
The numbers here do not: event-loop steps, tasks and allocated bytes depend only on the code,
the Python version and the locked dependencies. Measured on 2026-12-15, the counts were the
same on Python 3.11 to 3.15; the bytes were not (28,055 on 3.13, 29,133 on 3.15).

A test that fails here means the cost of a connection changed. If the change is intended,
update the budget in the same commit and give the reason in the commit message. `git log -p`
on this file is then the history of these costs.
"""

import asyncio
import gc
import logging
import sys
import tracemalloc

import pytest

from sse_starlette import EventSourceResponse

# Budgets, with the dependencies of uv.lock.
LOOP_STEPS_PER_RESPONSE = 17
# The step of the send itself. The library adds none.
LOOP_STEPS_PER_EVENT = 1
TASKS_PER_IDLE_CONNECTION = 5
# Object sizes differ between Python versions, so the bytes are checked on one version only.
BYTES_BUDGET_PYTHON = (3, 15)
BYTES_PER_IDLE_CONNECTION = 29_133
# Exact on macOS arm64. The tolerance is for other platforms and patch releases of Python.
BYTES_TOLERANCE = 0.02
# Not zero: asyncio keeps up to about 100 cancelled timers on its heap, about 20 KB that do
# not grow with the number of responses. Anything the library kept per response would.
MAX_RETAINED_BYTES_PER_RESPONSE = 50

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


async def noop_send(message):
    pass


async def never_receive():
    await asyncio.Event().wait()


class LoopSteps:
    """Counts the callbacks the event loop runs while the block is active."""

    def __enter__(self):
        self.count = 0
        original = self._original = asyncio.Handle._run
        counter = self

        def counting_run(handle):
            counter.count += 1
            return original(handle)

        asyncio.Handle._run = counting_run
        return self

    def __exit__(self, *exc_info):
        asyncio.Handle._run = self._original


async def complete_responses(count):
    async def one_event():
        yield {"data": "x"}

    for _ in range(count):
        await EventSourceResponse(one_event(), ping=NO_PING)(
            SCOPE, never_receive, noop_send
        )


async def loop_steps_of_stream(event_count, send):
    """Loop steps of one response that streams `event_count` events and completes.

    The shutdown watcher wakes every 0.5s on the same loop and adds its steps to whatever
    response is running at that moment. It can only add, so the minimum of several runs is
    the response alone.
    """

    async def events():
        for _ in range(event_count):
            yield {"data": "x"}

    counts = []
    for _ in range(20):
        with LoopSteps() as steps:
            await EventSourceResponse(events(), ping=NO_PING)(
                SCOPE, never_receive, send
            )
        counts.append(steps.count)
    return min(counts)


@pytest.fixture(autouse=True)
def library_logging_as_in_production(caplog):
    # conftest.py sets the root logger to DEBUG, and pytest keeps every log record of a
    # test. Both would be counted as memory of the connection.
    caplog.set_level(logging.WARNING, logger="sse_starlette")


async def test_call_whenResponseCompletes_thenLoopStepsMatchBudget():
    steps = await loop_steps_of_stream(event_count=1, send=noop_send)

    assert steps == LOOP_STEPS_PER_RESPONSE


async def test_call_whenEventsStreamed_thenLoopStepsPerEventMatchBudget():
    async def yielding_send(message):
        # A send that reaches the transport gives control to the loop: one step.
        await asyncio.sleep(0)

    steps_of_1_event = await loop_steps_of_stream(event_count=1, send=yielding_send)
    steps_of_101_events = await loop_steps_of_stream(
        event_count=101, send=yielding_send
    )

    assert (steps_of_101_events - steps_of_1_event) / 100 == LOOP_STEPS_PER_EVENT


async def open_idle_connections(count):
    """Opens `count` connections that have sent one event and now wait for the next."""
    release = asyncio.Event()
    all_streaming = asyncio.Event()
    streaming = 0

    async def send(message):
        nonlocal streaming
        if message["type"] == "http.response.body":
            streaming += 1
            if streaming == count:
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
        for _ in range(count)
    ]
    await all_streaming.wait()
    await asyncio.sleep(0)
    return connections, release


async def test_call_whenConnectionIdle_thenTasksMatchBudget():
    # The first response on a loop starts the shutdown watcher: one task per loop.
    await complete_responses(1)
    tasks_before = len(asyncio.all_tasks())

    connections, release = await open_idle_connections(1_000)
    tasks_per_connection = (len(asyncio.all_tasks()) - tasks_before) / 1_000

    release.set()
    await asyncio.gather(*connections)
    # The task that calls the response, plus the tasks the response starts.
    assert tasks_per_connection == TASKS_PER_IDLE_CONNECTION


@pytest.mark.skipif(
    sys.version_info[:2] != BYTES_BUDGET_PYTHON,
    reason="the bytes budget is for Python %d.%d" % BYTES_BUDGET_PYTHON,
)
async def test_call_whenConnectionIdle_thenMemoryMatchesBudget():
    # The shutdown watcher and the caches are allocated once, not per connection.
    await complete_responses(1)
    gc.collect()
    tracemalloc.start()
    bytes_before = tracemalloc.get_traced_memory()[0]

    connections, release = await open_idle_connections(1_000)
    gc.collect()
    bytes_per_connection = (tracemalloc.get_traced_memory()[0] - bytes_before) / 1_000

    tracemalloc.stop()
    release.set()
    await asyncio.gather(*connections)
    assert bytes_per_connection == pytest.approx(
        BYTES_PER_IDLE_CONNECTION, rel=BYTES_TOLERANCE
    )


async def test_call_whenManyResponsesCompleted_thenRetainedMemoryWithinBudget():
    # The same load once before measuring: sets and heaps of asyncio grow during the first
    # batch and keep that capacity (32 KB on Python 3.14). A leak grows with every batch.
    await complete_responses(1_000)
    gc.collect()
    tracemalloc.start()
    bytes_before = tracemalloc.get_traced_memory()[0]

    await complete_responses(1_000)
    gc.collect()
    retained_per_response = (tracemalloc.get_traced_memory()[0] - bytes_before) / 1_000

    tracemalloc.stop()
    assert retained_per_response < MAX_RETAINED_BYTES_PER_RESPONSE
