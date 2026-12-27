import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from starlette.requests import Request


@pytest.fixture
def example(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "examples" / "09_resume_report.py"
    spec = importlib.util.spec_from_file_location("resume_report_example", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(tmp_path)
    module.prepare_demo()
    return module


@pytest.fixture
def app(example):
    return example.app


async def test_report_whenReconnectingAfterDisconnect_thenReplayOnlyUnseenEvents(
    example, httpx_client
):
    # Disconnect as soon as the first event arrives, before the worker finishes.
    disconnected = anyio.Event()
    received = []

    async def send(message):
        if message.get("body"):
            received.append(message["body"])
            disconnected.set()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    path = "/reports/42"
    scope = {"type": "http", "method": "GET", "path": path, "headers": []}
    with anyio.fail_after(3):
        await example.app(scope, receive, send)
    assert len(received) == 1 and b"id: 42:1" in received[0]

    example.finish_demo()
    example.prepare_demo()  # Restarting preserves the finished report.
    resumed = await httpx_client.get(path, headers={"Last-Event-ID": "42:1"})
    assert resumed.status_code == 200
    assert b"id: 42:2" in resumed.content and b"2702 failures" in resumed.content
    assert b"queued" not in resumed.content

    fresh = await httpx_client.get(path)
    assert fresh.content == received[0] + resumed.content
    stopped = await httpx_client.get(path, headers={"Last-Event-ID": "42:2"})
    assert stopped.status_code == 204


@pytest.mark.parametrize("cursor", ["41:1", "42:2"])
async def test_report_whenCursorUnknownOrAhead_thenRejectedWith409(
    httpx_client, cursor
):
    response = await httpx_client.get("/reports/42", headers={"Last-Event-ID": cursor})
    assert response.status_code == 409


async def test_report_whenOwnerChangesMidStream_thenStreamEndsWithoutResult(example):
    example.finish_demo()
    request = Request({"type": "http", "path_params": {"report_id": 42}, "headers": []})
    response = await example.stream_report(request, "alice", example.read_report)
    events = response.body_iterator
    assert (await anext(events)).event == "queued"
    with closing(sqlite3.connect(example.DATABASE)) as db, db:
        db.execute("UPDATE reports SET owner='bob' WHERE id=42")
    assert await anext(events, None) is None


@pytest.mark.parametrize("cursor", ["", "41:1", "42:1", "42:2"])
async def test_report_whenOwnedBySomeoneElse_thenRejectedWith404ForAnyCursor(
    example, httpx_client, cursor
):
    example.finish_demo()
    with closing(sqlite3.connect(example.DATABASE)) as db, db:
        db.execute("UPDATE reports SET owner='bob' WHERE id=42")

    response = await httpx_client.get("/reports/42", headers={"Last-Event-ID": cursor})
    assert response.status_code == 404
    assert not response.content
