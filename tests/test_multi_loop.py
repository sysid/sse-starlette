"""
Tests for multi-loop and thread safety scenarios.

- Issue #140: Multi-loop safety (one poll task per event loop)
- Issue #149: handle_exit cannot signal context-local events (FIXED via polling)
- Issue #152: Watcher task leak (FIXED by sharing the poll task of the loop)

Whole streams on several loops and threads are covered in test_shutdown_detection.py.

Setup/teardown handled by conftest.reset_shutdown_state fixture.
"""

import asyncio
import gc
import threading
import weakref
from typing import List

import pytest

import sse_starlette.sse as sse_module
from sse_starlette.sse import (
    AppStatus,
    EventSourceResponse,
)


@pytest.fixture
def poll_tasks(monkeypatch):
    """Record every poll task that starts. The real polling still runs."""
    started: List = []
    poll_for_shutdown = sse_module._poll_for_shutdown

    async def recording_poll():
        started.append(asyncio.current_task())
        await poll_for_shutdown()

    monkeypatch.setattr(sse_module, "_poll_for_shutdown", recording_poll)
    return started


class TestMultiLoopSafety:
    """Test suite for multi-loop and thread safety."""

    def test_thread_isolation(self, poll_tasks):
        """Test that the poll task is isolated between different threads."""
        errors: List = []

        async def wait_briefly():
            waiting = asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            await asyncio.sleep(0.05)
            waiting.cancel()

        def run_in_thread():
            """Wait for shutdown in a new thread with its own event loop."""
            try:
                asyncio.run(wait_briefly())
            except Exception as e:
                errors.append(e)

        threads = []
        for _ in range(3):
            thread = threading.Thread(target=run_in_thread)
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

        assert not errors, f"Errors occurred: {errors}"
        assert len(poll_tasks) == 3
        assert len(set(id(t) for t in poll_tasks)) == 3, (
            "Poll tasks should be unique per thread"
        )

    async def test_pollTask_whenManyStreamsWait_thenHoldsOneCallback(self, poll_tasks):
        """
        A callback per stream makes a mass disconnect quadratic: a task scans its whole
        callback list whenever one is removed.
        """
        waiting = [
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            for _ in range(50)
        ]
        await asyncio.sleep(0.05)

        callbacks = len(poll_tasks[0]._callbacks or [])

        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        assert callbacks <= 1, f"{callbacks} callbacks for {len(waiting)} streams"

    async def test_pollTask_whenCancelledByOtherCode_thenAllStreamsEnd(
        self, poll_tasks
    ):
        waiting = [
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            for _ in range(3)
        ]
        await asyncio.sleep(0.05)

        poll_tasks[0].cancel()

        _, pending = await asyncio.wait(waiting, timeout=0.2)
        for task in pending:
            task.cancel()
        assert not pending, f"{len(pending)} streams still wait for a dead poll task"

    def test_closedLoop_whenStreamsStillWaited_thenIsNotKeptInMemory(self):
        async def leave_streams_open():
            for _ in range(3):
                asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            await asyncio.sleep(0.05)

        loop = asyncio.new_event_loop()
        loop.run_until_complete(leave_streams_open())
        # Closing the loop with pending tasks is the case under test, so asyncio is right
        # to log "Task was destroyed but it is pending!". Here the message even confirms
        # what the test asserts: the tasks were freed and do not keep the loop alive.
        # Set after the run, so that errors during the run are still logged.
        loop.set_exception_handler(lambda *_: None)
        loop.close()
        ref = weakref.ref(loop)
        del loop
        gc.collect()
        assert ref() is None


class TestIssue149HandleExitSignaling:
    """
    Tests for Issue #149: handle_exit cannot signal context-local events.

    Fixed by polling: one task per event loop polls should_exit, and all
    streams of the loop wait for it.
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

    async def test_all_tasks_share_same_shutdown_state(self, poll_tasks):
        """
        Verify that all tasks created with asyncio.create_task() on the same event
        loop share the same poll task.
        """
        tasks = [
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            for _ in range(3)
        ]
        await asyncio.sleep(0.05)
        assert not any(task.done() for task in tasks)

        unique_ids = set(id(t) for t in poll_tasks)
        assert len(unique_ids) == 1, (
            f"Expected all tasks to share one poll task, but found {len(unique_ids)}."
        )


class TestUvicornIntrospection:
    """Tests for uvicorn server introspection bypass when auto-drain is disabled."""

    async def test_uvicorn_should_exit_ignored_when_disabled(self):
        """
        Test that uvicorn's should_exit flag is ignored when automatic draining
        is disabled.

        The poll task checks uvicorn_server.should_exit as a fallback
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
