"""Pydantic data models for mcpforge."""

import re

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from mcpforge.contracts import FailureContract, PaginationSpec

KNOWN_PACKAGES: frozenset[str] = frozenset(
    {
        "aiohttp",
        "aiosqlite",
        "asyncpg",
        "beautifulsoup4",
        "boto3",
        "cachetools",
        "celery",
        "click",
        "cryptography",
        "elasticsearch",
        "fastmcp",
        "flask",
        "gql",
        "google-cloud-storage",
        "httpx",
        "lxml",
        "markdown",
        "matplotlib",
        "motor",
        "numpy",
        "opensearch-py",
        "orjson",
        "pandas",
        "pendulum",
        "pillow",
        "plotly",
        "pymongo",
        "python-dateutil",
        "python-jose",
        "pydantic",
        "pyyaml",
        "redis",
        "requests",
        "rich",
        "scipy",
        "scikit-learn",
        "seaborn",
        "sqlparse",
        "sqlalchemy",
        "starlette",
        "tenacity",
        "toml",
        "tqdm",
        "typer",
        "typing_extensions",
        "ujson",
        "websockets",
    }
)


class ToolParam(BaseModel):
    """A parameter for an MCP tool."""

    name: str
    type: str
    description: str
    required: bool = True
    default: str | None = None
    location: str | None = None
    media_type: str | None = None


# Fields for the SafeForge receipt. A plan may carry them, but the model that writes the plan is
# not asked for them: they are left out of the schema that goes to a provider.
SAFEFORGE_FIELDS = (
    "permissions",
    "auth_scopes",
    "data_zones",
    "egress_destinations",
    "read_only_hint",
    "destructive_hint",
    "idempotent_hint",
    "open_world_hint",
)


def _without_safeforge_fields(schema: dict) -> None:
    for name in SAFEFORGE_FIELDS:
        schema.get("properties", {}).pop(name, None)


class ToolDef(BaseModel):
    """Definition of a single MCP tool to generate."""

    model_config = ConfigDict(json_schema_extra=_without_safeforge_fields)

    name: str
    description: str
    params: list[ToolParam]
    return_type: str = "dict"
    is_async: bool = True
    error_cases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    method: str | None = None
    path: str | None = None
    auth: str | None = None
    auth_scheme: str | None = None
    auth_env_var: str | None = None
    auth_location: str | None = None
    auth_parameter_name: str | None = None
    retry_safe: bool = False
    permissions: list[str] = Field(default_factory=list)
    auth_scopes: list[str] = Field(default_factory=list)
    data_zones: list[str] = Field(default_factory=list)
    egress_destinations: list[str] = Field(default_factory=list)
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None
    idempotent_hint: bool | None = None
    open_world_hint: bool | None = None
    failure_contract: FailureContract | None = None
    pagination: PaginationSpec | None = None

    @model_serializer(mode="wrap")
    def serialize_tool(self, handler: SerializerFunctionWrapHandler) -> dict:
        """Preserve legacy dumps when the new contracts are unspecified."""
        data = handler(self)
        for key in ("failure_contract", "pagination"):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data


class ResourceDef(BaseModel):
    """Definition of an MCP resource to generate."""

    uri_pattern: str
    name: str
    description: str
    is_template: bool = False
    return_type: str = "str"
    tags: list[str] = Field(default_factory=list)

    @field_validator("uri_pattern", mode="before")
    @classmethod
    def validate_uri_pattern(cls, v: str) -> str:
        """Ensure URI pattern has a valid scheme (e.g. 'file://', 'docs://')."""
        if not re.match(r"^[a-z][a-z0-9+.-]*://", v):
            raise ValueError(
                f"Invalid URI pattern: {v!r} — must start with a scheme like 'file://' or 'docs://'"
            )
        return v


class PromptDef(BaseModel):
    """Definition of an MCP prompt to generate."""

    name: str
    description: str
    params: list[ToolParam] = Field(default_factory=list)
    template: str = ""
    tags: list[str] = Field(default_factory=list)


class ServerPlan(BaseModel):
    """Complete structured plan for an MCP server, extracted from natural language."""

    name: str
    slug: str = ""
    description: str
    version: str = "0.1.0"
    tools: list[ToolDef]
    resources: list[ResourceDef] = Field(default_factory=list)
    prompts: list[PromptDef] = Field(default_factory=list)
    env_vars: list[str] = Field(default_factory=list)
    external_packages: list[str] = Field(default_factory=list)
    transport: str = "streamable-http"
    auth: str | None = None
    auth_profile: str | None = None
    middleware_profiles: list[str] = Field(default_factory=list)
    openapi_metadata: dict[str, str | list[str]] = Field(default_factory=dict)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        """Keep supplied project identifiers portable and confined to one path component."""
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
            raise ValueError(
                f"Invalid server slug: {value!r}; use letters, digits, dots, underscores or "
                "hyphens, starting with a letter or digit"
            )
        return value

    @field_validator("external_packages", mode="before")
    @classmethod
    def validate_external_packages(cls, v: list[str]) -> list[str]:
        """Reject package names that could inject content into pyproject.toml."""
        _pkg_re = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
        for pkg in v:
            if not _pkg_re.match(pkg):
                raise ValueError(f"Invalid package name: {pkg!r}")
        return v

    @field_validator("env_vars", mode="before")
    @classmethod
    def validate_env_vars(cls, v: list[str]) -> list[str]:
        """Reject env var names that aren't valid shell identifiers."""
        _var_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        for var in v:
            if not _var_re.match(var):
                raise ValueError(f"Invalid env var name: {var!r}")
        return v

    @classmethod
    def check_unknown_packages(cls, packages: list[str]) -> list[str]:
        """Return package names not in the known-safe set."""
        return [p for p in packages if p.lower() not in KNOWN_PACKAGES]

    def model_post_init(self, __context: object) -> None:
        if not self.slug:
            raw = self.name.lower().replace(" ", "-").replace("_", "-")
            # Strip any character that isn't alphanumeric or a hyphen (prevents path traversal)
            slug = re.sub(r"[^a-z0-9-]", "", raw)
            # Collapse multiple hyphens and strip leading/trailing hyphens
            slug = re.sub(r"-+", "-", slug).strip("-")
            self.slug = slug or "server"


class ValidationResult(BaseModel):
    """Result of validating a generated MCP server."""

    syntax_ok: bool = False
    lint_errors: list[str] = Field(default_factory=list)
    import_ok: bool = False
    tests_passed: bool = False
    tests_run: int = 0
    tests_failed: int = 0
    test_output: str = ""
    errors: list[str] = Field(default_factory=list)
    # The part of `errors` that self-heal may send to the model provider.
    repair_errors: list[str] = Field(default_factory=list)
    environment: str = ""  # where a Python server's import check and tests ran

    @property
    def is_valid(self) -> bool:
        """True when the server is structurally sound (syntax + imports + lint).

        Deliberately excludes tests_passed: generated servers that call external
        APIs will have failing tests without credentials, but are still valid code.
        """
        return self.syntax_ok and self.import_ok and len(self.lint_errors) == 0

    @property
    def tests_ok(self) -> bool:
        """Legacy flag for passed tests or no output; not proof that tests ran."""
        return self.tests_passed or (self.tests_run == 0 and not self.test_output)

    @property
    def failed_output(self) -> str:
        """The end of what the tests printed, unless they passed. For the user only: it can
        hold anything the project logs, and it never goes to the model provider or over MCP."""
        return "" if self.tests_passed else self.test_output[-4000:]


# In `errors` (and `repair_errors`) in place of the output itself, for the reason above.
NO_FAILED_TEST = (
    "The test run failed, but not because of a failed test. "
    "Run `mcpforge validate` on the project to see the output."
)


class ValidationNotRunResult(ValidationResult):
    """Validation stopped before checks ran, for example after install failure."""

    validation_mode: str = "not_run"

    @property
    def tests_ok(self) -> bool:
        """A skipped test stage is not a passing test stage."""
        return False
