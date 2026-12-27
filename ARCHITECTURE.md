# Shutdown & Cancellation Flow

How an `EventSourceResponse` ends: which task ends the stream, what is cleaned up afterwards,
and what the client and the ASGI server see. All of it lives in `sse_starlette/sse.py`.

## Lifecycle of One Response

```mermaid
flowchart TD
    A["__call__(scope, receive, send)"] --> WS{"websocket scope?"}
    WS -- yes --> WRAP["wrap send:<br/>websocket.http.response.*"] --> HEAD
    WS -- no --> HEAD{"HEAD request?"}
    HEAD -- "yes (#218)" --> H1["start + empty body<br/>send_timeout applies,<br/>no stream, no tasks"] --> BG
    HEAD -- no --> TG["race group:<br/>race of the response tasks"]
    TG -. "http.disconnect: started<br/>in the outer group" .-> CH["close handler<br/>shielded, bounded by<br/>close_handler_timeout"]
    TG -- "exits, however the stream ended" --> CLOSE["finally: _close_body_iterator()<br/>shielded, bounded by cleanup_timeout<br/>(#245, #234),<br/>then a sync source's close()<br/>shielded, no timeout (#253)"]
    CLOSE --> JOIN["outer group exits:<br/>waits for the close handler"]
    CH -.-> JOIN
    JOIN --> ERR{"exception or<br/>outside cancellation?"}
    ERR -- yes --> RAISE["propagates out of __call__<br/>no closing frame, no background"]
    ERR -- no --> OWED{"closing frame owed?<br/>(#235)"}
    OWED -- yes --> FRAME["send more_body=False<br/>send_timeout applies, OSError swallowed"] --> BG
    OWED -- no --> BG["background task, if any"]
```

A HEAD request gets headers and an empty body without starting the stream (#218): an endless SSE
generator would never let a HEAD response finish. Neither the iterator nor
`data_sender_callable` is touched. The background task still runs, as it does for Starlette's
`FileResponse`.

---

## Response State

The tasks coordinate through a few attributes. The teardown after the task group decides
everything from them.

| Attribute | Set by | Read by |
|---|---|---|
| `active` | `True` at init; `False` from `_stream_response` once its closing send has returned, or from `_listen_for_disconnect` on `http.disconnect` | loops of `_ping`, `_listen_for_disconnect` and the grace period; `_ping`'s check under the lock |
| `_response_started` | `_stream_response`, after the start send | `_ping`: may a heartbeat go out yet? closing frame owed? |
| `_response_complete` | `_stream_response` after its closing send; the owed closing send in `__call__` | closing frame owed? |
| `_disconnect_message` | `_listen_for_disconnect` on `http.disconnect` | close handler to run? closing frame owed? |
| `_send_interrupted` | `_send_with_timeout` on timeout or any `BaseException`; the closing send in `_stream_response` on any `BaseException` | closing frame owed? |
| `_entered_iterator` | `_stream_response`: `aiter(body_iterator)` | `_close_body_iterator` |
| `_race_scope` | `__call__`: the cancel scope of the race group | `_send_with_timeout`: has the stream been cancelled? |

---

## Task Groups and `cancel_on_finish`

`__call__` runs two nested task groups:

| Group | Tasks | Purpose |
|---|---|---|
| race group (inner) | `_stream_response`, `_ping`, the exit listener, the disconnect listener, `data_sender_callable` | the first task to finish ends the stream |
| outer group | the close handler, only after a disconnect | lets the handler run beside the race group's exit and the iterator close ([why](#why-a-second-task-group)) |

Below, "the task group" without a qualifier is the race group.

```python
async def cancel_on_finish(coro):
    await coro()                        # run until coro returns
    task_group.cancel_scope.cancel()    # then cancel ALL sibling tasks
```

The task group is a race: the first wrapped task to **return** cancels the rest. A task that
**raises** cancels the rest too, and its exception leaves `__call__`. `collapse_excgroups()`
unwraps it from the `ExceptionGroup` first.

**Nothing that has to run to completion may depend on the race.** Any task may end it at any
time, and whatever still runs in the group is cancelled then. Work that must finish is protected
in one of two ways:

- It runs **after the task group**, in `__call__`, when it can wait until every task has finished:
  the iterator close, the owed closing frame and the background task (see Teardown).
- It runs **as a task of the outer group, shielded, with a deadline**, when it can neither wait
  for the race nor be waited for: `client_close_handler_callable` (see The Close Handler).

```mermaid
flowchart LR
    subgraph OG["outer group in __call__"]
        subgraph TG["race group, in start order"]
            S["cancel_on_finish(_stream_response)"]
            P["cancel_on_finish(_ping)<br/>only when ping > 0 (#206)"]
            X["cancel_on_finish(_listen_for_exit_signal_with_grace)"]
            DS["data_sender_callable<br/>NOT wrapped"]
            D["cancel_on_finish(listen_for_disconnect):<br/>_listen_for_disconnect,<br/>then start the close handler"]
        end
        H["_run_close_handler<br/>shielded, bounded by<br/>close_handler_timeout"]
    end
    S -- returns --> CANCEL["task_group.cancel_scope.cancel()<br/>cancels every sibling"]
    P -. "returns once active is False:<br/>in practice never first" .-> CANCEL
    X -- returns --> CANCEL
    D -- "http.disconnect" --> CANCEL
    D -. "http.disconnect: start_soon" .-> H
    TG -- "any task raises" --> FAIL["race cancelled,<br/>exception leaves __call__"]
    H -- raises --> FAIL
```

| Task | Returns (and so ends the stream) when | Raises |
|---|---|---|
| `_stream_response` | the iterator is exhausted and the closing frame was sent | generator errors, encoding errors, `SendTimeoutError`, send errors |
| `_ping` | it wakes from its sleep and `active` is `False`; in practice the task that turned it off has ended the race already | `SendTimeoutError`, send errors |
| `_listen_for_exit_signal_with_grace` | the exit signal fired and the grace period, if any, has elapsed or `active` turned `False` | — |
| `listen_for_disconnect` | `http.disconnect` arrived: `_listen_for_disconnect` records the message and returns, the close handler is started in the outer group | — |
| `data_sender_callable` | never ends the stream by returning | its errors |

### The Close Handler

On `http.disconnect` three things happen, in this order and without an `await` in between:

1. `_listen_for_disconnect` records the message in `_disconnect_message` and returns.
2. `listen_for_disconnect` starts `_run_close_handler` as a task of the outer group.
3. `cancel_on_finish` cancels the race group.

The stream is therefore cancelled before the handler takes its first step.
`_run_close_handler` awaits `client_close_handler_callable(message)` under
`anyio.move_on_after(close_handler_timeout, shield=True)`.

| Property | How | Why |
|---|---|---|
| Nothing is pulled or sent while it runs | the race is cancelled **before** the handler's first step | the client is gone; a generator that ends or a send that fails would only add errors |
| It runs to completion | outside the race: no sibling that returns and no exit signal ends it. Shielded: an error of the race and a cancellation from outside cancel the outer group, but do not reach it | up to 3.8.0 it was a task of the race, unprotected, and `_ping` or the grace loop cut it short by returning once they saw `active == False` |
| It cannot hang the response | deadline `close_handler_timeout`, then a warning is logged; `None` removes the deadline | nothing outside a shield can cancel it (same reasoning as #217) |
| It starts at once | it does not wait for the race group to exit | the race cannot exit while a sync iterator blocks in its worker thread, and the handler may be what wakes it |
| It does not delay the iterator close | the race group's exit and `_close_body_iterator` do not wait for it | closing a memory receive stream may be what releases a producer the handler waits for |

The last two rows are why the handler is a task of its own group; see
[Why a Second Task Group](#why-a-second-task-group).

**The handler has its own deadline, not `cleanup_timeout`.** That parameter is released as the
budget of the iterator close, where `0` means "do not wait for a slow `aclose()`". Shared, a `0`
would cancel every handler at its first `await`
(`test_closeHandler_whenCleanupTimeoutIsZero_thenStillRunsToCompletion`).

**The handler must not hand items to the stream.** The stream is cancelled when the handler
starts, so nothing takes them. An `await send()` into a rendezvous or full channel that the
generator used to read blocks until `close_handler_timeout`, and the rest of the handler is
skipped. Up to 3.8.0 the stream kept running during the handler and took such an item. This is
the one handler pattern that stopped working, by design: keeping the stream alive for it would
keep pulling from the generator and sending to a gone client. The handler does not need a stop
signal either: the cancellation stops the generator.

`tests/experimentation/test_close_handler_sentinel.py` shows the stall and the two remedies.

A handler that raises fails the response: the outer group cancels the race, and the error leaves
`__call__`. If a task of the race fails during the teardown as well, e.g. a generator whose
cleanup raises, both errors leave `__call__` side by side in one `ExceptionGroup`; neither hides
the other. `collapse_excgroups()` is applied around the race group too, so that group is not
nested.

Asserted by `tests/test_client_close_handler.py`.

#### Why a Second Task Group

Work that must finish usually goes into the teardown after the race group, like the iterator
close. The close handler cannot go there, and it cannot stay in the race either, because it needs
two things at once (the last two rows of the table above):

1. **It starts before the race group exits.** The exit may be blocked on a producer that only the
   handler can wake.
2. **The teardown does not wait for it.** The handler may be blocked on something only the
   teardown can unblock.

**Need 1 comes from user code, not from the library.** The library itself waits for nothing the
handler does. But the handler is user code and the user's only notice that the client is gone,
so it is the natural place to stop a producer: put a stop item into a `queue.Queue`, set a stop
event. With a sync iterator, that item is what lets the race exit:

- A sync iterable is wrapped in Starlette's `iterate_in_threadpool`, which pulls each item with
  `anyio.to_thread.run_sync()`. Its `abandon_on_cancel` defaults to `False`: a cancelled task
  still waits for its thread to return.
- A thread blocked in `queue.get()` returns only once an item is put. Cancelling the race does
  not end it, so the race exits only after the thread wakes.
- If the handler puts that item, it must already be running. Started after the race, the handler
  waits for the race, the race for the thread, and the thread for the handler.

Up to 3.8.0 the handler also started at the disconnect, so this pattern worked; a later start
would break it without a warning. Without a handler, such a sync iterator holds the response open
after a disconnect until its next item arrives, in every version: the library cannot interrupt a
thread, so the handler is the user's only way to wake it. An async generator has no such need. Cancellation reaches it at its next
`await`, so the race exits without the handler's help, and the early start only saves latency.

One task group offers three places for the handler. Each place breaks one of the two needs:

| Where the handler runs | It starts | It breaks when | Result | Test (`test_closeHandler_…`) |
|---|---|---|---|---|
| task of the race, unshielded (up to 3.8.0) | at the disconnect | a sibling returns: `_ping` or the grace loop seeing `active == False`, a generator that ends, a failed send | handler cut short | `whenSlowerThanPingInterval_…`, `whenSlowerThanGraceLoopPoll_…` |
| task of the race, shielded | at the disconnect | the handler waits for a producer blocked in `send()` on a memory stream. The race exit waits for the handler, the iterator close waits for the race exit, and only the iterator close releases the producer | deadlock until `close_handler_timeout`; the rest of the handler is skipped | `whenItWaitsForProducerBlockedInSend_…` |
| in the teardown, before, after or beside the iterator close | after the race exits | a sync iterator blocks its worker thread on `queue.get()`, and the handler would put the item. anyio cannot cancel the thread, so the race never exits and the handler never starts | deadlock with **no** deadline: `close_handler_timeout` is never armed | `whenSyncProducerIsBlocked_…` |
| **task of the outer group (4.0.0)** | at the disconnect | — | runs beside the race exit and the iterator close; the outer group's exit waits for both | all of `tests/test_client_close_handler.py` |

The same three placements as wait-for graphs. An arrow `X → Y` reads "X cannot go on until Y is
done"; a cycle is a deadlock:

```mermaid
flowchart LR
    subgraph A["handler in the teardown: cycle"]
        direction TB
        A1["handler"] -- "starts after" --> A2["race group exit"]
        A2 -- "waits for" --> A3["worker thread<br/>blocked in queue.get()"]
        A3 -- "waits for the item<br/>the handler puts" --> A1
    end
    subgraph B["handler shielded in the race: cycle"]
        direction TB
        B1["iterator close"] -- "starts after" --> B2["race group exit"]
        B2 -- "waits for" --> B3["handler"]
        B3 -- "waits for" --> B4["producer<br/>blocked in send()"]
        B4 -- "released only by" --> B1
    end
    subgraph C["handler in the outer group (4.0.0): no cycle"]
        direction TB
        C0["outer group exit"] -- "waits for" --> C1["handler"]
        C0 -- "waits for" --> C2["iterator close"]
        C2 -- "starts after" --> C3["race group exit"]
    end
```

In the outer group nothing in the teardown waits for the handler, and the handler waits for
nothing in the teardown. Only the outer group's exit waits for both, and nothing waits on that
exit in turn. A generator's `finally` and the handler may interleave at their awaits.

**No trick saves the single group.** A shielded task is still awaited by its group's exit (second
row). Every task started in a group lives in that group's one cancel scope, so the race cannot
be cancelled without also cancelling a handler that runs in it. The smallest scope that holds
the race, outlives it and is not cancelled with it is an enclosing task group.

**The structure has a cost.** The handler starts after the stream has been cancelled, so it must
not hand items to the stream (see above).

### Send Paths

| Send | Sent from | `send_timeout` | `_send_lock` | Interruption sets `_send_interrupted` |
|---|---|---|---|---|
| `http.response.start` | `_stream_response` | yes | no | yes |
| data chunk | `_stream_response` | yes | no | yes |
| ping | `_ping` | yes | yes; skipped when `active` is `False` | yes |
| closing frame | `_stream_response` | no | yes | yes |
| owed closing frame | `__call__`, after both groups | yes | no (all tasks done) | yes |
| HEAD start + empty body | `__call__` | yes | no | yes |

`_ping` skips its tick until the start send has returned (`_response_started`). Middleware may await
before it forwards the headers, and a ping sent meanwhile would reach the server ahead of them.

`_ping` re-checks `active` under the lock, and `_stream_response` sets it to `False` under the same
lock once its closing send returns, so no ping can follow the closing frame. `active` changes only
**after** that send (#235). If it changed first, `_listen_for_disconnect` could wake on any
non-disconnect message during the send, see `active == False`, return, and `cancel_on_finish`
would cancel the closing send itself.

Once the race has been cancelled, `_send_with_timeout` first calls
`anyio.lowlevel.checkpoint_if_cancelled()`, so **a cancelled stream never starts a send**. Without
it a send can follow the cancellation: `anext()` of a sync iterator returns its item after the
cancel (the worker thread is shielded), and nothing between that and the send is a checkpoint. A
server that raises `OSError` for a gone client (ASGI 2.4) would then fail the response on a plain
disconnect. The check comes before `_send_interrupted` can be set: no send started, so the
transport is intact and a closing frame can still follow.

The check sits behind `_race_scope.cancel_called`, a plain attribute read. It runs for every
event, and the unconditional coroutine call cost 0.5 µs per event, a fifth of the library's share
of a send (`test_stream_whenNotCancelled_thenNoCancellationCheckPerEvent`). The flag is set by
every end of the race: a task that returns, a task that raises, a disconnect. A cancellation from
outside does not set it. Nothing is lost there: that cancellation is delivered at the next
checkpoint, and no closing frame is owed to a response that leaves with `CancelledError`.

The closing send in `_stream_response` has no deadline. It needs none: it is not shielded, so a
disconnect or shutdown cancels a stalled send there
(`test_closingFrame_whenSendStalls_thenInterruptionEndsResponse`).

---

## Teardown After the Task Group

The teardown starts once the race group has exited, so every task of the race has finished. A
close handler may still be running: step 1 runs beside it, and the outer group then waits for it
before steps 2 and 3. Each step states what bounds it.

| Step | Runs when | Bounded by |
|---|---|---|
| 1. close the body iterator | always | `aclose()`: `cleanup_timeout`; a sync source's `close()`: nothing; both shielded |
| wait for the close handler | a disconnect with a handler | `close_handler_timeout`, shielded |
| 2. owed closing frame | no exception, see the conditions below | `send_timeout` |
| 3. background task | no exception | nothing |

### 1. Close the Body Iterator (#245, #234)

However the stream ends, `__call__` closes the body iterator exactly once, in a `finally` around
the task group, when it supports `aclose()`. That covers a normal end, client disconnect,
shutdown, encoding failures and interrupted sends (which leave a generator suspended at `yield`),
and cancellation from outside, including one that lands during the start send.

Why on every end: cancellation finalizes an async generator by itself, but an AnyIO memory receive
stream stays open after a cancelled `receive()`. Closing it makes an external producer's `send()`
raise `BrokenResourceError` instead of blocking forever or filling a buffer nobody reads.

Why after the task group, and never from inside a task:
- from `_stream_response` it raced a sibling `data_sender_callable`: on cancellation it closed
  the stream while the producer was still in its cancel handler, so a farewell `send_nowait()`
  hit the closed stream and the response raised `BrokenResourceError` on a plain disconnect
  (Flow 8);
- from `_ping` it cannot work: `_stream_response` is normally suspended in `__anext__()`, and
  `aclose()` raises `RuntimeError: aclose(): asynchronous generator is already running`;
- after the group exits nothing can race with `__anext__()`, and an interruption during the start
  send is covered too.

What gets closed:
- The iterable's own `aclose()` comes first, because it may release more than the iterator. A
  class-based iterable's `aclose()` is therefore also called on a normal end of stream.
- Otherwise the iterator the stream entered. When `__aiter__()` returns a separate object, only
  that object holds the running generator. That is why `_stream_response` iterates it with
  `anext()`: `async for` would call `__aiter__()` a second time.
- For synchronous content, closing Starlette's async wrapper does not close its source. After
  wrapper cleanup, the response calls the original iterable's `close()` or, if absent, the
  lazily entered iterator's `close()`. This includes successful streams and, for an iterable
  with its own `close()`, even a failed header send before iteration began.
- A receive stream passed as content is closed when the stream ends. To reuse one across
  responses, pass `receive_channel.clone()` (README).

How it is bounded:
- The async close runs in a shielded cancel scope, so asynchronous cleanup can still finish when the
  response is already cancelled.
- Nothing outside a shield can cancel it, so it has its own deadline, `cleanup_timeout`
  (default 30s, `None` = unbounded, #217). On expiry the cleanup is cancelled and a warning is
  logged. Whatever ended the stream then continues. The warning depends on `cancel_called`, not
  `cancelled_caught`: a generator that swallows the cancellation has still had its cleanup cut
  short.
- The deadline reaches only cleanup that can be cancelled. A nested shield or a blocking call in
  a generator's `finally` can still hang.
- A synchronous `close()` runs shielded in a worker with its own capacity limiter, outside
  `cleanup_timeout`. A full shared pool cannot prevent it from starting, but a close that never
  returns holds the response open. Give its blocking I/O a separate timeout.
- If `aclose()` or `close()` raises an `Exception`, it is logged and the original exception propagates, so a
  cleanup failure never hides the original failure.

Cost: disconnect and shutdown each wait up to `cleanup_timeout` for an `aclose()` that does slow
I/O. A finished generator or a memory stream closes at once, so the wait comes from class-based
iterables or from a generator suspended at `yield` whose `finally` does slow I/O. Open responses
close concurrently, so the async shutdown budget is `shutdown_grace_period + cleanup_timeout` in total,
not per response. A response whose client has just disconnected also waits for its close handler,
up to `close_handler_timeout`. The handler runs beside the close, so that response takes the
longer of the two, not their sum. The budget should fit within the server's graceful shutdown
timeout.

### 2. Send the Owed Closing Frame (#235)

When the exit signal cancels `_stream_response` while it waits for the next event, the closing
`more_body=False` frame was never sent. Without it uvicorn logs *"ASGI callable returned without
completing response"* and the client sees a truncated chunked body
(`RemoteProtocolError: incomplete chunked read`).

`__call__` therefore sends it after both groups, if they exited **without an exception** and all
four conditions hold:

| Condition | Why |
|---|---|
| `_response_started` | the start send must have completed: no response, no body |
| `not _response_complete` | `_stream_response` did not already send it |
| `_disconnect_message is None` | nobody is left to receive it |
| `not _send_interrupted` | a send that timed out, was cancelled or raised leaves the transport in an unknown state; another send could block shutdown |

In practice only the exit signal reaches this, when the stream is cancelled outside any send:
- **Shutdown while waiting for the next event** (the usual case): frame sent.
- **Shutdown during a data or ping send**: the cancelled send sets `_send_interrupted`, so **no**
  frame is sent and the client still sees a truncated body.
- **Shutdown after `anext()` returned, before the send started**: the send is skipped (see Send
  Paths) and `_send_interrupted` stays `False`: frame sent
  (`test_exitSignal_whenSyncIteratorYieldsAfterIt_thenItemIsNotSentAndClosingBodyIs`).

The send uses `send_timeout` and swallows `OSError`, the error ASGI 2.4 servers raise when the
peer has gone. `SendTimeoutError` is an `OSError` too. Either way the background task still runs.
Without `send_timeout`, a peer that stops reading stalls this send until the server cancels the
application. That `CancelledError` then skips the background task.

### 3. Run the Background Task

The background task runs only when no exception or outside cancellation left the task group. A
send timeout (headers, data or ping), a generator or encoding error, a close handler error, and an
outside cancellation all skip it.

---

## Flow 1: Normal Generator Exhaustion

```mermaid
sequenceDiagram
    participant G as generator
    participant S as _stream_response
    participant O as _ping, exit, disconnect
    participant T as __call__
    participant C as ASGI server
    S->>C: http.response.start
    loop every item
        S->>G: anext()
        G-->>S: item
        S->>C: chunk, more_body=True
    end
    G-->>S: StopAsyncIteration
    S->>C: closing frame, more_body=False (under _send_lock)
    Note over S: _response_complete = True, then active = False
    S->>T: returns, cancel_on_finish cancels siblings
    T->>O: cancel
    T->>G: aclose() (no-op for a finished generator)
    Note over T: no closing frame owed
    T->>T: background task
```

---

## Flow 2: Client Disconnect

```mermaid
sequenceDiagram
    participant G as generator
    participant S as _stream_response
    participant D as disconnect task
    participant H as close handler task
    participant T as __call__
    participant C as ASGI server
    S->>G: anext(), waiting for the next event
    C-->>D: http.disconnect
    Note over D: active = False, _disconnect_message recorded
    D->>H: start_soon, in the outer group
    D->>T: task_group.cancel_scope.cancel()
    par close handler, shielded, bounded by close_handler_timeout
        H->>H: await client_close_handler_callable(message)
    and teardown of the stream
        T-->>S: CancelledError at its await (in anext or in a send)
        S-->>G: CancelledError
        Note over T: the race group exits
        T->>G: aclose(), shielded, bounded by cleanup_timeout
    end
    Note over T: the outer group exits once both are done
    Note over T: no closing frame, the client is gone
    T->>T: background task
```

**The close handler runs to completion** (see The Close Handler). While it runs:

| Task | State |
|---|---|
| `_stream_response` | cancelled; a cancelled stream starts no further send (Send Paths) |
| generator | cancelled in `anext()`, or left at its `yield` if it had just produced an item and then closed by `aclose()`; a sync iterator only once its worker thread returns |
| `_ping` | cancelled, including a ping send blocked by backpressure |
| exit listener, grace period | cancelled |
| `data_sender_callable` | cancelled |

Only `close_handler_timeout` ends a handler that never returns. The iterator close does not wait
for the handler, and the handler does not wait for it.

---

## Flow 3: Server Shutdown (No Cooperative Shutdown)

The default when `shutdown_grace_period` is 0. If `shutdown_event` is given it is set, but the
stream is cancelled at once.

```mermaid
sequenceDiagram
    participant U as uvicorn
    participant W as poll task of the loop
    participant X as exit listener
    participant G as generator
    participant S as _stream_response
    participant T as __call__
    participant C as ASGI server
    U->>U: SIGTERM, patched handle_exit sets AppStatus.should_exit
    W->>W: polls every 0.5s, sees should_exit
    W->>X: finishes, sets the event of every stream
    Note over X: shutdown_event.set() if given, grace period 0
    X->>T: returns, cancel_on_finish cancels siblings
    T-->>S: CancelledError while waiting in anext
    S-->>G: CancelledError, no chance for a farewell
    T->>G: aclose(), shielded, bounded by cleanup_timeout
    T->>C: owed closing frame, more_body=False
    T->>T: background task
```

If the cancellation hits a data or ping send in flight instead, no closing frame is sent
(see Teardown step 2).

---

## Flow 4: Server Shutdown WITH Cooperative Shutdown (#167)

When `shutdown_event` and `shutdown_grace_period > 0` are given. The generator watches the event,
yields a farewell and returns.

```mermaid
sequenceDiagram
    participant X as exit listener
    participant G as generator
    participant S as _stream_response
    participant T as __call__
    participant C as ASGI server
    X->>X: exit signal seen
    X->>G: shutdown_event.set()
    par grace period
        X->>X: sleep(shutdown_grace_period)
    and generator cooperates
        G-->>S: farewell event
        S->>C: farewell chunk
        G-->>S: StopAsyncIteration
        S->>C: closing frame, more_body=False
        Note over S: active = False
    end
    S->>T: returns, cancel_on_finish cancels siblings, incl. the grace sleep
    T->>G: aclose() (no-op)
    Note over T: no closing frame owed, the farewell reached the client
    T->>T: background task
```

### Sub-scenario: Generator Ignores `shutdown_event` (Grace Expires)

```mermaid
sequenceDiagram
    participant X as exit listener
    participant G as generator
    participant S as _stream_response
    participant T as __call__
    participant C as ASGI server
    X->>G: shutdown_event.set()
    par grace period
        X->>X: sleep(shutdown_grace_period)
    and generator keeps going
        G-->>S: more events
        S->>C: chunks
    end
    Note over X: grace period elapsed
    X->>T: returns, cancel_on_finish cancels siblings
    T-->>S: CancelledError
    S-->>G: CancelledError, force-cancelled
    T->>G: aclose(), shielded
    T->>C: owed closing frame, unless a send was cut
    T->>T: background task
```

A grace period without `shutdown_event` only delays the cancellation: the generator is never
told that shutdown has begun.

---

## Flow 5: Send Timeout

Both writing tasks share `_send_with_timeout()`, which applies `send_timeout`. There are therefore
**three** origins. All set `_send_interrupted` and raise `SendTimeoutError`, and all end with
`SendTimeoutError` leaving `__call__`. None sends a closing frame or runs the background task.

### 5a: Data Send Times Out

```mermaid
sequenceDiagram
    participant G as generator
    participant S as _stream_response
    participant T as __call__
    participant C as ASGI server
    G-->>S: item
    S->>C: chunk, inside move_on_after(send_timeout)
    Note over C: peer stops reading, send hangs
    Note over S: deadline: _send_interrupted = True
    S-->>T: raises SendTimeoutError, task group cancels siblings
    Note over G: suspended at yield, not running
    T->>G: aclose() runs its finally (GeneratorExit)
    T-->>T: SendTimeoutError leaves __call__
```

### 5b: Heartbeat Send Times Out (Idle Stream)

The case `send_timeout` exists for: the client keeps the socket open but stops reading, so no
`http.disconnect` ever arrives and the heartbeat is the only traffic. Before this path was covered,
`_ping` blocked forever *while holding `_send_lock`*, which also deadlocked the closing send of
`_stream_response`.

```mermaid
sequenceDiagram
    participant G as generator
    participant S as _stream_response
    participant P as _ping
    participant T as __call__
    participant C as ASGI server
    S->>G: anext(), generator idle
    P->>P: sleep(ping_interval)
    P->>C: ping under _send_lock, inside move_on_after(send_timeout)
    Note over C: peer stops reading, send hangs
    Note over P: deadline: _send_interrupted = True
    P-->>T: raises SendTimeoutError, task group cancels siblings
    T-->>S: CancelledError thrown into the suspended anext
    S-->>G: CancelledError, its finally runs
    T->>G: aclose() (no-op, already finalized)
    T-->>T: SendTimeoutError leaves __call__
```

Asserted by `test_ping_whenSendTimesOut_thenTearsDownResponseAndRunsCleanup`.

### 5c: Headers Send Times Out

`_ping` sends nothing before the headers are out, so no heartbeat can time out for a start send that
stalls: it needs the timeout itself. The generator has not started, so its `finally` does not run.
Middleware that holds the headers back for longer than `send_timeout` ends the response this way too.

Asserted by `test_startSend_whenPeerStalls_thenRaisesSendTimeoutError`.

---

## Flow 6: Failure Inside the Response

Any task that raises cancels its siblings. After the iterator is closed, the exception leaves
`__call__`. No closing frame is sent and the background task does not run.

| Failure | Raised in | Generator state at close |
|---|---|---|
| generator raises | `_stream_response`, from `anext()` | finished, `aclose()` is a no-op |
| encoding fails (`ensure_bytes`) | `_stream_response` | suspended at `yield`, `aclose()` runs its `finally` |
| `data_sender_callable` raises | the producer task | cancelled in `anext()` |
| `client_close_handler_callable` raises | the close handler task, in the outer group | cancelled in `anext()` |

`data_sender_callable` is not wrapped in `cancel_on_finish`: a producer that **returns** leaves
the stream running until another task ends it.

---

## Flow 7: Cancellation From Outside

The ASGI server, a middleware or a caller's cancel scope cancels the task running `__call__`.

```mermaid
sequenceDiagram
    participant O as outer scope
    participant T as __call__
    participant S as response tasks
    participant G as generator
    O->>T: cancel
    T-->>S: CancelledError into every task
    Note over S: possibly during the start send: _entered_iterator is None,<br/>only the iterable's own aclose() can be used
    T->>G: aclose(), shielded so it can still await, bounded by cleanup_timeout
    T-->>O: CancelledError propagates
    Note over T: no closing frame, no background task
```

A close handler that is running at that moment is shielded: the cancellation waits for it, for up
to `close_handler_timeout`.

---

## Flow 8: Push Producer With a Memory Stream (#245)

`data_sender_callable` writes into an AnyIO memory send stream whose receive end is the body
iterator. On a client disconnect:

```mermaid
sequenceDiagram
    participant P as data_sender_callable
    participant R as receive stream (body)
    participant S as _stream_response
    participant D as _listen_for_disconnect
    participant T as __call__
    D->>T: http.disconnect, returns, cancel siblings
    T-->>S: CancelledError in receive(), R stays open
    T-->>P: CancelledError
    P->>R: farewell send_nowait() in its cancel handler, lands in the buffer
    Note over T: task group exits only after P has finished
    T->>R: aclose()
    Note over R: buffered farewell dropped, any outside producer's send()<br/>now raises BrokenResourceError
```

Before #245, `_stream_response` closed the stream on cancellation while `P` was still running its
cancel handler. The farewell `send_nowait()` then hit the closed stream, and the response raised
`BrokenResourceError` on a plain disconnect. Asserted by
`test_stream_whenProducerSendsAfterCancellation_thenResponseEndsWithoutError`.

---

## Shutdown Detection: Two-Layer Architecture

```mermaid
flowchart TD
    subgraph L1["Layer 1: signal capture, process-wide"]
        SIG["SIGTERM / SIGINT"] --> HE["uvicorn Server.handle_exit<br/>monkey-patched at import"]
        HE -- "if enable_automatic_graceful_drain" --> SE["AppStatus.should_exit = True"]
        HE --> ORIG["original uvicorn handler"]
        APP["application code"] -- "manual" --> SE
        FB["fallback (#132): Server.should_exit via<br/>signal.getsignal(SIGTERM).__self__<br/>re-resolved every poll, never copied (#211)"]
    end
    subgraph L2["Layer 2: one poll task per event loop"]
        PA["_poll_for_shutdown, loop A<br/>polls every 0.5s"]
        PB["_poll_for_shutdown, loop B<br/>polls every 0.5s"]
    end
    SE --> PA
    SE --> PB
    FB -. "if enable_automatic_graceful_drain" .-> PA
    FB -. "if enable_automatic_graceful_drain" .-> PB
    PA -- "finishes" --> LA["_listen_for_exit_signal returns<br/>in each response on loop A"]
    PB -- "finishes" --> LB["_listen_for_exit_signal returns<br/>in each response on loop B"]
```

- The first response on a loop starts the poll task, and all responses of the loop wait for it
  (#152). Each waits on its own event in `_Watcher.waiters`, and one done callback of the task sets
  them all. They do not use `await task`: a cancelled response would cancel the task for all others.
  Nor `asyncio.wait({task})`: it adds a callback to the task per response, and removing one scans
  them all, so many clients disconnecting at once would block the loop for quadratic time.
- `_watchers` maps each loop to its `_Watcher`, which holds the poll task. The key is the loop, not
  the thread, because a task belongs to its loop (#140). A loop closed without cancelling its tasks
  therefore cannot affect the next loop on the same thread.
- Both references in `_watchers` are weak. The task refers to its loop, so a strong reference to the
  watcher would keep the closed loop in memory.
- `_listen_for_exit_signal` returns at once if shutdown is already requested. The poll task may be
  asleep at that moment, and a new stream must not stay open until its next poll.
- If other code cancels the poll task, all streams of that loop end.
- Detection latency is up to one poll interval (0.5s).
- Without a running asyncio loop (e.g. trio, which the tests only simulate) each response polls
  for itself. This is best effort.
- `AppStatus.disable_automatic_graceful_drain()` turns off both the patched flag and the fallback.
  The application then has to set `AppStatus.should_exit` itself, or streams never end on
  shutdown.

The fallback is server-scoped on purpose (#211). `AppStatus.should_exit` is process-global and
never reset. Copying one server's exit into it would cancel every stream of every later server in
the process. Resolving the server only once, when the poll task starts, has the same effect for a
server started within one poll interval: the old poll task still holds the stopped server. uvicorn
restores the SIGTERM handler only after `serve()` returns, so re-resolving still finds a server
that is draining.

Two uvicorn stops are not detected, and an open stream then keeps the server from stopping. In both
cases the application has to set `AppStatus.should_exit`:

- The server runs outside the main thread and is stopped through its own `should_exit`. uvicorn
  installs no signal handler there, so the fallback cannot find the server.
- `limit_max_requests` is reached. uvicorn does not set `should_exit` in this case.

---

## Summary: Who Wins the Race?

| End of stream | Ends the race | Generator sees | Closing frame | Background | Leaves `__call__` |
|---|---|---|---|---|---|
| Generator exhausted | `_stream_response` returns | normal end | from `_stream_response` | yes | — |
| Client disconnects | `_listen_for_disconnect` | `CancelledError` | no | yes | — |
| Shutdown, no grace | exit listener | `CancelledError` | owed frame¹ | yes | — |
| Shutdown, grace, generator cooperates | `_stream_response` returns | `shutdown_event`, ends itself | from `_stream_response` | yes | — |
| Shutdown, grace expires | exit listener, after the grace period | `CancelledError` | owed frame¹ | yes | — |
| Client disconnect during grace | `_listen_for_disconnect` | `CancelledError` | no | yes | — |
| Data send times out | `_stream_response` raises | `GeneratorExit` from `aclose()` | no | no | `SendTimeoutError` |
| Headers send times out | `_stream_response` raises | nothing, it never started | no | no | `SendTimeoutError` |
| Heartbeat send times out | `_ping` raises | `CancelledError` | no | no | `SendTimeoutError` |
| Generator, encoding or producer error | the raising task | see Flow 6 | no | no | the error |
| Cancellation from outside | — | `CancelledError` | no | no | `CancelledError` |

The body iterator is `aclose()`d in every row, after all tasks of the race have finished. In the
two disconnect rows `client_close_handler_callable` runs shielded beside that teardown and the
`aclose()`; `__call__` waits for both.

¹ Only if no send was interrupted. A shutdown that cancels a data or ping send in flight leaves the
body truncated.
