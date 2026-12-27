# Testing

How this library is tested, what each kind of test is for, and what to do when one fails.

## The layers

| Layer | Question it answers | Where | Run with | Runs on a pull request | Can fail it |
|---|---|---|---|---|---|
| Behaviour tests | Does the response do what the ASGI contract and the README promise? | `tests/test_*.py` | `make test-unit` | yes, Python 3.11 to 3.15 | yes |
| Issue regressions | Does a fixed bug stay fixed? | `tests/test_issue{N}.py` | `make test-unit` | yes | yes |
| Performance budgets | Did the cost of a connection change? | `tests/perf/test_budgets.py` | `make test-unit` | yes | yes |
| Timings | How much faster or slower is this change than `main`? | `benchmarks/` | `make perf-compare` | yes, as a report | no |
| Release log | What did each release cost, and how does it compare with the one before? | `benchmarks/releases.md` | `perf-log` workflow, then `make perf-log-fetch` | no, started by hand after a release | no |
| Integration | Does it work with a real uvicorn over a real socket? | `tests/integration/` | `make test-docker` | no, needs Docker | |
| Experiments | Examples and multi-consumer runs that are not regular tests | `tests/experimentation/` | `make test-experimentation` | no | |

```mermaid
flowchart LR
    PR["pull request"] --> BUILD["workflow: build<br/>Python 3.11 to 3.15"]
    PR --> PERF["workflow: perf<br/>Python 3.15"]
    BUILD --> LINT["make lint, make ty"]
    BUILD --> UNIT["make test-unit<br/>behaviour, regressions,<br/>performance budgets,<br/>coverage of at least 85%"]
    PERF --> CMP["timings: base against<br/>the pull request"]
    LINT --> GATE{{"must pass<br/>to merge"}}
    UNIT --> GATE
    CMP --> REPORT[/"table in the<br/>job summary"/]
    LOCAL["developer machine"] -.-> DOCKER["make test-docker"]
    LOCAL -.-> EXP["make test-experimentation"]
```

The release workflow builds and publishes a tag. It runs no tests of its own and relies on `main`
being green.

## Behaviour tests and issue regressions

Most of them run without a server and without a socket. They call the response as an ASGI
application with stub `send` and `receive` functions; a few go through Starlette's `TestClient`
or an in-process HTTP client. Where the behaviour depends on uvicorn, a test starts a real server.

| File | Covers |
|---|---|
| `test_sse.py` | The response: streaming, pings, headers, disconnect, send timeout, closing of the generator |
| `test_event.py` | Encoding of `ServerSentEvent` and `JSONServerSentEvent` |
| `test_response_completion.py` | The closing `more_body=False` message is sent unless the client is gone |
| `test_client_close_handler.py` | The close handler runs to completion after a disconnect |
| `test_streaming_parity.py` | Behaviour kept in step with Starlette's `StreamingResponse` |
| `test_shutdown_detection.py` | Open streams end on shutdown: many streams, loops and threads |
| `test_shutdown_uvicorn.py` | The same with a real uvicorn server, stopped by its flag and by SIGTERM |
| `test_multi_loop.py` | One poll task per event loop and thread, `handle_exit()`, the switch for automatic draining |
| `test_fastapi.py` | The FastAPI usage in the README, against the real FastAPI: payloads and OpenAPI |
| `test_broadcasting_example.py`, `test_connection_limit_example.py` | Two of the programs in `examples/` |
| `test_issue{N}.py` | One file per fixed issue, named after its number |

Conventions:

- Test names follow `test_{method}_when{Condition}_then{Expected}`.
- A bug fix comes with a test in `tests/test_issue{N}.py` that fails without the fix.
- `tests/conftest.py` resets `AppStatus` around every test and runs the tests on asyncio only.
  Trio is not tested.
- A test that checks whether the library stopped a generator records it in the generator's
  `finally` and reads the record before its own cancel. `except CancelledError` misses a
  generator that is closed at its `yield`, and the test's own cancel stops the generator too.
- `make test-unit` fails below 85% coverage (`pyproject.toml`).

## Performance

Two questions, two tools. The split follows from one measurement: the same code, on the same
machine, took 171 µs per response in a quiet minute and 1,290 µs under load. The number of
event-loop steps it needed was 16 both times.

```
                 cost of one connection
                          |
          +---------------+----------------+
          |                                |
    counted exactly                 measured in time
    loop steps, tasks, bytes        milliseconds
          |                                |
    same on every machine           differs with machine and load
          |                                |
    PERFORMANCE BUDGETS             TIMINGS
    tests/perf/test_budgets.py      benchmarks/ with asv
    exact value, fails the PR       base against PR, report only
```

### Performance budgets

`tests/perf/test_budgets.py` pins five numbers. The values are at the top of that file.

| Budget | What it catches |
|---|---|
| Loop steps per response | An extra task, task group or checkpoint in start-up or teardown |
| Loop steps per event | An extra checkpoint on the hot path |
| Tasks per idle connection | An extra task per connection |
| Bytes per idle connection | More state per connection |
| Bytes retained per completed response | A leak |

The counts are the same on Python 3.11 to 3.15 and are checked on every version. Object sizes
differ between Python versions, so the bytes per idle connection are checked on Python 3.15
only and with a tolerance of 2%.

When a budget test fails, the cost of a connection changed:

```mermaid
flowchart TD
    F["budget test fails"] --> Q{"Is the new cost<br/>intended?"}
    Q -- no --> FIX["Find what added the step,<br/>task or bytes, and remove it"]
    Q -- yes --> UPD["Change the number in<br/>tests/perf/test_budgets.py<br/>in the same commit"]
    UPD --> MSG["Say in the commit message<br/>what the cost buys"]
    MSG --> LOG["git log -p on that file is<br/>the history of these costs"]
```

Do not widen a tolerance to make a test pass. The first entry in that history is version 4.0.0:
its close handler fix raised the loop steps per response from 16 to 17 and the bytes per idle
connection by 1.8 KB.

### Timings

[asv](https://asv.readthedocs.io) (airspeed velocity) measures how long six workloads take on
two commits and prints the ratio. The workloads are in `benchmarks/benchmarks/response.py`.

```bash
make perf-compare               # main against HEAD
make perf-compare BASE=v3.8.0   # any tag, branch or commit against HEAD
make perf-noise                 # HEAD against a copy of itself, 10 times
```

```mermaid
sequenceDiagram
    participant R as benchmarks/report.py
    participant A as asv
    participant E as one virtualenv, Python 3.15
    R->>A: asv continuous base head
    A->>E: build a wheel of each commit
    loop two rounds, order alternating
        A->>E: install the wheel of base
        E-->>A: timings of the six workloads
        A->>E: install the wheel of head
        E-->>A: timings of the six workloads
    end
    A-->>R: table with before, after and ratio
    R-->>R: print it, and in CI add it to the job summary
```

Both commits are measured in the same minutes, in alternating rounds, with the same
dependencies. That is the only kind of timing comparison that holds: a stored number from
another day or another machine is not a baseline.

What to know before using it:

- asv measures **commits**, not the working tree. Commit a change before measuring it.
- The benchmark file is always taken from the working tree and run against both commits. It
  uses only what old releases also have, so it can measure them.
- The first run builds the environment and takes about a minute longer.
- It writes `benchmarks/.asv/` (git-ignored) and `~/.asv-machine.json`.
- `make perf-noise` creates one commit object that no branch or ref points to. Nothing in the
  working tree, the index or the branches changes.

Reading the table, here version 3.8.0 against 4.0.0:

```
| Change | Before [6adad68b] | After [366bd38c] | Ratio | Benchmark                                |
|--------|-------------------|------------------|-------|------------------------------------------|
| +      | 323±8ms           | 381±20ms         |  1.18 | time_complete_2k_responses               |
| +      | 60.3±2ms          | 69.3±0.7ms       |  1.15 | time_open_and_disconnect_300_connections |
|        | 9.75±0.01ms       | 9.80±0.1ms       |  1.01 | time_control_starlette_stream_20k_chunks |
|        | 71.3±1ms          | 71.2±0.6ms       |  1.00 | time_stream_20k_events                   |
|        | 1.58±0.04μs       | 1.57±0.01μs      |  0.99 | time_encode_event                        |
```

1. Read `time_control_starlette_stream_20k_chunks` first. It streams through Starlette's own
   response and runs none of this library's code, so its ratio has to be about 1.00. If it is
   not, the run was disturbed; repeat it.
2. A ratio above 1 means slower. `+` marks a slowdown and `-` a speed-up that asv considers
   significant: more than 10% and outside the measured scatter. `~` in front of a ratio means
   the scatter was too large to tell.
3. A single run is an indication, not a verdict. A second run of the comparison above, minutes
   later on the same machine, gave 1.08 and ~1.14 for the first two rows and marked neither.
   The loop steps said 16 against 17 every time. This is why timings report and budgets gate.

In CI the `perf` workflow has two jobs. Neither fails because of a timing; they fail only when
the benchmarks cannot run.

| Job | Runs | Output |
|---|---|---|
| Timings against the base branch | On every pull request | The table above in the job summary |
| Noise of the runner | When started by hand, and on pull requests that change `benchmarks/` or the workflow | Lowest and highest ratio per benchmark over 3 comparisons of a commit with itself; a run started by hand can ask for more |

The noise job answers how large a ratio GitHub's runners report when nothing changed. Any
future decision to let a timing fail a pull request has to start from that number.

Its first run (2026-12-15, one runner, 10 repetitions) gave ratios from 0.95 to 1.03 and
reported none of the 50 comparisons as changed. One run is a sample, not a bound: repeat it
before choosing a threshold.

### Release log

`benchmarks/releases.md` has one line per release: the four counts of the budgets, and the
timings as ratios to the release before it. `time_disconnect_10k_connections_at_once` is not in
the log: the releases recorded before it existed have no value for it. The log answers what a pull
request cannot: how the cost of a connection moved over many releases.

```mermaid
flowchart LR
    TAG["release is tagged"] --> START["start the perf-log<br/>workflow by hand"]
    START --> EACH["for every release missing<br/>from the log: compare it<br/>with its predecessor"]
    EACH --> ARTIFACT[/"artifact: the log<br/>with the new lines"/]
    ARTIFACT --> FETCH["make perf-log-fetch<br/>in a clone"]
    FETCH --> COMMIT["check the diff<br/>and commit"]
```

After a release:

1. Start the workflow: Actions, `perf-log`, "Run workflow". It finds the releases that the
   log does not have.
2. When it has finished, run `make perf-log-fetch` on `main`. It replaces
   `benchmarks/releases.md` by the log of the newest run.
3. Check the new lines with `git diff` and commit them.

The workflow has read access only. It runs old releases with the dependencies of today, so
it gets no right to push or to open a pull request; the log reaches the repository through
a commit made by a person.

How a line comes about:

- Every release is compared with its predecessor in one asv run, in alternating rounds on
  the same runner. A ratio is therefore a comparison of two neighbours under the same
  conditions, not of two measurements from different days.
- The counts come from `benchmarks/benchmarks/counters.py`. It measures the same four numbers
  as the budgets, a second time, because asv has to run it against old releases, where
  `tests/perf/` does not exist. `tests/perf/test_release_log.py` fails when the two disagree.
- The log is recorded in CI only, so that all lines come from the same kind of machine.
  `benchmarks/report.py log` refuses to write to it elsewhere; `--output` with another file
  lets you try it.

How to read it:

- **Counts** compare down the whole table.
- **Timings** compare a release only with the one named in "Timings against". Read the
  control column first, as in the table of a pull request.
- Every release is measured with the dependencies of the day in "Measured", not with those of
  its own time. A new Starlette or anyio can move a count without any change in this library.
  Lines are never measured again, so such a step shows up between two lines measured on
  different days; the budgets, which use the locked dependencies, tell the two cases apart.

## Integration tests

`make test-docker` builds the image from `Dockerfile` and starts uvicorn in a container. Three
clients consume a stream, the container is killed, and the test checks that every client sees
the broken connection and received the expected events. These tests need a Docker socket and
do not run in CI.

## Experiments

`tests/experimentation/` holds runs with several consumers against a real uvicorn and a worked
example of a close handler. They need the extra dependency group
(`uv sync --group experimentation`), carry the `experimentation` marker and are excluded from
`make test-unit`.

## Which test for which change

| Change | Add or update |
|---|---|
| New behaviour or option | A test in the matching `tests/test_*.py` |
| Bug fix | `tests/test_issue{N}.py`, failing without the fix |
| Change to task groups, locks, timeouts or the streaming loop | Run `make test-unit`; if a budget moves, follow the flow above. Then `make perf-compare` |
| Change to an example in `examples/` | The example's test, if it has one |
| New benchmark | `benchmarks/benchmarks/response.py`; the pull request then runs the noise job |
| New release | Start the `perf-log` workflow, then `make perf-log-fetch` and commit |

## Known gaps

- The integration tests do not run in CI, and `tests/integration/README.md` is out of date.
- CI runs on Linux only. The budgets were measured on macOS and hold on Linux; the bytes per
  idle connection have a 2% tolerance to cover the difference between the two.
- The release log has no column for a benchmark added later: its table is append-only, and
  old lines would have to be measured again.
- Nothing measures the library behind a real server under load: socket backpressure, memory
  of the whole process, many concurrent clients.
- The noise of GitHub's runners for these benchmarks is known from a single run only.
