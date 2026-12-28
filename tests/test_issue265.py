"""Issue #265: data that is not text is sent as its Python repr, e.g. {'ok': True}."""

import os
import subprocess
import sys
import uuid
import warnings
from datetime import date

import pytest
from pydantic import BaseModel

from sse_starlette.event import JSONServerSentEvent, ServerSentEvent, ensure_bytes


class Item(BaseModel):
    name: str


STRUCTURED = [{"ok": True}, [1, None], (1, 2), {1}, frozenset({1}), Item(name="lamp")]
BYTES_LIKE = [b"abc", bytearray(b"abc"), memoryview(b"abc")]
TEXT = ["foo", "", 0, 1.5, True, date(2026, 1, 2), uuid.UUID(int=1), None]


def _type_name(value):
    return type(value).__name__


@pytest.mark.parametrize("data", STRUCTURED, ids=_type_name)
def test_init_whenDataIsStructured_thenWarnsAndNamesJsonServerSentEvent(data):
    with pytest.warns(FutureWarning, match=f"{_type_name(data)}.*JSONServerSentEvent"):
        ServerSentEvent(data)


@pytest.mark.parametrize("data", BYTES_LIKE, ids=_type_name)
def test_init_whenDataIsBytesLike_thenWarnsAndSuggestsDecoding(data):
    with pytest.warns(FutureWarning, match=f"{_type_name(data)}.*[Dd]ecode"):
        ServerSentEvent(data)


def test_init_whenDataIsStructured_thenWarningPointsToTheCaller():
    with pytest.warns(FutureWarning) as record:
        ServerSentEvent({"ok": True})
    assert record[0].filename == __file__


def test_yield_whenDefaultFilters_thenWarningIsShownOncePerProcess():
    """A yielded dict becomes an event inside the library, where Python hides a
    DeprecationWarning by default. A busy stream must not flood the log either."""
    code = (
        "from sse_starlette.event import ensure_bytes\n"
        "for i in range(3): ensure_bytes({'data': {'i': i}}, '\\r\\n')"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("JSONServerSentEvent") == 1


def test_encode_whenDataIsStructured_thenOutputIsUnchangedUntilRemoval():
    with pytest.warns(FutureWarning):
        event = ServerSentEvent({"ok": True})
    assert event.encode() == b"data: {'ok': True}\r\n\r\n"


@pytest.mark.parametrize("data", TEXT, ids=_type_name)
def test_init_whenDataHasATextForm_thenDoesNotWarn(data):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ServerSentEvent(data).encode()


@pytest.mark.parametrize(
    "item",
    [{"data": {"ok": True}}, {"data": b"abc"}, [1, None], Item(name="lamp")],
    ids=["dict-event-with-dict", "dict-event-with-bytes", "list", "model"],
)
def test_ensureBytes_whenYieldedItemIsStructured_thenWarnsOnce(item):
    with pytest.warns(FutureWarning) as record:
        ensure_bytes(item, "\r\n")
    assert len(record) == 1


@pytest.mark.parametrize(
    "item",
    [
        "foo",
        5,
        b"data: foo\n\n",
        {"data": "foo"},
        {"comment": "foo"},
        JSONServerSentEvent({"ok": True}),
        JSONServerSentEvent(Item(name="lamp")),
    ],
    ids=["str", "int", "raw-frame", "text-event", "comment", "json-dict", "json-model"],
)
def test_ensureBytes_whenYieldedItemIsSupported_thenDoesNotWarn(item):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ensure_bytes(item, "\r\n")
