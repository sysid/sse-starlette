"""Timings of one EventSourceResponse, for asv. How to run and read them: TESTING.md.

asv installs one commit of the library after the other and runs this file, taken from the
working tree, against each. So the benchmarks use only what old releases also have:
`sse_starlette.sse.EventSourceResponse` and `ServerSentEvent`, called as an ASGI app with
stub `send` and `receive`. No server, no socket.

asv has no async support. Every benchmark starts its own event loop with `asyncio.run()`;
that cost is the same for both commits of a comparison.
"""

import asyncio

from starlette.responses import StreamingResponse

from sse_starlette.sse import EventSourceResponse, ServerSentEvent

PAYLOAD = "x" * 100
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
# asv's default of 60s is too short for a busy CI runner.
TIMEOUT = 300


async def noop_send(message):
    pass


async def never_receive():
    await asyncio.Event().wait()


def time_encode_event():
    ServerSentEvent(data=PAYLOAD, event="message", id="42").encode()


def time_stream_20k_events():
    async def events():
        for _ in range(20_000):
            yield {"data": PAYLOAD, "event": "message"}

    asyncio.run(
        EventSourceResponse(events(), ping=NO_PING)(SCOPE, never_receive, noop_send)
    )


time_stream_20k_events.timeout = TIMEOUT


def time_control_starlette_stream_20k_chunks():
    """Control: Starlette's own response, none of this library's code.

    Its ratio between two commits has to be 1.00. If it is not, the run was disturbed and
    the other timings of that run are not to be trusted either.
    """

    async def chunks():
        for _ in range(20_000):
            yield b"event: message\r\ndata: " + PAYLOAD.encode() + b"\r\n\r\n"

    asyncio.run(StreamingResponse(chunks())(SCOPE, never_receive, noop_send))


time_control_starlette_stream_20k_chunks.timeout = TIMEOUT


def time_complete_2k_responses():
    """Start and tear down the response 2,000 times: the cost of the task groups."""

    async def one_event():
        yield {"data": "x"}

    async def run():
        for _ in range(2_000):
            await EventSourceResponse(one_event(), ping=NO_PING)(
                SCOPE, never_receive, noop_send
            )

    asyncio.run(run())


time_complete_2k_responses.timeout = TIMEOUT


def time_open_and_disconnect_300_connections():
    """Open a connection, let the client disconnect, wait for the response to return."""

    async def open_and_disconnect():
        gone, streaming = asyncio.Event(), asyncio.Event()

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                streaming.set()

        async def idle_after_first_event():
            yield {"data": "x"}
            await asyncio.Event().wait()

        response = asyncio.ensure_future(
            EventSourceResponse(idle_after_first_event(), ping=NO_PING)(
                SCOPE, receive, send
            )
        )
        await streaming.wait()
        gone.set()
        await response

    async def run():
        for _ in range(300):
            await open_and_disconnect()

    asyncio.run(run())


time_open_and_disconnect_300_connections.timeout = TIMEOUT


def time_disconnect_10k_connections_at_once():
    """Open 10,000 connections, let all clients disconnect together, wait for all responses.

    Shows teardown work that grows with the number of open connections, which the benchmark
    above cannot: it has one connection open at a time. Fewer connections do not show it
    either: at 1,000 a quadratic teardown was lost in the noise.
    """
    connections = 10_000

    async def run():
        gone, all_streaming = asyncio.Event(), asyncio.Event()
        streaming = 0

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal streaming
            if message["type"] == "http.response.body":
                streaming += 1
                if streaming == connections:
                    all_streaming.set()

        async def idle_after_first_event():
            yield {"data": "x"}
            await asyncio.Event().wait()

        responses = [
            asyncio.ensure_future(
                EventSourceResponse(idle_after_first_event(), ping=NO_PING)(
                    SCOPE, receive, send
                )
            )
            for _ in range(connections)
        ]
        await all_streaming.wait()
        gone.set()
        await asyncio.gather(*responses)

    asyncio.run(run())


time_disconnect_10k_connections_at_once.timeout = TIMEOUT
