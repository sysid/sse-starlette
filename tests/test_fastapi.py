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


def sse_responses(content_schema):
    """The recipe of the README."""
    return {
        200: {
            "content": {
                "text/event-stream": {
                    "itemSchema": {
                        "type": "object",
                        "required": ["data"],
                        "properties": {
                            "data": {
                                "type": "string",
                                "contentMediaType": "application/json",
                                "contentSchema": content_schema,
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


def test_openapi_whenRecipeUsed_thenDescribesItemsLikeFastAPIsOwn():
    # Two applications: in a shared one, FastAPI's own endpoint would register the
    # model and hide a reference that does not resolve.
    app = FastAPI()
    builtin_app = FastAPI()

    @app.get(
        "/items",
        response_class=EventSourceResponse,
        responses=sse_responses(Item.model_json_schema(mode="serialization")),
    )
    async def items():
        return EventSourceResponse(item_events())

    @builtin_app.get("/items", response_class=FastAPIEventSourceResponse)
    async def builtin_items() -> AsyncIterable[Item]:
        yield ITEM

    ours = documented_content(app, "/items")
    builtin = documented_content(builtin_app, "/items")["text/event-stream"]
    # FastAPI refers to the model, the recipe contains it.
    data = builtin["itemSchema"]["properties"]["data"]
    assert data["contentSchema"] == {"$ref": "#/components/schemas/Item"}
    data["contentSchema"] = builtin_app.openapi()["components"]["schemas"]["Item"]
    # The whole stream is a string. With "model", it would have to be an Item as well.
    assert ours == {
        "text/event-stream": {
            "schema": {"type": "string"},
            "itemSchema": builtin["itemSchema"],
        }
    }


def test_openapi_whenModelIsAlsoRequestBody_thenOutputSchemaNameResolves():
    app = FastAPI()

    # The recipe registers no model. This route does, as request body and as response.
    @app.post("/items")
    async def create(item: Item) -> Item:
        return item

    @app.get(
        "/items",
        response_class=EventSourceResponse,
        responses=sse_responses({"$ref": "#/components/schemas/Item-Output"}),
    )
    async def items():
        return EventSourceResponse(item_events())

    schemas = app.openapi()["components"]["schemas"]

    assert "Item" not in schemas
    assert "createdAt" in schemas["Item-Output"]["properties"]


class Problem(BaseModel):
    detail: str


def test_openapi_whenErrorDeclaredAsJsonContent_thenDocumentedAsJson():
    """With "model", FastAPI would document the error as text/event-stream."""
    app = FastAPI()
    problem_schema = Problem.model_json_schema(mode="serialization")
    not_found = {
        "description": "Not found",
        "content": {"application/json": {"schema": problem_schema}},
    }

    @app.get("/items", response_class=EventSourceResponse, responses={404: not_found})
    async def items():
        return EventSourceResponse(item_events())

    responses = app.openapi()["paths"]["/items"]["get"]["responses"]

    assert list(responses["200"]["content"]) == ["text/event-stream"]
    assert responses["404"] == not_found


def test_openapi_whenSubclassHasNoMediaType_thenErrorModelIsJsonAndStreamUnchanged():
    """The way back to the OpenAPI document of 4.x."""

    class UndocumentedEventSourceResponse(EventSourceResponse):
        media_type = None

    app = FastAPI()

    @app.get(
        "/items",
        response_class=UndocumentedEventSourceResponse,
        responses={404: {"model": Problem}},
    )
    async def items():
        return UndocumentedEventSourceResponse(item_events())

    responses = app.openapi()["paths"]["/items"]["get"]["responses"]
    response = TestClient(app).get("/items")

    assert "content" not in responses["200"]
    assert list(responses["404"]["content"]) == ["application/json"]
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.content == ITEM_EVENT
