"""
Tests for multi-loop and thread safety scenarios.

- Issue #140: Multi-loop safety (thread isolation)
- Issue #149: handle_exit cannot signal context-local events (FIXED via watcher)
- Issue #152: Watcher task leak (FIXED by using threading.local instead of ContextVar)

Setup/teardown handled by conftest.reset_shutdown_state fixture.
"""

import asyncio
import gc
import threading
import weakref
from typing import List

import anyio
import pytest

from sse_starlette.sse import (
    AppStatus,
    EventSourceResponse,
    _ensure_watcher_started_on_this_loop,
    _get_shutdown_state,
)


class TestMultiLoopSafety:
    """Test suite for multi-loop and thread safety."""

    def test_same_thread_shares_state(self):
        """Test that same thread shares shutdown state (Issue #152 fix).

        With threading.local, all code in the same thread shares state,
        preventing multiple watchers from being spawned.
        """

        async def get_state():
            return _get_shutdown_state()

        # Run in different asyncio event loops (still same thread)
        loop1 = asyncio.new_event_loop()
        asyncio.set_event_loop(loop1)
        try:
            state_a = loop1.run_until_complete(get_state())
        finally:
            loop1.close()

        loop2 = asyncio.new_event_loop()
        asyncio.set_event_loop(loop2)
        try:
            state_b = loop2.run_until_complete(get_state())
        finally:
            loop2.close()

        # With threading.local, same thread = same state
        assert state_a is state_b, "Same thread should share state (Issue #152 fix)"

    def test_thread_isolation(self):
        """Test that shutdown state is isolated between different threads."""
        states: List = []
        errors: List = []

        def get_state_in_thread():
            """Get state in a new thread with its own event loop."""
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

                async def get_state():
                    return _get_shutdown_state()

                state = loop.run_until_complete(get_state())
                states.append(state)
                loop.close()
            except Exception as e:
                errors.append(e)

        # Get state in multiple threads
        threads = []
        for _ in range(3):
            thread = threading.Thread(target=get_state_in_thread)
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

        assert not errors, f"Errors occurred: {errors}"
        assert len(states) == 3
        assert len(set(id(s) for s in states)) == 3, (
            "States should be unique per thread"
        )


class TestIssue149HandleExitSignaling:
    """
    Tests for Issue #149: handle_exit cannot signal context-local events.

    Fixed by watcher pattern: a single watcher polls should_exit and
    broadcasts to all registered events in the same thread.
    """

    async def test_handle_exit_wakes_waiting_task(self):
        """
        Test that handle_exit() wakes a task waiting on _listen_for_exit_signal.

        The watcher polls should_exit every 0.5s, so we need to wait for that.
        """
        task_exited = asyncio.Event()

        async def wait_for_exit():
            await EventSourceResponse._listen_for_exit_signal()
            task_exited.set()

        task = asyncio.create_task(wait_for_exit())
        await asyncio.sleep(0.1)  # Let task start waiting

        original = AppStatus.original_handler
        AppStatus.original_handler = None  # prevent calling Uvicorn handler if existent
        try:
            # Simulate shutdown signal
            AppStatus.handle_exit()
        finally:
            AppStatus.original_handler = original

        # Wait for watcher to poll and broadcast (max 0.5s + margin)
        try:
            await asyncio.wait_for(task_exited.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            pytest.fail("handle_exit() failed to wake waiting task within timeout.")

    async def test_handle_exit_wakes_multiple_waiting_tasks(self):
        """Test that handle_exit() wakes ALL waiting tasks."""
        num_tasks = 3
        exited = []

        async def wait_for_exit(task_id: int):
            await EventSourceResponse._listen_for_exit_signal()
            exited.append(task_id)

        tasks = [asyncio.create_task(wait_for_exit(i)) for i in range(num_tasks)]
        await asyncio.sleep(0.1)  # Let all tasks start waiting

        original = AppStatus.original_handler
        AppStatus.original_handler = None
        try:
            AppStatus.handle_exit()
        finally:
            AppStatus.original_handler = original

        # Wait for watcher to broadcast
        done, pending = await asyncio.wait(tasks, timeout=1.0)

        for t in pending:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        assert len(exited) == num_tasks, (
            f"Only {len(exited)}/{num_tasks} tasks woke up."
        )

    async def test_manual_shutdown_ignores_signal(self):
        """Test that manually setting should_exit wakes waiting tasks."""
        task_exited = asyncio.Event()

        async def wait_for_exit():
            await EventSourceResponse._listen_for_exit_signal()
            task_exited.set()

        task = asyncio.create_task(wait_for_exit())
        await asyncio.sleep(0.1)  # Let task start
        original_drain = AppStatus.enable_automatic_graceful_drain
        original_handler = AppStatus.original_handler
        try:
            AppStatus.disable_automatic_graceful_drain()
            AppStatus.original_handler = None
            AppStatus.handle_exit()
            await asyncio.sleep(1.0)
            assert not task_exited.is_set(), (
                "Task woke up despite automatic signaling being disabled."
            )
            AppStatus.should_exit = True  # Manually signal shutdown
            await asyncio.wait([task], timeout=1.0)
            assert task_exited.is_set(), (
                "Task did not wake up after manual shutdown signal."
            )
        finally:
            AppStatus.enable_automatic_graceful_drain = original_drain
            AppStatus.original_handler = original_handler

    async def test_all_tasks_share_same_shutdown_state(self):
        """
        Verify that all tasks created with asyncio.create_task() in the same thread
        share the same _ShutdownState.
        """
        state_ids = []

        async def get_state_in_task(task_id: int):
            state = _get_shutdown_state()
            state_ids.append((task_id, id(state)))

        # Create multiple tasks
        tasks = [asyncio.create_task(get_state_in_task(i)) for i in range(3)]
        await asyncio.gather(*tasks)

        # Verify all tasks got the same state instance
        unique_ids = set(state_id for _, state_id in state_ids)
        assert len(unique_ids) == 1, (
            f"Expected all tasks to share one state, but found {len(unique_ids)} unique states. "
            f"This indicates threading.local is not working as expected."
        )


class TestUvicornIntrospection:
    """Tests for uvicorn server introspection bypass when auto-drain is disabled."""

    async def test_uvicorn_should_exit_ignored_when_disabled(self):
        """
        Test that uvicorn's should_exit flag is ignored when automatic draining
        is disabled.

        The _shutdown_watcher checks uvicorn_server.should_exit as a fallback
        (Issue #132 fix), but this check should be bypassed when the user has
        disabled automatic draining.
        """
        from unittest.mock import MagicMock, patch

        # Create a mock uvicorn server with should_exit=True
        mock_server = MagicMock()
        mock_server.should_exit = True

        # IMPORTANT: Disable automatic draining BEFORE starting the watcher
        # In production, users call this at app startup, before any SSE connections
        AppStatus.disable_automatic_graceful_drain()

        # Mock _get_uvicorn_server to return our mock
        with patch("sse_starlette.sse._get_uvicorn_server", return_value=mock_server):
            task_exited = asyncio.Event()

            async def wait_for_exit():
                await EventSourceResponse._listen_for_exit_signal()
                task_exited.set()

            task = asyncio.create_task(wait_for_exit())
            await asyncio.sleep(0.1)  # Let task start and watcher begin

            # Wait beyond the watcher poll interval (0.5s)
            # If the uvicorn check weren't bypassed, task would wake up
            await asyncio.sleep(1.0)

            assert not task_exited.is_set(), (
                "Task woke up from uvicorn.should_exit despite auto-drain being disabled."
            )

            # Now manually signal shutdown
            AppStatus.should_exit = True

            # Wait for watcher to pick up manual signal
            try:
                await asyncio.wait_for(task_exited.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                pytest.fail(
                    "Task did not wake up after manual AppStatus.should_exit = True"
                )


class TestSequentialLoopsSameThread:
    """Regression tests for sequential and alternating event loops on one thread."""

    def test_shutdownWatcher_whenEarlierLoopClosedOnSameThread_thenNewLoopStartsWatcher(
        self,
    ):
        """Closing a loop without cancelling its background watcher must not break shutdown on later loops."""
        scope = {"type": "http", "method": "GET", "headers": []}

        async def noop_send(_message):
            pass

        async def never_receive():
            await anyio.sleep_forever()

        async def one_event():
            yield {"data": "hi"}

        async def endless():
            yield {"data": "first"}
            await anyio.sleep_forever()

        loop1 = asyncio.new_event_loop()
        loop1_ref = weakref.ref(loop1)
        try:
            loop1.run_until_complete(
                EventSourceResponse(one_event(), ping=0)(
                    scope, never_receive, noop_send
                )
            )
        finally:
            loop1.close()

        loop2 = asyncio.new_event_loop()
        try:

            async def run_on_loop2():
                async def trigger_exit():
                    await anyio.sleep(0.05)
                    AppStatus.should_exit = True

                with anyio.fail_after(1.5):
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(trigger_exit)
                        await EventSourceResponse(endless(), ping=0)(
                            scope, never_receive, noop_send
                        )

            loop2.run_until_complete(run_on_loop2())
        finally:
            pending = asyncio.all_tasks(loop2)
            for task in pending:
                task.cancel()
            if pending:
                loop2.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop2.close()

        del loop1
        gc.collect()
        assert loop1_ref() is None, "closed event loop must not be retained by state"

    def test_shutdownWatcher_whenEarlierLoopStoppedWithPendingWaiter_thenNewLoopStillWakes(
        self,
    ):
        """A stale event from a closed loop must be discarded instead of aborting broadcast."""
        loop1 = asyncio.new_event_loop()
        try:

            async def wait_and_stop():
                asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
                await asyncio.sleep(0.05)
                loop1.stop()

            loop1.create_task(wait_and_stop())
            loop1.run_forever()
        finally:
            loop1.close()

        loop2 = asyncio.new_event_loop()
        try:

            async def run_on_loop2():
                async def trigger_exit():
                    await anyio.sleep(0.05)
                    AppStatus.should_exit = True

                with anyio.fail_after(1.5):
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(trigger_exit)
                        await EventSourceResponse._listen_for_exit_signal()

            loop2.run_until_complete(run_on_loop2())
            assert _get_shutdown_state().events == set()
        finally:
            pending = asyncio.all_tasks(loop2)
            for task in pending:
                task.cancel()
            if pending:
                loop2.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop2.close()

    def test_shutdownWatcher_whenAlternatingOpenLoopsOnSameThread_thenOneWatcherPerLoop(
        self,
    ):
        """Alternating open loops on one thread each keep a single watcher without leaking duplicates."""
        import sse_starlette.sse as sse_module

        started_loops: list[asyncio.AbstractEventLoop] = []
        original_watcher = sse_module._shutdown_watcher

        async def tracking_watcher():
            started_loops.append(asyncio.get_running_loop())
            await original_watcher()

        sse_module._shutdown_watcher = tracking_watcher
        loop1 = asyncio.new_event_loop()
        loop2 = asyncio.new_event_loop()
        try:

            async def ensure():
                _ensure_watcher_started_on_this_loop()
                await asyncio.sleep(0)

            loop1.run_until_complete(ensure())
            loop2.run_until_complete(ensure())
            # Returning to loop1 while loop1's watcher is still pending must not start a duplicate.
            loop1.run_until_complete(ensure())

            assert started_loops == [loop1, loop2]

            # Cancelling loop2's watcher must leave loop1's watcher active and watcher_started True.
            for task in asyncio.all_tasks(loop2):
                task.cancel()
            loop2.run_until_complete(
                asyncio.gather(*asyncio.all_tasks(loop2), return_exceptions=True)
            )
            assert _get_shutdown_state().watcher_started is True

            # Returning to loop1 after loop2 exited still reuses loop1's existing watcher.
            loop1.run_until_complete(ensure())
            assert started_loops == [loop1, loop2]

            # Cancelling loop1's watcher clears watcher_started once no loop has a live watcher.
            for task in asyncio.all_tasks(loop1):
                task.cancel()
            loop1.run_until_complete(
                asyncio.gather(*asyncio.all_tasks(loop1), return_exceptions=True)
            )
            assert _get_shutdown_state().watcher_started is False
        finally:
            sse_module._shutdown_watcher = original_watcher
            for loop in (loop1, loop2):
                if not loop.is_closed():
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                    loop.close()
