"""Server-Sent Events response for Starlette / FastAPI.

Intentional divergence from ``starlette.responses.StreamingResponse``
--------------------------------------------------------------------

``EventSourceResponse`` is modelled on Starlette's ``StreamingResponse`` and
re-syncs most of its behaviour (WebSocket denial, ``collapse_excgroups()``
around the task group, ``memoryview`` chunk handling). The following points
are deliberate divergences — DO NOT "fix" them without reading the rationale:

1. ASGI ``spec_version >= 2.4`` fast path is NOT adopted.
   Upstream short-circuits to ``await stream_response(send)`` and converts
   ``OSError`` into ``ClientDisconnect``, skipping ``listen_for_disconnect``.
   We keep ``_listen_for_disconnect`` running because it
     (a) records the ``http.disconnect`` message that
         ``client_close_handler_callable`` is then called with,
     (b) ends the response as soon as ``http.disconnect`` arrives, even on an
         idle stream; the fast path notices a disconnect only when a send fails.
   Adopting the upstream fast path would regress both features.

2. ``_wrap_websocket_denial_send`` is inlined in this module rather than
   inherited from ``starlette.responses.Response``. The helper landed on
   Starlette ``main`` after our minimum pin (``starlette>=0.41.3``); inline
   until the floor moves past the release that contains it.

3. ``collapse_excgroups()`` is vendored in ``sse_starlette._utils`` rather
   than imported from ``starlette._utils`` (private module).

4. HEAD is answered with headers and an empty body; the stream never starts
   (Issue #218). Upstream ``StreamingResponse`` streams on HEAD too, which is
   harmless for finite bodies but never completes for an endless SSE
   generator, wedging keep-alive connections. Same contract as Starlette's
   ``FileResponse``: headers match GET, the background task still runs, and
   neither the iterator nor ``data_sender_callable`` is touched.
"""

import asyncio
import logging
import signal
import weakref
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Union,
)

import anyio
from starlette.background import BackgroundTask
from starlette.concurrency import iterate_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import Receive, Scope, Send, Message

from sse_starlette._utils import collapse_excgroups
from sse_starlette.event import ServerSentEvent, ensure_bytes


logger = logging.getLogger(__name__)


def _get_uvicorn_server():
    """
    Try to get uvicorn Server instance via signal handler introspection.

    When uvicorn registers signal handlers, they're bound methods on the Server instance.
    We can retrieve the Server from the handler's __self__ attribute.

    Returns None if:
    - Not running under uvicorn
    - Signal handler isn't a bound method
    - Any introspection fails
    """
    try:
        handler = signal.getsignal(signal.SIGTERM)
        if hasattr(handler, "__self__"):
            server = handler.__self__
            if hasattr(server, "should_exit"):
                return server
    except Exception:
        pass
    return None


def _shutdown_requested() -> bool:
    """
    Check both shutdown sources:
    1. AppStatus.should_exit - set when our monkey-patch works, or manually
    2. uvicorn Server.should_exit - via signal handler introspection (Issue #132 fix)
    """
    if AppStatus.should_exit:
        return True
    if not AppStatus.enable_automatic_graceful_drain:
        return False
    # Issue #211: look the server up on every poll, a poll task can outlive the server it
    # first saw. uvicorn restores the SIGTERM handler only after serve() returns, so a
    # draining server is still found here.
    # Do NOT copy its flag into the process-global AppStatus.should_exit; nothing resets
    # it, so every later server in the process would be cancelled.
    server = _get_uvicorn_server()
    return server is not None and server.should_exit


async def _poll_for_shutdown() -> None:
    while not _shutdown_requested():
        await anyio.sleep(0.5)


class _Watcher:
    """The one poll task of an event loop, and the streams that wait for it."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.waiters: set[anyio.Event] = set()
        self.task = loop.create_task(_poll_for_shutdown())
        # Not a `finally` in the task: a task cancelled before its first step skips it.
        # The callback also keeps the watcher alive as long as the task runs.
        self.task.add_done_callback(self._wake_all)

    def _wake_all(self, _: asyncio.Task[None]) -> None:
        for event in self.waiters:
            event.set()

    async def wait(self) -> None:
        # Not `asyncio.wait({self.task})`: it adds a callback to the task per stream, and
        # removing one scans them all, so a mass disconnect would take quadratic time.
        event = anyio.Event()
        self.waiters.add(event)
        try:
            await event.wait()
        finally:
            self.waiters.discard(event)


# The watcher of each event loop (Issue #152). Keyed by loop because a task belongs
# to its loop: never await a task of another loop (Issue #140).
# Both references are weak: the task refers to its loop, so a strong one would keep the
# key alive, and a closed loop would never be freed.
_watchers: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.ref[_Watcher]
] = weakref.WeakKeyDictionary()


def _wrap_websocket_denial_send(send: Send) -> Send:
    """Mirror of ``starlette.responses.Response._wrap_websocket_denial_send``.

    Divergence #2 (see module docstring): inlined because the helper landed
    on Starlette ``main`` (commit 9ee9519) after our minimum pin
    ``starlette>=0.41.3``. Drop this once the floor moves past the release
    that contains it.
    """

    async def wrapped(message: Message) -> None:
        message_type = message["type"]
        if message_type in {"http.response.start", "http.response.body"}:
            message = {**message, "type": "websocket." + message_type}
        await send(message)

    return wrapped


class SendTimeoutError(TimeoutError):
    pass


class AppStatus:
    """Helper to capture a shutdown signal from Uvicorn so we can gracefully terminate SSE streams."""

    should_exit = False
    enable_automatic_graceful_drain = True
    original_handler: Optional[Callable] = None

    @staticmethod
    def disable_automatic_graceful_drain():
        """
        Prevent automatic SSE stream termination on server shutdown.

        WARNING: When disabled, you MUST set AppStatus.should_exit = True
        at some point during shutdown, or streams will never close and the
        server will hang indefinitely (or until uvicorn's graceful shutdown
        timeout expires).
        """
        AppStatus.enable_automatic_graceful_drain = False

    @staticmethod
    def enable_automatic_graceful_drain_mode():
        """
        Re-enable automatic SSE stream termination on server shutdown.

        This restores the default behavior where SIGTERM triggers immediate
        stream draining. Call this to undo a previous call to
        disable_automatic_graceful_drain().
        """
        AppStatus.enable_automatic_graceful_drain = True

    @staticmethod
    def handle_exit(*args, **kwargs):
        if AppStatus.enable_automatic_graceful_drain:
            AppStatus.should_exit = True
        if AppStatus.original_handler is not None:
            AppStatus.original_handler(*args, **kwargs)


try:
    from uvicorn.main import Server

    AppStatus.original_handler = Server.handle_exit
    Server.handle_exit = AppStatus.handle_exit
except ImportError:
    logger.debug(
        "Uvicorn not installed. Graceful shutdown on server termination disabled."
    )

Content = Union[str, bytes, dict, ServerSentEvent, Any]
SyncContentStream = Iterable[Content]
AsyncContentStream = AsyncIterable[Content]
ContentStream = Union[AsyncContentStream, SyncContentStream]


class _SyncContentAdapter:
    """Keep the iterator that Starlette's thread-pool adapter consumes."""

    def __init__(self, content: SyncContentStream) -> None:
        self._content = content
        self._iterator: Optional[Iterator[Content]] = None

    def __iter__(self) -> Iterator[Content]:
        self._iterator = iter(self._content)
        return self._iterator

    async def close_iterator(self) -> None:
        close = getattr(self._content, "close", None) or getattr(
            self._iterator, "close", None
        )
        if close is not None:
            # Cleanup must start even when every regular worker is occupied by next().
            with anyio.CancelScope(shield=True):
                try:
                    await anyio.to_thread.run_sync(
                        close, limiter=anyio.CapacityLimiter(1)
                    )
                except Exception:
                    logger.exception("Error closing sync iterator")


class EventSourceResponse(Response):
    """Streaming response implementing the SSE (Server-Sent Events) specification.

    Args:
        content: Async or synchronous iterable yielding SSE event data.
        status_code: HTTP status code. Default: 200.
        headers: Additional HTTP headers.
        media_type: Response media type. Default: "text/event-stream".
        background: Background task to run after response completes.
        ping: Ping interval in seconds. Default: 15. Set to 0 to disable
            keep-alive pings entirely (no ping task is started).
        sep: Line separator for SSE messages ("\\r\\n", "\\r", or "\\n").
        ping_message_factory: Callable returning custom ping ServerSentEvent.
        data_sender_callable: Async callable for push-based data sending.
        send_timeout: Timeout in seconds for each send of the response headers, an
            event, a heartbeat or the closing body. Middleware time counts against
            it. Must be > 0; ``None`` means no limit.
        client_close_handler_callable: Async callback awaited with the
            ``http.disconnect`` message as soon as it arrives. The stream is
            cancelled first, so nothing more is pulled or sent, and the handler runs
            beside its teardown; neither waits for the other. Nothing but
            ``close_handler_timeout`` cuts the handler short: not a sibling task, not
            shutdown, not a cancellation from outside. The handler must not hand
            items to the stream: nothing takes them any more.
        shutdown_event: Optional ``anyio.Event`` set by the library when server
            shutdown is detected. Generators can watch this event to send farewell
            messages and exit cooperatively instead of receiving CancelledError.
        shutdown_grace_period: Seconds to wait after setting ``shutdown_event``
            before force-cancelling the generator. Must be >= 0. Should be less
            than your ASGI server's graceful shutdown timeout. Default: 0
            (immediate cancel, identical to pre-v3.3.0 behavior).
        cleanup_timeout: Seconds to wait for the body iterator's ``aclose()``, which
            runs once the stream has ended for any reason. On expiry the cleanup is
            cancelled, a warning is logged and the original interruption continues.
            Must be >= 0; ``None`` means no limit. Only cleanup that can be cancelled
            is bounded: a nested shield or a blocking call can still hang.
            Disconnect and shutdown wait for it too, so ``shutdown_grace_period`` plus
            ``cleanup_timeout`` should fit within the server's graceful shutdown
            timeout. A synchronous iterable's or iterator's ``close()`` runs in a
            worker after every stream, including a successful one. This timeout does
            not limit it; give any blocking I/O in ``close()`` its own timeout.
            Default: ``DEFAULT_CLEANUP_TIMEOUT``.
        close_handler_timeout: Seconds to wait for
            ``client_close_handler_callable``. On expiry the handler is cancelled and
            a warning is logged. Must be >= 0; ``None`` means no limit. The handler
            runs beside the iterator close, so a disconnect waits for the longer of
            the two, not for their sum. Default: ``DEFAULT_CLOSE_HANDLER_TIMEOUT``.
    """

    # On the class, because FastAPI reads it there to document a response_class.
    media_type = "text/event-stream"

    DEFAULT_PING_INTERVAL = 15
    DEFAULT_SEPARATOR = "\r\n"
    DEFAULT_CLEANUP_TIMEOUT = 30.0
    DEFAULT_CLOSE_HANDLER_TIMEOUT = 5.0

    def __init__(
        self,
        content: ContentStream,
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
        media_type: str = "text/event-stream",
        background: Optional[BackgroundTask] = None,
        ping: Optional[Union[int, float]] = None,
        sep: Optional[str] = None,
        ping_message_factory: Optional[Callable[[], ServerSentEvent]] = None,
        data_sender_callable: Optional[
            Callable[[], Coroutine[None, None, None]]
        ] = None,
        send_timeout: Optional[float] = None,
        client_close_handler_callable: Optional[
            Callable[[Message], Awaitable[None]]
        ] = None,
        shutdown_event: Optional[anyio.Event] = None,
        shutdown_grace_period: float = 0,
        cleanup_timeout: Optional[float] = DEFAULT_CLEANUP_TIMEOUT,
        close_handler_timeout: Optional[float] = DEFAULT_CLOSE_HANDLER_TIMEOUT,
    ) -> None:
        # Validate separator
        if sep not in (None, "\r\n", "\r", "\n"):
            raise ValueError(f"sep must be one of: \\r\\n, \\r, \\n, got: {sep}")
        self.sep = sep or self.DEFAULT_SEPARATOR

        # If content is sync, wrap it for async iteration.
        self._sync_content: Optional[_SyncContentAdapter] = None
        if isinstance(content, AsyncIterable):
            self.body_iterator = content
        else:
            self._sync_content = _SyncContentAdapter(content)
            self.body_iterator = iterate_in_threadpool(self._sync_content)

        self.status_code = status_code
        self.media_type = self.media_type if media_type is None else media_type
        self.background = background
        self.data_sender_callable = data_sender_callable
        # anyio cancels a scope whose deadline has already passed as it is entered,
        # so a send_timeout of 0 or less would fail every send.
        # Here and below, "not x > 0" instead of "x <= 0" also rejects NaN, for which
        # every comparison is False.
        if send_timeout is not None and not send_timeout > 0:
            raise ValueError("send_timeout must be > 0")
        self.send_timeout = send_timeout

        # Build SSE-specific headers.
        _headers = MutableHeaders()
        if headers is not None:  # pragma: no cover
            _headers.update(headers)

        # "The no-store response directive indicates that any caches of any kind (private or shared)
        # should not store this response."
        # -- https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Cache-Control
        # allow cache control header to be set by user to support fan out proxies
        # https://www.fastly.com/blog/server-sent-events-fastly

        _headers.setdefault("Cache-Control", "no-store")
        # mandatory for servers-sent events headers
        _headers["Connection"] = "keep-alive"
        _headers["X-Accel-Buffering"] = "no"
        self.init_headers(_headers)

        self.ping_interval = self.DEFAULT_PING_INTERVAL if ping is None else ping
        self.ping_message_factory = ping_message_factory

        self.client_close_handler_callable = client_close_handler_callable
        # The handler runs shielded (see _run_close_handler), so like the shielded
        # aclose() it needs a deadline of its own. Not cleanup_timeout: that one is
        # released as the budget of the iterator close, where 0 means "do not wait",
        # and 0 here would cancel every handler at its first await.
        if close_handler_timeout is not None and not close_handler_timeout >= 0:
            raise ValueError("close_handler_timeout must be >= 0")
        self._close_handler_timeout = close_handler_timeout

        # Cooperative shutdown (Issue #167): Allow generators to send farewell
        # events before force-cancellation. The grace period should be less than
        # your ASGI server's graceful shutdown timeout (e.g. uvicorn's
        # --timeout-graceful-shutdown), otherwise the process is killed before
        # the grace period expires.
        if not shutdown_grace_period >= 0:
            raise ValueError("shutdown_grace_period must be >= 0")
        self._shutdown_event = shutdown_event
        self._shutdown_grace_period = shutdown_grace_period

        # Issue #217: nothing outside a shield can cancel it, so the shielded
        # aclose() in _close_body_iterator needs its own deadline.
        if cleanup_timeout is not None and not cleanup_timeout >= 0:
            raise ValueError("cleanup_timeout must be >= 0")
        self._cleanup_timeout = cleanup_timeout
        # Cancel scope of the race of the response tasks, set by __call__.
        self._race_scope: Optional[anyio.CancelScope] = None
        # Set once _stream_response has entered the body; None if it never got there.
        self._entered_iterator: Optional[AsyncIterator[Any]] = None

        self.active = True
        # Response lifecycle, so a stream cut short by the exit signal can still be
        # ended with the closing empty body. _send_interrupted marks a send that never
        # returned (stalled peer, timeout, send error): the transport is then in an
        # unknown state and another send could block shutdown, so none is attempted.
        self._response_started = False
        self._response_complete = False
        self._disconnect_message: Optional[Message] = None
        self._send_interrupted = False
        # https://github.com/sysid/sse-starlette/pull/55#issuecomment-1732374113
        self._send_lock = anyio.Lock()

    @property
    def ping_interval(self) -> Union[int, float]:
        return self._ping_interval

    @ping_interval.setter
    def ping_interval(self, value: Union[int, float]) -> None:
        if not isinstance(value, (int, float)):
            raise TypeError("ping interval must be int or float")
        if not value >= 0:
            raise ValueError("ping interval must be >= 0 (0 disables ping)")
        self._ping_interval = value

    def enable_compression(self, force: bool = False) -> None:
        raise NotImplementedError("Compression is not supported for SSE streams.")

    async def _send_with_timeout(self, send: Send, message: Message) -> None:
        """Send one ASGI message, applying the response's per-send timeout."""
        # Rule: once the race is cancelled, no new send may start. The race is the
        # task group in __call__ whose first finished task cancels the others;
        # self._race_scope is its cancel scope.
        #
        # The cancellation alone does not enforce it. anext() of a sync iterator
        # returns its item even after the race is cancelled (the worker thread is
        # shielded), so the next await to see the cancellation would be send(). A
        # server may also answer a send to a gone client with OSError before any
        # checkpoint, and that error, not the cancellation, then leaves the task.
        #
        # The guard sits before the try: when it raises, no send has started, so
        # _send_interrupted stays False and the closing frame can still go out.
        # checkpoint_if_cancelled() alone would be correct, but it is a coroutine
        # call per event and cost a fifth of the send path; reading the plain bool
        # self._race_scope.cancel_called first skips it while the stream runs.
        if self._race_scope is not None and self._race_scope.cancel_called:
            await anyio.lowlevel.checkpoint_if_cancelled()
        try:
            with anyio.move_on_after(self.send_timeout) as cancel_scope:
                await send(message)
        except BaseException:
            self._send_interrupted = True
            raise

        if cancel_scope and cancel_scope.cancel_called:
            self._send_interrupted = True
            raise SendTimeoutError()

    async def _close_content(self) -> None:
        try:
            await self._close_body_iterator()
        finally:
            # Closing Starlette's async adapter does not close its source.
            if self._sync_content is not None:
                await self._sync_content.close_iterator()

    async def _close_body_iterator(self) -> None:
        """Close the body once, after every task of the race has finished.

        Runs on every end of the stream: normal end, client disconnect, shutdown,
        encoding or send failure, and cancellation from outside, including one that
        lands during the start send. Encoding and send failures leave an async
        generator suspended at yield; cancellation finalizes it but leaves e.g. an
        AnyIO memory receive stream open, so an external producer would never learn
        the client is gone. Closing only after the race group has exited means a
        ``data_sender_callable`` producer has finished its cancel handler before its
        stream is closed under it, and nothing can race with ``__anext__``. The
        iterable's own aclose() comes first because it may release more than the
        iterator.
        """
        aclose = getattr(self.body_iterator, "aclose", None) or getattr(
            self._entered_iterator, "aclose", None
        )
        if aclose is None:
            return
        with anyio.move_on_after(self._cleanup_timeout, shield=True) as cleanup_scope:
            try:
                await aclose()
            except Exception:
                logger.exception("Error closing body iterator")
        # cancel_called, not cancelled_caught: a generator that swallows the
        # cancellation has still had its cleanup cut short.
        if cleanup_scope.cancel_called:
            logger.warning(
                "Body iterator cleanup cancelled after %s seconds",
                self._cleanup_timeout,
            )

    async def _stream_response(self, send: Send) -> None:
        """Send out SSE data to the client as it becomes available in the iterator."""
        # _ping sends nothing before the headers are out, so no heartbeat can time out
        # on a peer that stalls here: this send needs the timeout itself.
        await self._send_with_timeout(
            send,
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            },
        )
        self._response_started = True

        # Keep the iterator actually entered: __aiter__() of an iterable may return a
        # new object, and only that object holds the running generator, so
        # _close_body_iterator() needs it. anext(), not `async for`, because that
        # would call __aiter__() on it a second time.
        iterator = self._entered_iterator = aiter(self.body_iterator)
        while True:
            try:
                data = await anext(iterator)
            except StopAsyncIteration:
                break
            chunk = ensure_bytes(data, self.sep)
            logger.debug("chunk: %s", chunk)
            await self._send_with_timeout(
                send,
                {"type": "http.response.body", "body": chunk, "more_body": True},
            )

        async with self._send_lock:
            # Flip `active` only after the closing send returns. If it flipped first,
            # _listen_for_disconnect could wake on any non-disconnect message during
            # that send, see active=False, return, and cancel_on_finish would cancel
            # the closing send itself.
            await self._send_with_timeout(
                send, {"type": "http.response.body", "body": b"", "more_body": False}
            )
            self._response_complete = True
            self.active = False

    async def _listen_for_disconnect(self, receive: Receive) -> None:
        """Watch for a disconnect message from the client.

        Divergence #1 (see module docstring): kept unconditionally instead of
        adopting Starlette's ASGI 2.4 ``OSError → ClientDisconnect`` fast path,
        because this loop is the only way to notice a disconnect on an idle
        stream.

        It only records the message; ``__call__`` then starts
        ``_run_close_handler`` and cancels the stream.
        """
        while self.active:
            message = await receive()
            if message["type"] == "http.disconnect":
                self.active = False
                self._disconnect_message = message
                logger.debug("Got event: http.disconnect. Stop streaming.")
                break

    async def _run_close_handler(self) -> None:
        """Await ``client_close_handler_callable`` if the client has disconnected.

        ``__call__`` runs two nested task groups. The inner one, the race, holds the
        response tasks; the first to finish cancels the others. The outer one holds
        only this handler, which the disconnect listener starts there.

        Nothing but ``close_handler_timeout`` stops the handler:

        - It is outside the race, so neither a finished response task nor the exit
          signal cancels it.
        - It is shielded, because the outer group is still cancelled when a race
          task raises or the server cancels the request.
        - So the timeout is the only limit left; without it a hung handler would
          hold the response open forever.

        Why the outer group, and not one of the two obvious places:

        - After the race: a sync iterator blocked in its worker thread, e.g. on
          ``queue.get()``, keeps the race from exiting, because anyio waits for the
          thread. If the handler is what would put the stop item into that queue,
          it never starts, and the iterator never wakes: deadlock.
        - Inside the race, as up to 3.8.0: the race then exits only after the
          handler returns, and ``_close_body_iterator()`` runs only after the race.
          If the handler waits for a producer that stops only once the iterator is
          closed, both wait for each other until ``close_handler_timeout`` fires.

        In the outer group the handler runs beside both the race teardown and the
        iterator close, so neither waits for the other.
        """
        if self._disconnect_message is None or not self.client_close_handler_callable:
            return
        with anyio.move_on_after(
            self._close_handler_timeout, shield=True
        ) as handler_scope:
            await self.client_close_handler_callable(self._disconnect_message)
        # cancel_called, not cancelled_caught: a handler that swallows the
        # cancellation has still been cut short.
        if handler_scope.cancel_called:
            logger.warning(
                "client_close_handler_callable cancelled after %s seconds",
                self._close_handler_timeout,
            )

    @staticmethod
    async def _listen_for_exit_signal() -> None:
        """Wait for the one poll task of this event loop."""
        if _shutdown_requested():
            return  # the shared task may be asleep: do not wait for its next poll

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Not asyncio (e.g. trio): there is no loop to share a task on
            await _poll_for_shutdown()
            return

        ref = _watchers.get(loop)
        watcher = ref() if ref is not None else None
        if watcher is None or watcher.task.done():
            watcher = _Watcher(loop)
            _watchers[loop] = weakref.ref(watcher)
        await watcher.wait()

    async def _listen_for_exit_signal_with_grace(self) -> None:
        """Wait for shutdown signal, then optionally give generator a grace period.

        Issue #167: When a shutdown_event is provided, the library sets it before
        returning, giving the generator a chance to send farewell events and exit
        cooperatively. The shutdown_grace_period controls how long to wait before
        force-cancelling via task group cancellation.
        """
        await self._listen_for_exit_signal()

        # Signal the user's generator that shutdown is happening
        if self._shutdown_event:
            self._shutdown_event.set()

        # Grace period: let generator finish naturally before force-cancel
        if self._shutdown_grace_period > 0:
            with anyio.move_on_after(self._shutdown_grace_period):
                while self.active:
                    await anyio.sleep(0.1)

    async def _ping(self, send: Send) -> None:
        """Periodically send ping messages to keep the connection alive on proxies.
        - frequency ca every 15 seconds.
        - Alternatively one can send periodically a comment line (one starting with a ':' character)

        Invariant (Issue #206): must NOT be started when ``ping_interval == 0``
        (ping disabled), because ``anyio.sleep(0)`` is a bare checkpoint and the
        loop would busy-spin, flooding the client with pings and contending for
        ``_send_lock`` with the data stream. ``__call__`` skips the task instead
        of returning early here, since ``_ping`` runs under ``cancel_on_finish``
        and any return would tear down the whole response.
        """
        while self.active:
            await anyio.sleep(self._ping_interval)
            # Middleware may suspend before forwarding http.response.start.
            # A heartbeat must not reach the server ahead of the headers.
            if not self._response_started:
                continue
            sse_ping = (
                self.ping_message_factory()
                if self.ping_message_factory
                else ServerSentEvent(
                    comment=f"ping - {datetime.now(timezone.utc)}", sep=self.sep
                )
            )
            ping_bytes = ensure_bytes(sse_ping, self.sep)
            logger.debug("ping: %s", ping_bytes)

            async with self._send_lock:
                if self.active:
                    # A SendTimeoutError raised here deliberately does NOT
                    # aclose() the body iterator, unlike _stream_response. When a
                    # heartbeat times out, _stream_response is normally suspended
                    # inside body_iterator.__anext__(), where ag_running_async is
                    # set, so aclose() would raise "RuntimeError: aclose():
                    # asynchronous generator is already running" (verified).
                    # Propagating instead lets the task group cancel
                    # _stream_response, which throws into the suspended
                    # __anext__ and runs the generator's finally block -- see
                    # test_ping_whenSendTimesOut_thenTearsDownResponseAndRunsCleanup.
                    await self._send_with_timeout(
                        send,
                        {
                            "type": "http.response.body",
                            "body": ping_bytes,
                            "more_body": True,
                        },
                    )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Entrypoint for Starlette's ASGI contract.

        A HEAD request gets headers and an empty body, no stream. Any other request
        runs the race, a task group of:

        - ``_stream_response``: sends the events, then the closing empty body
        - ``_ping``: sends keep-alive comments; not started if ``ping_interval`` is 0
        - ``_listen_for_exit_signal_with_grace``: waits for server shutdown
        - ``_listen_for_disconnect``: waits for the client to go away
        - ``data_sender_callable``, if given: the user's producer

        Every task but ``data_sender_callable`` cancels the race when it returns, so
        the first of them to finish stops all the others wherever they are. Work
        that must run to completion therefore lives outside the race:

        - ``client_close_handler_callable`` runs in an outer task group, shielded.
          The disconnect listener schedules it as it cancels the race, so it runs
          beside the teardown below; see ``_run_close_handler``.
        - Once the race has exited, the body iterator is closed.
        - Leaving the outer group then waits for the handler, if it still runs.
        - If the exit signal stopped the stream before its closing empty body, that
          body is sent now; not after a disconnect or an interrupted send.
        - Last, the background task runs, if one is set.

        The last two steps are skipped when the race or the close handler raised:
        the error leaves ``__call__`` before them.
        """
        # WebSocket denial parity with Starlette's StreamingResponse: a
        # streaming response on a websocket scope must wrap send so message
        # types become ``websocket.http.response.*``.
        if scope["type"] == "websocket":
            send = _wrap_websocket_denial_send(send)

        # HEAD must not open a stream (Issue #218, divergence #4 in the
        # module docstring).
        #
        # Starlette adds HEAD to every GET route, so an SSE endpoint also
        # answers HEAD. Streaming on HEAD never completes: the ASGI server
        # discards the body bytes but still waits for ``more_body=False``,
        # which the stream only sends once the generator ends. The response
        # therefore hangs for the client, and the handler, its session and
        # its socket leak.
        #
        # Starlette's FileResponse answers HEAD the same way -- headers and
        # an empty body -- and both Response and FileResponse still run the
        # background task, so this follows the same contract.
        if scope["type"] == "http" and scope["method"].upper() == "HEAD":
            try:
                await self._send_with_timeout(
                    send,
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    },
                )
                await self._send_with_timeout(
                    send,
                    {"type": "http.response.body", "body": b"", "more_body": False},
                )
            finally:
                # The endpoint may have opened a resource before constructing
                # the response, even though HEAD never enters the iterator.
                await self._close_content()
            if self.background is not None:
                await self.background()
            return

        # collapse_excgroups parity with Starlette's StreamingResponse: anyio
        # v4 wraps task-group failures in ExceptionGroup; user middleware
        # expects the bare exception.
        with collapse_excgroups():
            # Outer group: holds at most one task, the close handler, which the
            # disconnect listener starts here. Outside the race, the handler runs
            # beside the race teardown and the iterator close in the finally below,
            # so neither waits for the other. Awaiting it after the race or inside
            # it deadlocks; _run_close_handler explains both cases.
            async with anyio.create_task_group() as handler_group:
                # Collapsed here too: an error of the race and one of the handler
                # then leave __call__ side by side in one group, not nested.
                with collapse_excgroups():
                    try:
                        async with anyio.create_task_group() as task_group:
                            self._race_scope = task_group.cancel_scope

                            # https://trio.readthedocs.io/en/latest/reference-core.html#custom-supervisors
                            async def cancel_on_finish(
                                coro: Callable[[], Awaitable[None]],
                            ):
                                await coro()
                                task_group.cancel_scope.cancel()

                            # noinspection async-call
                            task_group.start_soon(
                                cancel_on_finish, lambda: self._stream_response(send)
                            )
                            # ping_interval == 0 disables keep-alive pings entirely (#206)
                            if self._ping_interval > 0:
                                # noinspection async-call
                                task_group.start_soon(
                                    cancel_on_finish, lambda: self._ping(send)
                                )
                            # noinspection async-call
                            task_group.start_soon(
                                cancel_on_finish,
                                self._listen_for_exit_signal_with_grace,
                            )

                            if self.data_sender_callable:
                                # noinspection async-call
                                task_group.start_soon(self.data_sender_callable)

                            async def listen_for_disconnect() -> None:
                                await self._listen_for_disconnect(receive)
                                # No await up to the cancel in cancel_on_finish: the
                                # stream is cancelled before the handler's first
                                # step, so nothing more is pulled from the generator
                                # or sent to the gone client meanwhile.
                                # noinspection async-call
                                handler_group.start_soon(self._run_close_handler)

                            # Wait for the client to disconnect last
                            # noinspection async-call
                            task_group.start_soon(
                                cancel_on_finish, listen_for_disconnect
                            )
                    finally:
                        await self._close_content()

        # The exit signal cancels _stream_response while it waits for the next event,
        # before it sends the closing body. Without one the ASGI server sees a started
        # response that never finished: uvicorn logs "ASGI callable returned without
        # completing response" and the client gets a truncated chunked body instead
        # of a clean end of stream.
        if (
            self._response_started
            and not self._response_complete
            and self._disconnect_message is None
            and not self._send_interrupted
        ):
            try:
                await self._send_with_timeout(
                    send,
                    {"type": "http.response.body", "body": b"", "more_body": False},
                )
                self._response_complete = True
            except OSError:
                # Best effort during shutdown: ASGI 2.4 servers raise OSError when the
                # peer has already gone, and SendTimeoutError is an OSError too.
                pass

        if self.background is not None:
            await self.background()
