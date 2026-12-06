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
     (a) invokes ``client_close_handler_callable`` on disconnect,
     (b) flips ``self.active = False`` so ``_ping`` and the cooperative
         shutdown grace loop exit promptly.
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
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncIterable,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    Optional,
    Set,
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


@dataclass
class _ShutdownState:
    """Per-thread state for shutdown coordination.

    Issue #152 fix: Uses threading.local() instead of ContextVar to ensure
    one watcher per thread rather than one per async context.
    """

    events: Set[anyio.Event] = field(default_factory=set)
    watcher_started: bool = False


# Each thread gets its own shutdown state (one event loop per thread typically)
_thread_state = threading.local()


def _get_shutdown_state() -> _ShutdownState:
    """Get or create shutdown state for the current thread."""
    state = getattr(_thread_state, "shutdown_state", None)
    if state is None:
        state = _ShutdownState()
        _thread_state.shutdown_state = state
    return state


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


async def _shutdown_watcher() -> None:
    """
    Poll for shutdown and broadcast to all events in this context.

    One watcher runs per thread (event loop). Checks two shutdown sources:
    1. AppStatus.should_exit - set when our monkey-patch works
    2. uvicorn Server.should_exit - via signal handler introspection (Issue #132 fix)

    When either becomes True, signals all registered events.
    """
    state = _get_shutdown_state()

    try:
        while True:
            # Re-resolve each poll (Issue #211): a watcher can outlive the server it
            # first saw. uvicorn restores the SIGTERM handler only after serve()
            # returns, so a draining server is still found here.
            uvicorn_server = _get_uvicorn_server()
            # Check our flag (monkey-patch worked or manually set)
            if AppStatus.should_exit:
                break
            # Check uvicorn's flag directly (monkey-patch failed - Issue #132).
            # Issue #211: do NOT copy it into the process-global AppStatus.should_exit;
            # nothing resets it, so every later server in the process would be cancelled.
            if (
                AppStatus.enable_automatic_graceful_drain
                and uvicorn_server is not None
                and uvicorn_server.should_exit
            ):
                break
            await anyio.sleep(0.5)

        # Shutdown detected - broadcast to all waiting events
        for event in list(state.events):
            event.set()
    finally:
        # Allow watcher to be restarted if loop is reused
        state.watcher_started = False


def _ensure_watcher_started_on_this_loop() -> None:
    """Ensure the shutdown watcher is running for this thread (event loop)."""
    state = _get_shutdown_state()
    if not state.watcher_started:
        state.watcher_started = True
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_shutdown_watcher())
        except RuntimeError:
            # No running loop - shouldn't happen in normal use
            state.watcher_started = False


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
SyncContentStream = Iterator[Content]
AsyncContentStream = AsyncIterable[Content]
ContentStream = Union[AsyncContentStream, SyncContentStream]


class EventSourceResponse(Response):
    """Streaming response implementing the SSE (Server-Sent Events) specification.

    Args:
        content: Async iterable or sync iterator yielding SSE event data.
        status_code: HTTP status code. Default: 200.
        headers: Additional HTTP headers.
        media_type: Response media type. Default: "text/event-stream".
        background: Background task to run after response completes.
        ping: Ping interval in seconds. Default: 15. Set to 0 to disable
            keep-alive pings entirely (no ping task is started).
        sep: Line separator for SSE messages ("\\r\\n", "\\r", or "\\n").
        ping_message_factory: Callable returning custom ping ServerSentEvent.
        data_sender_callable: Async callable for push-based data sending.
        send_timeout: Timeout in seconds for individual data or heartbeat sends.
        client_close_handler_callable: Async callback on client disconnect.
        shutdown_event: Optional ``anyio.Event`` set by the library when server
            shutdown is detected. Generators can watch this event to send farewell
            messages and exit cooperatively instead of receiving CancelledError.
        shutdown_grace_period: Seconds to wait after setting ``shutdown_event``
            before force-cancelling the generator. Must be >= 0. Should be less
            than your ASGI server's graceful shutdown timeout. Default: 0
            (immediate cancel, identical to pre-v3.3.0 behavior).
        cleanup_timeout: Seconds to wait for the body iterator's ``aclose()`` after
            an encoding failure or an interrupted send. On expiry the cleanup is
            cancelled, a warning is logged and the original interruption continues.
            Must be >= 0; ``None`` means no limit. Only cleanup that can be cancelled
            is bounded: a nested shield or a blocking call can still hang.
            Default: ``DEFAULT_CLEANUP_TIMEOUT``.
    """

    DEFAULT_PING_INTERVAL = 15
    DEFAULT_SEPARATOR = "\r\n"
    DEFAULT_CLEANUP_TIMEOUT = 30.0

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
    ) -> None:
        # Validate separator
        if sep not in (None, "\r\n", "\r", "\n"):
            raise ValueError(f"sep must be one of: \\r\\n, \\r, \\n, got: {sep}")
        self.sep = sep or self.DEFAULT_SEPARATOR

        # If content is sync, wrap it for async iteration
        if isinstance(content, AsyncIterable):
            self.body_iterator = content
        else:
            self.body_iterator = iterate_in_threadpool(content)

        self.status_code = status_code
        self.media_type = self.media_type if media_type is None else media_type
        self.background = background
        self.data_sender_callable = data_sender_callable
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

        # Cooperative shutdown (Issue #167): Allow generators to send farewell
        # events before force-cancellation. The grace period should be less than
        # your ASGI server's graceful shutdown timeout (e.g. uvicorn's
        # --timeout-graceful-shutdown), otherwise the process is killed before
        # the grace period expires.
        if shutdown_grace_period < 0:
            raise ValueError("shutdown_grace_period must be >= 0")
        self._shutdown_event = shutdown_event
        self._shutdown_grace_period = shutdown_grace_period

        # Issue #217: nothing outside a shield can cancel it, so the shielded
        # aclose() in _stream_response needs its own deadline.
        if cleanup_timeout is not None and cleanup_timeout < 0:
            raise ValueError("cleanup_timeout must be >= 0")
        self._cleanup_timeout = cleanup_timeout

        self.active = True
        # Response lifecycle, so a stream cut short by the exit signal can still be
        # ended with the closing empty body. _send_interrupted marks a send that never
        # returned (stalled peer, timeout, send error): the transport is then in an
        # unknown state and another send could block shutdown, so none is attempted.
        self._response_started = False
        self._response_complete = False
        self._client_disconnected = False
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
        if value < 0:
            raise ValueError("ping interval must be >= 0 (0 disables ping)")
        self._ping_interval = value

    def enable_compression(self, force: bool = False) -> None:
        raise NotImplementedError("Compression is not supported for SSE streams.")

    async def _send_with_timeout(self, send: Send, message: Message) -> None:
        """Send one ASGI message, applying the response's per-send timeout."""
        try:
            with anyio.move_on_after(self.send_timeout) as cancel_scope:
                await send(message)
        except BaseException:
            self._send_interrupted = True
            raise

        if cancel_scope and cancel_scope.cancel_called:
            self._send_interrupted = True
            raise SendTimeoutError()

    async def _close_body_iterator(self, *, entered: bool) -> None:
        """Close the body iterator so its cleanup runs, bounded by the deadline.

        Issue #217: the shield needs its own deadline (``cleanup_timeout``),
        because nothing outside a shield can cancel it.

        Issue #156: with ``entered=False`` the iterator was never iterated --
        e.g. the client disconnected while the initial ``http.response.start``
        send was still in flight, before the first ``__anext__()``. A plain
        ``aclose()`` is a no-op for a never-entered async generator: its body
        never runs, so no ``try`` is registered and its ``finally`` cleanup
        never executes. Enter it first (discarding the first item, which can
        no longer be sent) so that the following ``aclose()`` throws
        ``GeneratorExit`` at the yield point and the ``finally`` runs. If
        entering raises, the generator has already terminated and its cleanup
        has run. Custom async iterators without ``__anext__`` are just closed.
        """
        aclose = getattr(self.body_iterator, "aclose", None)
        if aclose is None:
            return
        with anyio.move_on_after(self._cleanup_timeout, shield=True) as cleanup_scope:
            try:
                if not entered:
                    anext = getattr(self.body_iterator, "__anext__", None)
                    if anext is not None:
                        try:
                            await anext()
                        except StopAsyncIteration:
                            # The generator ran to completion on entry; its
                            # cleanup has already run, nothing left to close.
                            return
                        except Exception:
                            # The generator failed on entry and is closed;
                            # its cleanup has run. Keep the original error
                            # (the interrupted send) as the propagating one.
                            logger.exception(
                                "Error entering body iterator while closing it "
                                "after an interrupted start"
                            )
                            return
                await aclose()
            except Exception:
                logger.exception(
                    "Error closing body iterator after encoding or send failure"
                )
        # cancel_called, not cancelled_caught: a generator that swallows
        # the cancellation has still had its cleanup cut short.
        if cleanup_scope.cancel_called:
            logger.warning(
                "Body iterator cleanup cancelled after %s seconds",
                self._cleanup_timeout,
            )

    async def _stream_response(self, send: Send) -> None:
        """Send out SSE data to the client as it becomes available in the iterator."""
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
        except BaseException:
            # Issue #156: a send that yields (custom middleware, alternative
            # ASGI server) lets a disconnect cancel the response here, before
            # the iterator below is ever entered. Close (and first enter) the
            # iterator so its cleanup still runs before the error escapes.
            await self._close_body_iterator(entered=False)
            raise
        self._response_started = True

        async for data in self.body_iterator:
            try:
                chunk = ensure_bytes(data, self.sep)
                logger.debug("chunk: %s", chunk)
                await self._send_with_timeout(
                    send,
                    {"type": "http.response.body", "body": chunk, "more_body": True},
                )
            except BaseException:
                # The iterator is suspended at yield during encoding and sending.
                # Close it on failure so its cleanup runs before the error escapes.
                await self._close_body_iterator(entered=True)
                raise

        async with self._send_lock:
            # Flip `active` only after the closing send returns. If it flipped first,
            # _listen_for_disconnect could wake on any non-disconnect message during
            # that send, see active=False, return, and cancel_on_finish would cancel
            # the closing send itself.
            try:
                await send(
                    {"type": "http.response.body", "body": b"", "more_body": False}
                )
            except BaseException:
                self._send_interrupted = True
                raise
            self._response_complete = True
            self.active = False

    async def _listen_for_disconnect(self, receive: Receive) -> None:
        """Watch for a disconnect message from the client.

        Divergence #1 (see module docstring): kept unconditionally instead of
        adopting Starlette's ASGI 2.4 ``OSError → ClientDisconnect`` fast path,
        because this loop drives ``client_close_handler_callable`` and flips
        ``self.active = False`` for ``_ping`` and the shutdown grace loop.
        """
        while self.active:
            message = await receive()
            if message["type"] == "http.disconnect":
                self.active = False
                self._client_disconnected = True
                logger.debug("Got event: http.disconnect. Stop streaming.")
                if self.client_close_handler_callable:
                    await self.client_close_handler_callable(message)
                break

    @staticmethod
    async def _listen_for_exit_signal() -> None:
        """Wait for shutdown signal via the shared watcher."""
        if AppStatus.should_exit:
            return

        _ensure_watcher_started_on_this_loop()

        state = _get_shutdown_state()
        event = anyio.Event()
        state.events.add(event)

        try:
            # Double-check after registration
            if AppStatus.should_exit:
                return
            await event.wait()
        finally:
            state.events.discard(event)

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
        """Entrypoint for Starlette's ASGI contract. We spin up tasks:
        - _stream_response to push events
        - _ping to keep the connection alive
        - _listen_for_exit_signal to respond to server shutdown
        - _listen_for_disconnect to respond to client disconnect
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
            await self._send_with_timeout(
                send,
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                },
            )
            await self._send_with_timeout(
                send, {"type": "http.response.body", "body": b"", "more_body": False}
            )
            if self.background is not None:
                await self.background()
            return

        # collapse_excgroups parity with Starlette's StreamingResponse: anyio
        # v4 wraps task-group failures in ExceptionGroup; user middleware
        # expects the bare exception.
        with collapse_excgroups():
            async with anyio.create_task_group() as task_group:
                # https://trio.readthedocs.io/en/latest/reference-core.html#custom-supervisors
                async def cancel_on_finish(coro: Callable[[], Awaitable[None]]):
                    await coro()
                    task_group.cancel_scope.cancel()

                task_group.start_soon(
                    cancel_on_finish, lambda: self._stream_response(send)
                )
                # ping_interval == 0 disables keep-alive pings entirely (#206)
                if self._ping_interval > 0:
                    task_group.start_soon(cancel_on_finish, lambda: self._ping(send))
                task_group.start_soon(
                    cancel_on_finish, self._listen_for_exit_signal_with_grace
                )

                if self.data_sender_callable:
                    task_group.start_soon(self.data_sender_callable)

                # Wait for the client to disconnect last
                task_group.start_soon(
                    cancel_on_finish, lambda: self._listen_for_disconnect(receive)
                )

        # The exit signal cancels _stream_response while it waits for the next event,
        # before it sends the closing body. Without one the ASGI server sees a started
        # response that never finished: uvicorn logs "ASGI callable returned without
        # completing response" and the client gets a truncated chunked body instead
        # of a clean end of stream.
        if (
            self._response_started
            and not self._response_complete
            and not self._client_disconnected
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
