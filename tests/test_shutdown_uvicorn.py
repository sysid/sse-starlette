"""
Shutdown detection with a real uvicorn server and an open, endless stream.

uvicorn waits for open connections when it stops, so a stream that misses the shutdown
keeps the server running.
"""

import asyncio
import signal
import socket
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
import uvicorn

import sse_starlette
from sse_starlette.sse import AppStatus, EventSourceResponse


async def test_openStream_whenUvicornIsStoppedByItsFlag_thenEndsWithoutLatchingExitFlag():
    async def endless():
        yield {"data": "x"}
        await anyio.sleep_forever()

    async def app(scope, receive, send):
        await EventSourceResponse(endless())(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.01)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await reader.readuntil(b"data: x")

            server.should_exit = True

            with anyio.fail_after(3):
                await reader.read()  # until the server closes the connection
                await serving
        finally:
            server.force_exit = True
            writer.close()

    # Issue #211: the flag is process-wide and would end the streams of later servers
    assert AppStatus.should_exit is False


# Runs in its own process, because SIGTERM ends the process.
SERVER_WITH_WRAPPED_SIGTERM_HANDLER = """
import signal
import socket
from contextlib import asynccontextmanager

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route

import sse_starlette


async def endless():
    yield {"data": sse_starlette.__file__}
    await anyio.sleep_forever()


async def endpoint(request):
    return sse_starlette.EventSourceResponse(endless())


@asynccontextmanager
async def lifespan(app):
    uvicorn_handler = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda sig, frame: uvicorn_handler(sig, frame))
    yield


app = Starlette(routes=[Route("/", endpoint)], lifespan=lifespan)
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen()
print(sock.getsockname()[1], flush=True)
uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])
"""


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM handling on Windows")
def test_openStream_whenAppWrapsSigtermHandler_thenServerStops():
    """The server cannot be found through a wrapped handler, only the uvicorn patch helps."""
    library = Path(sse_starlette.__file__)
    server = subprocess.Popen(
        [sys.executable, "-c", SERVER_WITH_WRAPPED_SIGTERM_HANDLER],
        cwd=library.parents[1],  # python -c imports from here first
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(server.stdout.readline())
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            lines = client.makefile("r", encoding="utf-8")
            data = next(line for line in lines if line.startswith("data: "))
            assert Path(data.removeprefix("data: ").strip()) == library, (
                "the server runs another sse_starlette than this test"
            )

            server.send_signal(signal.SIGTERM)

            server.wait(5)  # raises TimeoutExpired if the stream keeps it running
    finally:
        server.kill()
        server.wait()
        server.stdout.close()
