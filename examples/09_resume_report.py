# /// script
# requires-python = ">=3.11"
# dependencies = ["sse-starlette", "uvicorn"]
# ///
"""
Resume a saved report with Last-Event-ID. The worker runs outside the stream.

From a fresh checkout, start the single-user demo. It seeds report 42 in
sse-report-demo.sqlite3. Stop curl after the queued event, then finish the report
from another terminal in the same directory. You can restart the server too.

    python examples/09_resume_report.py
    curl -N http://127.0.0.1:8000/reports/42
    python examples/09_resume_report.py --finish
    curl -N -H 'Last-Event-ID: 42:1' http://127.0.0.1:8000/reports/42

EventSource sends the last ID on reconnect. A new page starts without it
and gets both milestones. Close the EventSource on "complete". If it
reconnects anyway, a 204 tells it to stop. For an unknown cursor, this
app returns 409. A fetch client can read that status and open a fresh
stream. EventSource only reports an error and stops. Don't reopen on
every error, as that would also retry a 204 or 404.

To start over, stop the server and delete sse-report-demo.sqlite3.
"""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from sse_starlette import EventSourceResponse, ServerSentEvent


DATABASE = Path("sse-report-demo.sqlite3")


def read_report(owner, report_id):
    # No connection or transaction stays open while the client waits.
    with closing(sqlite3.connect(f"file:{DATABASE}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(
            "SELECT result FROM reports WHERE owner=? AND id=?", (owner, report_id)
        ).fetchone()


async def stream_report(request: Request, owner, read):
    """read(owner, report_id) returns a row with a nullable result, or None."""
    report_id = request.path_params["report_id"]

    async def lookup():
        return await anyio.to_thread.run_sync(read, owner, report_id)

    # Check access before interpreting the cursor, even for a completed report.
    row = await lookup()
    headers = {"Cache-Control": "no-store"}
    if row is None:
        return Response(status_code=404, headers=headers)

    # An immutable report has just two milestones. Never reuse a report ID.
    queued, complete = f"{report_id}:1", f"{report_id}:2"
    last = request.headers.get("Last-Event-ID", "")
    if last == complete and row["result"] is not None:
        return Response(status_code=204, headers=headers)
    if last and last != queued:
        return Response(status_code=409, headers=headers)

    async def generate():
        if not last:
            yield ServerSentEvent(id=queued, event="queued", data="Report queued")
        # The previous send could have stalled while ownership changed.
        while True:
            current = await lookup()
            if current is None:
                return
            if current["result"] is not None:
                yield ServerSentEvent(
                    id=complete, event="complete", data=current["result"]
                )
                return
            await anyio.sleep(1)

    return EventSourceResponse(generate(), headers=headers)


async def events(request: Request):
    # Only for this local demo. Get the real user ID from trusted auth middleware.
    return await stream_report(request, "alice", read_report)


app = Starlette(routes=[Route("/reports/{report_id:int}", events)])


def prepare_demo():
    with closing(sqlite3.connect(DATABASE)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS reports "
            "(id INTEGER PRIMARY KEY, owner TEXT, result TEXT)"
        )
        db.execute("INSERT OR IGNORE INTO reports VALUES (42, 'alice', NULL)")


def finish_demo():
    # Stand in for an independent worker scanning a batch of samples.
    row = read_report("alice", 42)
    if row is None or row["result"] is not None:
        return
    failures = sum(i % 37 == 0 for i in range(1, 100_001))
    with closing(sqlite3.connect(f"file:{DATABASE}?mode=rw", uri=True)) as db, db:
        db.execute(
            "UPDATE reports SET result=? "
            "WHERE id=42 AND owner='alice' AND result IS NULL",
            (f"{failures} failures in 100000 samples",),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--finish", action="store_true")
    args = parser.parse_args()
    if args.finish:
        if not DATABASE.is_file():
            parser.error("Start the demo in this directory first.")
        finish_demo()
    else:
        import uvicorn

        prepare_demo()
        uvicorn.run(app, host="127.0.0.1", port=8000)
