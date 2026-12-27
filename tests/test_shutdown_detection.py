"""
Shutdown detection: every open stream ends when the application shuts down.

The tests run whole responses and do not use the internals of the detection, so they
stay valid when the implementation changes.

Setup/teardown handled by conftest.reset_shutdown_state fixture.
"""

import asyncio
import gc
import sys
import threading
import weakref
from unittest.mock import MagicMock, patch

import anyio
import pytest

from sse_starlette.sse import AppStatus, EventSourceResponse

SCOPE = {"type": "http", "method": "GET", "headers": []}
DETECT = 1.5  # poll interval 0.5s plus margin


async def _never():
    await anyio.sleep_forever()


async def _sink(_):
    pass


async def _endless():
    yield {"data": "x"}
    await anyio.sleep_forever()


async def _one():
    yield {"data": "x"}


def _open(gen=None):
    # create_task() gives every response its own context, as every request has
    response = EventSourceResponse(gen or _endless(), ping=0)
    return asyncio.create_task(response(SCOPE, _never, _sink))


async def _assert_all_end(streams):
    done, pending = await asyncio.wait(streams, timeout=DETECT)
    for t in pending:
        t.cancel()
    assert not pending, f"{len(pending)}/{len(streams)} streams missed the shutdown"
    for t in done:
        t.result()


async def _cancel(streams):
    for t in streams:
        t.cancel()
    await asyncio.gather(*streams, return_exceptions=True)


# Issue #152: one poll task per connection added up to 100% CPU
async def test_openStreams_whenManyOnOneLoop_thenShareOnePollTask():
    before = asyncio.all_tasks()
    streams = [_open() for _ in range(100)]
    await asyncio.sleep(0.1)
    await _cancel(streams)
    assert len(asyncio.all_tasks() - before) == 1


async def test_openStreams_whenExitFlagSet_thenAllEnd():
    streams = [_open() for _ in range(20)]
    await asyncio.sleep(0.1)
    assert not any(t.done() for t in streams)
    AppStatus.should_exit = True
    await _assert_all_end(streams)


async def test_openStreams_whenSomeLeaveBeforeShutdown_thenOthersStayOpenAndEndOnShutdown():
    streams = [_open() for _ in range(6)]
    await asyncio.sleep(0.1)
    await _cancel(streams[::2])
    await asyncio.sleep(0.6)
    assert not any(t.done() for t in streams[1::2])
    AppStatus.should_exit = True
    await _assert_all_end(streams[1::2])


async def test_openStreams_whenOneIsCancelledDuringShutdown_thenOthersEnd():
    streams = [_open() for _ in range(6)]

    async def killer():
        yield {"data": "x"}
        try:
            await anyio.sleep_forever()
        finally:
            streams[-1].cancel()

    streams.insert(0, _open(killer()))
    await asyncio.sleep(0.1)
    AppStatus.should_exit = True
    _, pending = await asyncio.wait(streams, timeout=DETECT)
    await _cancel(pending)
    assert not pending


async def test_newStream_whenEarlierShutdownWasHandled_thenRunsAndEndsOnNextShutdown():
    first = _open()
    await asyncio.sleep(0.1)
    AppStatus.should_exit = True
    await _assert_all_end([first])

    AppStatus.should_exit = False
    second = _open()
    await asyncio.sleep(0.7)
    assert not second.done(), "stream ended without a shutdown"
    AppStatus.should_exit = True
    await _assert_all_end([second])


# Issue #132: uvicorn's own flag counts. Issue #211: it must not be copied into AppStatus
async def test_openStream_whenUvicornFlagSet_thenEndsWithoutLatchingExitFlag():
    server = MagicMock(should_exit=False)
    with patch("sse_starlette.sse._get_uvicorn_server", return_value=server):
        stream = _open()
        await asyncio.sleep(0.6)
        assert not stream.done()
        server.should_exit = True
        await _assert_all_end([stream])
    assert AppStatus.should_exit is False


async def test_openStream_whenNoUvicornServer_thenStillEndsOnExitFlag():
    with patch("sse_starlette.sse._get_uvicorn_server", return_value=None):
        stream = _open()
        await asyncio.sleep(0.6)
        assert not stream.done()
        AppStatus.should_exit = True
        await _assert_all_end([stream])


# Issue #140: state bound to one loop must not be used by another
def test_openStreams_whenLoopsRunInSeveralThreads_thenAllEnd():
    errors = []
    ready = threading.Barrier(5, timeout=5)

    async def serve():
        streams = [_open() for _ in range(3)]
        await asyncio.sleep(0.1)
        await asyncio.to_thread(ready.wait)
        await _assert_all_end(streams)

    def run():
        try:
            asyncio.run(serve())
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    ready.wait()
    AppStatus.should_exit = True
    for t in threads:
        t.join()
    assert not errors, errors


# close() without cancelling the tasks leaves the poll task of the first loop suspended
def test_openStreams_whenEarlierLoopClosedUncleanly_thenStillEnd():
    async def once():
        await _open(_one())

    async def serve():
        streams = [_open() for _ in range(3)]
        await asyncio.sleep(0.1)
        AppStatus.should_exit = True
        await _assert_all_end(streams)

    first = asyncio.new_event_loop()
    first.run_until_complete(once())
    # Closing the loop without cancelling its poll task is the case under test, so
    # asyncio is right to log "Task was destroyed but it is pending!". Ignoring it is
    # safe: the task holds no resources, and the assertion is about the next loop.
    # Set after the run, so that errors during the run are still logged.
    first.set_exception_handler(lambda *_: None)
    first.close()
    asyncio.run(serve())


def test_closedLoop_whenItServedStreams_thenIsNotKeptInMemory():
    async def once():
        await _open(_one())
        return weakref.ref(asyncio.get_running_loop())

    ref = asyncio.run(once())
    gc.collect()
    assert ref() is None


# Simulates a server without asyncio, e.g. trio, which is not a test dependency
async def test_openStream_whenNoAsyncioLoop_thenPollsItself():
    with patch("sse_starlette.sse.asyncio") as fake:
        fake.get_running_loop.side_effect = RuntimeError("no running event loop")
        stream = _open()
        await asyncio.sleep(0.6)
        assert not stream.done()
        AppStatus.should_exit = True
        await _assert_all_end([stream])


async def test_newStream_whenShutdownIsAlreadySet_thenEndsWithoutWaitingForNextPoll():
    earlier = _open()  # its poll task sleeps while the flag is set
    await asyncio.sleep(0.05)
    AppStatus.should_exit = True
    with anyio.fail_after(0.2):
        await _open()
    await _assert_all_end([earlier])


@pytest.fixture
def frequent_thread_switches():
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(interval)


@pytest.mark.parametrize("closed_cleanly", [True, False])
def test_openStreams_whenThreadsRanManyShortLoops_thenAllEnd(
    closed_cleanly, frequent_thread_switches
):
    threads_count, short_loops = 8, 10
    errors = []
    ready = threading.Barrier(threads_count + 1, timeout=10)

    async def serve_short_streams():
        await asyncio.gather(*(_open(_one()) for _ in range(3)))
        left = asyncio.all_tasks() - {asyncio.current_task()}
        assert len(left) <= 1, f"{len(left)} poll tasks on one loop"

    async def serve_until_shutdown():
        streams = [_open() for _ in range(3)]
        await asyncio.sleep(0.1)
        await asyncio.to_thread(ready.wait)
        await _assert_all_end(streams)

    def run():
        try:
            for _ in range(short_loops):
                if closed_cleanly:
                    asyncio.run(serve_short_streams())
                else:
                    loop = asyncio.new_event_loop()
                    loop.run_until_complete(serve_short_streams())
                    # Abandons the poll task on purpose, see
                    # test_openStreams_whenEarlierLoopClosedUncleanly_thenStillEnd.
                    loop.set_exception_handler(lambda *_: None)
                    loop.close()
            asyncio.run(serve_until_shutdown())
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(threads_count)]
    for t in threads:
        t.start()
    ready.wait()
    AppStatus.should_exit = True
    for t in threads:
        t.join()
    assert not errors, errors
