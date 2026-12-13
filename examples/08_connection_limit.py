# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "sse-starlette",
#   "uvicorn",
# ]
# ///
"""
Limit the number of concurrently open SSE streams.

This example demonstrates:
- Holding a permit for the whole lifetime of a stream
- Rejecting over-limit clients with ``503 Service Unavailable`` instead of queueing them

Why the permit lives in ``__call__``: an endpoint only builds the response object;
the stream runs after the endpoint has returned. A semaphore held in the endpoint
is therefore released before the first event is sent and limits nothing.

Why reject instead of queue: a permit frees up only when another stream ends,
which for an endless stream may be never. A queued client would wait with no
response headers, and its disconnect would go unnoticed while it waits.

Usage:
    python examples/08_connection_limit.py

Test with curl (MAX_STREAMS = 2):
    curl -N http://localhost:8000/events   # terminal 1: streams
    curl -N http://localhost:8000/events   # terminal 2: streams
    curl -i http://localhost:8000/events   # terminal 3: 503, Retry-After: 5
"""

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from sse_starlette import EventSourceResponse

MAX_STREAMS = 2


class LimitedEventSourceResponse(EventSourceResponse):
    def __init__(self, *args, limiter: anyio.Semaphore, **kwargs):
        super().__init__(*args, **kwargs)
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            self.limiter.acquire_nowait()
        except anyio.WouldBlock:
            # A browser EventSource does not reconnect after a non-200 response:
            # the client has to handle the error event and retry on its own.
            rejection = PlainTextResponse(
                "Too many open streams", status_code=503, headers={"Retry-After": "5"}
            )
            await rejection(scope, receive, send)
            return
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.limiter.release()


# One limiter shared by all requests: the limit is per process.
stream_limiter = anyio.Semaphore(MAX_STREAMS)


async def events(request):
    async def _event_generator():
        i = 0
        while True:
            i += 1
            yield dict(data=i)
            await anyio.sleep(1)

    return LimitedEventSourceResponse(_event_generator(), limiter=stream_limiter)


app = Starlette(routes=[Route("/events", events)])

if __name__ == "__main__":
    print("Starting connection limit SSE server...")
    print("Available endpoints:")
    print(f"  - http://localhost:8000/events (at most {MAX_STREAMS} open streams)")

    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
