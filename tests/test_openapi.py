"""Tests for the openapi module."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.openapi import load_spec, parse_openapi
from mcpforge.writer import write_server, write_server_multi

SAMPLE_SPEC: dict = {
    "openapi": "3.0.0",
    "info": {"title": "Pet Store", "version": "1.0", "description": "A pet store API"},
    "servers": [{"url": "https://petstore.example.com"}],
    "paths": {
        "/pets": {
            "get": {
                "operationId": "list_pets",
                "summary": "List all pets",
                "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer"}}],
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {"application/json": {"schema": {"type": "array"}}},
                    }
                },
            },
            "post": {
                "operationId": "create_pet",
                "summary": "Create a pet",
                "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
                "responses": {"201": {"description": "Created"}},
            },
        },
        "/pets/{id}": {
            "get": {
                "operationId": "get_pet",
                "summary": "Get a pet by ID",
                "parameters": [{"name": "id", "in": "path", "schema": {"type": "string"}}],
                "responses": {"200": {"description": "ok"}},
            }
        },
    },
}

SECURED_SPEC: dict = {
    **SAMPLE_SPEC,
    "components": {
        "securitySchemes": {
            "bearerAuth": {"type": "http", "scheme": "bearer"},
            "apiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
        }
    },
    "security": [{"bearerAuth": []}],
    "paths": {
        "/pets": {
            "get": {
                "operationId": "list_pets",
                "summary": "List all pets",
                "tags": ["pets", "read"],
                "responses": {"200": {"description": "ok"}},
            },
            "post": {
                "operationId": "create_pet",
                "summary": "Create a pet",
                "tags": ["pets", "write"],
                "security": [{"apiKeyAuth": []}],
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}
                    }
                },
                "responses": {"201": {"description": "Created"}},
            },
        }
    },
}


def test_parse_openapi_extracts_correct_tool_count() -> None:
    """parse_openapi extracts 3 tools from the sample spec."""
    plan = parse_openapi(SAMPLE_SPEC)
    assert len(plan.tools) == 3


def test_parse_openapi_tool_names_are_snake_cased() -> None:
    """Tool names are snake_cased from operationId."""
    plan = parse_openapi(SAMPLE_SPEC)
    names = {t.name for t in plan.tools}
    assert names == {"list_pets", "create_pet", "get_pet"}


def test_parse_openapi_parameter_types() -> None:
    """Parameters map to correct Python types."""
    plan = parse_openapi(SAMPLE_SPEC)
    list_pets = next(t for t in plan.tools if t.name == "list_pets")
    limit_param = next(p for p in list_pets.params if p.name == "limit")
    assert limit_param.type == "int"

    get_pet = next(t for t in plan.tools if t.name == "get_pet")
    id_param = next(p for p in get_pet.params if p.name == "id")
    assert id_param.type == "str"


def test_parse_openapi_base_url_in_env_vars() -> None:
    """servers[0].url adds BASE_URL to env_vars."""
    plan = parse_openapi(SAMPLE_SPEC)
    assert "BASE_URL" in plan.env_vars


def test_parse_openapi_request_body_adds_body_param() -> None:
    """requestBody adds a body: dict param."""
    plan = parse_openapi(SAMPLE_SPEC)
    create_pet = next(t for t in plan.tools if t.name == "create_pet")
    param_names = [p.name for p in create_pet.params]
    assert "body" in param_names
    body_param = next(p for p in create_pet.params if p.name == "body")
    assert body_param.type == "dict"
    assert body_param.location == "body"
    assert body_param.media_type == "application/json"


def test_parse_openapi_tracks_parameter_locations() -> None:
    plan = parse_openapi(SAMPLE_SPEC)
    list_pets = next(t for t in plan.tools if t.name == "list_pets")
    limit_param = next(p for p in list_pets.params if p.name == "limit")
    assert limit_param.location == "query"

    get_pet = next(t for t in plan.tools if t.name == "get_pet")
    id_param = next(p for p in get_pet.params if p.name == "id")
    assert id_param.location == "path"
    assert id_param.required is True


def test_parse_openapi_raises_for_empty_paths() -> None:
    """parse_openapi raises ValueError when paths is empty."""
    spec = {**SAMPLE_SPEC, "paths": {}}
    with pytest.raises(ValueError, match="no paths"):
        parse_openapi(spec)


def test_parse_openapi_raises_for_swagger_2x() -> None:
    """parse_openapi raises ValueError for OpenAPI 2.x (swagger) specs."""
    spec = {k: v for k, v in SAMPLE_SPEC.items() if k != "openapi"}
    spec["swagger"] = "2.0"
    with pytest.raises(ValueError, match="OpenAPI 3.x"):
        parse_openapi(spec)


def test_load_spec_loads_json(tmp_path: Path) -> None:
    """load_spec loads a JSON file correctly."""
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(SAMPLE_SPEC), encoding="utf-8")
    loaded = load_spec(spec_file)
    assert loaded["info"]["title"] == "Pet Store"


def test_load_spec_loads_yaml(tmp_path: Path) -> None:
    """load_spec loads a YAML file correctly."""
    minimal_spec = {
        "openapi": "3.0.0",
        "info": {"title": "YAML Server", "version": "1.0"},
        "paths": {
            "/hello": {
                "get": {
                    "operationId": "say_hello",
                    "summary": "Say hello",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(yaml.dump(minimal_spec), encoding="utf-8")
    loaded = load_spec(spec_file)
    assert loaded["info"]["title"] == "YAML Server"


def test_parse_openapi_server_name_from_title() -> None:
    """parse_openapi sets server name from spec info.title."""
    plan = parse_openapi(SAMPLE_SPEC)
    assert plan.name == "Pet Store"


def test_parse_openapi_list_operation_return_type() -> None:
    """list operation with array response has list[dict] return_type."""
    plan = parse_openapi(SAMPLE_SPEC)
    list_pets = next(t for t in plan.tools if t.name == "list_pets")
    assert list_pets.return_type == "list[dict]"


def test_parse_openapi_description_from_info() -> None:
    """parse_openapi uses info.description as server description."""
    plan = parse_openapi(SAMPLE_SPEC)
    assert plan.description == "A pet store API"


def test_parse_openapi_filters_include_tags() -> None:
    plan = parse_openapi(SECURED_SPEC, include_tags={"write"})
    assert [tool.name for tool in plan.tools] == ["create_pet"]


def test_parse_openapi_filters_exclude_tags() -> None:
    plan = parse_openapi(SECURED_SPEC, exclude_tags={"write"})
    assert [tool.name for tool in plan.tools] == ["list_pets"]


def test_parse_openapi_filters_operations_and_limit() -> None:
    plan = parse_openapi(SECURED_SPEC, operations={"create_pet"}, operation_limit=1)
    assert len(plan.tools) == 1
    assert plan.tools[0].name == "create_pet"


def test_parse_openapi_auth_metadata_and_env_vars() -> None:
    plan = parse_openapi(SECURED_SPEC)
    create_pet = next(tool for tool in plan.tools if tool.name == "create_pet")
    assert create_pet.auth == "api_key"
    assert create_pet.auth_scheme == "apiKeyAuth"
    assert create_pet.auth_env_var == "APIKEYAUTH_API_KEY"
    assert create_pet.auth_location == "header"
    assert create_pet.auth_parameter_name == "X-API-Key"
    assert create_pet.retry_safe is False
    assert create_pet.method == "POST"
    assert create_pet.path == "/pets"
    assert "BEARERAUTH_BEARER_TOKEN" in plan.env_vars
    assert "APIKEYAUTH_API_KEY" in plan.env_vars
    assert "REQUEST_TIMEOUT_SECONDS" in plan.env_vars
    assert "httpx" in plan.external_packages
    assert plan.openapi_metadata["source"] == "openapi"


def test_parse_openapi_path_level_parameters_are_inherited() -> None:
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "Path Params", "version": "1.0"},
        "paths": {
            "/orgs/{org_id}/users": {
                "parameters": [
                    {
                        "name": "org_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "get": {
                    "operationId": "list_users",
                    "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "ok"}},
                },
            }
        },
    }

    plan = parse_openapi(spec)
    tool = plan.tools[0]
    locations = {param.name: param.location for param in tool.params}
    assert locations == {"org_id": "path", "limit": "query"}
    assert tool.retry_safe is True


def test_parse_openapi_adds_schema_error_and_pagination_context() -> None:
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "Paged API", "version": "1.0"},
        "paths": {
            "/items": {
                "get": {
                    "operationId": "list_items",
                    "summary": "List items",
                    "parameters": [
                        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "items": {"type": "array"},
                                            "next_cursor": {"type": "string"},
                                        },
                                    }
                                }
                            },
                        },
                        "429": {"description": "Too many requests"},
                    },
                }
            }
        },
    }

    plan = parse_openapi(spec)
    tool = plan.tools[0]

    assert "Returns object fields: items, next_cursor." in tool.description
    assert "Pagination parameters: cursor, limit." in tool.description
    assert tool.error_cases == ["HTTP 429: Too many requests"]


def test_parse_openapi_oauth_placeholder_uses_env_token_and_guidance() -> None:
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "OAuth API", "version": "1.0"},
        "components": {
            "securitySchemes": {
                "oauth": {
                    "type": "oauth2",
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": "https://auth.example.test/token",
                            "scopes": {"items:read": "Read items"},
                        }
                    },
                }
            }
        },
        "paths": {
            "/items": {
                "get": {
                    "operationId": "list_items",
                    "summary": "List items",
                    "security": [{"oauth": ["items:read"]}],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }

    plan = parse_openapi(spec)
    tool = plan.tools[0]

    assert tool.auth == "oauth2"
    assert tool.auth_env_var == "OAUTH_ACCESS_TOKEN"
    assert "OAUTH_ACCESS_TOKEN" in plan.env_vars
    assert "never proxy MCP client tokens" in tool.description


@pytest.mark.parametrize(
    ("item", "location"), [(0, r"paths\./bad"), ({"get": []}, r"paths\./bad\.get")]
)
@pytest.mark.parametrize("operation_limit", [None, 1])
def test_parse_openapi_rejects_malformed_path_with_valid_sibling(item, location, operation_limit):
    spec = {**SAMPLE_SPEC, "paths": {**SAMPLE_SPEC["paths"], "/bad": item}}
    with pytest.raises(ValueError, match=location):
        parse_openapi(spec, operation_limit=operation_limit)


def test_parse_openapi_rejects_non_string_path_key():
    spec = {**SAMPLE_SPEC, "paths": {**SAMPLE_SPEC["paths"], 7: {"get": {}}}}

    with pytest.raises(ValueError, match=r"paths\.7.*string"):
        parse_openapi(spec)


def test_cli_reports_non_object_paths(tmp_path: Path) -> None:
    spec_file = tmp_path / "array-paths.json"
    spec_file.write_text(
        json.dumps({"openapi": "3.0.0", "info": {}, "paths": ["/items"]}),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli,
        ["generate", "ignored", "--from-openapi", str(spec_file), "--dry-run", "--yes"],
    )

    assert result.exit_code != 0
    assert "paths must be an object" in result.output


def test_parse_openapi_validates_trace_operation_shape():
    spec = {
        **SAMPLE_SPEC,
        "paths": {
            "/items": {
                "get": {"operationId": "get_items", "responses": {"200": {}}},
                "trace": [],
            }
        },
    }

    with pytest.raises(ValueError, match=r"paths\./items\.trace.*object"):
        parse_openapi(spec)


def test_parse_openapi_rejects_non_string_method_key():
    spec = {**SAMPLE_SPEC, "paths": {"/items": {1: {}}}}

    with pytest.raises(ValueError, match=r"paths\./items\.1.*string"):
        parse_openapi(spec)


@pytest.mark.parametrize("limit", [0, -1])
def test_parse_openapi_rejects_non_positive_operation_limit(limit):
    with pytest.raises(ValueError, match="operation_limit must be a positive integer"):
        parse_openapi(SAMPLE_SPEC, operation_limit=limit)


@pytest.mark.parametrize("multi", [False, True])
def test_cursor_parameters_generate_a_plain_project(tmp_path: Path, multi: bool) -> None:
    """A cursor stays an ordinary parameter; it adds no files."""
    operation = {
        "operationId": "list_items",
        "parameters": [{"name": "cursor", "in": "query", "schema": {"type": "string"}}],
        "responses": {"200": {"description": "ok"}},
    }
    plan = parse_openapi(
        {
            "openapi": "3.0.0",
            "info": {"title": "Items", "version": "1"},
            "paths": {"/items": {"get": operation}},
        }
    )
    assert [param.name for param in plan.tools[0].params] == ["cursor"]
    if multi:
        files = {"server.py": "code", "tools/items.py": "code"}
        write_server_multi(plan, files, "tests", tmp_path)
    else:
        write_server(plan, "code", "tests", tmp_path)
    written = {
        path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file()
    }
    assert written == {
        "server.py",
        "test_server.py",
        "pyproject.toml",
        "README.md",
        "config.json",
        ".env.example",
        "fastmcp.json",
        *(["tools/items.py"] if multi else []),
    }
