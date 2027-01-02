# mcpforge

<!-- mcp-name: io.github.saagpatel/mcpforge -->

[![PyPI](https://img.shields.io/pypi/v/fastmcp-builder?style=flat-square&logo=pypi&logoColor=white&label=PyPI)](https://pypi.org/project/fastmcp-builder/)
[![Python](https://img.shields.io/pypi/pyversions/fastmcp-builder?style=flat-square&logo=python&logoColor=white)](https://pypi.org/project/fastmcp-builder/)
[![CI](https://img.shields.io/github/actions/workflow/status/saagpatel/mcpforge/ci.yml?style=flat-square&logo=githubactions&logoColor=white&label=CI)](https://github.com/saagpatel/mcpforge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](https://github.com/saagpatel/mcpforge/blob/main/LICENSE)

> ### One English sentence in. A tested, spec-free FastMCP 4 server out.

Apart from security reports, which [SECURITY.md](https://github.com/saagpatel/mcpforge/blob/main/SECURITY.md) covers,
I fix things here when I feel like it.

**mcpforge** turns a plain-English description into a complete FastMCP 4 MCP server — tools, Pydantic input validation, error handling, a pytest suite, run config, and client setup docs — all wired together and ready to inspect, validate, and install. There's no MCP schema or protocol boilerplate to hand-write: the sentence is the spec. You write it; Claude writes the implementation; mcpforge runs the generated test suite and validators before you ever run it.

## ⚡ 60-second start

![mcpforge demo: one command to a tested, validated MCP server](https://raw.githubusercontent.com/saagpatel/mcpforge/main/docs/assets/hero.gif)

You need Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and an Anthropic API key.

```bash
uv tool install fastmcp-builder      # or: pip install fastmcp-builder
export ANTHROPIC_API_KEY="your_anthropic_api_key"

mcpforge generate "A weather server that returns today's forecast for a city" -o weather-server
```

> **No key yet? Try the demo.** `mcpforge demo` runs the real plan → generate → validate pipeline against a built-in recording and writes a complete, validated weather server — no API key, no spend. It's the fastest way to see exactly what mcpforge produces:
>
> ```bash
> uvx --from fastmcp-builder mcpforge demo
> ```

> **Bring your own key (BYOK).** Generation runs on *your* Anthropic API key — mcpforge calls the Claude API directly and nothing is proxied through a hosted service. A single `generate` makes a few model calls (plan → server → tests), so a typical run costs roughly **$0.05–$0.40** in API usage on the default model (`claude-sonnet-5-6`, $2 / $10 per million tokens; it thinks before it answers, and thinking is billed as output). That figure is an **estimate** — it scales with server complexity and your chosen model, and is not a live measurement. Everything that doesn't call the model — `validate`, `inspect`, `list`, `doctor`, and `init` — is free.

That's the whole loop. mcpforge plans the tools, generates the code, then runs syntax, security, lint, import, and pytest checks against the result — so what lands in `./weather-server/` is already validated:

```python
# weather-server/server.py  (excerpt)
"""Weather forecast MCP server."""

from fastmcp import FastMCP

mcp = FastMCP("Weather")

# Illustrative lookup — describe a real source and mcpforge wires the call for you.
_FORECASTS: dict[str, dict] = {
    "san francisco": {"high_c": 18, "low_c": 12, "summary": "Foggy"},
    "denver": {"high_c": 24, "low_c": 9, "summary": "Clear"},
}


@mcp.tool
async def get_forecast(city: str) -> dict:
    """Return today's forecast for a city."""
    key = city.strip().lower()
    if key not in _FORECASTS:
        raise ValueError(f"No forecast available for {city!r}")
    return {"city": city, **_FORECASTS[key]}


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
```

Every generation also produces `test_server.py` (a real pytest suite), `pyproject.toml`, a `README.md`, and an MCP client `config.json` — a complete project, not a snippet. Run it with:

```bash
cd weather-server
uv run server.py            # start the server (streamable-http)
uv run pytest -v            # run the generated tests
mcpforge validate .         # re-run the full validation suite anytime
```

![Generated server: tests pass, then it runs](https://raw.githubusercontent.com/saagpatel/mcpforge/main/docs/assets/run-and-test.gif)

> The snippet above is an illustrative toy ("weather") for the docs. Real generations match your description — see [`examples/`](https://github.com/saagpatel/mcpforge/tree/main/examples) for live generated servers (todo, file reader, database query, Slack notifier, TypeScript).

## Build, then audit — the MCP toolkit

mcpforge has a sibling: **[mcp-audit](https://github.com/saagpatel/MCPAudit)** (`mcp-audits` on PyPI). They're two halves of one workflow — forge a server, then audit what your agents can actually touch before you trust it.

| Stage | Tool | What it does |
|-------|------|--------------|
| **Build** | `mcpforge` | Generate a complete, tested MCP server from one sentence. |
| **Audit** | `mcp-audit` | Review the MCP servers in a config file and risk-score what each one can reach. |

```bash
# build
mcpforge generate "A weather server that returns today's forecast for a city" -o weather-server

# audit the servers listed in the generated config (connects to nothing, no install needed)
cd weather-server
uvx --from mcp-audits mcp-audit check --config ./config.json
```

That safe form reads the file and starts no server. To also connect and check what each server exposes, add `--connect-all --ssrf-check`. The connecting form can run the local commands listed in the config, so use it only on a config you trust; servers listed by URL must already be running, as it cannot start them:

```bash
uvx --from mcp-audits mcp-audit check --config ./config.json --connect-all --ssrf-check
```

<!-- Record the build+audit GIF (`vhs docs/assets/build-then-audit.tape`), then uncomment the line below: -->
<!-- ![Forge a server, then audit your MCP surface](https://raw.githubusercontent.com/saagpatel/mcpforge/main/docs/assets/build-then-audit.gif) -->

`mcp-audit` is read-only by default — it never edits a config and reports env-var key names only, never values. Build with confidence, then verify your blast radius.

Registry-ready metadata lives in [`server.json`](server.json) with the MCP Registry name
`io.github.saagpatel/mcpforge` and PyPI package `fastmcp-builder`. Treat that metadata as
discovery/provenance context, not as proof that generated servers are safe to run without review.

## Use as an MCP server

mcpforge is itself an MCP server: point an MCP client (Claude Code, Claude Desktop, Cursor) at it and your agent can forge, validate, and inspect MCP servers inside a conversation. It runs locally over stdio (it writes files into your workspace and calls your model provider on your own key), so it is not offered as a hosted remote.

```bash
uvx fastmcp-builder
```

Add it to a client config (Claude Code shown). `generate`, `update`, and `plan` call the model provider, so set the key in the server env:

```json
{
  "mcpServers": {
    "mcpforge": {
      "command": "uvx",
      "args": ["fastmcp-builder"],
      "env": { "ANTHROPIC_API_KEY": "<your-key>", "MCPFORGE_WORKSPACE": "/path/to/workspace" }
    }
  }
}
```

Workspace paths are resolved against `MCPFORGE_WORKSPACE` and confined to it. Provider-backed generation and updates cost roughly $0.05 to $0.30 per call on your key. OpenAPI dry runs use the local spec and return the plan without writing files or calling a provider.

| Tool | What it does | Writes | Cost | Arguments |
|---|---|---|---|---|
| `generate` | Generate a FastMCP server | By default, writes files, installs dependencies, and executes generated code during validation. `dry_run` returns the plan and dry-run flag without writing files. `no_execute` writes files and skips installation and execution. | API call except OpenAPI dry runs | `description`, `transport`, `output_path`, `model`, `provider`, `language`, `template`, `from_openapi`, `multi_file`, `no_execute`, `strict`, `dry_run`, `auth_profile`, `middleware_profiles` |
| `update` | Apply a natural-language change to an existing Python server | Replaces the server and test files. Validation after replacement installs dependencies and executes generated code. | API call | `server_path`, `request`, `model`, `provider` |
| `plan` | Extract the structured server plan without generating code | no | API call | `description`, `transport`, `model`, `provider` |
| `validate` | Python runs syntax, security, lint, import, and pytest checks. TypeScript runs `tsc --noEmit` and Vitest. | executes generated code. TypeScript installs dependencies with `npm install` first; a Python project needs `uv sync` run in its folder before | none | `server_path` |
| `inspect` | Summarize a generated server without executing it | no | none | `server_path` |
| `doctor` | Check local prerequisites and provider readiness | creates and removes a temporary workspace file | none | `workspace_path` |
| `list_generated_servers` | List mcpforge-generated servers in a workspace | no | none | `workspace_path`, `recursive` |

## Features

- **Plain-English generation** — describe your server in natural language; Claude writes the implementation
- **Complete project scaffold** — tools, Pydantic input models, error handling, `pyproject.toml`, and a pytest suite generated together
- **FastMCP 4 native** — output uses modern FastMCP decorators and transport configuration, not raw MCP protocol boilerplate
- **Validate before running** — `mcpforge validate` runs syntax, security, lint, import, and pytest checks against generated servers
- **Iterate safely** — `mcpforge update` modifies an existing generated server and backs up changed files before writing
- **Discover generated servers** — `mcpforge list` finds mcpforge-generated projects in a workspace
- **Inspect and diagnose** — `mcpforge inspect` summarizes generated server shape, while `mcpforge doctor` checks local readiness
- **Machine-readable output** — status-like commands expose `--json` for agent workflows
- **OpenAPI curation controls** — include/exclude tags, operation allowlists, and operation limits keep generated integrations focused
- **Scaffold without an LLM** — `mcpforge init` creates a minimal FastMCP server skeleton for local iteration
- **MCP server mode** — `mcpforge-server` exposes generation, planning, validation, inspection, doctor, and discovery tools so AI assistants can build safely

## Pagination contracts and failure semantics

The [pagination contract docs](docs/pagination/README.md) describe adapter behavior,
protocol-level list pagination, and observed traversal outcomes. Pagination
incompleteness follows the shared [failure contract](docs/FAILURE-SEMANTICS.md).
Run `mcpforge contracts fixtures` to check all pagination fixtures, and all upstream
failure fixtures in a single-file and a multi-file Python server. Regenerate or check
the examples in the docs with `mcpforge contracts pagination-docs [--path DIR]
[--check]` and `mcpforge contracts failure-docs [--path FILE] [--check]`. Paths default
to `docs/pagination` and `docs/FAILURE-SEMANTICS.md` under the current directory.
Installable example servers for each pattern ([cursor](examples/pagination/cursor-server/),
[offset](examples/pagination/offset-server/),
[page-token](examples/pagination/page_token-server/)) demonstrate pagination over
stdio. Generate your own with `mcpforge contracts pagination-example PATTERN --output DIR`.

## More commands

The PyPI distribution is `fastmcp-builder`; the installed commands are `mcpforge`, `mcpforge-server` and `fastmcp-builder`. Beyond `generate`:

```bash
# See it work with no API key — generate a weather server from a built-in recording
mcpforge demo

# Generate a new MCP server
mcpforge generate "A todo list manager with create, read, update, and delete operations"

# Validate an existing generated server
mcpforge validate ./my-server

# Modify an existing generated server
mcpforge update ./my-server "Add a tool to export todos as CSV"

# Find generated servers in the current workspace
mcpforge list . --recursive

# Inspect a generated server without executing it
mcpforge inspect ./my-server

# Check local prerequisites and provider readiness
mcpforge doctor
```

Useful generation flags:
- `--dry-run` displays the structured plan without writing files.
- `--no-execute` writes files but skips dependency installation and generated-code execution. Python still reports static syntax, security, and lint results; imports and generated tests do not run. TypeScript also skips type checking and generated tests, and its MCP response reports `validation_mode: "write_only"` and `tests_status: "not_run"`. Provider-backed planning and code generation may still make API calls. The legacy `tests_ok` flag alone does not prove tests ran.
- `--strict` treats Python lint errors as hard validation failures; TypeScript has no lint stage.
- `--from-openapi FILE` generates from an OpenAPI 3.x spec.
- `--openapi-include-tag TAG`, `--openapi-exclude-tag TAG`, `--openapi-operation ID`, and `--openapi-limit N` curate OpenAPI conversion.
- `--language python|typescript` chooses the target server language.
- `--auth-profile none|api-key|jwt` adds optional Python auth profile metadata and env docs.
- `--middleware-profile logging|timing|rate-limit` adds optional Python middleware profiles; repeat it to combine profiles.
- `--provider anthropic|openai|openrouter` selects the generation provider. `openrouter` is the "bring any model" path: set `OPENROUTER_API_KEY` and pick any OpenRouter model with `--model` (e.g. `--model anthropic/claude-opus-4.8`), including free and low-cost ones. Generation quality and structured-output support vary by model — the recommended models are Claude Opus 4.8 (xHigh) and/or GPT 5.5 (High/Extra High). The `openai` package is a default dependency (included in all installs) because it backs both `--provider openai` and `--provider openrouter`; set `MCPFORGE_ENABLE_OPENAI_PROVIDER=1` to enable the direct OpenAI provider for use with `OPENAI_API_KEY`.

Useful status flags:
- `mcpforge list --json`
- `mcpforge inspect PATH --json`
- `mcpforge validate PATH --json`
- `mcpforge doctor --json`
- `mcpforge version --json`

For a Python server, `mcpforge inspect` lists every function in `server.py` under a
decorator called `tool`. It reads the file and does not run it, so it cannot say whether a
tool is really registered, or renamed elsewhere. `tools.unsure` holds the names it cannot
settle from the decorator, such as `name=VARIABLE`, `**options`, or a second decorator below
`@mcp.tool` when no name is given. If the file does not parse, `tools.parse_error` says why,
and the list holds only what a simple text search finds.

`mcpforge doctor --json` always prints the complete JSON report and exits 0 when
the report's `ok` is true, or 1 when it is false, matching ordinary `doctor`.

For Cloud development, use the portable [MCP Forge Cloud workflow skill](.agents/skills/mcpforge-cloud-workflow/SKILL.md).
It covers prepared startup and credential-free checks, continuing an authorized
existing PR, and the tested GitHub connector fallback when configured Git transport
is blocked, with remote history and tested contents verified before delivery.

## Tech Stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.12+ |
| Generation | Anthropic Claude via `anthropic` SDK; OpenAI and OpenRouter via `openai` SDK (included by default) |
| MCP framework | FastMCP 4 |
| CLI | Click 8 |
| Templates | Jinja2 |
| Validation | Pydantic v2 |
| Output | Rich |

## Development setup

The repository names Python 3.12 in `.python-version` and asks for uv 0.13.9 or newer; `pyproject.toml` accepts 0.13.0 (CI pins exactly 0.13.9). Set up the locked environment and run the full local check with:

```bash
make setup
make check
```

`make check` includes validation of `examples/todo-server`; on macOS it uses the available `sandbox-exec` boundary. CI disables that wrapper for the example-validation command because GitHub-hosted runners do not provide it.

## Architecture

The `generate` command sends the user's description to Claude with a structured prompt that includes FastMCP 4 idioms and a tool-schema contract. Claude returns a JSON plan (tool names, signatures, and descriptions) that mcpforge validates against a Pydantic model before rendering through Jinja2 templates into a complete project directory. The generated project is then validated with syntax checks, security scanning, ruff linting, import checks, and pytest execution. The `update` command reads an existing generated server, asks Claude for a targeted modification, writes backups for changed files, and validates the result.

## Status

### Stack

The current package version is 0.6.0, and its name on PyPI is `fastmcp-builder`. 0.5.0 was the first published release with the failure and pagination contracts and the SafeForge receipt: 0.4.0 had them but was never published, and 0.4.1 left them out. The Python projects it generates, and the Python examples here, ask for `fastmcp>=4.2.11,<5`. Python projects generated by 0.4.x ask for `fastmcp>=3.4.10,<4` and stay on FastMCP 3; `mcpforge validate` checks them with the FastMCP they have installed, and `mcpforge update` refuses them until you move them: ask for `fastmcp>=4.2.11,<5` and `mcp>=2.3.0,<3` in `pyproject.toml` and in the project's FastMCP configuration file, run `uv sync`, then `mcpforge validate`. Python projects generated by 0.3.4 ask for `fastmcp>=3.1.0` without an upper limit. Version 0.4.0 is only a GitHub tag and was never published to PyPI. Version 0.3.4 added a `fastmcp-builder` console-script alias and corrected the registry metadata. Version 0.3.3 added `mcpforge demo`, the OpenRouter provider, and MCP Registry metadata. The project targets Python 3.12+ and FastMCP 4. The repository toolchain uses Python 3.12 and asks for uv 0.13.9 or newer (`pyproject.toml` accepts 0.13.0).

### Known risks

- Generated code runs during ordinary validation. When sandboxing is enabled, which is the default on macOS, it uses `sandbox-exec` and stops if that cannot start. With `MCPFORGE_NO_SANDBOX=1`, macOS runs the code directly, without any sandbox. Other systems have none. Review generated code before use. The project's own Python and pytest report the result, so code that wants to can report a false one.
- Installing dependencies is never sandboxed and can run the project's own code. `mcpforge validate` and `update` run `uv sync`, and TypeScript validation runs `npm install`. Review a project that isn't yours first. The MCP server's `validate` tool doesn't install Python dependencies.
- An MCP client doesn't receive what uv, npm, ruff or `tsc` print when they fail, because they can quote files from outside the project. It gets ruff's findings in `server.py`, the place and number of type errors, and a sentence naming the command to run in your own terminal. There, and with `--json`, you see the full output.
- When validation fails after `generate` or `update` in the command line, self-heal asks the model provider for a repair, once. It sends `server.py` or its affected functions, the problems that the syntax, security and lint checks found in it, and for a failed import the exception's type, its message and the traceback lines inside `server.py`. In the message, paths are shortened to the project or to `~`. It doesn't send what the server prints or logs, other output of ruff, or test output; you see those yourself. An exception's message can hold a secret if your code puts one there. Strings of 20 or more token characters are replaced, a short password is not.
- Python validation runs the import check and the tests with the Python of one environment and tries no other: `UV_PROJECT_ENVIRONMENT` if set, else `.venv` in the project (the nearest folder with a `pyproject.toml`) or in the uv workspace that lists it. Without any `pyproject.toml` it is the active `VIRTUAL_ENV`, else `.venv` in the folder, and `uv sync` does not run. pytest has to be installed in that environment itself; one from your user or system packages does not count. `PYTHONPATH` and `PYTHONHOME` are not passed on: install the package into the environment instead. `UV_ENV_FILE` is not read: export the variables your server needs.
- When the import check, the tests, `tsc` or Vitest run out of time or are cancelled, mcpforge also ends what is still in the step's own process group. What moved out of it runs on, and so does everything that a step leaves behind after a normal end. On Windows only the step itself is ended. For `uv sync` and `npm install`, which can ask for a password in your terminal, only the program itself is ended.
- mcpforge looks up `uv`, `node` and `npm` through your `PATH` and trusts it, version managers included.
- TypeScript validation runs `tsc` and Vitest outside the sandbox.
- Validation runs the `pytest` command from the project's environment and goes by its exit status. The project's pytest settings, your `PYTEST_ADDOPTS` and your `PYTHONPATH` count as they do for that command; a `PYTHONPATH` that names another pytest makes the command use that one. Skipped tests, and tests that these settings leave out, can go unnoticed. Check `tests_run`: 0 means that pytest's summary named no passed or failed test, even if `valid` is true. For TypeScript, `tests_run` includes skipped tests.
- Python `--no-execute` performs static syntax, security, and lint checks only; imports and generated tests do not run. Static results are not proof of runtime behavior.
- The update command currently handles Python servers. TypeScript validation is narrower than the Python validation pipeline and does not use the Python lint or security stages.
- Provider compatibility and deployment readiness depend on the selected provider and environment. See [the provider matrix](docs/PROVIDER-MATRIX.md).

### Next steps

Use [CHANGELOG.md](CHANGELOG.md) for release history and [the provider matrix](docs/PROVIDER-MATRIX.md) for hosted-provider readiness before planning release work.

See [CHANGELOG.md](CHANGELOG.md) for the full version history.

## License

MIT
