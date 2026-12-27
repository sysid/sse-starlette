"""
Regression tests for Issue #152: Watcher Task Leak.

Bug: ContextVar creates isolated state per async context, so each SSE
connection (running in fresh ASGI context) spawns its own _shutdown_watcher.
N connections = N watchers = CPU exhaustion over time.

Fix: All connections on the same event loop share one watcher, the poll task.

See: thoughts/issue152-watcher-leak-analysis.md
"""

import asyncio

from sse_starlette.sse import EventSourceResponse

# Watcher polls every 0.5s, so we need >0.5s for it to detect shutdown.
# Add margin for test system load variance.
WATCHER_POLL_INTERVAL = 0.5
WATCHER_DETECT_TIMEOUT = WATCHER_POLL_INTERVAL + 0.2  # 0.7s


class TestIssue152WatcherLeak:
    """Regression tests for Issue #152: only one watcher per event loop."""

    async def test_single_watcher_per_thread(self):
        """
        Issue #152 regression: Only one watcher should be started per event loop.

        In real ASGI apps:
        - Each request runs on the SAME event loop (its poll task is shared)
        - Each request runs in a NEW async context (ContextVar is isolated)

        With one poll task per loop (fixed): task is shared → 1 watcher
        With ContextVar (bug): state isolated per context → N watchers
        """
        import sse_starlette.sse as sse_module

        watcher_starts = []
        original_watcher = sse_module._poll_for_shutdown

        async def tracking_watcher():
            """Track when watcher is started."""
            watcher_starts.append(True)
            await original_watcher()

        sse_module._poll_for_shutdown = tracking_watcher

        try:
            num_connections = 10

            # Simulate 10 SSE connections on the same event loop.
            # create_task() gives each its own context, as a real ASGI server does
            for _ in range(num_connections):
                asyncio.create_task(EventSourceResponse._listen_for_exit_signal())

            await asyncio.sleep(0.1)

            assert len(watcher_starts) == 1, (
                f"Issue #152: {len(watcher_starts)} watchers started for "
                f"{num_connections} connections. Expected 1 shared watcher."
            )
        finally:
            sse_module._poll_for_shutdown = original_watcher

    async def test_watcher_broadcasts_to_all_events(self):
        """Verify that one watcher can signal multiple waiting tasks.

        This test also serves as coverage for test_issue132.py's broadcast test.
        """
        import sse_starlette.sse as sse_module

        # Create multiple waiting tasks (simulating multiple SSE connections)
        tasks = [
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            for _ in range(5)
        ]
        await asyncio.sleep(0.05)
        assert not any(task.done() for task in tasks)

        # Trigger shutdown
        sse_module.AppStatus.should_exit = True

        # Wait for watcher to broadcast
        await asyncio.sleep(WATCHER_DETECT_TIMEOUT)

        # All tasks should have been woken up
        for i, task in enumerate(tasks):
            assert task.done(), f"Task {i} was not signaled by watcher"

    async def test_rapid_ensure_calls_spawn_single_watcher(self):
        """Many connections opened at once don't spawn multiple watchers."""
        import sse_starlette.sse as sse_module

        watcher_starts = []
        original_watcher = sse_module._poll_for_shutdown

        async def tracking_watcher():
            watcher_starts.append(True)
            await original_watcher()

        sse_module._poll_for_shutdown = tracking_watcher

        try:
            # Rapid-fire 100 calls
            for _ in range(100):
                asyncio.create_task(EventSourceResponse._listen_for_exit_signal())

            await asyncio.sleep(0.1)

            assert len(watcher_starts) == 1, (
                f"Rapid calls spawned {len(watcher_starts)} watchers, expected 1"
            )
        finally:
            sse_module._poll_for_shutdown = original_watcher

    async def test_event_removal_during_broadcast_is_safe(self):
        """A connection that leaves before the broadcast doesn't affect the others.

        They wait for the same task, which must survive the cancellation of one.
        """
        import sse_starlette.sse as sse_module

        tasks = [
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            for _ in range(3)
        ]
        await asyncio.sleep(0.05)

        # Cancel one task before shutdown triggers broadcast
        tasks[1].cancel()
        await asyncio.sleep(0.05)
        assert not tasks[0].done() and not tasks[2].done()

        # Trigger shutdown
        sse_module.AppStatus.should_exit = True
        await asyncio.sleep(WATCHER_DETECT_TIMEOUT)

        # Remaining tasks should be woken up
        assert tasks[0].done(), "Task 0 should be done"
        assert tasks[2].done(), "Task 2 should be done"

    async def test_watcher_cleanup_allows_restart(self):
        """After watcher exits, a new connection can start a new watcher."""
        import sse_starlette.sse as sse_module

        watcher_starts = []
        original_watcher = sse_module._poll_for_shutdown

        async def tracking_watcher():
            watcher_starts.append(True)
            await original_watcher()

        sse_module._poll_for_shutdown = tracking_watcher

        try:
            # First watcher
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            await asyncio.sleep(0.05)
            assert len(watcher_starts) == 1

            # Trigger shutdown to exit first watcher
            sse_module.AppStatus.should_exit = True
            await asyncio.sleep(WATCHER_DETECT_TIMEOUT)  # Wait for watcher to exit

            # Reset for second round
            sse_module.AppStatus.should_exit = False

            # Second watcher should be allowed to start
            asyncio.create_task(EventSourceResponse._listen_for_exit_signal())
            await asyncio.sleep(0.05)

            assert len(watcher_starts) == 2, (
                f"Expected watcher to restart after cleanup (2 sequential spawns), "
                f"got {len(watcher_starts)}"
            )
        finally:
            sse_module._poll_for_shutdown = original_watcher
