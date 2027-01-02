import functools
import re
import json
import warnings
from typing import Optional, Any, Union


# Data that json.dumps accepts but str() turns into a Python repr (see #265).
_STRUCTURED_TYPES = (dict, list, tuple, set)
_BYTES_TYPES = (bytes, bytearray, memoryview)


def _warn_unsupported_data(data: Any, stacklevel: int) -> None:
    """Warn when data would be sent as its Python repr instead of text.

    Rejecting it outright is the plan for 6.0.0; until then the event still
    encodes the same way it always did, so nothing changes silently.
    """
    if data is None or isinstance(data, str):
        return
    if isinstance(data, _BYTES_TYPES):
        warnings.warn(
            "data must be text, got bytes. Decode it first, or use "
            "JSONServerSentEvent to send JSON. This will raise TypeError in "
            "sse-starlette 6.0.0.",
            DeprecationWarning,
            stacklevel=stacklevel,
        )
    elif isinstance(data, _STRUCTURED_TYPES) or hasattr(type(data), "model_dump"):
        warnings.warn(
            f"data must be text, got {type(data).__name__}. Use "
            "JSONServerSentEvent to send JSON. This will raise TypeError in "
            "sse-starlette 6.0.0.",
            DeprecationWarning,
            stacklevel=stacklevel,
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
        self.data = data
        self._checked_data = data
        self.event = event
        self.id = id
        self.retry = retry
        self.comment = comment
        self._sep = sep if sep is not None else self.DEFAULT_SEPARATOR
        # Fail where the event is created: the same event may go to many streams, and
        # an error in encode() would end all of them.
        self._check_single_line_fields()
        _warn_unsupported_data(data, stacklevel=3)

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
        if self.data is not self._checked_data:
            self._checked_data = self.data
            _warn_unsupported_data(self.data, stacklevel=3)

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
            # Clients only accept ASCII digits, even if an int subclass displays units.
            buffer += f"retry: {int.__repr__(self.retry)}{self._sep}"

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
    _warn_unsupported_data(data, stacklevel=3)
    return ServerSentEvent(str(data), sep=sep).encode()
