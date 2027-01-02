import functools
import json
import warnings
from datetime import date
from enum import Enum

import pytest
from pydantic import BaseModel

from sse_starlette.event import ServerSentEvent, JSONServerSentEvent, ensure_bytes


def test_ensure_bytes_whenBytearray_thenPreservesFrame():
    """A preformatted bytearray frame is passed through as an immutable copy."""
    frame = bytearray(b"event: delta\ndata: token\n\n")
    encoded = ensure_bytes(frame, "\r\n")
    frame.clear()
    assert isinstance(encoded, bytes)
    assert encoded == b"event: delta\ndata: token\n\n"


def test_ensure_bytes_whenMemoryview_thenReturnsBytes():
    """Parity with Starlette's StreamingResponse: memoryview chunks pass through."""
    mv = memoryview(b"hello")
    assert ensure_bytes(mv, "\r\n") == b"hello"


@pytest.mark.parametrize(
    "input, expected",
    [
        ("foo", b"data: foo\r\n\r\n"),
        (dict(data="foo", event="bar"), b"event: bar\r\ndata: foo\r\n\r\n"),
        (
            dict(data="foo", event="bar", id="xyz"),
            b"id: xyz\r\nevent: bar\r\ndata: foo\r\n\r\n",
        ),
        (
            dict(data="foo", event="bar", id="xyz", retry=1),
            b"id: xyz\r\nevent: bar\r\ndata: foo\r\nretry: 1\r\n\r\n",
        ),
        (
            dict(data="foo", event="bar", id="xyz", retry=1, sep="\n"),
            b"id: xyz\nevent: bar\ndata: foo\nretry: 1\n\n",
        ),
        (
            dict(comment="a comment"),
            b": a comment\r\n\r\n",
        ),
        (
            dict(data="foo", comment="a comment"),
            b": a comment\r\ndata: foo\r\n\r\n",
        ),
    ],
)
def test_server_sent_event(input, expected):
    print(input, expected)
    if isinstance(input, str):
        assert ServerSentEvent(input).encode() == expected
    else:
        assert ServerSentEvent(**input).encode() == expected


def test_sse_whenDataIsDict_thenWarnsToUseJSONServerSentEvent():
    """A dict would be sent as its Python repr, which the browser cannot parse."""
    with pytest.warns(DeprecationWarning, match="Use JSONServerSentEvent"):
        assert ServerSentEvent(data={"ok": True}).encode() == (
            b"data: {'ok': True}\r\n\r\n"
        )


@pytest.mark.parametrize("data", [[1, None], (1, 2), {1, 2}])
def test_sse_whenDataIsStructured_thenWarns(data):
    with pytest.warns(DeprecationWarning, match="Use JSONServerSentEvent"):
        ServerSentEvent(data=data)


@pytest.mark.parametrize("data", [b"hello", bytearray(b"hello"), memoryview(b"h")])
def test_sse_whenDataIsBytesLike_thenWarnsToDecodeFirst(data):
    with pytest.warns(DeprecationWarning, match="Decode it first"):
        ServerSentEvent(data=data)


def test_sse_whenDataIsPydanticModel_thenWarns():
    class Item(BaseModel):
        name: str

    with pytest.warns(DeprecationWarning, match="got Item"):
        ServerSentEvent(data=Item(name="lamp"))


@pytest.mark.parametrize("data", ["text", 42, 1.5, True, date(2026, 1, 2)])
def test_sse_whenDataIsTextOrScalar_thenDoesNotWarn(data):
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert ServerSentEvent(data=data).encode()


def test_sse_whenDataIsStrSubclass_thenDoesNotWarn():
    class Markup(str):
        pass

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert ServerSentEvent(data=Markup("<b>")).encode() == b"data: <b>\r\n\r\n"


def test_sse_whenDataAssignedAfterCreation_thenWarnsOnEncode():
    """encode() re-checks, because data may be assigned after the event is built."""
    event = ServerSentEvent(data="text")
    event.data = {"ok": True}
    with pytest.warns(DeprecationWarning, match="Use JSONServerSentEvent"):
        event.encode()


def test_ensure_bytes_whenPlainStructuredValue_thenWarns():
    """A yielded list never reaches ServerSentEvent: ensure_bytes str()s it first."""
    with pytest.warns(DeprecationWarning, match="Use JSONServerSentEvent"):
        assert ensure_bytes([1, None], "\r\n") == b"data: [1, None]\r\n\r\n"


def test_ensure_bytes_whenDictValue_thenWarns():
    with pytest.warns(DeprecationWarning, match="Use JSONServerSentEvent"):
        ensure_bytes({"data": {"ok": True}}, "\r\n")


def test_ensure_bytes_whenRawBytes_thenDoesNotWarn():
    """Raw bytes are a preformatted frame and are sent unchanged."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert ensure_bytes(b"data: raw\n\n", "\r\n") == b"data: raw\n\n"


def test_json_sse_whenDataIsDict_thenDoesNotWarn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert (
            JSONServerSentEvent({"ok": True}).encode() == b'data: {"ok":true}\r\n\r\n'
        )


def test_server_sent_event_id_with_nul_raises():
    """A client ignores an id field that contains NUL (WHATWG HTML 9.2.6)."""
    with pytest.raises(ValueError, match="NUL"):
        ServerSentEvent("foo", id="a\0b").encode()
    assert ServerSentEvent("foo", id="ab").encode() == b"id: ab\r\ndata: foo\r\n\r\n"


@pytest.mark.parametrize(
    "input, expected",
    [
        (dict(data={"foo": "bar"}), b'data: {"foo":"bar"}\r\n\r\n'),
        (
            dict(data={"foo": "bar"}, event="baz"),
            b'event: baz\r\ndata: {"foo":"bar"}\r\n\r\n',
        ),
        (
            dict(data={"foo": "bar"}, event="baz", id="xyz"),
            b'id: xyz\r\nevent: baz\r\ndata: {"foo":"bar"}\r\n\r\n',
        ),
        (
            dict(data={"foo": "bar"}, event="baz", id="xyz", retry=1),
            b'id: xyz\r\nevent: baz\r\ndata: {"foo":"bar"}\r\nretry: 1\r\n\r\n',
        ),
        (
            dict(comment="a comment"),
            b": a comment\r\n\r\n",
        ),
        (
            dict(data={"foo": "bar"}, comment="a comment"),
            b': a comment\r\ndata: {"foo":"bar"}\r\n\r\n',
        ),
    ],
)
def test_json_server_sent_event(input, expected):
    assert JSONServerSentEvent(**input).encode() == expected


@pytest.mark.parametrize("event_class", [ServerSentEvent, JSONServerSentEvent])
@pytest.mark.parametrize("field", ["id", "event"])
@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n"], ids=("LF", "CR", "CR+LF"))
def test_init_whenIdOrEventHasLineBreak_thenRaisesValueError(
    event_class, field, line_break
):
    """The field cannot hold a line break (WHATWG HTML 9.2.5). Removing it would send
    another value, for an id a wrong resume position."""
    with pytest.raises(ValueError, match=f"{field} must not contain line breaks"):
        event_class("foo", **{field: f"a{line_break}b"})


def test_init_whenIdHasNul_thenRaisesValueError():
    with pytest.raises(ValueError, match="id must not contain NUL"):
        ServerSentEvent("foo", id="a\0b")


@pytest.mark.parametrize("field", ["id", "event"])
def test_encode_whenLineBreakAssignedAfterCreation_thenRaisesValueError(field):
    event = ServerSentEvent("foo", id="1", event="update")
    setattr(event, field, "a\ndata: injected")
    with pytest.raises(ValueError, match=f"{field} must not contain line breaks"):
        event.encode()


@pytest.mark.parametrize("field", ["id", "event"])
def test_ensure_bytes_whenDictHasLineBreakInIdOrEvent_thenRaisesValueError(field):
    with pytest.raises(ValueError, match=f"{field} must not contain line breaks"):
        ensure_bytes({"data": "foo", field: "a\nb"}, sep="\n")


class EscapingStr(str):
    """Escapes what is added to it, like markupsafe.Markup."""

    def __add__(self, other):
        return EscapingStr(str(self) + other.replace('"', "&#34;"))

    def __radd__(self, other):
        return EscapingStr(other.replace('"', "&#34;") + str(self))


@pytest.mark.parametrize("field", ["id", "event"])
def test_encode_whenIdOrEventIsEscapingStr_thenDataIsNotEscaped(field):
    event = ServerSentEvent('{"a":1}', **{field: EscapingStr("x")})

    assert event.encode() == f'{field}: x\r\ndata: {{"a":1}}\r\n\r\n'.encode()


class Kind(str, Enum):
    UPDATE = "update"


@pytest.mark.parametrize("field", ["id", "event"])
def test_encode_whenIdOrEventIsStrEnum_thenSendsItsValue(field):
    """An f-string would send "Kind.UPDATE" from Python 3.12 on."""
    event = ServerSentEvent("foo", **{field: Kind.UPDATE})

    assert event.encode() == f"{field}: update\r\ndata: foo\r\n\r\n".encode()


class ModelWithAlias:
    """Stands in for a Pydantic model, whose dump depends on mode and by_alias."""

    def model_dump(self, *, mode="python", by_alias=False):
        key = "createdAt" if by_alias else "created_at"
        return {key: "2026-01-02" if mode == "json" else object()}


@pytest.mark.parametrize(
    "data, expected",
    [
        (ModelWithAlias(), b'data: {"createdAt":"2026-01-02"}\r\n\r\n'),
        (
            {"item": ModelWithAlias()},
            b'data: {"item":{"createdAt":"2026-01-02"}}\r\n\r\n',
        ),
        ([ModelWithAlias()], b'data: [{"createdAt":"2026-01-02"}]\r\n\r\n'),
        (
            {"items": (1, ModelWithAlias())},
            b'data: {"items":[1,{"createdAt":"2026-01-02"}]}\r\n\r\n',
        ),
    ],
    ids=("payload", "in-dict", "in-list", "in-nested-tuple"),
)
def test_jsonServerSentEvent_whenDataContainsModel_thenEncodesItsJsonDumpWithAliases(
    data, expected
):
    assert JSONServerSentEvent(data).encode() == expected


class AnyAttribute:
    """Answers every attribute, like unittest.mock.Mock, and so has a model_dump."""

    def __getattr__(self, name):
        return lambda **kwargs: "not a model"


@pytest.mark.parametrize("data", [ModelWithAlias, AnyAttribute()])
def test_jsonServerSentEvent_whenModelDumpNotDefinedByType_thenRaisesTypeError(data):
    """A model class is not a model. A Mock would even be dumped forever, because its
    model_dump() returns the next Mock."""
    with pytest.raises(TypeError, match="is not JSON serializable"):
        JSONServerSentEvent(data)


@pytest.mark.parametrize(
    "data", [date(2026, 1, 2), ModelWithAlias()], ids=("date", "model")
)
def test_jsonServerSentEvent_whenJsonEncoderPatched_thenPatchDecides(data, monkeypatch):
    """Some applications extend json globally. Their output must not change."""
    monkeypatch.setattr("json.JSONEncoder.default", lambda self, obj: "patched")

    assert JSONServerSentEvent(data).encode() == b'data: "patched"\r\n\r\n'


class DateEncoder(json.JSONEncoder):
    def default(self, o):
        return o.isoformat() if isinstance(o, date) else super().default(o)


@pytest.mark.parametrize(
    "options", [{"default": str}, {"cls": DateEncoder}], ids=("default", "cls")
)
def test_jsonServerSentEvent_whenJsonDumpsPatched_thenPatchEncodesItsTypes(
    options, monkeypatch
):
    """Our own default must not replace the one that the application has set."""
    monkeypatch.setattr("json.dumps", functools.partial(json.dumps, **options))

    event = JSONServerSentEvent({"day": date(2026, 1, 2)})

    assert event.encode() == b'data: {"day":"2026-01-02"}\r\n\r\n'


def test_jsonServerSentEvent_whenPatchedEncoderRejectsModel_thenModelIsStillDumped(
    monkeypatch,
):
    monkeypatch.setattr("json.dumps", functools.partial(json.dumps, cls=DateEncoder))

    event = JSONServerSentEvent(ModelWithAlias())

    assert event.encode() == b'data: {"createdAt":"2026-01-02"}\r\n\r\n'


@pytest.mark.parametrize("data", [object(), {"nested": object()}])
def test_jsonServerSentEvent_whenDataNotSerializable_thenRaisesTypeError(data):
    with pytest.raises(
        TypeError, match="Object of type object is not JSON serializable"
    ):
        JSONServerSentEvent(data)


@pytest.mark.parametrize(
    "input, expected",
    [
        (b"data: foo\r\n\r\n", b"data: foo\r\n\r\n"),
        ("foo", b"data: foo\n\n"),
        (dict(data="foo", event="bar"), b"event: bar\ndata: foo\n\n"),
    ],
)
def test_ensure_bytes(input, expected):
    assert ensure_bytes(input, sep="\n") == expected


@pytest.mark.parametrize("event", [{"data": "foo"}, {"data": "foo", "sep": "\r\n"}])
def test_ensure_bytes_whenDict_thenPreservesInput(event):
    original = event.copy()

    assert ensure_bytes(event, sep="\n") == b"data: foo\n\n"
    assert event == original


@pytest.mark.parametrize(
    "stream_sep,line_sep",
    [
        ("\n", "\n"),
        ("\n", "\r"),
        ("\n", "\r\n"),
        ("\r", "\n"),
        ("\r", "\r"),
        ("\r", "\r\n"),
        ("\r\n", "\n"),
        ("\r\n", "\r"),
        ("\r\n", "\r\n"),
    ],
    ids=(
        "stream-LF:line-LF",
        "stream-LF:line-CR",
        "stream-LF:line-CR+LF",
        "stream-CR:line-LF",
        "stream-CR:line-CR",
        "stream-CR:line-CR+LF",
        "stream-CR+LF:line-LF",
        "stream-CR+LF:line-CR",
        "stream-CR+LF:line-CR+LF",
    ),
)
def test_multiline_data(stream_sep, line_sep):
    lines = line_sep.join(["foo", "bar", "xyz"])
    result = ServerSentEvent(lines, event="event", sep=stream_sep).encode()
    assert (
        result
        == "event: event{0}data: foo{0}data: bar{0}data: xyz{0}{0}".format(
            stream_sep
        ).encode()
    )


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n"], ids=("LF", "CR", "CR+LF"))
def test_custom_sep(sep):
    result = ServerSentEvent("foo", event="event", sep=sep).encode()
    assert result == "event: event{0}data: foo{0}{0}".format(sep).encode()


def test_retry_is_int():
    response = ServerSentEvent(0, retry=1)
    assert response.retry == 1

    with pytest.raises(TypeError) as ctx:
        _ = ServerSentEvent(0, retry="ten").encode()  # type: ignore
    assert str(ctx.value) == "retry argument must be int"


def test_retry_whenIntSubclassFormatsWithUnits_thenEncodesDigitsOnly():
    class Milliseconds(int):
        def __str__(self):
            return f"{int(self)} ms"

    event = ServerSentEvent(retry=Milliseconds(1500))
    assert event.encode() == b"retry: 1500\r\n\r\n"


def test_retry_whenNegative_thenRaisesValueError():
    """A client ignores a negative retry field (WHATWG HTML 9.2.6)."""
    with pytest.raises(ValueError, match="retry argument must be >= 0"):
        ServerSentEvent("foo", retry=-1).encode()
    assert ServerSentEvent("foo", retry=0).encode() == b"data: foo\r\nretry: 0\r\n\r\n"


@pytest.mark.parametrize("retry", [True, False])
def test_retry_whenBool_thenRaisesTypeError(retry):
    """bool is an int subclass, but 'retry: True' is not ASCII digits, so a client ignores it."""
    with pytest.raises(TypeError, match="retry argument must be int"):
        ServerSentEvent("foo", retry=retry).encode()


@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n"], ids=("LF", "CR", "CR+LF"))
def test_encode_whenCommentHasLineBreak_thenEveryLineIsAComment(line_break):
    """Without the colon, the second line would reach the client as a data field."""
    event = ServerSentEvent(comment=f"note{line_break}data: forged")
    assert event.encode() == b": note\r\n: data: forged\r\n\r\n"


@pytest.mark.parametrize(
    "data, expected",
    [
        ("", "data: \r\n\r\n"),
        ("foo\n", "data: foo\r\ndata: \r\n\r\n"),
        ("a\u2028b\nc", "data: a\u2028b\r\ndata: c\r\n\r\n"),
    ],
    ids=("empty", "trailing-break", "U+2028-is-no-break"),
)
def test_encode_whenDataAtLineBreakBoundary_thenLinesArePreserved(data, expected):
    assert ServerSentEvent(data).encode() == expected.encode()
