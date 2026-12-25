# Examples

Runnable examples demonstrating sse-starlette features.

## Prerequisites

- `pip install sse-starlette` (or install from source)
- Most examples: `pip install 'sse-starlette[examples]'` (pulls fastapi, uvicorn, pydantic)
- Example 03 additionally: `pip install 'sse-starlette[examples-db]'` (pulls sqlalchemy, aiosqlite)

## Examples

| Example | Feature | Dependencies |
|---------|---------|-------------|
| [01_basic_sse.py](01_basic_sse.py) | Basic streaming (Starlette + FastAPI), conditional data | fastapi, uvicorn |
| [02_broadcasting.py](02_broadcasting.py) | Multi-client broadcasting via per-client queues | fastapi, uvicorn |
| [03_database_streaming.py](03_database_streaming.py) | Thread-safe DB sessions in SSE generators | fastapi, uvicorn, sqlalchemy, aiosqlite |
| [04_advanced_features.py](04_advanced_features.py) | Custom ping, error handling, separators, headers | fastapi, uvicorn |
| [05_memory_channels.py](05_memory_channels.py) | Memory channels with `data_sender_callable` | uvicorn |
| [06_send_timeout.py](06_send_timeout.py) | Frozen client detection via `send_timeout` | uvicorn |
| [07_cooperative_shutdown.py](07_cooperative_shutdown.py) | Graceful shutdown with farewell events (v3.3.0) | uvicorn |
| [08_connection_limit.py](08_connection_limit.py) | Limit concurrent streams, reject over-limit clients with 503 | uvicorn |
| [09_resume_report.py](09_resume_report.py) | Resume a saved report with `Last-Event-ID` after a disconnect | uvicorn |

## Running

Each example declares its dependencies inline ([PEP 723](https://peps.python.org/pep-0723/)). With [uv](https://docs.astral.sh/uv/):

```
uv run examples/01_basic_sse.py
```

This installs `sse-starlette` from PyPI. To run an example against your checkout instead:

```
uv run --extra examples python examples/01_basic_sse.py
```

Example 03 also needs `--extra examples-db`.

Or install dependencies manually and run with Python directly:

```
pip install sse-starlette fastapi uvicorn
python examples/01_basic_sse.py
```

Then test with:

```
curl -N http://localhost:8000/<endpoint>
```

See each file's docstring for specific endpoints and curl commands.
