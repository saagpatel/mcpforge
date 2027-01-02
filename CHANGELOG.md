# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2027-01-02

A security release. The MCP tools no longer pass on what uv, npm, ruff and `tsc` print when they
fail, apart from ruff's findings in `server.py` and the place and number of type errors. More
commands stop at links.

**What can newly stop:**

- `update`, `validate` and `generate --force` on a project with one of the links named below.
- Every command that writes a Python server, so also a plain `generate`, `demo`, `init` and
  `generate --no-execute`, if a folder *above* the new one holds a project (a `pyproject.toml`)
  whose `pyproject.toml`, `uv.lock`, `uv.toml` or `.venv` is a link, whose `.venv` is a file or
  has a linked `bin`, `lib` or `site-packages`, or if it holds a linked `uv.toml`.

The message names the link. Put a copy there, or for a shared environment set an absolute
`UV_PROJECT_ENVIRONMENT`.

### Security

- The MCP tools `generate`, `update`, `validate` and `doctor` return our own sentence, with the exit
  code of an install or check, instead of a failed program's output. uv quotes files such as
  `.python-version` and the `pyproject.toml` of a workspace member, and ruff, npm and `tsc` quote
  their settings. Where such a file was a link, the client received text from outside the project.
  To see the output, run the command that the sentence names in your own terminal.
- Ruff's findings in `server.py` are returned as before, except that those of `TID`, `ICN` and
  `I002` come without their text, which can be from the settings. Of a type error in a TypeScript
  project the MCP tools return only the number, such as `error TS2322`, and for a file of the
  project that is no link also the place; at most 50 of them. The message can quote any file that
  the project imports.
- `update`, `validate` and `generate --force` stop at a link in place of `pyproject.toml`, `uv.lock` or
  `uv.toml`, there and in a project above. `update` checks before it reads anything of the project.
  `validate` makes the same check, which includes `server.py` and `test_server.py`: on the command
  line before it runs `uv sync`, so not without a `pyproject.toml`; the MCP tool, which runs no
  `uv sync`, for every Python project.
- They also stop at a `.venv` that is a link or a file naming another folder, and at a real one whose
  `bin`, `lib` or `site-packages` is a link: `uv sync` changed that other environment, and could
  delete packages there. To use a shared environment, name it with an absolute
  `UV_PROJECT_ENVIRONMENT`.

**What this does not stop:**

- On the command line, also with `--json`, you still see everything these programs print. That can
  quote a linked file that isn't checked, such as `.python-version`.
- The MCP tools `inspect` and `list_generated_servers` follow links. They return names from the
  files, such as those of tools, environment variables and servers, but no values.
- A package in `site-packages` that is itself a link is not noticed.
- In a TypeScript project no link is checked before `npm install`.
- A project's own code runs with your rights during `uv sync`, `npm install` and TypeScript checks,
  and can read files during validation. Review a project that isn't yours first.
- Self-heal on the command line still sends the model provider the message of a failed import, as
  the README describes.

### Changed

- The default model for `--provider openai` is `gpt-6-luna` instead of `gpt-4o-mini`, which OpenAI
  shuts down on January 14, 2027. Reasoning is turned off for it. No call to the real model has
  been made yet.
- Without `--model`, `--provider openai` now uses that default. Before, it asked OpenAI for the
  Claude default model.

### Added

- On the command line, `generate` now adds `readOnlyHint` to Python tools that only read: those
  your plan marks so, and those whose name and HTTP method say so (`get_item`, `list_files`) while their code shows no
  write. The second is a guess, so check it. It sets only the label, not the retry permission. A
  "Label mismatch" line names each labelled tool whose code (or a helper in the same file) shows a
  write that is recognised; the check is partial. The `init` template is labelled, too. The MCP
  server's `generate` tool does not add the label yet.

## [0.5.0] - 2026-12-25

New Python servers and every bundled Python example run on FastMCP 4 (MCP SDK 2).
TypeScript servers are unchanged.

### The contracts and the SafeForge receipt are back

0.4.1 left out two parts of the unpublished 0.4.0 tag. 0.5.0 has both again, with the fixes
listed below:

- The failure and pagination contracts: `mcpforge contracts` with `pagination-example`,
  `pagination-docs`, `failure-docs` and `fixtures`, the `failure_contract` and `pagination`
  fields of a planned tool, and `failure_contracts.json` and `failure_runtime.py` in generated
  servers. A server whose tool declares a contract or pagination, or that comes from an OpenAPI
  operation with a cursor or page parameter, returns the `status`, `failure` and `items`
  envelope instead of the plain upstream response, as in 0.4.0. Servers you generated with
  0.4.1 are not changed.
- The SafeForge receipt: `mcpforge.forge_receipt` and `mcpforge.safeforge_fixture`, with the
  eight tool fields it reads (`permissions`, `auth_scopes`, `data_zones`,
  `egress_destinations` and four `*_hint` fields). A saved plan that carries them loads and
  keeps them. They are no longer part of the plan schema that a model provider is sent.
  In the failure contracts, `read_only_hint` and `idempotent_hint` set the default retry
  permission again, as in 0.4.0.

### Upgrading from 0.4.x

- Servers that mcpforge 0.4.x wrote stay on FastMCP 3, because they ask for
  `fastmcp>=3.4.10,<4`. `mcpforge validate` and `mcpforge list` work on them as before:
  validation uses the FastMCP that is installed in the project's own environment. `update`
  (command line and MCP tool) refuses them until you move them, before a model is asked, because
  it would write FastMCP 4 code and does not change `pyproject.toml`. Servers from 0.3.4 or
  earlier have no upper limit, so a fresh install without their `uv.lock` can bring in FastMCP
  4, and `validate` then shows the errors of the server's own import or tests. To move a server,
  ask for `fastmcp>=4.2.11,<5` and `mcp>=2.3.0,<3` in its `pyproject.toml` and `fastmcp.json`,
  run `uv sync`, then `mcpforge validate`. The [upgrade
  guide](https://gofastmcp.com/getting-started/upgrading/from-fastmcp-3) lists what FastMCP 4
  changed.
- mcpforge itself needs FastMCP 4. Installed with `pip` next to code that needs FastMCP 3 it
  conflicts; `uv tool install fastmcp-builder` keeps it apart.

### New default model

**Not yet tried with a real model:** Claude Sonnet 5.6 as the default and the new FastMCP 4
prompts were checked with recorded answers and against Anthropic's documentation, but no real
model has written a server with them yet. To stay on the old model, pass
`--model claude-sonnet-4-6`; to stay on the old version, install `fastmcp-builder==0.4.1`.

- The default model is now `claude-sonnet-5-6`, because `claude-sonnet-4-6` may be retired
  from February 17, 2027. It costs $2 / $10 per million tokens instead of $3 / $15. It
  thinks before it answers, which is billed as output and can make a run take longer: each
  call now has room for the thinking on top of the answer, and a call that runs out of room,
  or that the model declines, stops with a clear error (no traceback) instead of using half
  an answer. A connection that breaks, or an overload, in the middle of a streamed answer is
  tried again, like other temporary errors. Stay on the old model with
  `--model claude-sonnet-4-6` until it is retired.
- `temperature` is sent only to models that are known to accept it (Claude 3.x, and Opus,
  Sonnet and Haiku 4 up to 4.6). Newer or unknown models, such as `--model claude-sonnet-5-6`,
  used to fail with a 400 and now work.

### Changed

- The generator, multi-file generator, test generator, updater and self-heal prompts, the
  README template and the command help now describe FastMCP 4. Each prompt lists the names
  FastMCP 4 removed or changed and what to use instead. Test generation tells rate-limited
  servers to lift the limits in their tests.
- `mcpforge update` stops, before anything is sent to a model, on a project that runs on
  FastMCP 3 (its `pyproject.toml` asks for `<4`, or FastMCP 3 is installed in its `.venv`),
  and says how to move it first: updates are now written for FastMCP 4, and `update` does not
  change `pyproject.toml`. The same applies to the MCP tool `update`.
- Python servers that mcpforge writes (`generate`, `update`, self-heal, `init`, `demo`) start
  without FastMCP's banner: `mcp.run(...)` gets `show_banner=False`. FastMCP 4 otherwise asks
  pypi.org for a newer version when it shows the banner, so a start could contact a server.
  `FASTMCP_CHECK_FOR_UPDATES=off` switches the check off from outside, for servers that were
  written before and for `fastmcp run`, which shows the banner itself. This is FastMCP's own
  check only; code that a model writes into a server can still contact anybody.
- FastMCP is now `>=4.2.11,<5` in the package, both generated-project templates, the
  pagination example generator and every Python example. Generated projects also ask for
  `mcp>=2.3.0,<3`, the SDK FastMCP 4 builds on, and the package asks for `pydantic>=2.12.0`,
  which FastMCP 4 needs. 4.2.11 is the first release with the security fixes of December 22.
- The three pagination example servers use the SDK 2 request handlers and `MCPError`, and
  read `next_cursor`. The failure-semantics document shows the `resultType` field that
  FastMCP 4 adds to tool results.
- Python validation chooses one environment and runs the import check and the tests with
  its Python, instead of `uv run`. The README has the rule. A project without `pytest` is
  reported; a `pytest` from elsewhere could run before. The result names the
  environment. `PYTHONPATH` and `PYTHONHOME` are not passed on to these two steps:
  install the package instead. A file named in `UV_ENV_FILE` is no longer read: export
  its variables. Without a `pyproject.toml`, `uv sync` does not run.
- The plan that a model provider is asked for no longer lists the eight SafeForge fields of
  a tool (`permissions`, `auth_scopes`, `data_zones`, `egress_destinations` and the four
  `*_hint` fields). They went to the provider with every planning request. A plan that
  carries them still loads, and the SafeForge receipt reads them as before.

### Removed

- The TypeScript version of the failure runtime. No generated server ever used it, only
  `mcpforge contracts fixtures`, which now runs the two Python server types and no longer
  needs Node.js.
- The separate cleanup time of `failure_runtime.py` (`CLEANUP_GRACE_S`). A call now ends
  when the operation has ended, so cleanup that hangs holds the call. The deadline and a
  client that cancels stop a generator's own `finally` at its first real wait: put cleanup
  that has to finish into `with CancelScope(shield=True):`, with
  `from anyio import CancelScope`.

### Added

- Validation refuses a Python server that uses a name FastMCP 4 removed, changed or
  deprecated, unless the project runs on FastMCP 3. Examples are `ctx.sample`, `import_server`,
  `mount(prefix=)`, `as_proxy`, an `httpx` client passed to FastMCP, `.nextCursor`,
  `Client("server.py")` with a string path, `ctx.elicit` without `response_type`, `McpError`
  from `mcp`, `client.ping()` and `on_initialize`. Each finding gives the file, the line and the
  replacement. Generation, updates and `--no-execute` make the same check.

### Fixed

- Failure contracts: two tools with the same name, such as the OpenAPI operations
  `listItems` and `list_items`, shared one retry permission, so a write could be marked
  retryable. `generate` now refuses such a plan before it generates code. With
  `--interactive` you can rename a tool first.
- `generate` checks the output folder before it generates code. A folder that isn't empty
  (without `--force`) used to be reported only after the paid model calls.
- `generate`, `init` and `update` report a read-only file or a full disk as an error
  message, not a traceback.
- `failure_runtime.py` reports an operation's malformed JSON as `malformed`, which is
  never retryable, and its own `TimeoutError` as `timeout`. Both were `upstream_error`.
- Values, items and the end of a stream that arrive after the deadline no longer count,
  also when the operation held the event loop. A stream whose items are always ready stops
  at its deadline and can be cancelled.
- An error while a stream is closed no longer replaces the failure that came first.
- The MCP server's `validate` tool finds the environment of a uv workspace member and one
  set with `UV_PROJECT_ENVIRONMENT`. It used to answer `not_run`, even after `uv sync`.
- `validate` answers at once for a folder without a server, and for one where `server.py`
  or `src/server.ts` is not a regular file. A pipe of that name could make it wait forever.
- `validate` answers `not_run` for a `server.py` it cannot read, instead of failing.
- When the import check, the tests, `tsc` or Vitest run out of time or are cancelled, what
  is still in their process group is ended as well. It could run on, and hold up the
  answer. What a step leaves behind after a normal end, or what moved out of the group,
  runs on. On Windows only the step itself is ended.
- `uv sync` installs the project you name, also when `UV_PROJECT` or `UV_WORKING_DIR` is
  set. The import check and the tests ignore the two as well.
- `validate` says so when a test run fails without a failed test, and shows the end of the
  output. A Vitest that fails without a message no longer counts as a success. With `--json`
  the output is in `test_output`. The MCP server's `validate` says it with one fixed sentence
  and returns no output.
- The command line prints names, paths and messages as they are. Square brackets in them
  could end it with an error of its own, and control characters reached the terminal.
  Not covered: Unicode line separators and bidirectional marks are printed unchanged, and
  Rich's own `Text` objects lose a few control characters (bell, backspace) before the
  filter sees them. Python's own report of an unexpected error is not covered either.

### Security

- Quotes in a project's folder name can't add rules to the macOS sandbox. `sandbox-exec`
  is started by its full path, and a step whose sandbox can't start is reported as failed.
- `generate --force`, `init --force` and `contracts pagination-example --force` stop too if a
  file they would write, or a folder on the way to it, is a link.
- Self-heal sends less to the model provider when a server can't be imported: the
  exception's type, its message and the traceback lines inside `server.py`. It used to send
  the complete error output, with everything the server logged and full local paths. It also
  no longer sends output of ruff that isn't a problem in `server.py`. Your own screen shows
  everything as before. A secret in the exception's message is still sent, unless it is a
  string of 20 or more token characters.

## [0.4.1] - 2026-12-25

The first published release after 0.3.4. It contains the `.env` fix and what is listed
under 0.4.0, without two unfinished parts (see Removed).

### Security

- A `.env` file in the current folder could make `mcpforge-server` and
  `fastmcp-builder` listen on the network. FastMCP reads its options from that file, so
  `FASTMCP_TRANSPORT` and `FASTMCP_HOST` in it replaced the local stdio connection.
  Whoever could reach the port could then call the tools, which write files and run code,
  without signing in. The file can come with any project you start the server in.
  The server no longer reads options from it.
  - Affected: 0.3.4 and the 0.4.0 tag, both confirmed. Earlier versions start the server
    the same way. The `mcpforge` command itself doesn't start a server, so the file can't
    open it to the network.
  - Until you update: set `FASTMCP_ENV_FILE=/dev/null` in the server's environment (in
    your MCP client's settings), or start it only in folders whose `.env` you know.
  - If you set FastMCP options in a `.env` on purpose: use real environment variables, or
    name the file in `FASTMCP_ENV_FILE`.
  - Python servers that mcpforge generated still read a `.env` in the folder they are started
    in, as every FastMCP server does. They name their transport in the code, but a server that
    uses HTTP takes its host and port from there.
  - FastMCP's own `fastmcp run` reads the file before mcpforge's code starts, so this fix
    doesn't cover it. Start the server with one of the two commands above.
- `update` and self-heal stop if `server.py`, `test_server.py` or one of their `.bak` files
  is a link, also a hard link. They used to read and write through it, which could reach a
  file outside the project. This finds links that are there when mcpforge looks. It does not
  protect against another program that changes the project folder at the same time, or against
  the project's own code while its dependencies are installed: `uv sync` is not sandboxed and
  can already reach every file you can. Review a project that isn't yours first.
  `generate --force` and `demo --force` still write through links, as in 0.3.4.
- Lint and `doctor` start `ruff` in Python's isolated mode and with a short list of
  variables, such as `PATH` and `HOME`. `RUFF_*` and `PYTHON*` settings don't count there.
  They could load code from the current folder or make lint overwrite a file. Ruff no
  longer writes a cache. A Python that needs `LD_LIBRARY_PATH` to start fails both.
  After `pip install --user -e`, and on Windows after any `pip install --user`, ruff is no
  longer found: install mcpforge in an environment of its own.

### Removed

- The failure and pagination contracts from 0.4.0: `mcpforge contracts` with
  `pagination-example`, `pagination-docs`, `failure-docs` and `fixtures`, and the
  `failure_contract` and `pagination` fields of a planned tool. Generated servers return
  the plain upstream response again instead of the `status`, `failure` and `items`
  envelope, also for OpenAPI operations with a cursor or page parameter.
  This only affects you if you installed the v0.4.0 tag from GitHub. That version was
  never published to PyPI. Servers you already generated keep working, because they
  carry their own copy of the runtime. A saved plan with one of the two fields is
  refused: remove both fields, or stay on the v0.4.0 tag, which doesn't have the
  `.env` fix. The contracts are planned for 0.5.0.
- The SafeForge receipt from 0.4.0: `mcpforge.forge_receipt`, `mcpforge.safeforge_fixture`,
  their assets, document and JSON schema, and eight fields of a planned tool:
  `permissions`, `auth_scopes`, `data_zones`, `egress_destinations`, `read_only_hint`,
  `destructive_hint`, `idempotent_hint` and `open_world_hint`. They were only in the
  Python API and in the plan data, which the MCP server's `plan` tool returns; no command
  used the receipt. The v0.4.0 tag keeps them.
  A saved plan that has these fields still loads, and they are ignored. No prompt or
  template mentioned them, but they were part of the plan that the model saw when it
  wrote the code. In v0.4.0, `read_only_hint` and `idempotent_hint` also set the default
  retry permission in the failure contracts, which are gone too.

### Fixed

- A fresh install could bring in version 1 or later of the `anthropic` package, which no
  longer takes `temperature`. Generating with the default model then stopped with a
  `TypeError`. mcpforge now asks for `anthropic` below 1, and for `openai` below 4.
  0.3.4 has the same problem: `pip install "anthropic<1"` in its environment helps there.
- Validation runs the `pytest` command that is installed in the project's environment. If the
  project had none, another `pytest` on your `PATH` could run instead and report success.
- `list` and the MCP tool `list_generated_servers` skip a folder whose `config.json` or server
  file they can't read. `list` says so in a warning, the tool under `skipped`. In 0.4.0 one
  bad `config.json` stopped the whole list.
- A `ruff` that fails without a message is reported instead of counting as a clean file.
- A project's ruff settings `fix` and `fix-only` no longer change `server.py` during lint.

## [0.4.0] - 2026-12-24

Tagged, but never published to PyPI: the `.env` problem described under 0.4.1 was found
before the upload. Use 0.4.1.

This release collects six months of work since 0.3.4. For installers, the main
change is that new Python servers and every bundled Python example now ask for
`fastmcp>=3.4.10,<4`, so they no longer pick up FastMCP 4 unseen.

### Added

- `mcpforge contracts`: shared contracts for failure outcomes and pagination,
  with documentation, a CLI group and credential-free fixture checks.
- `mcpforge contracts pagination-example` writes an installable example server
  for cursor, offset or page-token pagination. Three of them are committed under
  [examples/pagination](https://github.com/saagpatel/mcpforge/tree/v0.4.0/examples/pagination).
- Failure contracts for generated Python servers: defined behaviour for timeouts,
  cancellation and cleanup, in `failure_contracts.json` and `failure_runtime.py`.
  They are written when a tool declares a failure contract or pagination. An OpenAPI
  operation with a recognised pagination parameter (`cursor`, `page_token`, `offset`
  and similar) gets them without asking. All tools of that server that call an upstream
  service are then generated to return a `status`, `failure` and `items` envelope
  instead of the raw response. Check `status`: a failure there does not set `isError`.
  Only the pagination examples and the contract fixtures set it.
  Generated TypeScript servers don't have this; a TypeScript version of the runtime
  is used by `mcpforge contracts fixtures` only.
- A no-execute forge receipt for SafeForge, which also records the runtime
  inputs it was built from.
- `scripts/stranger_test.sh`: installs mcpforge into an empty temporary folder
  (from PyPI or a local wheel), runs the offline weather demo, and runs the demo's
  own tests. It needs no API key and makes no model call.
- Tests that fail if any template or example lacks the FastMCP upper limit, and
  that the version in `pyproject.toml`, `__init__.py`, `server.json`, the README
  and the changelog all agree.

### Changed

- `mcpforge inspect` labels a complete remote configuration `Remote MCP Config Complete`
  instead of `Remote MCP Ready`.
- `--openapi-limit` must be at least 1.
- FastMCP is now `>=3.4.10,<4` in the package, the Python project
  templates, `fastmcp.json`, and every Python example.
- Generated servers listen at other paths. `fastmcp.json` names `/mcp` instead of
  `/mcp/`, and servers with the SSE transport use `/sse` instead of `/mcp`, in
  `config.json` too. Update client settings when you regenerate a server.
- TypeScript generation with a transport other than stdio is refused. It used to go
  on although the generated server only speaks stdio.
- The MCP server's `validate` tool no longer installs a Python project's dependencies.
  Installing can run the project's own build code. Without a `.venv` it reports
  `not_run` and asks you to review the project and run `uv sync`. Servers that
  mcpforge generated and installed validate as before.
- `mcpforge inspect` lists every function under a decorator called `tool`, on any
  object. `tools.unsure` holds the names it cannot settle from the decorator, and
  `tools.parse_error` says why a file could not be parsed.
- The README shows the safe `mcp-audit check` command first.
- Release builds are reproducible: the publish workflow rebuilds from a fresh
  clone, compares checksums, writes a software bill of materials and signs build
  provenance. A new check runs the same steps on pull requests.
- CI uses uv 0.13.9, and the repository accepts 0.13.0 or newer. `make check` runs
  every local check in one command.
- Repository housekeeping: Cursor Cloud environment, privacy cleanup of
  home-directory paths in docs, and workflow permission and action pinning.

### Fixed

- Generated projects require patched MCP SDK releases, and the package allowlist
  accepts only known distributions (names are compared the standard way).
- Default output paths for generated servers stay inside the working folder.
- Validation stops after a failed or rejected install, runs ruff through the
  interpreter and says when it is missing, and reports a failed pytest run even
  when it prints nothing. Passed and failed counts come from the final summary.
- Updates must return JSON with string `server_code` and `test_code` fields
  before either file is replaced.
- Inspection and discovery name the file when a project's configuration is
  malformed, and accept a null deployment transport.
- OpenAPI generation reports malformed path items and operations and honors the
  requested transport in the CLI and the MCP server. Plan previews honor an
  explicit transport.
- The MCP server reports the mcpforge version at initialization and checks
  language, template, transport and profile choices before planning. Relative
  paths resolve from the configured workspace.
- `mcpforge doctor --json` exits 1 when a prerequisite check fails. `doctor` checks
  the `ruff` that comes with mcpforge instead of one on `PATH`, and no longer needs a
  `pytest` on `PATH`, because every generated project installs its own.
- TypeScript `--no-execute` and MCP `no_execute` write files without installing,
  type checking or running tests, and say so.
- In the failure contracts, which 0.4.1 removes: a generator's own cleanup is no longer interrupted by a timeout or
  cancellation.
- The interactive OpenAPI flow creates its client before refinement.
- The reproducibility checker reports build failures with exit code 2.
- Validation works on Macs where uv keeps its cache outside the project: the
  sandboxed import check and tests use a cache inside the project folder, so valid
  servers are no longer reported as invalid.
- `ruff` is now a runtime dependency, and validation runs it through the installed
  interpreter. A plain install crashed in validation, the demo included, when no
  `ruff` was on `PATH`.
- The installed `mcpforge version` now matches the package version. The 0.3.4
  wheel printed 0.3.3.

### Security

- Dependency updates for published advisories, including click, mcp, cryptography,
  dnspython, anyio, PyJWT and joserfc, plus zod in the TypeScript examples.

### Tests

- Coverage raised from 84% to 92% and the 90% gate cleared. Added TypeScript
  generation, protocol and package-allowlist coverage.

## [0.3.4] - 2026-06-28

### Fixed

- Added the `fastmcp-builder` console-script alias so the MCP Registry can launch
  the server with `uvx fastmcp-builder`.
- Corrected MCP Registry metadata for the PyPI `fastmcp-builder` package.

## [0.3.3] - 2026-06-20

### Added

- `mcpforge demo`: generate a complete, validated weather MCP server with no API
  key and no spend. It runs the real plan → generate → validate pipeline against
  a built-in recording (a replay client serving a packaged cassette), so new
  users can see exactly what mcpforge produces before configuring a provider.
- OpenRouter provider (`--provider openrouter`): run generation against any
  OpenRouter model with a single `OPENROUTER_API_KEY`, including free and
  low-cost ones. Structured output forces schema-honoring routing
  (`provider.require_parameters`), and the CLI surfaces a recommended-models
  note (Claude Opus 4.8 / GPT 5.5).
- Official MCP Registry metadata: `server.json`, a README `mcp-name` marker, and
  `docs/registry-publish.md` describing the publish flow.

### Changed

- `generate_json()` now uses Anthropic structured outputs (`messages.parse` with
  `output_format`) instead of `temperature=0` plus JSON extraction. `generate()`
  and `generate_stream()` forward `temperature` only for models that accept it
  (a version floor of Opus ≥ 4.7 plus the Fable/Mythos families), so the newest
  reasoning models (Opus 4.7+, Fable 5) work without a 400.

### Documentation

- README now leads with a hero GIF driven by `mcpforge demo` (deterministic, no
  API key) and documents the `demo` command and the OpenRouter provider.

## [0.3.2] - 2026-06-20

### Changed

- Bumped the `fastmcp` dependency floor from `>=3.2.3` to `>=3.4.2`, tracking the
  latest FastMCP 3.x release. Generated-server shape and the full example suite
  were re-validated against FastMCP 3.4.2.

### Fixed

- Removed a personal email address from the published package metadata
  (`[project.authors]` in `pyproject.toml`). PyPI metadata is immutable, so a new
  release was required to correct the public project page.

### Documentation

- Repositioned the README to lead with "one English sentence in, a tested,
  spec-free FastMCP 3.x server out", added a bring-your-own-key note with a
  clearly-estimated per-generation cost range, and fixed the dangling
  `demo-assets.md` link.
- Rendered and embedded the deterministic `run-and-test.gif` demo (drives the
  committed `examples/todo-server` fixture, no API key required) and added
  `demo-assets.md` with the demo shot list and per-asset sanitization checklist.

## [0.3.1] - 2026-06-18

### Security

- Upgraded `idna` (3.11 → 3.18) and `starlette` (1.0.0 → 1.2.1) in the locked
  dependency set, resolving GHSA-65pc-fj4g-8rjx (CVE-2026-45409) and
  GHSA-86qp-5c8j-p5mr (CVE-2026-48710).
- Upgraded `vitest` to `^4.1.0` in the TypeScript example fixtures, resolving
  GHSA-5xrq-8626-4rwp (CVE-2026-47429). Development-only dependency in the
  examples; not part of the published `fastmcp-builder` distribution.

### Documentation

- Rewrote the README into a 60-second quick start with PyPI, Python, and CI
  badges, a synthetic sample generated server, and copy-paste commands.
- Added a "Build, then audit" section pairing mcpforge with the companion
  `mcp-audit` (`mcp-permission-audit`) tool.
- Added reproducible [`vhs`](https://github.com/charmbracelet/vhs) demo tapes
  under `docs/assets/` (hero, run-and-test, build-then-audit) with pre-staged
  README embed slots, plus a `demo-assets.md` shot-list and `launch-posts.md`
  launch drafts.

## [0.3.0] - 2026-05-10

### Added

- Read-only generated-server inspection through `mcpforge inspect`.
- Local readiness diagnostics through `mcpforge doctor`.
- JSON output for status-oriented commands including `list`, `validate`, and `version`.
- MCP server parity for generation options, inspection, doctor checks, and server discovery.
- OpenAPI curation controls for tags, operations, limits, auth/env metadata, and method/path metadata.
- Generated `.env.example`, Python `fastmcp.json`, and TypeScript README/env scaffolding.
- Live generated fixture examples for REST API, filesystem, database, and TypeScript todo profiles.
- Provider abstraction with Anthropic stable and OpenAI explicitly gated until deterministic evidence exists.
- First-class prompt/resource model support and prompt/resource conformance checks.

### Changed

- Publish the Python distribution as `fastmcp-builder` while preserving the `mcpforge` import package and console commands.
- Hardened TypeScript validation so Vitest test counts come from the real test summary.
- Hardened nested template-injection checks across plan content.

## [0.2.0] - 2026-05-10

### Added

- FastMCP 3.x server generation from plain-English descriptions.
- Claude-powered code generation via the Anthropic API.
- Interactive CLI (`mcpforge`) with `generate`, `update`, `validate`, `list`, `init`, and `version` commands.
- MCP server mode (`mcpforge-server`) for IDE and agent integration.
- Jinja2-based template system for server scaffolding.
- YAML configuration support for generation parameters.
- Rich terminal output with progress indicators.
- Python and TypeScript generated-server examples.
- PyPI publishing workflow via GitHub Actions.

### Changed

- Centralized the default Anthropic model pin so the CLI, API client, and MCP server share one source of truth.
- Treat executed test failures as validation failures in CLI and MCP validation outputs.
- Updated generated-server guidance and bundled examples to use standard Python exceptions instead of string-based `McpError`.
- Aligned CI with the package's Python 3.12+ runtime requirement.

## [0.1.0] - 2024-12-01

### Added
- Initial project scaffold
- Basic FastMCP server generation prototype

[Unreleased]: https://github.com/saagpatel/mcpforge/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.6.0
[0.5.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.5.0
[0.4.1]: https://github.com/saagpatel/mcpforge/releases/tag/v0.4.1
[0.4.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.4.0
[0.3.4]: https://github.com/saagpatel/mcpforge/releases/tag/v0.3.4
[0.3.3]: https://github.com/saagpatel/mcpforge/releases/tag/v0.3.3
[0.3.2]: https://github.com/saagpatel/mcpforge/releases/tag/v0.3.2
[0.3.1]: https://github.com/saagpatel/mcpforge/releases/tag/v0.3.1
[0.3.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.3.0
[0.2.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.2.0
[0.1.0]: https://github.com/saagpatel/mcpforge/releases/tag/v0.1.0
