"""The FastAPI usage shown in the README, run against the real FastAPI.

It depends on FastAPI internals: how a route is documented, and how a generator endpoint
reaches the response class. An update of the locked FastAPI version may change both.
"""

from collections.abc import AsyncIterable
from datetime import date

from fastapi import FastAPI
from fastapi.sse import EventSourceResponse as FastAPIEventSourceResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from sse_starlette import EventSourceResponse, JSONServerSentEvent


class Item(BaseModel):
    name: str
    created_at: date = Field(serialization_alias="createdAt")
    # A default makes the input and the output schema differ.
    stock: int = 0


ITEM = Item(name="lamp", created_at=date(2026, 1, 2))
ITEM_EVENT = (
    b'event: item\r\ndata: {"name":"lamp","createdAt":"2026-01-02","stock":0}\r\n\r\n'
)


def sse_responses(schema_name):
    """The recipe of the README, for the model Item."""
    return {
        200: {
            "model": Item,
            "content": {
                "text/event-stream": {
                    "itemSchema": {
                        "type": "object",
                        "required": ["data"],
                        "properties": {
                            "data": {
                                "type": "string",
                                "contentMediaType": "application/json",
                                "contentSchema": {
                                    "$ref": f"#/components/schemas/{schema_name}"
                                },
                            },
                            "event": {"type": "string"},
                            "id": {"type": "string"},
                            "retry": {"type": "integer", "minimum": 0},
                        },
                    }
                }
            },
        }
    }


async def item_events():
    yield JSONServerSentEvent(ITEM, event="item")


def documented_content(app, path):
    return app.openapi()["paths"][path]["get"]["responses"]["200"]["content"]


def test_endpoint_whenResponseReturned_thenStreamsModelAsJson():
    app = FastAPI()

    @app.get("/items", response_class=EventSourceResponse)
    async def items():
        return EventSourceResponse(item_events())

    response = TestClient(app).get("/items")

    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.content == ITEM_EVENT


def test_endpoint_whenGenerator_thenStreamsModelAsJson():
    app = FastAPI()

    @app.get("/items", response_class=EventSourceResponse)
    async def items():
        yield JSONServerSentEvent(ITEM, event="item")

    response = TestClient(app).get("/items")

    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.content == ITEM_EVENT


def test_openapi_whenResponseClassSet_thenDocumentsEventStream():
    app = FastAPI()

    @app.get("/items", response_class=EventSourceResponse)
    async def items():
        return EventSourceResponse(item_events())

    assert list(documented_content(app, "/items")) == ["text/event-stream"]


def test_openapi_whenRecipeUsed_thenItemSchemaEqualsFastAPIsOwn():
    # Two applications: in a shared one, FastAPI's own endpoint would register the
    # model and hide that the recipe did not.
    app = FastAPI()
    builtin_app = FastAPI()

    @app.get(
        "/items", response_class=EventSourceResponse, responses=sse_responses("Item")
    )
    async def items():
        return EventSourceResponse(item_events())

    @builtin_app.get("/items", response_class=FastAPIEventSourceResponse)
    async def builtin_items() -> AsyncIterable[Item]:
        yield ITEM

    ours = documented_content(app, "/items")
    builtin = documented_content(builtin_app, "/items")
    assert list(ours) == ["text/event-stream"]
    assert (
        ours["text/event-stream"]["itemSchema"]
        == builtin["text/event-stream"]["itemSchema"]
    )
    assert (
        app.openapi()["components"]["schemas"]["Item"]
        == builtin_app.openapi()["components"]["schemas"]["Item"]
    )


def test_openapi_whenModelIsAlsoRequestBody_thenOutputSchemaNameResolves():
    app = FastAPI()

    @app.post("/items")
    async def create(item: Item):
        return None

    @app.get(
        "/items",
        response_class=EventSourceResponse,
        responses=sse_responses("Item-Output"),
    )
    async def items():
        return EventSourceResponse(item_events())

    schemas = app.openapi()["components"]["schemas"]

    assert "Item" not in schemas
    assert "createdAt" in schemas["Item-Output"]["properties"]
