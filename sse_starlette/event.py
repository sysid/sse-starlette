import functools
import re
import json
import warnings
from typing import Optional, Any, Union


def _warn_if_not_text(data: Any) -> None:
    # Most data is text: leave before the other checks.
    if isinstance(data, str):
        return
    if isinstance(data, (bytes, bytearray, memoryview)):
        advice = "Decode it to str first."
    # model_dump on the type, for the reason given in _dump_model.
    elif isinstance(data, (dict, list, tuple, set, frozenset)) or hasattr(
        type(data), "model_dump"
    ):
        advice = "Use JSONServerSentEvent to send JSON."
    else:
        return
    # Not a DeprecationWarning: Python hides those by default if they point to a library,
    # as they do for a yielded dict.
    warnings.warn(
        f"data of type {type(data).__name__} is sent as its Python repr, which clients "
        f"cannot parse. {advice} This will raise a TypeError in 6.0.0.",
        FutureWarning,
        stacklevel=3,
    )


class ServerSentEvent:
    """
    Helper class to format data for Server-Sent Events (SSE).
    """

    _LINE_SEP_EXPR = re.compile(r"\r\n|\r|\n")
    DEFAULT_SEPARATOR = "\r\n"

    def __init__(
        self,
        data: Optional[Any] = None,
        *,
        event: Optional[str] = None,
        id: Optional[str] = None,
        retry: Optional[int] = None,
        comment: Optional[str] = None,
        sep: Optional[str] = None,
    ) -> None:
        # ponytail: data assigned after creation is not checked. The TypeError of 6.0.0
        # should also run in encode(), like _check_single_line_fields().
        _warn_if_not_text(data)
        self.data = data
        self.event = event
        self.id = id
        self.retry = retry
        self.comment = comment
        self._sep = sep if sep is not None else self.DEFAULT_SEPARATOR
        # Fail where the event is created: the same event may go to many streams, and
        # an error in encode() would end all of them.
        self._check_single_line_fields()

    def _check_single_line_fields(self) -> None:
        # Runs twice per event, so no loop over the two fields.
        if self.id is not None:
            if "\n" in self.id or "\r" in self.id:
                raise ValueError("id must not contain line breaks")
            if "\0" in self.id:
                raise ValueError("id must not contain NUL")
        if self.event is not None and ("\n" in self.event or "\r" in self.event):
            raise ValueError("event must not contain line breaks")

    def _split_lines(self, text: str) -> list[str]:
        # Most text has no line break, and the regex is slow: skip it then.
        if "\n" not in text and "\r" not in text:
            return [text]
        return self._LINE_SEP_EXPR.split(text)

    def encode(self) -> bytes:
        # Again, because the fields may have been assigned after creation.
        self._check_single_line_fields()

        buffer = ""
        if self.comment is not None:
            line_sep = f"{self._sep}: "
            buffer += (
                ": " + line_sep.join(self._split_lines(str(self.comment))) + self._sep
            )

        # join, because "+" would let a str subclass such as markupsafe.Markup take over
        # the buffer and escape the data, and an f-string would send the name of a str
        # enum member instead of its value.
        if self.id is not None:
            buffer += "".join(("id: ", self.id, self._sep))

        if self.event is not None:
            buffer += "".join(("event: ", self.event, self._sep))

        if self.data is not None:
            # Break multi-line data into multiple data: lines
            line_sep = f"{self._sep}data: "
            buffer += (
                "data: " + line_sep.join(self._split_lines(str(self.data))) + self._sep
            )

        if self.retry is not None:
            # bool is an int subclass but would encode as "True"/"False".
            if not isinstance(self.retry, int) or isinstance(self.retry, bool):
                raise TypeError("retry argument must be int")
            if self.retry < 0:
                raise ValueError("retry argument must be >= 0")
            buffer += f"retry: {self.retry}{self._sep}"

        buffer += self._sep
        return buffer.encode("utf-8")


def _dump_model(obj: Any) -> Any:
    try:
        # First, because an application may have patched it to support more types.
        return json.JSONEncoder().default(obj)
    except TypeError:
        # Duck-typed, so that Pydantic does not become a dependency. On the type,
        # because a model class or a Mock has the attribute too, but is no model.
        if not hasattr(type(obj), "model_dump"):
            raise
    return obj.model_dump(mode="json", by_alias=True)


def _dump_json(data: Any) -> str:
    dumps = functools.partial(
        json.dumps,
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    )
    try:
        # First without our default: it would replace the default or cls that an
        # application may have patched into json.dumps.
        return dumps(data)
    except TypeError:
        pass
    return dumps(data, default=_dump_model)


class JSONServerSentEvent(ServerSentEvent):
    """
    Helper class to format JSON data for Server-Sent Events (SSE).

    Pydantic v2 models are encoded with their aliases, also inside dicts, lists and
    tuples.
    """

    def __init__(
        self,
        data: Optional[Any] = None,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(
            _dump_json(data) if data is not None else None,
            *args,
            **kwargs,
        )


def ensure_bytes(data: Union[bytes, dict, ServerSentEvent, Any], sep: str) -> bytes:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, ServerSentEvent):
        return data.encode()
    if isinstance(data, dict):
        data = {**data, "sep": sep}
        return ServerSentEvent(**data).encode()
    _warn_if_not_text(data)
    return ServerSentEvent(str(data), sep=sep).encode()
