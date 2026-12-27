# Server-Sent Events for [Starlette](https://github.com/encode/starlette) and [FastAPI](https://fastapi.tiangolo.com/)

[![Downloads](https://static.pepy.tech/badge/sse-starlette/week)](https://pepy.tech/project/sse-starlette)
[![PyPI Version][pypi-image]][pypi-url]
[![Build Status][build-image]][build-url]

> Background: https://sysid.github.io/server-sent-events/

Production ready Server-Sent Events implementation for Starlette and FastAPI following the [W3C SSE specification](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events).

## Installation

```bash
pip install sse-starlette
uv add sse-starlette

# To run the examples (fastapi, uvicorn, pydantic)
uv add sse-starlette[examples]

# Example 03 also needs the DB extras (sqlalchemy, aiosqlite)
uv add sse-starlette[examples,examples-db]

# Recommended ASGI server
uv add sse-starlette[uvicorn,granian,daphne]
```

## Quick Start

```python
import asyncio
from starlette.applications import Starlette
from starlette.routing import Route
from sse_starlette import EventSourceResponse

async def generate_events():
    for i in range(10):
        yield {"data": f"Event {i}"}
        await asyncio.sleep(1)

async def sse_endpoint(request):
    return EventSourceResponse(generate_events())

app = Starlette(routes=[Route("/events", sse_endpoint)])
```

## Core Features

- **Standards Compliant**: Full SSE specification implementation
- **Framework Integration**: Native Starlette and FastAPI support
- **Async/Await**: Built on modern Python async patterns
- **Connection Management**: Automatic client disconnect detection
- **Graceful Shutdown**: Proper cleanup on server termination with cooperative shutdown support
- **Thread Safety**: Streams can run in several threads, each with its own event loop
- **Multi-Loop Support**: Works correctly with multiple asyncio event loops

For a detailed look at the internal task coordination, shutdown detection, and cancellation
flows, see [ARCHITECTURE.md](ARCHITECTURE.md).

### When to choose over built-in FastAPI SSE

| | sse-starlette 5 | FastAPI built-in |
|---|---|---|
| **Frameworks** | Starlette and FastAPI | FastAPI |
| **Event sources** | Generators, iterables, memory channels | Generator endpoints |
| **Typed data** | Encodes Pydantic v2 models, no validation | Validates and encodes by return type |
| **OpenAPI event schema** | [Written by hand](#typed-events-with-fastapi) | Generated from the return type |
| **Server shutdown (uvicorn)** | Ends open streams, optionally with a [farewell event](#cooperative-shutdown) | Waits for open streams, unless `--timeout-graceful-shutdown` cuts them off |
| **Stalled client** | Optional `send_timeout` | No timeout of its own |
| **Client disconnect** | Stops the stream; optional [close handler](#close-handler) | Stops the stream |
| **Dependency** | Additional package | Included in FastAPI |

**Choose FastAPI's built-in SSE** for validated payloads and a generated API schema with little code.

**Choose sse-starlette** for endless or long-lived streams, for plain Starlette, or if you need control
over shutdown, timeouts, pings or cleanup.

## Key Components

### EventSourceResponse

The main response class that handles SSE streaming:

```python
from sse_starlette import EventSourceResponse

# Basic usage
async def stream_data():
    for item in data:
        yield {"data": item, "event": "update", "id": str(item.id)}

return EventSourceResponse(stream_data())
```

### ServerSentEvent

For structured event creation:

```python
from sse_starlette import ServerSentEvent

event = ServerSentEvent(
    data="Custom message",
    event="notification", 
    id="msg-123",
    retry=5000
)
```

`id` and `event` must not contain line breaks, and `id` must not contain NUL: creating such an event
raises `ValueError`. Before 5.0.0, line breaks were removed silently. If you yield a `dict`, the event
is created inside the stream, so the error ends the stream. Check these values first if they come from
a request.

### JSONServerSentEvent

For an easy way to send json data as SSE events:

```python
from sse_starlette import JSONServerSentEvent

event = JSONServerSentEvent(
    data={"field":"value"}, # Anything serializable with json.dumps, and Pydantic v2 models
)
```

Since 5.0.0, `data` can be or contain Pydantic v2 models, also inside dicts, lists and tuples:

```python
from datetime import date
from pydantic import BaseModel, Field

class Order(BaseModel):
    created_at: date = Field(serialization_alias="createdAt")

order = Order(created_at=date(2026, 1, 2))

JSONServerSentEvent(order)                # data: {"createdAt":"2026-01-02"}
JSONServerSentEvent({"orders": [order]})  # data: {"orders":[{"createdAt":"2026-01-02"}]}
```

- Models are encoded with `model_dump(mode="json", by_alias=True)`. For other options, pass your own
  JSON: `ServerSentEvent(order.model_dump_json(by_alias=True, exclude_none=True))`.
- Outside a model, types that `json` does not support, such as `date` or `UUID`, still raise
  `TypeError`.
- Infinite and NaN floats raise `ValueError`, also in the `float` fields of a model. In model fields
  without a precise type, such as `Any` or `dict`, Pydantic turns them into `null` without an error.
- Pydantic v1 models are not supported and raise `TypeError`.

## Advanced Usage

### Typed Events with FastAPI

Return the response from the endpoint, and set `response_class` so that FastAPI documents the route as
`text/event-stream`:

```python
from fastapi import FastAPI
from pydantic import BaseModel
from sse_starlette import EventSourceResponse, JSONServerSentEvent

class Item(BaseModel):
    name: str
    price: float

# Optional: documents the events. "itemSchema" describes one event.
item_events = {
    200: {
        "content": {
            "text/event-stream": {
                "itemSchema": {
                    "type": "object",
                    "required": ["data"],
                    "properties": {
                        "data": {
                            "type": "string",
                            "contentMediaType": "application/json",
                            "contentSchema": Item.model_json_schema(mode="serialization"),
                        },
                        "event": {"type": "string"},
                        "id": {"type": "string"},
                        "retry": {"type": "integer", "minimum": 0},
                    },
                }
            }
        },
    }
}

app = FastAPI()

async def stream_items():
    yield JSONServerSentEvent(Item(name="lamp", price=19.5), event="item")

@app.get("/items", response_class=EventSourceResponse, responses=item_events)
async def items():
    return EventSourceResponse(stream_items(), send_timeout=30)
```

Notes on the event schema:

- Describe events with `itemSchema`, not with `schema`, which stands for the stream as a whole.
  FastAPI documents that as a string, so a model there, or in `"model"`, contradicts it.
- `itemSchema` comes from OpenAPI 3.2, but FastAPI marks its documents as 3.1.0. Tools that do not
  know the keyword may ignore it.
- `model_json_schema()` works here only for a model that contains no other models or enums: their
  `#/$defs/...` references do not resolve inside an OpenAPI document. If another route returns such a
  model, refer to it with `{"$ref": "#/components/schemas/Item"}`. If it is also a request body and its
  input and output schemas differ, for example because a field has a default, the name is `Item-Output`.

FastAPI documents every `"model"` in `responses` with the media type of the `response_class`. Since
5.0.0 that is `text/event-stream`, also for error responses, although `HTTPException` sends JSON.
Declare the content of errors explicitly:

```python
class Problem(BaseModel):
    detail: str

not_found = {
    404: {
        "description": "Not found",
        "content": {
            "application/json": {"schema": Problem.model_json_schema(mode="serialization")}
        },
    }
}
```

To get the OpenAPI document of earlier versions back, use a subclass of `EventSourceResponse` with
`media_type = None` as the `response_class`. The stream is still sent as `text/event-stream`.

For a simple stream, the endpoint can be the generator itself:

```python
@app.get("/simple", response_class=EventSourceResponse)
async def simple():
    yield JSONServerSentEvent(Item(name="lamp", price=19.5))
```

This shorthand has limits:

- It needs FastAPI 0.134.0 or later.
- Options such as `ping` and `send_timeout` keep their defaults, unless you subclass
  `EventSourceResponse`.
- If the stream is cut short, the response may end before the generator's `finally` has run, and
  `cleanup_timeout` does not cover it.
- Wrap models in `JSONServerSentEvent`. A model that is yielded directly is sent as its `str()`.
- A yielded `dict` holds event fields. In FastAPI's own SSE support it is the JSON payload.

### Custom Ping Configuration

```python
from sse_starlette import ServerSentEvent

def custom_ping():
    return ServerSentEvent(comment="Custom ping message")

return EventSourceResponse(
    generate_events(),
    ping=10,  # Ping every 10 seconds
    ping_message_factory=custom_ping
)
```

### Multi-Threaded Usage

Streams can run in several threads, each with its own asyncio event loop:

```python
import asyncio
import threading

import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route

from sse_starlette import EventSourceResponse
from sse_starlette.sse import AppStatus

async def events():
    for i in range(5):
        yield {"data": f"{threading.current_thread().name}: event {i}"}
        await asyncio.sleep(1)

async def endpoint(request):
    return EventSourceResponse(events())

app = Starlette(routes=[Route("/", endpoint)])

# Each server runs its own event loop in its own thread
servers = [uvicorn.Server(uvicorn.Config(app, port=port)) for port in (8001, 8002)]
threads = [threading.Thread(target=server.run) for server in servers]
for thread in threads:
    thread.start()

try:
    for thread in threads:
        thread.join()
except KeyboardInterrupt:
    # uvicorn handles signals only in the main thread, so stop the servers here
    AppStatus.should_exit = True  # ends the open streams
    for server in servers:
        server.should_exit = True
```

### Database Streaming (Thread-Safe)

```python
async def stream_database_results(request):
    # CORRECT: Create session within generator context
    async with AsyncSession() as session:
        results = await session.execute(select(User))
        for row in results:
            if await request.is_disconnected():
                break
            yield {"data": row.name, "id": str(row.id)}

return EventSourceResponse(stream_database_results(request))
```

### Error Handling and Timeouts

```python
async def robust_stream(request):
    try:
        for i in range(100):
            if await request.is_disconnected():
                break
            yield {"data": f"Item {i}"}
            await asyncio.sleep(0.5)
    finally:
        # Cleanup goes here: it runs however the stream ends
        pass

return EventSourceResponse(
    robust_stream(request),
    send_timeout=30,  # Timeout hanging sends
    headers={"Cache-Control": "no-cache"}
)
```

**Put cleanup in `finally`, not in `except CancelledError`.** When a stream is cut short (client
disconnect, server shutdown, send timeout), the generator ends in one of two ways: with
`CancelledError` if it is waiting at an `await`, or with `GeneratorExit` if it is suspended at a
`yield`. Which of the two it is depends on timing. Only `finally` runs in both cases.

### Memory Channels Alternative

For complex data flows, use memory channels instead of generators:

```python
import anyio
from functools import partial

async def data_producer(send_channel):
    async with send_channel:
        for i in range(10):
            await send_channel.send({"data": f"Item {i}"})
            await anyio.sleep(1)

async def channel_endpoint(request):
    send_channel, receive_channel = anyio.create_memory_object_stream(10)
    
    return EventSourceResponse(
        receive_channel,
        data_sender_callable=partial(data_producer, send_channel)
    )
```

When the stream ends for any reason (client disconnect, shutdown, send failure, or the
channel running dry), the response closes `receive_channel` after all its tasks,
including `data_sender_callable`, have finished. A producer outside the response then
gets `anyio.BrokenResourceError` from `send()` and can stop. To keep a receive stream
open across responses, pass a `receive_channel.clone()` instead.

### Cooperative Shutdown

By default, generators are cancelled immediately when the server shuts down. With
cooperative shutdown, generators can detect the shutdown signal, send farewell events to clients,
and exit gracefully within a configurable grace period.

```python
import anyio
from sse_starlette import EventSourceResponse

async def graceful_stream(request):
    shutdown_event = anyio.Event()

    async def generate():
        try:
            while not shutdown_event.is_set():
                yield {"data": "tick"}
                # Check for shutdown between iterations
                with anyio.move_on_after(1.0):
                    await shutdown_event.wait()
            # Shutdown detected — send farewell event
            yield {"event": "shutdown", "data": "Server is shutting down"}
        finally:
            # Cleanup goes here. It also runs when the grace period expired
            # and the generator was force-cancelled.
            pass

    return EventSourceResponse(
        generate(),
        shutdown_event=shutdown_event,       # Library sets this on shutdown
        shutdown_grace_period=5.0,           # Seconds to wait before force-cancel
    )
```

**How it works:**

1. On server shutdown, the library sets your `shutdown_event`
2. Your generator sees the event and can yield final events
3. If the generator exits within `shutdown_grace_period`, shutdown is clean (no `CancelledError`)
4. If the generator doesn't exit in time, it is force-cancelled as before

**Important:** `shutdown_grace_period` should be less than your ASGI server's graceful shutdown
timeout (e.g. uvicorn's `--timeout-graceful-shutdown`), otherwise the process is killed before the
grace period expires.

After an async stream ends, the response awaits the body iterator's `aclose()` for up to
`cleanup_timeout`. A finished async generator or a memory stream closes at once, but a class-based
iterable whose `aclose()` does network I/O can take that long. Open responses close concurrently,
so budget `shutdown_grace_period + cleanup_timeout` within the server's graceful shutdown timeout,
or lower `cleanup_timeout`. A `client_close_handler_callable` that is still running when shutdown
begins has its own deadline, `close_handler_timeout`. It runs beside the iterator close, so budget
the longer of the two, not their sum.

For synchronous streams, the response calls the iterable's own `close()` if present, otherwise
the iterator's `close()`, even on a normal end of stream. It runs in a worker thread that cannot
be cancelled: `cleanup_timeout` does not bound this call. Give blocking I/O inside `close()` its
own timeout and include it in the server's shutdown budget.

Without `shutdown_event` (the default), behavior is identical to previous versions: immediate
cancellation on server shutdown.

## Configuration Options

### EventSourceResponse Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `content` | `ContentStream` | Required | Async generator or iterable |
| `ping` | `int` | 15 | Ping interval in seconds (`0` disables keep-alive pings) |
| `sep` | `str` | `"\r\n"` | Line separator (`\r\n`, `\r`, `\n`) |
| `send_timeout` | `float` | `None` | Timeout in seconds for each send of the headers, an event or a ping, including time spent in middleware; must be `> 0` (`None` = no limit) |
| `headers` | `dict` | `None` | Additional HTTP headers |
| `ping_message_factory` | `Callable` | `None` | Custom ping message creator |
| `client_close_handler_callable` | `Callable` | `None` | Async callback awaited with the `http.disconnect` message as soon as it arrives. The stream is cancelled first and torn down beside the handler; neither waits for the other. The handler runs to completion: only `close_handler_timeout` cuts it short, not shutdown and not the server cancelling the request. See [Close handler](#close-handler) |
| `shutdown_event` | `anyio.Event` | `None` | Event set by library on server shutdown |
| `shutdown_grace_period` | `float` | `0` | Seconds to wait after setting `shutdown_event` before force-cancel |
| `cleanup_timeout` | `float` | `30.0` | Seconds to wait for the body iterator's `aclose()`, which runs once the stream has ended for any reason, then cancel it and log a warning (`None` = no limit). Cannot stop a nested shield or a blocking call; does not limit a synchronous stream's worker-thread `close()` |
| `close_handler_timeout` | `float` | `5.0` | Seconds to wait for `client_close_handler_callable`, then cancel it and log a warning (`None` = no limit) |

### Client Disconnection

```python
async def monitored_stream(request):
    events_sent = 0
    try:
        while events_sent < 100:
            if await request.is_disconnected():
                print(f"Client disconnected after {events_sent} events")
                break
            
            yield {"data": f"Event {events_sent}"}
            events_sent += 1
            await asyncio.sleep(1)
            
    except asyncio.CancelledError:
        print("Stream cancelled")
        raise
```

### Close Handler

`client_close_handler_callable` is for cleanup that belongs to the connection, not to the
generator: remove the client from a registry, write an audit record, release a lease.

```python
async def on_close(message):
    await registry.remove(client_id)

return EventSourceResponse(
    generate(),
    client_close_handler_callable=on_close,
    close_handler_timeout=5.0,
)
```

When `http.disconnect` arrives, the stream is cancelled and the handler starts, in that order and
without delay. The handler then runs beside the teardown of the stream:

- The generator is cancelled at its `await`, or closed at its `yield`, and its `finally` runs. The
  handler does not have to stop it.
- Nothing cuts the handler short but `close_handler_timeout`: no shutdown signal, no error in the
  stream, no cancellation by the server. On expiry it is cancelled and a warning is logged.
- The response returns once both the handler and the teardown are done.

**Do not hand items to the stream from the handler.** Nothing reads them any more. An
`await send_stream.send(...)` into a rendezvous or a full channel blocks until
`close_handler_timeout` expires, and the rest of the handler is skipped. Drop the signal, or use
`send_nowait()` and accept `WouldBlock`. `tests/experimentation/test_close_handler_sentinel.py`
shows the failure and both remedies.

**A sync iterator blocked in `queue.get()` needs the handler to wake it.** A sync iterable runs in
a worker thread, and a thread cannot be cancelled: after a disconnect the response stays open
until the iterator returns. If it waits for an item, put a stop item from the handler:

```python
events = queue.Queue()  # maxsize=0: unbounded, put() never blocks

def generate():
    while (item := events.get()) is not None:
        yield {"data": item}

async def on_close(message):
    events.put(None)  # wakes the blocked get()
```

This works because the handler starts as soon as the disconnect arrives, not after the teardown
of the stream. It does not break the rule above: `queue.Queue()` defaults to `maxsize=0`, which
means unbounded, so `put()` returns at once. Mind the opposite meaning in anyio, where
`max_buffer_size=0` is a rendezvous channel. With a bounded queue, use `put_nowait()` and ignore
`queue.Full`: a full queue means `get()` is not blocked. Without a handler, poll with
`get(timeout=...)` and check a stop flag. Asserted by
`test_closeHandler_whenSyncProducerIsBlocked_thenStartsAtOnceAndCanWakeIt`.

**Do not use in the handler what the generator's `finally` releases.** The two run concurrently, so
after its first `await` the handler may find a connection or session from the generator's cleanup
already closed. Release such a resource in one place only: the generator's `finally` or the handler.

## Testing

Shutdown is detected per event loop and per server, so tests need no manual reset in the common case. That includes suites that start a real uvicorn server per test and stop it programmatically (`server.should_exit = True`): a stopped server does not affect streams served by a later one in the same process.

One exception: a real `SIGTERM`/`SIGINT` delivered to the process sets the process-wide `AppStatus.should_exit`, and nothing clears it (the process is expected to exit). If your tests send real signals to an in-process server and keep running, reset the flag between tests:

```python
import pytest
from sse_starlette.sse import AppStatus

@pytest.fixture(autouse=True)
def reset_sse_app_status():
    yield
    AppStatus.should_exit = False
```

## Production Considerations

### Performance Limits

- **Memory**: Each connection maintains a buffer. Monitor memory usage.
- **Connections**: Limited by system file descriptors and application design.
- **Network**: High-frequency events can saturate bandwidth.

### Error Recovery

Implement client-side reconnection logic:

```javascript
function createEventSource(url) {
    const eventSource = new EventSource(url);
    
    eventSource.onerror = function() {
        setTimeout(() => {
            createEventSource(url);  // Reconnect after delay
        }, 5000);
    };
    
    return eventSource;
}
```

## Learning Resources

### Examples Directory

The `examples/` directory contains production-ready patterns:

- **`01_basic_sse.py`**: Fundamental SSE concepts
- **`02_broadcasting.py`**: Multi-client message distribution
- **`03_database_streaming.py`**: Thread-safe database integration
- **`04_advanced_features.py`**: Custom protocols and error handling

See [`examples/README.md`](examples/README.md) for the full list and how to run them.

## Troubleshooting

### Common Issues

**Database session errors with async generators**
- Create database sessions inside generators, not as dependencies

**Hanging connections after client disconnect**  
- Always check `await request.is_disconnected()` in loops
- Use `send_timeout` parameter to detect dead connections

If you are using Postman, please see: https://github.com/sysid/sse-starlette/issues/47#issuecomment-1445953826

### Limiting Concurrent Streams

An endpoint only builds the response; the stream runs after the endpoint has returned. A semaphore held in the endpoint (`async with semaphore: return EventSourceResponse(...)`) is therefore released before the first event is sent and limits nothing. Hold the permit in the response's `__call__` instead, and reject over-limit clients with `503` rather than queueing them: a permit frees up only when another stream ends, which for an endless stream may be never.

See [`examples/08_connection_limit.py`](examples/08_connection_limit.py). A browser `EventSource` does not reconnect after a non-200 response, so the client has to handle the error and retry itself.

## Network-Level Gotchas

Network infrastructure components can buffer SSE streams, breaking real-time delivery. Here are the most common issues and solutions:

### Reverse Proxy Buffering (Nginx/Apache)

**Problem**: Nginx buffers responses by default, delaying SSE events until ~16KB accumulates.

**Solution**: Add the `X-Accel-Buffering: no` header.

**Nginx Configuration** (if you can't modify app headers):
```nginx
location /events {
    proxy_pass http://localhost:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection '';
    proxy_buffering off;           # Disable for this location
    chunked_transfer_encoding off;
}
```

### CDN Issues

**Cloudflare**: Buffers ~100KB before flushing to clients, breaking real-time delivery.
**Akamai**: Edge servers buffer by default.

### Load Balancer Problems

**HAProxy**: Timeout settings must exceed heartbeat frequency.
```haproxy
# Ensure timeouts > ping interval
timeout client 60s    # If ping every 45s
timeout server 60s
```

**F5 Load Balancers**: Buffer responses by default.

## Contributing

See [`examples/`](examples/README.md) for implementation patterns. Run tests with:

```bash
make test-unit              # Unit tests only (default dev install)
make test                   # Unit + docker integration tests
make test-experimentation   # Optional experimentation tests (multi-consumer load tests)
                            # Requires the `experimentation` dependency group:
                            #   uv sync --group experimentation
```

The `experimentation` group is opt-in (kept out of the default `dev` install) to keep the
contributor footprint small. See `tests/experimentation/` for the tests it enables.

`make test-unit` includes performance budgets (`tests/perf/test_budgets.py`): the event-loop
steps, tasks and bytes that one connection costs. If your change moves one of these numbers,
the test fails. Update the budget in the same commit and explain the cost in the commit message.

[TESTING.md](TESTING.md) describes all test layers, including how to compare the timings of a
change with `main` (`make perf-compare`). What each release cost is recorded in
[benchmarks/releases.md](benchmarks/releases.md).

## Security

Please report vulnerabilities privately, see [SECURITY.md](SECURITY.md).

<!-- Badges -->
[pypi-image]: https://img.shields.io/pypi/v/sse-starlette.svg
[pypi-url]: https://pypi.org/project/sse-starlette/
[build-image]: https://github.com/sysid/sse-starlette/actions/workflows/build.yml/badge.svg
[build-url]: https://github.com/sysid/sse-starlette/actions/workflows/build.yml

