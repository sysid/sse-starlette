import warnings

import pytest

from sse_starlette.event import JSONServerSentEvent, ServerSentEvent, ensure_bytes


class Model:
    def model_dump(self):
        return {}


@pytest.mark.parametrize(
    "data", [{"a": 1}, [1], (1,), {1}, b"a", bytearray(b"a"), Model()]
)
def test_non_text_data_warns(data):
    with pytest.warns(DeprecationWarning, match="data should be text"):
        ServerSentEvent(data=data)


@pytest.mark.parametrize("data", [[1], (1,), Model()])
def test_yielded_non_text_value_warns(data):
    with pytest.warns(DeprecationWarning, match="data should be text"):
        ensure_bytes(data, "\r\n")


def test_data_assigned_after_creation_warns():
    event = ServerSentEvent()
    event.data = [1]
    with pytest.warns(DeprecationWarning, match="data should be text"):
        event.encode()


@pytest.mark.parametrize("data", ["a", 1, 1.5, True, None])
def test_other_data_does_not_warn(data):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ServerSentEvent(data=data).encode()


def test_json_event_does_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        JSONServerSentEvent({"a": 1}).encode()


def test_warning_says_str_of_the_value_is_sent():
    class Named(Model):
        def __str__(self):
            return "name='lamp'"

    with pytest.warns(DeprecationWarning, match=r"its str\(\) is sent"):
        assert b"data: name='lamp'" in ServerSentEvent(data=Named()).encode()
