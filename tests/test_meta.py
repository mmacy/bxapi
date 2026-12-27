import re
from collections.abc import Callable

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from osrlib.crawl.commands import ALL_COMMAND_CLASSES
from osrlib.versioning import SCHEMA_VERSION, engine_version
from pydantic import BaseModel

from bxapi import __version__
from bxapi.app import create_app
from bxapi.routers import V1_ROUTERS, meta
from bxapi.settings import Settings


def test_health_needs_no_key(player: TestClient) -> None:
    response = player.get("/health", headers={"Authorization": ""})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_meta_reports_versions_and_local_referee(client: TestClient) -> None:
    body = client.get("/v1/meta").json()
    assert body == {
        "api_version": __version__,
        "engine_version": engine_version(),
        "schema_version": SCHEMA_VERSION,
        "auth_enabled": False,
        "client": "local",
        "role": "referee",
        "max_party_size": 20,
        "storage": {"used_bytes": 0, "max_bytes": 1024**3},
    }


def test_meta_reports_the_key_owner(player: TestClient, referee: TestClient, other: TestClient) -> None:
    assert player.get("/v1/meta").json() | {"api_version": ""} == {
        "api_version": "",
        "engine_version": engine_version(),
        "schema_version": SCHEMA_VERSION,
        "auth_enabled": True,
        "client": "game",
        "role": "player",
        "max_party_size": 20,
        "storage": {"used_bytes": 0, "max_bytes": 1024**3},
    }
    assert referee.get("/v1/meta").json()["role"] == "referee"
    assert other.get("/v1/meta").json()["client"] == "other"


def test_openapi_documents_the_bearer_scheme(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"] == "bxapi"
    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    assert "/v1/meta" in schema["paths"]


def test_openapi_describes_errors_as_problem_documents(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    responses = schema["paths"]["/v1/sessions"]["get"]["responses"]
    for status in ("401", "422"):
        assert list(responses[status]["content"]) == ["application/problem+json"]
        assert responses[status]["content"]["application/problem+json"]["schema"] == {
            "$ref": "#/components/schemas/Problem"
        }
    assert "application/json" in responses["200"]["content"]
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "Problem" in schema["components"]["schemas"]


def test_openapi_lists_validation_error_only_where_a_request_can_cause_it(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "422" not in paths["/v1/meta"]["get"]["responses"]
    assert "422" not in paths["/v1/sessions/{session_id}"]["get"]["responses"]
    assert "A query parameter" in paths["/v1/sessions"]["get"]["responses"]["422"]["description"]
    assert "the body isn't valid JSON" in paths["/v1/sessions"]["post"]["responses"]["422"]["description"]
    # The operations the document lists without a 422 accept any query string and any id.
    assert client.get("/v1/meta", params={"limit": "many"}).status_code == 200
    assert client.get("/v1/sessions/%20").status_code == 404


def test_openapi_describes_osrlib_models_in_json_terms(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    descriptions = str(schemas)
    assert "`" * 3 + "python" not in descriptions
    assert "Examples:" not in descriptions
    assert "Attributes:" not in descriptions
    assert "Raises:" not in descriptions
    assert "`None`" not in descriptions
    assert "`null` outside a battle" in schemas["EncounterView"]["properties"]["battle_round"]["description"]
    assert schemas["Rejection"]["description"].startswith("One reason a validator refused an input")
    assert [name for name, schema in schemas.items() if not schema.get("description")] == []
    move = schemas["MoveParty"]["properties"]
    assert "default" not in move["command_type"]
    assert '"move_party"' in move["command_type"]["description"]
    assert "never pass it" not in move["command_type"]["description"]
    assert move["source"]["description"].startswith("Referee only.")
    commands = {command.__name__: schemas[command.__name__]["properties"] for command in ALL_COMMAND_CLASSES}
    described = {
        name for name, fields in commands.items() if fields["source"]["description"].startswith("Referee only.")
    }
    assert described == set(commands)


def test_operation_ids_are_the_endpoint_names_and_unique(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation_ids = [operation["operationId"] for path in schema["paths"].values() for operation in path.values()]
    assert "get_meta" in operation_ids
    assert "get_health" in operation_ids
    assert len(operation_ids) == len(set(operation_ids))


def test_every_field_has_a_description(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert {"DiceRollRequest", "Meta", "MoveParty", "PlayerView", "Problem"} <= set(schemas)
    undescribed = [
        f"{name}.{field}"
        for name, schema in schemas.items()
        for field, field_schema in schema.get("properties", {}).items()
        if not field_schema.get("description")
    ]
    assert undescribed == []


def test_no_text_in_the_document_has_a_documentation_link(client: TestClient) -> None:
    # A link like [`MoveParty`][osrlib.crawl.commands.MoveParty] resolves only on osrlib's documentation site.
    text = client.get("/openapi.json").text
    assert re.findall(r"\[`[^`\]]+`\]\[[\w.]*\]", text) == []


def test_tag_overviews_list_exactly_their_operations(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    expected: dict[str, set[str]] = {}
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            for tag in operation["tags"]:
                expected.setdefault(tag, set()).add(f"{method.upper()} {path}")
    listed = {tag["name"]: set(re.findall(r"`([A-Z]+ /[^`]+)`", tag["description"])) for tag in schema["tags"]}
    assert listed == expected


def test_retry_after_identifies_the_errors_that_send_it(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    for path, operations in paths.items():
        if not path.startswith("/v1/"):
            continue
        for method, operation in operations.items():
            responses = operation["responses"]
            for status in ("409", "503"):
                response = responses.get(status, {})
                # problem_responses puts each code and its retry advice on one line.
                expected = set(re.findall(r"^- `(\w+)`: .*Retry-After", response.get("description", ""), re.MULTILINE))
                if status == "503" or method == "post":
                    assert expected, (method, path, status)
                header = response.get("headers", {}).get("Retry-After", {})
                listed = set(re.findall(r"`(\w+)`", header.get("description", "")))
                assert listed == expected, (method, path, status)


def test_every_path_parameter_has_a_description(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    checked = 0
    for path, operations in paths.items():
        if not path.startswith("/v1"):
            continue
        for method, operation in operations.items():
            for parameter in operation.get("parameters", []):
                if parameter["in"] == "path":
                    checked += 1
                    assert parameter.get("description"), (
                        f"{method.upper()} {path}: {parameter['name']} has no description"
                    )
    assert checked >= 20


def test_problem_documents_its_extra_members(client: TestClient) -> None:
    problem = client.get("/openapi.json").json()["components"]["schemas"]["Problem"]
    assert problem["additionalProperties"] is True
    assert set(problem["required"]) == {"title", "status", "detail", "code"}
    for member in (
        "errors",
        "error_count",
        "resource",
        "id",
        "revision",
        "command_type",
        "field",
        "index",
        "rejections",
    ):
        assert member in problem["properties"]
        assert "default" not in problem["properties"][member]
    assert "docs/spec.md" not in problem["description"]


def test_openapi_documents_server_errors_and_body_limits(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    problem = {"$ref": "#/components/schemas/Problem"}
    for path, operations in schema["paths"].items():
        if not path.startswith("/v1/"):
            continue
        for method, operation in operations.items():
            responses = operation["responses"]
            for status in ("401", "500", "503"):
                assert list(responses[status]["content"]) == ["application/problem+json"], f"{method} {path} {status}"
                assert responses[status]["content"]["application/problem+json"]["schema"] == problem, status
            # The server reads the body of every request with one of these methods, also to refuse it.
            reads_body = method in ("post", "put", "patch")
            for status in ("400", "408", "413", "415"):
                assert (status in responses) == reads_body, f"{method} {path} {status}"
    assert schema["info"]["license"] == {"name": "MIT", "identifier": "MIT"}
    assert "ValidationError" not in schema["components"]["schemas"]


def test_openapi_keeps_a_route_s_own_error_schema(settings: Settings) -> None:
    class Teapot(BaseModel):
        reason: str

    app = create_app(settings)

    @app.get("/teapot", responses={418: {"model": Teapot}, 422: {"description": "Bad"}})
    def get_teapot() -> None:
        """Brew nothing."""

    responses = app.openapi()["paths"]["/teapot"]["get"]["responses"]
    assert responses["418"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/Teapot"}}}


def test_docs_can_be_turned_off(settings: Settings, make_client: Callable[..., TestClient]) -> None:
    shown = make_client(settings)
    hidden = make_client(settings.model_copy(update={"docs_enabled": False}))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert shown.get(path).status_code == 200
        assert hidden.get(path).status_code == 404
    assert hidden.get("/health").status_code == 200


def test_docs_need_no_key(player: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert player.get(path, headers={"Authorization": ""}).status_code == 200


def _routes() -> list[tuple[str, str]]:
    """Return the method and path of every route, from the routers `create_app` mounts."""
    mounted = [("", meta.health_router)] + [("/v1", router) for router in V1_ROUTERS]
    return [
        (method, prefix + route.path_format)
        for prefix, router in mounted
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    ]


def test_every_v1_route_needs_a_key(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    app = create_app(keyed_settings)
    anonymous = make_client(keyed_settings)
    checked = []
    for method, template in _routes():
        path = re.sub(r"\{[^}]+\}", "x", template)
        # A malformed body shows that the server checks the key before it reads the body.
        response = anonymous.request(method, path, content=b"{not json")
        if path.startswith("/v1/"):
            assert response.status_code == 401, f"{method} {template} returned {response.status_code}"
            assert response.json()["code"] == "unauthorized"
            checked.append(f"{method} {template}")
        else:
            assert response.status_code == 200, f"{method} {template} returned {response.status_code}"
    documented = [
        f"{method.upper()} {path}" for path, operations in app.openapi()["paths"].items() for method in operations
    ]
    assert sorted(checked) == sorted(entry for entry in documented if entry.split(" ")[1].startswith("/v1/"))
    assert "POST /v1/sessions/{session_id}/commands" in checked


def test_a_trailing_slash_is_not_redirected(client: TestClient) -> None:
    response = client.get("/v1/meta/", follow_redirects=False)
    assert (response.status_code, response.json()["code"]) == (404, "not_found")


def _union_members(union: dict[str, object]) -> tuple[str, list[str]]:
    discriminator = union["discriminator"]
    assert isinstance(discriminator, dict)
    return discriminator["propertyName"], sorted(set(discriminator["mapping"].values()))


def test_every_union_member_requires_its_tag(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    schemas = schema["components"]["schemas"]
    body = schema["paths"]["/v1/sessions/{session_id}/commands"]["post"]["requestBody"]["content"]["application/json"]
    events = schemas["CommandOutcome"]["properties"]["events"]["items"]
    for union, tag in ((body["schema"], "command_type"), (events, "event_type")):
        name, members = _union_members(union)
        assert name == tag
        assert len(members) > 10
        for ref in members:
            member = schemas[ref.removeprefix("#/components/schemas/")]
            assert tag in member["required"], f"{ref} doesn't require {tag}"
    assert set(schemas["MoveParty"]["required"]) == {"direction", "command_type"}


def test_a_command_without_its_tag_is_refused(client: TestClient) -> None:
    response = client.post("/v1/sessions/ses_x/commands", json={"direction": "north"})
    assert (response.status_code, response.json()["code"]) == (422, "validation_error")
