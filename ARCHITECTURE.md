# Shutdown & Cancellation Flow

## Task Group Architecture

When `EventSourceResponse.__call__` is invoked, it creates an `anyio` task group with
four concurrent tasks, each wrapped in `cancel_on_finish`. **Whichever task returns first
cancels all siblings** via `task_group.cancel_scope.cancel()`.

```
EventSourceResponse.__call__(scope, receive, send)
   |
   v
anyio.create_task_group()
   |
   +-- cancel_on_finish(_stream_response)      # pushes SSE data to client
   +-- cancel_on_finish(_ping)                 # keepalive pings every ~15s
   |                                           # (skipped entirely when ping=0)
   +-- cancel_on_finish(_listen_for_exit_signal_with_grace)  # server shutdown
   +-- cancel_on_finish(_listen_for_disconnect) # client disconnect
   |   (+ optional: data_sender_callable)
   |
   v
All tasks finished --> aclose() body iterator --> closing frame (if owed)
                   --> background task (if any) --> return
```

---

## The `cancel_on_finish` Pattern

```python
async def cancel_on_finish(coro):
    await coro()                        # run until coro returns
    task_group.cancel_scope.cancel()    # then cancel ALL sibling tasks
```

This makes the task group a **race**: the first task to complete wins and kills the rest.

However the stream ends, `__call__` closes the body iterator exactly once, in a
`finally` around the task group, when it supports `aclose()`. That covers a normal end,
client disconnect, shutdown, encoding failures and interrupted sends (which leave the
iterator suspended at `yield`), and cancellation from outside, including one that
lands during the start send. Cancellation finalizes an async generator by itself, but
an AnyIO memory receive stream stays open after a cancelled `receive()`; closing it
makes an external producer's `send()` raise `BrokenResourceError` instead of blocking
or filling an abandoned buffer.

The close waits for the task group to exit, so every task has finished first:
- nothing can race with `__anext__()`;
- a `data_sender_callable` producer has finished its cancel handler before its stream
  is closed. Closing earlier, inside `_stream_response`, raced the sibling producer: a
  farewell `send_nowait()` in its cancel handler hit the closed stream and escaped the
  task group as `BrokenResourceError`. Now the farewell lands in the buffer and is
  dropped.

The close targets the iterator the stream entered: when `__aiter__()` returns a
separate object, that object holds the running generator. An iterable's own
`aclose()` takes priority, because it may release more than the iterator.
The close runs in a shielded cancel scope so asynchronous cleanup can finish even
when the response is already cancelled.
If `aclose()` raises an `Exception`, it is logged and the original exception
propagates, so cleanup failures do not mask the original failure.

Nothing outside a shield can cancel it, so the close has its own deadline,
`cleanup_timeout` (#217). On expiry the cleanup is cancelled, a warning is logged and
the original exception is re-raised. The deadline only reaches cleanup that can be
cancelled: a nested shield or a blocking call in the generator's `finally` can still
hang. Because the close runs on every end of the stream, disconnect and shutdown can
each wait up to `cleanup_timeout` for an `aclose()` that does slow I/O. A finished
async generator or a memory stream closes at once, so in practice that means
class-based iterables, or a generator suspended at `yield` whose `finally` does slow
I/O. Open responses close concurrently, so the shutdown budget is
`shutdown_grace_period + cleanup_timeout`, not that sum per response. The closing `more_body=False` frame needs no deadline because it is not
shielded, so a disconnect or shutdown can already cancel a stalled send.

---

## Flow 1: Normal Generator Exhaustion

```
Generator yields all items and finishes naturally.

_stream_response         _ping        _exit_signal    _disconnect
      |                    |               |               |
  async for data:          |               |               |
    send(chunk)       sleep(15)       wait(event)     receive()
    send(chunk)            |               |               |
      ...                  |               |               |
  [generator ends]         |               |               |
  self.active = False      |               |               |
  send(more_body=False)    |               |               |
  return                   |               |               |
      |                    |               |               |
  cancel_on_finish ----> CANCEL          CANCEL          CANCEL
      |
      v
  Task group exits cleanly
```

---

## Flow 2: Client Disconnect

```
Client closes connection (browser navigates away, network drop).

_stream_response         _ping        _exit_signal    _disconnect
      |                    |               |               |
  async for data:     sleep(15)       wait(event)     receive()
    send(chunk)            |               |               |
      |                    |               |          http.disconnect
      |                    |               |          self.active=False
      |                    |               |          return
      |                    |               |               |
      |               cancel_on_finish <-------- CANCEL <--+
      |                    |               |
   CANCEL <----------------+----- CANCEL <-+
      |
      v
  Task group exits (iterator cancelled in __anext__ or during send)
      |
      v
  __call__ aclose()s the iterator
```

---

## Flow 3: Server Shutdown (No Cooperative Shutdown)

Default behavior when `shutdown_event` is not provided.

```
                          SIGTERM / SIGINT
                               |
                               v
                    Server.handle_exit() [monkey-patched]
                               |
                    AppStatus.should_exit = True
                               |
                               v
              _shutdown_watcher (polls every 0.5s)
                               |
                    detects should_exit == True
                               |
                    broadcasts to all registered anyio.Events
                               |
                               v

_stream_response         _ping        _exit_signal_with_grace    _disconnect
      |                    |                    |                      |
  async for data:     sleep(15)       _listen_for_exit_signal()   receive()
    send(chunk)            |                    |                      |
      |                    |             event.wait() returns          |
      |                    |                    |                      |
      |                    |             shutdown_event = None         |
      |                    |             grace_period = 0              |
      |                    |             --> return immediately        |
      |                    |                    |                      |
   CANCEL <------------ CANCEL <-- cancel_on_finish           CANCEL <-+
      |
      v
  Generator receives CancelledError (no chance for farewell)
  Task group exits
```

---

## Flow 4: Server Shutdown WITH Cooperative Shutdown (Issue #167)

When `shutdown_event` and `shutdown_grace_period` are provided.

```
                          SIGTERM / SIGINT
                               |
                               v
                    AppStatus.should_exit = True
                               |
                    _shutdown_watcher broadcasts
                               |
                               v

_stream_response         _ping        _exit_signal_with_grace    _disconnect
      |                    |                    |                      |
  async for data:     sleep(15)       _listen_for_exit_signal()   receive()
    send(chunk)            |                    |                      |
      |                    |             event.wait() returns          |
      |                    |                    |                      |
      |                    |             shutdown_event.set()          |
      |                    |              (user event signaled)        |
      |                    |                    |                      |
      |                    |             move_on_after(grace_period)   |
      |                    |              |                            |
      |                    |              +-- while self.active:       |
      |                    |              |     sleep(0.1)             |
      |                    |              |                            |
  [generator sees event]   |              |     (polling...)           |
  yield farewell event     |              |                            |
  return                   |              |                            |
  self.active = False      |              |                            |
  send(more_body=False)    |              |                            |
  return                   |              |                            |
      |                    |              |                            |
  cancel_on_finish -----> CANCEL         CANCEL                  CANCEL
      |
      v
  Clean exit! Farewell event reached client.
```

### Sub-scenario: Generator ignores shutdown_event (grace expires)

```
_stream_response                    _exit_signal_with_grace
      |                                      |
  async for data:                   _listen_for_exit_signal() returns
    send(chunk)                              |
      |                             shutdown_event.set()
      |                                      |
  [generator ignores event,        move_on_after(grace_period)
   keeps yielding]                   |
      |                              +-- while self.active:
      |                              |     sleep(0.1)
      |                              |       ...
      |                              |     (grace_period seconds pass)
      |                              |
      |                              +-- move_on_after EXPIRES
      |                                      |
      |                                    return
      |                                      |
   CANCEL <----------------------- cancel_on_finish
      |
      v
  Generator receives CancelledError (force-cancelled)
```

---

## Flow 5: Send Timeout

`send_timeout` is applied by `_send_with_timeout()`, which both writing tasks
share. There are therefore **two** origins, and they clean up differently.

### 5a: Data send times out

```
_stream_response         _ping        _exit_signal    _disconnect
      |                    |               |               |
  async for data:          |               |               |
    move_on_after(timeout):|               |               |
      send(chunk)          |               |               |
        [send hangs!]      |               |               |
           ...             |               |               |
    [timeout expires]      |               |               |
    timeout detected       |               |               |
    raise SendTimeoutError |               |               |
      |                    |               |               |
  EXCEPTION propagates through cancel_on_finish into task group
  Task group cancels all siblings
  __call__ aclose()s the iterator, then SendTimeoutError propagates
```

### 5b: Heartbeat send times out (idle stream)

The case `send_timeout` exists for: the client keeps the socket open but stops
reading, so no `http.disconnect` ever arrives and the heartbeat is the only
traffic. Before this path was covered, `_ping` blocked forever *while holding
`_send_lock`*, which also deadlocked `_stream_response`'s terminal send.

```
_stream_response         _ping        _exit_signal    _disconnect
      |                    |               |               |
  suspended in       await sleep(interval) |               |
  __anext__()             |                |               |
  (generator idle)   async with _send_lock:|               |
      |              move_on_after(timeout):               |
      |                send(ping)          |               |
      |                  [send hangs!]     |               |
      |              [timeout expires]     |               |
      |              timeout detected      |               |
      |              raise SendTimeoutError|               |
      |                    |               |               |
  EXCEPTION propagates through cancel_on_finish into task group
  Task group cancels all siblings
      |                    |               |               |
  CancelledError thrown into the suspended __anext__
  Generator's finally block runs
```

**Why 5b does not `aclose()` the iterator.** `_ping` cannot: `_stream_response` is
typically suspended inside `body_iterator.__anext__()`, where `ag_running_async` is
set, and `aclose()` would raise `RuntimeError: aclose(): asynchronous generator is
already running`. Cancellation already finalizes the generator, so the ping path
relies on that; `__call__` then closes the iterator once the task group has exited.
Asserted by `test_ping_whenSendTimesOut_thenTearsDownResponseAndRunsCleanup`.

---

## Shutdown Detection: Two-Layer Architecture

```
Layer 1: Signal Capture (process-wide)
+------------------------------------------------------------------+
|                                                                  |
|  SIGTERM/SIGINT                                                  |
|       |                                                          |
|       v                                                          |
|  uvicorn.Server.handle_exit()  [monkey-patched at import time]   |
|       |                                                          |
|       v                                                          |
|  AppStatus.should_exit = True                                    |
|  + calls original uvicorn handler                                |
|                                                                  |
|  Fallback (monkey-patch fails, e.g. uvicorn 0.29+):             |
|  _get_uvicorn_server() introspects signal.getsignal(SIGTERM)    |
|  to find uvicorn's Server instance and check .should_exit        |
|  - re-resolved on every watcher poll (Issue #211)                |
|  - NEVER copied into AppStatus.should_exit (Issue #211)          |
|                                                                  |
+------------------------------------------------------------------+

The fallback is server-scoped on purpose. `AppStatus.should_exit` is
process-global and never reset, so copying a server's exit into it cancels
every stream of every later server in the process. Resolving the server only
once at watcher start has the same effect for a server started within one
poll interval (0.5s): the old watcher still holds the stopped server. uvicorn
restores the SIGTERM handler only after `serve()` returns, so re-resolving
still finds a server that is draining.

Layer 2: Per-Thread Broadcast (thread-local)
+------------------------------------------------------------------+
|                                                                  |
|  Thread A (main event loop)          Thread B (secondary loop)   |
|  +----------------------------+     +------------------------+   |
|  | _thread_state.shutdown_state|     | _thread_state (separate)|  |
|  |   .events = {ev1, ev2, ev3}|     |   .events = {ev4}      |  |
|  |   .watcher_started = True  |     |   .watcher_started=True|  |
|  +----------------------------+     +------------------------+   |
|           |                                   |                  |
|    _shutdown_watcher()                 _shutdown_watcher()       |
|    polls AppStatus.should_exit         polls AppStatus.should_exit|
|    every 0.5s                          every 0.5s                |
|           |                                   |                  |
|    on True: ev1.set()                  on True: ev4.set()        |
|             ev2.set()                                            |
|             ev3.set()                                            |
|                                                                  |
+------------------------------------------------------------------+
```

Each SSE connection registers its own `anyio.Event` with the thread's shutdown state.
One watcher per thread broadcasts to all connections in that thread.

---

## Summary: Who Wins the Race?

| Scenario | Task that returns first | Effect on generator |
|---|---|---|
| Generator exhausted | `_stream_response` | Clean exit, farewell sent |
| Client disconnects | `_listen_for_disconnect` | CancelledError |
| Server shutdown (no grace) | `_listen_for_exit_signal_with_grace` | CancelledError |
| Server shutdown (with grace, generator cooperates) | `_stream_response` | Clean exit, farewell sent |
| Server shutdown (with grace, generator ignores) | `_listen_for_exit_signal_with_grace` (after timeout) | CancelledError |
| Send timeout (data) | `_stream_response` (via exception) | SendTimeoutError, iterator `aclose()`d |
| Send timeout (heartbeat) | `_ping` (via exception) | SendTimeoutError, finalized by task-group cancellation |
| Client disconnect during grace | `_listen_for_disconnect` | Grace period cut short |
